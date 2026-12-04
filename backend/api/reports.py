"""Read-only management reports and source evidence for the signed-in owner."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session, selectinload

from backend.api.records import require_owned_period
from backend.database import BusinessRecord, FileInterpretation, JournalEntry, Period, RawRecord, get_db
from backend.services.predictive_report import build_predictive_report, evidence_reference, source_query

router = APIRouter()


@router.get("/{period_id}/predictive")
def predictive_report(period: Period = Depends(require_owned_period), db: Session = Depends(get_db)):
    return build_predictive_report(db, period)


@router.get("/{period_id}/entries/{entry_id}")
def journal_detail(entry_id: int, period: Period = Depends(require_owned_period), db: Session = Depends(get_db),
                   raw_record_id: int | None = None, interpretation_version: int | None = None):
    entry = (db.query(JournalEntry).options(selectinload(JournalEntry.lines))
             .filter_by(id=entry_id, period_id=period.id, status="posted").one_or_none())
    if entry is None:
        raise HTTPException(404, "Posted journal entry not found in this period")
    record = source_query(db, period.id).filter(BusinessRecord.id == entry.source_record_id).one_or_none()
    if ((raw_record_id is not None and (not record or record.raw_id != raw_record_id))
            or (interpretation_version is not None and (not record or record.interpretation_version != interpretation_version))):
        raise HTTPException(409, "This posting was rebuilt. Reopen the statement to inspect its current journal evidence.")
    evidence = evidence_reference(period.id, entry.id, record)
    raw = db.get(RawRecord, record.raw_id) if record and record.raw_id is not None else None
    raw_data = raw.raw_data if raw else None
    interpretation = db.get(FileInterpretation, record.file_id) if record else None
    fields = None
    if interpretation and interpretation.version == record.interpretation_version:
        fields = [{**field, "value": (raw_data or {}).get(field["source_column"])}
                  for field in interpretation.payload.get("fields", [])]
    elif record:
        posted = db.get(BusinessRecord, record.id)
        roles = (posted.normalized_data or {}).get("ontology", {}).get("roles")
        if roles is not None:
            fields = [{"source_column": column, **binding, "value": (raw_data or {}).get(column)}
                      for column, binding in roles.items()]
    return {**evidence, "date": entry.date, "description": entry.description,
            "record_type": record.record_type if record else None, "raw_data": raw_data, "fields": fields,
            "lines": [{"account_code": line.account_code, "account_name": line.account_name,
                       "debit": line.debit, "credit": line.credit} for line in sorted(entry.lines, key=lambda l: l.id)]}
