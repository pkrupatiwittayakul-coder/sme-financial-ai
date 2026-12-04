"""
Entity-Design API
==================
Endpoints that drive the new two-sequence workflow:

  Sequence 1 — POST /api/design/{period_id}/run
      For every file in the period, send columns+sample to the LLM and
      persist proposed EntityDesigns + EntityRelationDesigns.

  Sequence 2 — GET  /api/design/{period_id}
      Returns the assembled graph (nodes + edges + counts + memory hit
      info) for the dashboard to render and let the user interact with.

  User edits:
    PATCH  /api/design/entity/{design_id}     update objective/constraints/position
    POST   /api/design/{period_id}/relation   add a user-defined edge
    DELETE /api/design/relation/{rel_id}      drop an edge
    POST   /api/design/{period_id}/approve    mark the design approved + remember
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional, List, Dict, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.database import (
    get_db, Period, Company, File as FileModel,
    RawRecord, EntityDesign, EntityRelationDesign, FileInterpretation, PeriodOntologyApproval, JournalEntry,
)
from backend.api.records import require_owned_period
from backend.services.auth_service import get_current_user
from backend.services.file_interpretation import ensure_interpretation, trusted_template, layout_signature
from backend.services import design_memory
from backend.services.ontology_review import active_design, lock_period, review_state
from backend.services.entity_designer import design_from_file, design_from_interpretation, merge_designs, trusted_file_design
from backend.services.graph_assembler import persist_design, assemble_graph


router = APIRouter()


def _diagram_with_file_meaning(design, meaning, file_id):
    """A diagram refresh must represent the row meaning saved for this file."""
    proposed = design["interpretation"]
    if proposed == meaning:
        return design
    accepted = design_from_interpretation(meaning, file_id)
    if (proposed["entity_key"], proposed["record_kind"]) != (meaning["entity_key"], meaning["record_kind"]):
        # A graph for a different business event cannot supply relationships for this row.
        return accepted
    row = next(e for e in accepted["entities"] if e["entity_key"] == meaning["entity_key"])
    entities = [{**e, "objective": row["objective"], "attributes": row["attributes"]}
                if e["entity_key"] == meaning["entity_key"] else e for e in design["entities"]]
    return {**design, "entities": entities}


# ─── Sequence 1: run the LLM designer ───────────────────────────────────────
@router.post("/{period_id}/run")
def run_design(
    period_id: int,
    db: Session = Depends(get_db),
    period: Period = Depends(require_owned_period),
):
    """
    For every file in this period, run the entity-designer (with memory
    lookup) and persist the resulting EntityDesigns + relations.
    """
    lock_period(db, period_id)
    user_id = period.company.user_id
    files = db.query(FileModel).filter(FileModel.period_id == period_id).all()
    if not files:
        raise HTTPException(400, "No files in this period.  Upload first.")

    per_file_designs = []
    memory_hits = 0
    llm_calls = 0
    fallback_calls = 0

    for f in files:
        sample_rows = (db.query(RawRecord).filter(RawRecord.file_id == f.id)
                       .order_by(RawRecord.row_number, RawRecord.id).limit(5).all())
        if not sample_rows:
            continue
        columns = list(sample_rows[0].raw_data.keys())
        saved = trusted_template(db, f, columns)
        if saved is not None:
            design = trusted_file_design(db, f, columns, saved)
        else:
            design = design_from_file(
                db=db, file_type=f.file_type or "unknown", columns=columns,
                sample_rows=[row.raw_data for row in sample_rows], user_id=user_id, file_id=f.id,
            )
        if saved is not None:
            memory_hits += 1
        elif design.get("source") == "llm":
            llm_calls += 1
        else:
            fallback_calls += 1
        meaning = ensure_interpretation(db, f, columns, design)
        per_file_designs.append(_diagram_with_file_meaning(design, meaning.payload, f.id))

    if not per_file_designs:
        raise HTTPException(400, "No raw records to analyse.")

    combined = merge_designs(per_file_designs)
    info = persist_design(
        db, period_id, combined,
        source="llm" if llm_calls else ("memory" if memory_hits else "fallback"),
    )

    review = review_state(db, period_id)
    if review["status"] == "approved":
        # An identical redesign can regenerate database IDs without changing
        # the reviewed semantics. Keep the rendered approval states consistent.
        _mark_approved(*active_design(db, period_id))
    db.commit()
    return {
        "review": review,
        "period_id": period_id,
        "period_label": period.label,
        "memory_hits": memory_hits,
        "llm_calls": llm_calls,
        "fallback_calls": fallback_calls,
        "scope": "diagram",
        "entities_proposed": info["entities_persisted"],
        "relations_proposed": info["relations_persisted"],
        "design": assemble_graph(db, period_id),
    }


# ─── Sequence 2: assembled graph for the dashboard ─────────────────────────
@router.get("/{period_id}")
def get_design(
    period_id: int,
    db: Session = Depends(get_db),
    period: Period = Depends(require_owned_period),
):
    graph = assemble_graph(db, period_id)
    user_id = period.company.user_id
    return {
        "period_id": period_id,
        "graph": graph,
        "review": review_state(db, period_id),
        "memory": design_memory.stats(db, user_id=user_id),
    }


# ─── User edits an entity ───────────────────────────────────────────────────
class EntityPatch(BaseModel):
    label: Optional[str] = None
    category: Optional[str] = None
    objective: Optional[str] = None
    department: Optional[str] = None
    constraints: Optional[Dict[str, Any]] = None
    attributes: Optional[List[Dict[str, Any]]] = None
    position_x: Optional[float] = None
    position_y: Optional[float] = None
    color: Optional[str] = None
    user_notes: Optional[str] = None
    status: Optional[Literal["approved", "edited", "rejected", "proposed"]] = None


@router.patch("/entity/{design_id}")
def patch_entity(
    design_id: int,
    patch: EntityPatch,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    d = (db.query(EntityDesign).join(Period).join(Company)
         .filter(EntityDesign.id == design_id, Company.user_id == user.id).one_or_none())
    if not d:
        raise HTTPException(404, "Entity design not found")

    lock_period(db, d.period_id)
    db.refresh(d)
    fields = patch.model_dump(exclude_unset=True)
    for k, v in fields.items():
        setattr(d, k, v)
    if "status" not in fields and fields.keys() - {"position_x", "position_y", "color"}:
        d.status = "edited"
    if fields:
        d.source = "user"
    d.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(d)
    return {
        "id": d.id, "entity_key": d.entity_key,
        "status": d.status, "updated": True,
    }


# ─── User adds a relationship ───────────────────────────────────────────────
class RelationCreate(BaseModel):
    from_key: str
    to_key: str
    label: str = "links_to"
    cardinality: str = "1—N"
    objective: str = ""


@router.post("/{period_id}/relation")
def add_relation(
    period_id: int,
    body: RelationCreate,
    db: Session = Depends(get_db),
    period: Period = Depends(require_owned_period),
):
    lock_period(db, period_id)
    keys = {
        e.entity_key for e in db.query(EntityDesign).filter(
            EntityDesign.period_id == period_id, EntityDesign.status != "rejected"
        ).all()
    }
    if body.from_key not in keys or body.to_key not in keys:
        raise HTTPException(400, "Both entities must exist in this period's design.")
    existing = db.query(EntityRelationDesign).filter_by(period_id=period_id, from_key=body.from_key,
                                                       to_key=body.to_key, label=body.label or "links_to").first()
    if existing and existing.status != "rejected":
        raise HTTPException(409, "This relationship already exists.")
    if existing:
        db.delete(existing)
        db.flush()
    r = EntityRelationDesign(
        period_id=period_id,
        from_key=body.from_key,
        to_key=body.to_key,
        label=body.label or "links_to",
        cardinality=body.cardinality or "1—N",
        objective=body.objective or "",
        confidence=0.99,
        status="user_added",
        source="user",
        created_at=datetime.utcnow(),
    )
    db.add(r)
    db.commit()
    db.refresh(r)
    return {"id": r.id, "status": r.status}


@router.delete("/relation/{rel_id}")
def delete_relation(rel_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    r = (db.query(EntityRelationDesign).join(Period).join(Company)
         .filter(EntityRelationDesign.id == rel_id, Company.user_id == user.id).one_or_none())
    if not r:
        raise HTTPException(404, "Relation not found")
    lock_period(db, r.period_id)
    r.status = "rejected"
    r.source = "user"
    db.commit()
    return {"deleted": rel_id}


# ─── Approve + commit to memory ─────────────────────────────────────────────
def _mark_approved(ents, rels):
    for e in ents:
        if e.status not in ("edited", "rejected"):
            e.status = "approved"
        e.updated_at = datetime.utcnow()
    for r in rels:
        if r.status not in ("user_added", "rejected"):
            r.status = "approved"


class OntologyApproval(BaseModel):
    signature: str = Field(min_length=64, max_length=64)


@router.post("/{period_id}/approve")
def approve_design(
    period_id: int,
    approval: Optional[OntologyApproval] = None,
    db: Session = Depends(get_db),
    period: Period = Depends(require_owned_period),
):
    """Confirm the reviewed period graph and publish its records, findings and books atomically."""
    lock_period(db, period_id)
    before = review_state(db, period_id)
    if approval and approval.signature != before["signature"]:
        raise HTTPException(409, {"message": "The ontology changed. Review the current graph before approving.",
                                  "review": before, "pending_file_ids": before["pending_file_ids"]})
    if before["status"] in ("empty", "needs_interpretation"):
        raise HTTPException(409, {"message": " ".join(before["conflicts"]) or "Review each file meaning and its active row entity first.",
                                  "pending_file_ids": before["pending_file_ids"], "review": before})
    if before["status"] == "approved":
        journals = db.query(JournalEntry).filter_by(period_id=period_id).count()
        return {"period_id": period_id, "scope": "period", "status": "confirmed", "review": before,
                "pipeline": None, "journals_posted": journals, "pending_file_ids": [], "already_approved": True}
    user_id = period.company.user_id
    ents, rels = active_design(db, period_id)
    _mark_approved(ents, rels)
    db.flush()

    saved = 0
    files = db.query(FileModel).filter_by(period_id=period_id).all()
    for f in files:
        meaning = db.get(FileInterpretation, f.id)
        sample = db.query(RawRecord).filter_by(file_id=f.id).order_by(RawRecord.row_number, RawRecord.id).first()
        if not sample or not meaning:
            continue
        cols = list(sample.raw_data)
        nodes = [e for e in ents if e.status != "rejected"
                 and (e.source_file_id == f.id or e.entity_key == meaning.payload["entity_key"])]
        keys = {e.entity_key for e in nodes}
        payload = {
            "interpretation": meaning.payload,
            "entities": [_entity_to_dict(e) for e in nodes],
            "relations": [_relation_to_dict(r) for r in rels
                          if r.status != "rejected" and r.from_key in keys and r.to_key in keys],
        }
        design_memory.remember(db, f.file_type or "unknown", cols, payload, user_id=user_id,
                               scope=f"{period.company_id}:{layout_signature(f, cols)}")
        saved += 1

    marker = db.get(PeriodOntologyApproval, period_id)
    if marker is None:
        marker = PeriodOntologyApproval(period_id=period_id)
        db.add(marker)
    marker.signature = before["signature"]
    period.status = "confirmed"
    db.flush()

    from backend.api.pipeline import run_pipeline_internal
    try:
        with Session(bind=db.connection(), join_transaction_mode="create_savepoint") as publication:
            result = run_pipeline_internal(period_id, publication)
            if result.get("status") != "completed":
                raise RuntimeError("The approved period could not be published.")
            publication.commit()
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {
        "period_id": period_id,
        "scope": "period",
        "status": "confirmed",
        "review": before | {"status": "approved"},
        "pipeline": result,
        "pending_file_ids": [],
        "journals_posted": result["journal_entries"],
        "entities_approved": sum(e.status in ("approved", "edited") for e in ents),
        "relations_approved": sum(r.status in ("approved", "user_added") for r in rels),
        "memory_entries_saved": saved,
    }


def _entity_to_dict(e: EntityDesign) -> Dict:
    return {
        "entity_key": e.entity_key,
        "label": e.label,
        "category": e.category,
        "objective": e.objective,
        "department": e.department,
        "constraints": e.constraints or {},
        "attributes": e.attributes or [],
        "confidence": e.confidence,
        "color": e.color,
        "position_x": e.position_x,
        "position_y": e.position_y,
    }


def _relation_to_dict(r: EntityRelationDesign) -> Dict:
    return {
        "from_key": r.from_key,
        "to_key": r.to_key,
        "label": r.label,
        "cardinality": r.cardinality,
        "objective": r.objective,
        "confidence": r.confidence,
    }
