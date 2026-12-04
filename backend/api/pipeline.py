"""
Pipeline convenience endpoints.
POST /api/pipeline/schema/{file_id}      — retrieve the file interpretation and its review status
POST /api/pipeline/{period_id}           — full pipeline (also callable internally)
GET  /api/pipeline/{period_id}/progress  — SSE stream of stage events
"""
import asyncio
import json
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import update
from sqlalchemy.orm import Session
from backend.database import (
    get_db, File as FileModel, FileInterpretation, FinancialStatement, StatementLine, RawRecord,
    BusinessRecord, ValidationResult, ImportanceScore,
    JournalEntry, JournalLine,
    Period, Entity,
)
from backend.services.record_extractor import InvalidMonetaryBinding, parse_posting_date
from backend.services.file_interpretation import ensure_interpretation, trusted_template
from backend.api.records import (ordered_raw_records, replace_business_records, replace_period_journals,
                                 require_owned_file, require_owned_period)
from backend.api.statements import save_income_statement
from backend.services.validation_engine import validate_period_records, summarize_validations
from backend.services.importance_scorer import score_all_records
from backend.services.accounting_mapper import map_all_records
from backend.services.statement_generator import generate_income_statement, generate_trial_balance
from backend.services.entity_resolver import extract_entities_from_records
from backend.services.entity_designer import design_from_file, design_from_interpretation
from backend.services.graph_assembler import persist_design
from backend.services.validation_agent import run_validation_agent
from backend.services.pipeline_progress import (
    reset as pp_reset, update as pp_update, snapshot as pp_snapshot,
)

router = APIRouter()


def _prepare_file(db, file):
    interpretation = db.get(FileInterpretation, file.id)
    if interpretation is not None:
        return interpretation, None
    sample = (db.query(RawRecord).filter_by(file_id=file.id)
              .order_by(RawRecord.row_number, RawRecord.id).limit(5).all())
    columns = list(sample[0].raw_data) if sample else []
    trusted = trusted_template(db, file, columns)
    if trusted:
        design = design_from_interpretation(trusted, file.id)
    else:
        design = design_from_file(
            db=db, file_type=file.file_type or "unknown", columns=columns,
            sample_rows=[r.raw_data for r in sample], user_id=file.period.company.user_id, file_id=file.id,
        )
    interpretation = ensure_interpretation(db, file, columns, design)
    persist_design(db, file.period_id, design, source=design.get("source", "fallback"),
                   file_id=file.id, replace=False)
    return interpretation, design.get("source", "fallback")


@router.post("/schema/{file_id}", dependencies=[Depends(require_owned_file)])
def pipeline_schema(file_id: int, db: Session = Depends(get_db)):
    file = db.get(FileModel, file_id)
    if file is None:
        raise HTTPException(404, "File not found")
    row, _ = _prepare_file(db, file)
    fields = row.payload["fields"]
    return {"file_id": file.id, "file_type": file.file_type, "status": row.status,
            "interpretation_version": row.version, "interpretation": row.payload,
            "mappings_confirmed": sum(bool(f.get("role")) for f in fields) if row.status == "approved" else 0}


