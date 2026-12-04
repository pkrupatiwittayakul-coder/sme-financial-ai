"""Record extraction, entity resolution, validation, scoring endpoints."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session
from backend.database import (
    get_db, Company, Period, File as FileModel, RawRecord,
    BusinessRecord, ValidationResult, ImportanceScore, JournalEntry, JournalLine,
)
from backend.services.auth_service import get_current_user
from backend.services.record_extractor import extract_interpreted_records

router = APIRouter()


def require_owned_period(period_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    period = db.query(Period).join(Company).filter(Period.id == period_id, Company.user_id == user.id).first()
    if period is None:
        raise HTTPException(404, "Period not found")
    return period


def require_owned_file(file_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    file = (db.query(FileModel).join(Period).join(Company)
            .filter(FileModel.id == file_id, Company.user_id == user.id).first())
    if file is None:
        raise HTTPException(404, "File not found")
    return file


def delete_journal_entries(db, condition):
    entry_ids = select(JournalEntry.id).where(condition)
    db.query(JournalLine).filter(JournalLine.entry_id.in_(entry_ids)).delete(synchronize_session=False)
    db.query(JournalEntry).filter(condition).delete(synchronize_session=False)


def replace_period_journals(db: Session, period_id: int, entries):
    delete_journal_entries(db, JournalEntry.period_id == period_id)
    headers = [JournalEntry(
        period_id=period_id,
        source_record_id=entry["source_record_id"],
        date=entry["date"],
        description=entry["description"],
        status=entry["status"],
    ) for entry in entries]
    db.add_all(headers)
    db.flush()
    # Legacy SQLite files can contain dangling lines at newly allocated IDs.
    new_ids = select(JournalEntry.id).where(JournalEntry.period_id == period_id)
    db.query(JournalLine).filter(JournalLine.entry_id.in_(new_ids)).delete(synchronize_session=False)
    for header, entry in zip(headers, entries):
        for line in entry["lines"]:
            db.add(JournalLine(entry_id=header.id, **line))
    db.flush()


def ordered_raw_records(db: Session, file_id: int):
    return db.query(RawRecord).filter_by(file_id=file_id).order_by(RawRecord.row_number, RawRecord.id).all()


def replace_business_records(db: Session, file: FileModel, interpretation, raw_records) -> int:
    rows = [r.raw_data for r in raw_records]
    extracted = extract_interpreted_records(interpretation.payload, rows, file.id, interpretation.version)

    # Remove dependent lines before old entry IDs can be reused on a rerun.
    old_ids = select(BusinessRecord.id).where(BusinessRecord.file_id == file.id)
    db.query(ValidationResult).filter(ValidationResult.business_record_id.in_(old_ids)).delete(synchronize_session=False)
    db.query(ImportanceScore).filter(
        ImportanceScore.object_type.in_(["SalesTransaction", "SupplierInvoice", "InventoryMovement", "ChartOfAccount", "OntologyRecord"]),
        ImportanceScore.object_id.in_(old_ids),
    ).delete(synchronize_session=False)
    delete_journal_entries(db, JournalEntry.source_record_id.in_(old_ids))
    db.query(BusinessRecord).filter_by(file_id=file.id).delete(synchronize_session=False)

    for record in extracted:
        db.add(BusinessRecord(
            file_id=file.id,
            raw_record_id=raw_records[record["row_number"]].id,
            record_type=record["record_type"],
            date=record["date"],
            amount=record["amount"],
            normalized_data=record["normalized_data"],
        ))
    db.flush()
    return len(extracted)


def _process_reviewed_period(db, period_id):
    # Both explicit routes use the same source interpretation and posting path as uploads.
    from backend.api.pipeline import run_pipeline_internal

    result = run_pipeline_internal(period_id, db)
    if result.get("status") == "needs_interpretation":
        raise HTTPException(409, {"message": result["warning"], "pending_file_ids": result["pending_file_ids"]})
    return result


@router.post("/extract/{file_id}", dependencies=[Depends(require_owned_file)])
def extract_business_records(file_id: int, db: Session = Depends(get_db)):
    file = db.get(FileModel, file_id)
    if file is None:
        raise HTTPException(404, "File not found")
    _process_reviewed_period(db, file.period_id)
    return {"file_id": file_id, "file_type": file.file_type,
            "records_extracted": db.query(BusinessRecord).filter_by(file_id=file_id).count()}


@router.post("/process/{period_id}", dependencies=[Depends(require_owned_period)])
def full_process_period(period_id: int, db: Session = Depends(get_db)):
    result = _process_reviewed_period(db, period_id)
    return {
        "period_id": period_id,
        "records_processed": result.get("records_extracted", 0),
        "journal_entries_created": result.get("journal_entries", 0),
        "validation_summary": result.get("validation_summary", {}),
        "importance_scores_created": result.get("records_extracted", 0),
    }


@router.get("/list/{period_id}", dependencies=[Depends(require_owned_period)])
def list_records(period_id: int, record_type: str = None, db: Session = Depends(get_db)):
    files = db.query(FileModel).filter(FileModel.period_id == period_id).all()
    file_ids = [f.id for f in files]
    q = (db.query(BusinessRecord, RawRecord.row_number)
         .outerjoin(RawRecord, (BusinessRecord.raw_record_id == RawRecord.id)
                    & (BusinessRecord.file_id == RawRecord.file_id))
         .filter(BusinessRecord.file_id.in_(file_ids)))
    if record_type:
        q = q.filter(BusinessRecord.record_type == record_type)
    recs = q.order_by(BusinessRecord.file_id, BusinessRecord.id).limit(200).all()
    return [
        {"id": r.id, "record_type": r.record_type, "date": r.date, "file_id": r.file_id,
         "raw_record_id": r.raw_record_id, "source_row": row_number + 1 if row_number is not None else None,
         "amount": r.amount, "data": r.normalized_data}
        for r, row_number in recs
    ]


@router.get("/validations/{period_id}", dependencies=[Depends(require_owned_period)])
def get_validations(period_id: int, status: str = None, db: Session = Depends(get_db)):
    q = db.query(ValidationResult).filter(ValidationResult.period_id == period_id)
    if status:
        q = q.filter(ValidationResult.status == status)
    results = q.limit(500).all()
    return [
        {"id": r.id, "validation_type": r.validation_type, "status": r.status,
         "severity": r.severity, "message": r.message, "record_id": r.business_record_id}
        for r in results
    ]
