"""Identify exactly which period-level ontology the owner reviewed before posting."""
import hashlib
import json

from sqlalchemy import update

from backend.database import EntityDesign, EntityRelationDesign, File, FileInterpretation, Period, PeriodOntologyApproval


def lock_period(db, period_id):
    # A real write also opens a SQLite transaction before a nested savepoint.
    db.execute(update(Period).where(Period.id == period_id).values(status=Period.status))


def active_design(db, period_id, meanings=None):
    """The effective graph shared by display, approval, validation and instance building."""
    if meanings is None:
        meanings = (db.query(FileInterpretation).join(File, File.id == FileInterpretation.file_id)
                    .filter(File.period_id == period_id).all())
    current_keys = {m.payload["entity_key"] for m in meanings}
    approved_files = {m.file_id for m in meanings if m.status == "approved"}
    kinds = {}
    for m in meanings:
        if m.status == "approved":
            kinds.setdefault(m.payload["entity_key"], set()).add(m.payload["record_kind"])
    entities = db.query(EntityDesign).filter_by(period_id=period_id).order_by(EntityDesign.entity_key).all()
    relations = db.query(EntityRelationDesign).filter_by(period_id=period_id).order_by(
        EntityRelationDesign.from_key, EntityRelationDesign.to_key, EntityRelationDesign.label,
        EntityRelationDesign.cardinality, EntityRelationDesign.objective).all()
    visible = []
    for entity in entities:
        bound_row = entity.entity_key == "UnresolvedRow" or any(
            isinstance(attr, dict) and "source_column" in attr for attr in entity.attributes or [])
        superseded = (bound_row and entity.source_file_id in approved_files and entity.entity_key not in current_keys)
        if entity.status != "rejected" and not superseded:
            visible.append(entity)
    keys = {entity.entity_key for entity in visible}
    edges = []
    for r in relations:
        if r.status == "rejected" or r.from_key not in keys or r.to_key not in keys:
            continue
        if (kinds.get(r.from_key) and kinds[r.from_key] <= {"custom", "coa"}
                and r.to_key in {"Journal", "JournalEntry"} and r.label == "generates"):
            continue
        edges.append(r)
    return visible, edges


def review_state(db, period_id):
    files = (db.query(File.id, FileInterpretation).outerjoin(FileInterpretation, File.id == FileInterpretation.file_id)
             .filter(File.period_id == period_id).order_by(File.id).all())
    entities, relations = active_design(db, period_id, [m for _, m in files if m])
    # Approval follows business meaning. Moving a node, confidence scores and relabeling
    # 'proposed' as 'approved' do not alter the source semantics or the reporting agreement.
    visible_keys = {entity.entity_key for entity in entities}
    pending = []
    conflicts = []
    rejected = {row.entity_key for row in db.query(EntityDesign.entity_key)
                .filter_by(period_id=period_id, status="rejected")}
    removed = {(r.from_key, r.to_key, r.label) for r in db.query(
        EntityRelationDesign.from_key, EntityRelationDesign.to_key, EntityRelationDesign.label
    ).filter_by(period_id=period_id, status="rejected")}
    for fid, meaning in files:
        if not meaning or meaning.status != "approved":
            pending.append(fid)
            continue
        key = meaning.payload["entity_key"]
        if key not in visible_keys:
            pending.append(fid)
            conflicts.append(f"File {fid} requires the row entity {key}. Restore it or revise the file meaning.")
        elif meaning.payload["record_kind"] in {"sales", "purchase", "inventory"}:
            blocked = rejected & {"Journal", "Account"}
            if (key, "Journal", "generates") in removed:
                blocked.add(f"{key} → Journal (generates)")
            if ("Journal", "Account", "posts_to") in removed:
                blocked.add("Journal → Account (posts_to)")
            if blocked:
                pending.append(fid)
                conflicts.append(f"File {fid} has an accounting treatment. Restore {', '.join(sorted(blocked))} "
                                 "or choose an operational record for this file.")

    content = {
        "files": [(fid, (m.version, m.status, m.payload) if m else None) for fid, m in files],
        "entities": [(e.entity_key, e.label, e.category, e.objective, e.department, e.constraints,
                      e.attributes, e.user_notes) for e in entities],
        "relations": [(r.from_key, r.to_key, r.label, r.cardinality, r.objective) for r in relations],
    }
    signature = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False,
                                          separators=(",", ":")).encode()).hexdigest()
    approval = db.get(PeriodOntologyApproval, period_id)
    if not files:
        status = "empty"
    elif pending:
        status = "needs_interpretation"
    elif approval is not None and approval.signature == signature:
        status = "approved"
    else:
        status = "needs_ontology_approval"
    return {"status": status, "signature": signature, "pending_file_ids": pending, "conflicts": conflicts}
