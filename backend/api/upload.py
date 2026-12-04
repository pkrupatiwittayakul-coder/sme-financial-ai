"""File upload endpoints."""
import shutil
from pathlib import Path
from uuid import uuid4
from fastapi import APIRouter, UploadFile, File as FastFile, Depends, Form, HTTPException
from sqlalchemy.orm import Session
from backend.database import get_db, File as FileModel, RawRecord, Company
from backend.api.records import require_owned_period
from backend.services.auth_service import get_current_user
from backend.config import UPLOAD_DIR
from backend.services.file_parser import parse_file
from backend.services.file_classifier import classify_file

router = APIRouter()


def _parse_and_save_file(company_id: int, period_id: int, file, db: Session):
    """Parse uploaded file, store raw records, return (db_file, rows, columns)."""
    filename = Path((file.filename or "upload").replace("\\", "/")).name
    dest_path = Path(UPLOAD_DIR) / f"c{company_id}_p{period_id}_{uuid4().hex}{Path(filename).suffix}"
    try:
        with dest_path.open("xb") as target:
            shutil.copyfileobj(file.file, target)
        rows, columns, row_count = parse_file(str(dest_path))
        if not rows or not columns:
            raise ValueError("The file must contain a header and at least one data row.")
    except Exception as exc:
        dest_path.unlink(missing_ok=True)
        raise HTTPException(400, f"Could not parse file: {exc}") from exc

    file_type, business_process, confidence = classify_file(filename, columns)
    db_file = FileModel(period_id=period_id, filename=filename, path=str(dest_path),
                        file_type=file_type, business_process=business_process,
                        classification_confidence=confidence, row_count=row_count)
    try:
        db.add(db_file)
        db.flush()
        db.add_all(RawRecord(file_id=db_file.id, row_number=i, raw_data=row)
                   for i, row in enumerate(rows))
        db.commit()
    except Exception:
        db.rollback()
        dest_path.unlink(missing_ok=True)
        raise
    return db_file, rows, columns


@router.post("/auto")
async def upload_and_process(
    company_id: int = Form(...),
    file: UploadFile = FastFile(...),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Save raw evidence, design its interpretation, and process approved inputs."""
    company = db.query(Company).filter(Company.id == company_id, Company.user_id == user.id).first()
    if not company:
        raise HTTPException(404, "Company not found")

    # Get or create period
    from backend.api.companies import _get_or_create_period
    period = _get_or_create_period(company_id, db)
    period_id = period.id

    # Parse and save file
    db_file, _, _ = _parse_and_save_file(company_id, period_id, file, db)

    from backend.api.pipeline import run_pipeline_internal
    result = run_pipeline_internal(period_id, db, uploaded_file_id=db_file.id)

    return {
        "file_id": db_file.id,
        "filename": db_file.filename,
        "file_type": db_file.file_type,
        "row_count": db_file.row_count,
        "period_id": period_id,
        "period_label": result.get("period_label", period.label),
        **result,
    }


@router.get("/files/{period_id}", dependencies=[Depends(require_owned_period)])
def list_files(period_id: int, db: Session = Depends(get_db)):
    files = db.query(FileModel).filter(FileModel.period_id == period_id).all()
    return [
        {
            "id": f.id,
            "filename": f.filename,
            "file_type": f.file_type,
            "business_process": f.business_process,
            "classification_confidence": f.classification_confidence,
            "row_count": f.row_count,
        }
        for f in files
    ]