def run_pipeline_internal(period_id: int, db: Session, *, uploaded_file_id: int = None) -> dict:
    """Full pipeline. Sequence 1 (LLM design) -> Sequence 2 (graph) ->
    extract -> validate -> journal -> statements."""
    pp_reset(period_id)
    pp_update(period_id, stage="design", pct=2, message="Pipeline started")

    # Initial proposal generation can require an external model. Complete it
    # before holding the period's write lock; existing approved meanings are reused.
    initial_files = db.query(FileModel).filter_by(period_id=period_id).order_by(FileModel.id).all()
    sources = []
    for file in initial_files:
        _, source = _prepare_file(db, file)
        if source:
            sources.append(source)

    # Serialize this rebuild with interpretation approvals on the same period.
    # The write starts a real SQLite transaction before any nested savepoint.
    db.execute(update(Period).where(Period.id == period_id).values(status=Period.status))
    try:
        with Session(bind=db.connection(), join_transaction_mode="create_savepoint") as posting:
            result = _run_approved_pipeline(period_id, posting, sources)
            posting.commit()
        db.commit()
        return result
    except InvalidMonetaryBinding as exc:
        db.rollback()
        file = db.get(FileModel, exc.file_id)
        message = f"{file.filename}: {exc}"
        if uploaded_file_id == exc.file_id:
            # Keep the original upload and let the user correct the proposed role.
            # CAS prevents an older failed run from reverting a concurrent approval.
            changed = db.execute(update(FileInterpretation).where(
                FileInterpretation.file_id == exc.file_id, FileInterpretation.version == exc.version
            ).values(status="proposed", version=exc.version + 1))
            db.commit()
            if changed.rowcount:
                return _pending_result(db, period_id, [exc.file_id], message)
        raise HTTPException(422, message) from exc
    except Exception:
        db.rollback()
        pp_update(period_id, status="error", message="Period rebuild failed; prior postings were retained.")
        raise


def _pending_result(db, period_id, pending_file_ids, warning):
    retained = db.query(JournalEntry).filter_by(period_id=period_id).count()
    prior_statement = (db.query(FinancialStatement.id).filter_by(period_id=period_id, statement_type="income_statement")
                       .order_by(FinancialStatement.id.desc()).first())
    pp_update(period_id, pct=100, status="completed", message="File interpretation needs review")
    return {
        "period_id": period_id, "period_label": db.get(Period, period_id).label,
        "status": "needs_interpretation", "pending_file_ids": pending_file_ids, "warning": warning,
        "records_extracted": 0, "journal_entries": 0,
        "retained_journal_entries": retained, "retained_statement_id": prior_statement.id if prior_statement else None,
        "income_statement": None, "trial_balance": [], "pipeline_log": [],
    }


