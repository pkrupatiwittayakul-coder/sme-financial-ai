"""Review what each source row and column means for the owner's reporting period."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database import Company, File, FileInterpretation, InterpretationTemplate, Period, RawRecord, User, get_db
from backend.services.auth_service import get_current_user
from backend.services.file_interpretation import approve_interpretation, validate_source_values
from backend.services.ontology_review import lock_period
from backend.services.graph_assembler import persist_design
from backend.services.entity_designer import design_from_interpretation
from backend.services.interpretation import ROLE_OPTIONS, fallback_interpretation

router = APIRouter()


class Approval(BaseModel):
    version: int = Field(ge=0)
    interpretation: dict
    auto_apply: bool = False


def _sample(db, file_id):
    return list(db.scalars(select(RawRecord.raw_data).where(RawRecord.file_id == file_id)
                           .order_by(RawRecord.row_number, RawRecord.id).limit(3)))


def _file_view(file, samples, row, template=None):
    columns = list(samples[0]) if samples else []
    return {
        "file_id": file.id, "filename": file.filename, "columns": columns, "sample_rows": samples,
        "status": row.status if row else "proposed", "source": row.source if row else "fallback",
        "version": row.version if row else 0,
        "auto_apply": bool(template and template.auto_apply and not template.conflicted),
        "template_conflict": bool(template and template.conflicted),
        "interpretation": row.payload if row else fallback_interpretation(file.file_type, columns),
    }


@router.get("/{period_id}")
def list_interpretations(period_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    period = db.scalar(select(Period).join(Company).where(Period.id == period_id, Company.user_id == current_user.id))
    if period is None:
        raise HTTPException(404, "Period not found")
    files = db.execute(select(File, FileInterpretation, InterpretationTemplate)
                       .outerjoin(FileInterpretation, FileInterpretation.file_id == File.id)
                       .outerjoin(InterpretationTemplate, (InterpretationTemplate.company_id == period.company_id)
                                  & (InterpretationTemplate.signature == FileInterpretation.signature))
                       .where(File.period_id == period_id).order_by(File.id))
    return {"period_id": period_id, "roles_by_kind": {**ROLE_OPTIONS, "unknown": [], "custom": []},
            "files": [_file_view(file, _sample(db, file.id), row, template) for file, row, template in files]}


@router.put("/files/{file_id}")
def approve_file(file_id: int, approval: Approval, db: Session = Depends(get_db),
                 current_user: User = Depends(get_current_user)):
    file = db.scalar(select(File).join(Period).join(Company)
                     .where(File.id == file_id, Company.user_id == current_user.id))
    if file is None:
        raise HTTPException(404, "File not found")
    samples = _sample(db, file.id)
    columns = list(samples[0]) if samples else []
    if not columns:
        raise HTTPException(422, "The file has no imported source columns.")

    # Acquire the period before applying a correction so two concurrent rebuilds
    # cannot post from different versions. This also starts a real SQLite write
    # transaction before the pipeline's internally committing session/savepoint.
    lock_period(db, file.period_id)
    try:
        row = approve_interpretation(db, file, columns, approval.version, approval.interpretation,
                                     auto_apply=approval.auto_apply)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if row is None:
        raise HTTPException(409, "The interpretation changed. Reload the file before approving.")
    try:
        validate_source_values(db, file, row)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, f"{file.filename}: {exc}") from exc
    persist_design(db, file.period_id, design_from_interpretation(row.payload, file.id),
                   source="interpretation", file_id=file.id, replace=False)
    template = db.get(InterpretationTemplate, (file.period.company_id, row.signature))
    response = _file_view(file, samples, row, template)

    from backend.api.pipeline import run_pipeline_internal
    with Session(bind=db.connection(), join_transaction_mode="create_savepoint") as posting:
        response["pipeline"] = run_pipeline_internal(file.period_id, posting)
        posting.commit()
    db.commit()
    return response
