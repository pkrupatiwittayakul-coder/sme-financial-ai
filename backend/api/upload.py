"""Import a CSV or every populated worksheet as separately reviewable evidence."""
import shutil
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, UploadFile, File as FastFile, Depends, Form, HTTPException
from sqlalchemy.orm import Session, joinedload

from backend.api.companies import _get_or_create_period
from backend.api.records import require_owned_period
from backend.config import UPLOAD_DIR
from backend.database import get_db, Company, Period, File as FileModel, FileSheet, RawRecord
from backend.services.auth_service import get_current_user
from backend.services.file_classifier import classify_file
from backend.services.file_parser import parse_tables
from backend.services.ontology_review import lock_period

router = APIRouter()


def _save_upload(company_id, period_id, upload, db):
    filename = Path((upload.filename or "upload").replace("\\", "/")).name
    path = Path(UPLOAD_DIR) / f"c{company_id}_p{period_id}_{uuid4().hex}{Path(filename).suffix}"
    try:
        with path.open("xb") as target:
            shutil.copyfileobj(upload.file, target)
        tables = parse_tables(path)
        if not tables:
            raise ValueError("The file must contain a header and at least one data row.")
    except Exception as exc:
        path.unlink(missing_ok=True)
        raise HTTPException(400, f"Could not read the upload: {exc}") from exc

    imported = []
    try:
        lock_period(db, period_id)
        for table in tables:
            multi = len(tables) > 1
            label = f"{filename} [{table.sheet_name}]" if multi else filename
            kind, process, confidence = classify_file(label, table.columns)
            file = FileModel(period_id=period_id, filename=label, path=str(path), file_type=kind,
                             business_process=process, classification_confidence=confidence,
                             row_count=len(table.rows))
            db.add(file)
            db.flush()
            db.add(FileSheet(file_id=file.id, original_filename=filename, sheet_name=table.sheet_name, multi_sheet=multi))
            db.add_all(RawRecord(file_id=file.id, row_number=number, raw_data=row)
                       for number, row in zip(table.row_numbers, table.rows))
            imported.append({"file_id": file.id, "filename": label, "file_type": kind,
                             "sheet_name": table.sheet_name, "row_count": len(table.rows)})
        db.commit()
    except Exception:
        db.rollback()
        path.unlink(missing_ok=True)
        raise
    return imported


@router.post("/auto")
def upload_and_process(company_id: int = Form(...), file: UploadFile = FastFile(...),
                             period_id: int | None = Form(None), db: Session = Depends(get_db),
                             user=Depends(get_current_user)):
    company = db.query(Company).filter_by(id=company_id, user_id=user.id).first()
    if not company:
        raise HTTPException(404, "Company not found")
    if period_id is None:
        period_id = _get_or_create_period(company_id, db).id
    elif not db.query(Period.id).filter_by(id=period_id, company_id=company_id).first():
        raise HTTPException(404, "Period not found")
    imported = _save_upload(company_id, period_id, file, db)
    from backend.api.pipeline import run_pipeline_internal
    result = run_pipeline_internal(period_id, db, uploaded_file_id=imported[0]["file_id"])
    return {**imported[0], "files": imported, "period_id": period_id, **result}


@router.get("/files/{period_id}", dependencies=[Depends(require_owned_period)])
def list_files(period_id: int, db: Session = Depends(get_db)):
    files = db.query(FileModel).options(joinedload(FileModel.sheet), joinedload(FileModel.interpretation)).filter_by(
        period_id=period_id).order_by(FileModel.id).all()
    return [{"id": f.id, "filename": f.filename, "file_type": f.effective_kind,
             "sheet_name": f.sheet.sheet_name if f.sheet else None, "business_process": f.business_process,
             "classification_confidence": f.classification_confidence, "row_count": f.row_count} for f in files]