def _run_approved_pipeline(period_id, db, sources):
    files = db.query(FileModel).filter_by(period_id=period_id).order_by(FileModel.id).all()
    if not files:
        pp_update(period_id, pct=100, status="error", message="No files for this period")
        return {
            "period_id": period_id,
            "pipeline_log": ["No files found for this period"],
            "warning": "Upload files first.",
            "journal_entries": 0,
            "income_statement": None,
            "trial_balance": [],
        }

    log = []
    pp_update(period_id, stage="design", pct=4, message="Checking file interpretations")
    interpretations = {}
    for f in files:
        interpretation, source = _prepare_file(db, f)
        interpretations[f.id] = interpretation
        if source:
            sources.append(source)
    pending = [f.id for f in files if interpretations[f.id].status != "approved"]
    if pending:
        return _pending_result(db, period_id, pending,
                               "Review the proposed file meaning before this period can be rebuilt.")

    pp_update(period_id, stage="extract", pct=8, message=f"Interpreting {len(files)} file(s)")
    total_extracted = 0
    for index, file in enumerate(files, 1):
        raw_records = ordered_raw_records(db, file.id)
        count = replace_business_records(db, file, interpretations[file.id], raw_records)
        total_extracted += count
        log.append(f"Extracted {count} records from {file.filename}")
        pp_update(period_id, stage="extract", pct=8 + int(26 * index / len(files)),
                  message=f"Extracted {count} records from file {index} of {len(files)}")

    # Step 2: Collect all records
    all_records = []
    for f in files:
        recs = db.query(BusinessRecord).filter(BusinessRecord.file_id == f.id).all()
        for r in recs:
            all_records.append({
                "id": r.id, "file_id": r.file_id,
                "record_type": r.record_type, "date": r.date,
                "amount": r.amount, "normalized_data": r.normalized_data,
            })

    pp_update(period_id, stage="validate", pct=38,
              message=f"Validating {len(all_records)} records")

    # Step 3: Auto-detect date range -> update period
    period = db.get(Period, period_id)
    period_label = period.label if period else str(period_id)
    detected_label = period_label

    posting_days = []
    for record in all_records:
        if record["record_type"] != "ChartOfAccount":
            day = parse_posting_date(record.get("date"))
            if day is not None:
                posting_days.append(day)
    if posting_days:
        sd, ed = min(posting_days), max(posting_days)
        start_date, end_date = sd.isoformat(), ed.isoformat()
        if sd.year == ed.year and sd.month == ed.month:
            detected_label = sd.strftime("%b %Y")
        elif sd.year == ed.year:
            detected_label = f"{sd.strftime('%b')}-{ed.strftime('%b %Y')}"
        else:
            detected_label = f"{sd.strftime('%b %Y')}-{ed.strftime('%b %Y')}"

        if period:
            period.label = detected_label
            period.start_date = start_date
            period.end_date = end_date
            db.flush()

        log.append(f"Period detected: {detected_label} ({start_date} -> {end_date})")

    # Step 4: Validate + score + journal entries
    file_type_map = {fid: row.payload["record_kind"] for fid, row in interpretations.items()}

    db.query(ValidationResult).filter(ValidationResult.period_id == period_id).delete()
    db.flush()

    all_validations = validate_period_records(all_records, file_type_map, period_id)

    for v in all_validations:
        db.add(ValidationResult(
            period_id=v["period_id"],
            business_record_id=v.get("business_record_id"),
            validation_type=v["validation_type"],
            status=v["status"],
            severity=v["severity"],
            message=v["message"],
        ))
    db.flush()
    pp_update(period_id, stage="validate", pct=52,
              message=f"{len(all_validations)} validation results")

    scores = score_all_records(all_records, all_validations)
    for s in scores:
        db.add(ImportanceScore(
            object_type=s["object_type"],
            object_id=s["object_id"],
            total_score=s["total_score"],
            level=s["level"],
            reason=s["reason"],
        ))
    db.flush()

    pp_update(period_id, stage="map", pct=60, message="Mapping records to journal entries")
    journal_entries = map_all_records(all_records, period_id)
    replace_period_journals(db, period_id, journal_entries)
    log.append(f"Created {len(journal_entries)} journal entries")
    pp_update(period_id, stage="map", pct=78,
              message=f"Created {len(journal_entries)} journal entries")

    # Step 5: Generate statements
    pp_update(period_id, stage="generate", pct=82, message="Generating financial statements")
    entries_for_stmt = []
    for je in db.query(JournalEntry).filter(JournalEntry.period_id == period_id).all():
        lines = db.query(JournalLine).filter(JournalLine.entry_id == je.id).all()
        entries_for_stmt.append({
            "id": je.id,
            "source_record_id": je.source_record_id,
            "date": je.date,
            "description": je.description,
            "lines": [{"account_code": l.account_code, "account_name": l.account_name,
                       "debit": l.debit, "credit": l.credit} for l in lines],
        })

    trial_balance = generate_trial_balance(entries_for_stmt)
    income_statement = None
    if journal_entries:
        income_statement = generate_income_statement(entries_for_stmt, detected_label)
        save_income_statement(db, period_id, income_statement["lines"])
        log.append("Income statement generated")
    else:
        # A revision can legitimately reinterpret every row as non-accounting data.
        old = db.query(FinancialStatement.id).filter_by(period_id=period_id, statement_type="income_statement")
        db.query(StatementLine).filter(StatementLine.statement_id.in_(old)).delete(synchronize_session=False)
        db.query(FinancialStatement).filter_by(period_id=period_id, statement_type="income_statement").delete()
        db.commit()
        log.append("No accounting events to post")
    pp_update(period_id, stage="generate", pct=92, message=log[-1])

    # Step 6: Ontology instances (legacy entity_resolver — kept for backwards compat)
    db.query(Entity).filter(Entity.period_id == period_id).delete()
    db.commit()

    entity_dicts = extract_entities_from_records(all_records, period_id)
    for ed in entity_dicts:
        db.add(Entity(
            period_id=ed["period_id"],
            entity_type=ed["entity_type"],
            entity_name=ed["entity_name"],
            attributes=ed["attributes"],
        ))
    db.commit()

    entity_counts = {}
    for ed in entity_dicts:
        entity_counts[ed["entity_type"]] = entity_counts.get(ed["entity_type"], 0) + 1

    log.append(f"Sequence 2: {len(entity_dicts)} instance entities resolved")
    pp_update(period_id, stage="generate", pct=94,
              message=f"Sequence 2 done - {len(entity_dicts)} instances resolved")

    # -- Sequence 3: native validation agent (TFRS / IFRS for SMEs) --------
    pp_update(period_id, stage="validate", pct=95,
              message="Sequence 3 - validating against TFRS for SMEs")
    sq3 = {}
    try:
        sq3 = run_validation_agent(db, period_id)
        log.append(
            f"Sequence 3: {sq3.get('findings_total', 0)} findings "
            f"({sq3.get('rule_findings', 0)} rule, {sq3.get('agent_findings', 0)} agent) "
            f"- verdict {sq3.get('summary', {}).get('verdict', 'n/a')}"
        )
    except Exception as exc:  # noqa: BLE001
        log.append(f"Sequence 3 skipped: {exc}")
        sq3 = {"error": str(exc)}

    pp_update(period_id, stage="validate", pct=100, status="completed",
              message=f"Pipeline complete - SQ3 verdict "
                      f"{sq3.get('summary', {}).get('verdict', 'n/a')}")

    val_summary = summarize_validations(all_validations)

    result = {
        "period_id": period_id,
        "status": "completed",
        "period_label": detected_label,
        "pipeline_log": log,
        "records_extracted": total_extracted,
        "journal_entries": len(journal_entries),
        "validation_summary": val_summary,
        "income_statement": income_statement,
        "trial_balance": trial_balance,
        "entity_counts": entity_counts,
        "design_summary": {
            "memory_hits": sources.count("company_template"),
            "llm_calls": sources.count("llm"),
            "fallback_calls": sources.count("fallback"),
        },
        "validation_agent": {
            "findings_total": sq3.get("findings_total", 0),
            "rule_findings": sq3.get("rule_findings", 0),
            "agent_findings": sq3.get("agent_findings", 0),
            "summary": sq3.get("summary", {}),
            "standard": sq3.get("standard", "TFRS for SMEs"),
        },
    }
    return result


