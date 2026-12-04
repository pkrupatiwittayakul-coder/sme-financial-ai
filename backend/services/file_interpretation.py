"""Choose a file-specific interpretation, and remember human decisions within a company."""
import hashlib
import json
import re
from pathlib import PurePath

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from backend.database import ColumnMapping, File, FileInterpretation, InterpretationTemplate, Period, RawRecord
from backend.services.interpretation import (
    ROLE_OPTIONS, fallback_interpretation, is_familiar_template, validate_interpretation,
)


def layout_signature(file, columns):
    # Keep unrelated exports separate even when both systems use columns A/B/C.
    # Recognise conventional trailing report periods, e.g. receipts_2026-01.csv.
    sheet = file.sheet
    name = PurePath((sheet.original_filename if sheet else file.filename) or "")
    family = re.sub(r"[-_ ](?:20\d{2}[-_]?(?:0[1-9]|1[0-2])|"
                    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[-_ ]?20\d{2})$",
                    "", name.stem, flags=re.IGNORECASE)
    parts = [family, name.suffix, file.file_type, list(columns)]
    if sheet and sheet.multi_sheet:
        parts.append(sheet.sheet_name)
    source = json.dumps(parts, ensure_ascii=False)
    return hashlib.sha256(source.encode()).hexdigest()


def _insert_if_new(db, model, values):
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else postgres_insert
    statement = insert(model).values(**values).on_conflict_do_nothing()
    return db.execute(statement).rowcount == 1


def trusted_template(db, file, columns):
    """Only an owner's explicit per-layout decision may bypass the designer for opaque exports."""
    template = db.get(InterpretationTemplate, (file.period.company_id, layout_signature(file, columns)))
    if template and template.auto_apply and not template.conflicted:
        return template.payload
    return None


def _bindings(payload):
    return (payload["entity_key"], payload["record_kind"], sorted(
        (field["source_column"], field["attribute"], field["role"]) for field in payload["fields"]
    ))


def _legacy_roles(db, file, columns, fallback):
    """Keep deliberate edits to the old mappings visible when adopting an old file."""
    if file.file_type not in ROLE_OPTIONS:
        return None
    saved = db.scalars(select(ColumnMapping).where(ColumnMapping.file_id == file.id)).all()
    roles = {f["source_column"]: f["role"] for f in fallback["fields"]}
    changed = False
    for mapping in saved:
        if mapping.raw_column not in roles or not mapping.approved:
            continue
        role = mapping.standard_field if mapping.approved > 0 else None
        if role == "unknown":
            role = None
        if role not in (None, *ROLE_OPTIONS[file.file_type]):
            continue
        if role != roles[mapping.raw_column]:
            changed = True
            roles[mapping.raw_column] = role
    if not changed:
        return None
    fields = [{**field, "role": roles[field["source_column"]]} for field in fallback["fields"]]
    try:
        return validate_interpretation({**fallback, "record_kind": file.file_type, "fields": fields}, columns)
    except ValueError:
        # Older versions allowed several columns to claim a single posting role.
        # The owner must resolve it; do not execute either guess.
        return fallback


def ensure_interpretation(db, file, columns, design):
    """Return the durable row for an upload; reruns cannot overwrite an owner's correction."""
    existing = db.get(FileInterpretation, file.id)
    if existing:
        return existing

    signature = layout_signature(file, columns)
    template = db.get(InterpretationTemplate, (file.period.company_id, signature))
    fallback = fallback_interpretation(file.file_type, columns)
    familiar = is_familiar_template(file.file_type, columns)
    source = design.get("source", "fallback")
    payload = validate_interpretation(design.get("interpretation", fallback), columns)
    status = "proposed"
    old_roles = _legacy_roles(db, file, columns, fallback)
    if template and template.auto_apply and not template.conflicted and old_roles is None:
        payload, source, status = template.payload, "company_template", "approved"
    elif old_roles is not None:
        payload, source = old_roles, "legacy_mapping"
    elif template and not template.conflicted:
        # A matching filename and opaque headers can still mean a different thing.
        # Reuse the approved interpretation as a suggestion in that case.
        if source != "llm" or _bindings(template.payload) == _bindings(payload):
            payload, source = template.payload, "company_template"
            if familiar and _bindings(payload) == _bindings(fallback):
                status = "approved"
    elif not template and source == "fallback" and familiar and payload == fallback:
        status = "approved"

    _insert_if_new(db, FileInterpretation, dict(file_id=file.id, signature=signature,
                                               payload=payload, source=source, status=status, version=1))
    return db.get(FileInterpretation, file.id, populate_existing=True)


def approve_interpretation(db, file, columns, expected_version, payload, *, auto_apply=False):
    """Compare and swap the interpretation, and refresh its company template in this transaction."""
    payload = validate_interpretation(payload, columns, for_approval=True)
    signature = layout_signature(file, columns)
    values = dict(signature=signature, payload=payload, source="user", status="approved",
                  version=expected_version + 1)
    if expected_version == 0:
        saved = _insert_if_new(db, FileInterpretation, {"file_id": file.id, **values})
    else:
        changed = db.execute(update(FileInterpretation).where(
            FileInterpretation.file_id == file.id, FileInterpretation.version == expected_version
        ).values(**values))
        saved = changed.rowcount == 1
    if not saved:
        return None

    company_id = file.period.company_id
    _insert_if_new(db, InterpretationTemplate, dict(company_id=company_id, signature=signature,
                                                    payload=payload, conflicted=False))
    template = db.scalars(select(InterpretationTemplate).where(
        InterpretationTemplate.company_id == company_id, InterpretationTemplate.signature == signature
    ).with_for_update()).one()
    decisions = db.scalars(select(FileInterpretation.payload).join(File, File.id == FileInterpretation.file_id)
                           .join(Period, Period.id == File.period_id).where(
                               Period.company_id == company_id, FileInterpretation.signature == signature,
                               FileInterpretation.source == "user"))
    template.conflicted = any(_bindings(other) != _bindings(payload) for other in decisions)
    template.payload = payload
    template.auto_apply = auto_apply
    db.flush()
    return db.get(FileInterpretation, file.id, populate_existing=True)


def validate_source_values(db, file, interpretation):
    """Check posting roles against every imported value before accepting the binding."""
    from backend.services.record_extractor import validate_monetary_bindings

    roles = {field["source_column"]: field["role"] for field in interpretation.payload["fields"]}
    rows = db.scalars(select(RawRecord.raw_data).where(RawRecord.file_id == file.id)
                      .order_by(RawRecord.row_number, RawRecord.id)).yield_per(500)
    validate_monetary_bindings(rows, roles, file.id, interpretation.version)
