"""
SQ3 — Validation Agent API
==========================
  POST   /api/validate/{period_id}/run      Run the SQ3 native validation agent
  GET    /api/validate/{period_id}          List findings + summary for a period
  PATCH  /api/validate/finding/{finding_id} Acknowledge / dismiss / mark fixed
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.database import get_db, Period, AgentValidation, Company
from backend.api.records import require_owned_period
from backend.services.auth_service import get_current_user
from backend.services.ontology_review import lock_period, review_state
from backend.services.validation_agent import run_validation_agent, summarize_findings

router = APIRouter()


@router.post("/{period_id}/run", dependencies=[Depends(require_owned_period)])
def run_validation(period_id: int, db: Session = Depends(get_db)):
    """Run SQ3 over the period and return the summary + findings."""
    lock_period(db, period_id)
    state = review_state(db, period_id)
    if state["status"] != "approved":
        raise HTTPException(409, {"message": "Approve the current source interpretations and graph before running validation.",
                                  "review": state})
    result = run_validation_agent(db, period_id)
    if result.get("error"):
        raise HTTPException(400, result["error"])
    db.commit()
    result["findings"] = _list_findings(db, period_id)
    return result


@router.get("/{period_id}", dependencies=[Depends(require_owned_period)])
def get_validation(period_id: int, db: Session = Depends(get_db)):
    """Return persisted SQ3 findings + a recomputed summary for a period."""
    findings = _list_findings(db, period_id)
    return {
        "period_id": period_id,
        "findings_total": len(findings),
        "summary": summarize_findings(findings),
        "review": review_state(db, period_id),
        "findings": findings,
    }


class FindingPatch(BaseModel):
    ack_status: Optional[str] = None   # open / acknowledged / dismissed / fixed
    user_notes: Optional[str] = None


@router.patch("/finding/{finding_id}")
def patch_finding(finding_id: int, patch: FindingPatch, db: Session = Depends(get_db), user=Depends(get_current_user)):
    f = (db.query(AgentValidation).join(Period, AgentValidation.period_id == Period.id).join(Company)
         .filter(AgentValidation.id == finding_id, Company.user_id == user.id).one_or_none())
    if not f:
        raise HTTPException(404, "Finding not found")
    fields = patch.model_dump(exclude_unset=True)
    if "ack_status" in fields:
        if fields["ack_status"] not in ("open", "acknowledged", "dismissed", "fixed"):
            raise HTTPException(400, "Invalid ack_status")
        f.ack_status = fields["ack_status"]
    if "user_notes" in fields:
        f.user_notes = fields["user_notes"]
    db.commit()
    db.refresh(f)
    return {"id": f.id, "ack_status": f.ack_status, "updated": True}


# ── helpers ─────────────────────────────────────────────────────────────────
def _list_findings(db: Session, period_id: int):
    rows = (
        db.query(AgentValidation)
        .filter(AgentValidation.period_id == period_id)
        .order_by(AgentValidation.id.asc())
        .all()
    )
    # Sort: fails first, then warnings, then passes; agent before rule within tier
    sev_rank = {"fail": 0, "warning": 1, "pass": 2}
    rows.sort(key=lambda r: (sev_rank.get(r.status, 3), 0 if r.source == "agent" else 1))
    return [{
        "id": r.id,
        "sequence": r.sequence,
        "standard": r.standard,
        "section_ref": r.section_ref,
        "rule_code": r.rule_code,
        "rule_name": r.rule_name,
        "category": r.category,
        "status": r.status,
        "severity": r.severity,
        "finding": r.finding,
        "recommendation": r.recommendation,
        "affected_entities": r.affected_entities or [],
        "evidence": r.evidence or {},
        "confidence": round(float(r.confidence or 0), 2),
        "source": r.source,
        "ack_status": r.ack_status,
        "user_notes": r.user_notes or "",
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]