@router.post("/{period_id}", dependencies=[Depends(require_owned_period)])
def run_pipeline(period_id: int, db: Session = Depends(get_db)):
    files = db.query(FileModel).filter(FileModel.period_id == period_id).all()
    if not files:
        raise HTTPException(404, "No files found for this period. Upload files first.")
    return run_pipeline_internal(period_id, db)


@router.get("/{period_id}/progress")
async def pipeline_progress(period_id: int, request: Request):
    """Server-Sent Events stream of the pipeline's current stage / pct / log."""
    async def event_gen():
        last_payload = None
        last_emit = 0
        for _ in range(480):
            if await request.is_disconnected():
                break
            snap = pp_snapshot(period_id)
            payload = json.dumps(snap, default=str)
            if payload != last_payload:
                yield f"event: progress\ndata: {payload}\n\n"
                last_payload = payload
                last_emit = 0
            else:
                last_emit += 1
                if last_emit >= 20:
                    yield ": keepalive\n\n"
                    last_emit = 0
            if snap.get("status") in ("completed", "error"):
                break
            await asyncio.sleep(0.25)
        snap = pp_snapshot(period_id)
        yield f"event: progress\ndata: {json.dumps(snap, default=str)}\n\n"

    headers = {
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    return StreamingResponse(event_gen(), media_type="text/event-stream", headers=headers)
