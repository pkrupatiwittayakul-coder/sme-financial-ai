"""Financial statement generation endpoints."""
from fastapi import APIRouter, Depends, HTTPException, Query
from typing import Annotated
from urllib.parse import quote
from fastapi.responses import StreamingResponse
from sqlalchemy import case, func, select
from decimal import InvalidOperation
from sqlalchemy.orm import Session, selectinload
import io
from backend.api.records import require_owned_period
from backend.services.predictive_report import source_query, evidence_reference
from backend.services.ontology_review import lock_period, review_state
from backend.database import (
    get_db, Period, JournalEntry, JournalLine,
    FinancialStatement, StatementLine,
    ValidationResult, ImportanceScore, Company, BusinessRecord, File,
)
from backend.services.statement_generator import (
    generate_income_statement, generate_trial_balance,
    generate_exception_report, generate_balance_sheet,
    generate_pdf_report, INCOME_LINES, journal_cents,
)

router = APIRouter(dependencies=[Depends(require_owned_period)])


def save_income_statement(db: Session, period_id: int, lines):
    # Allocate the replacement while the issued row still exists. SQLite would
    # otherwise reuse its ID, making chat citations point at a different revision.
    statement = FinancialStatement(period_id=period_id, statement_type="income_statement")
    db.add(statement)
    db.flush()
    prior = (FinancialStatement.period_id == period_id, FinancialStatement.statement_type == "income_statement",
             FinancialStatement.id != statement.id)
    old_ids = select(FinancialStatement.id).where(*prior)
    db.query(StatementLine).filter(StatementLine.statement_id.in_(old_ids)).delete(synchronize_session=False)
    db.query(FinancialStatement).filter(*prior).delete(synchronize_session=False)
    # A legacy SQLite file may have stale lines referencing this newly assigned ID.
    db.query(StatementLine).filter_by(statement_id=statement.id).delete(synchronize_session=False)
    for line in lines:
        db.add(StatementLine(
            statement_id=statement.id,
            line_name=line["line_name"],
            amount=line["amount"],
            account_code=line.get("account_code", ""),
            line_type=line["line_type"],
            evidence_count=line.get("evidence_count", 0),
        ))
    db.flush()


@router.post("/generate/{period_id}")
def generate_statements(period_id: int, db: Session = Depends(get_db)):
    """Generate Income Statement and Trial Balance for a period."""
    period = db.get(Period, period_id)
    if not period:
        raise HTTPException(404, "Period not found")

    lock_period(db, period_id)
    review = review_state(db, period_id)
    if review["status"] in {"needs_ontology_approval", "needs_interpretation"}:
        raise HTTPException(409, "Approve the current ontology before issuing a new statement.")
    entries = _load_entries(period_id, db)

    # Generate
    trial_balance = generate_trial_balance(entries)
    income_statement = generate_income_statement(entries, period.label)

    # Fetch exception data
    validations = db.query(ValidationResult).filter(ValidationResult.period_id == period_id).all()
    val_list = [{"validation_type": v.validation_type, "status": v.status,
                  "severity": v.severity, "message": v.message,
                  "business_record_id": v.business_record_id} for v in validations]

    scores = (db.query(ImportanceScore)
              .join(BusinessRecord, (BusinessRecord.id == ImportanceScore.object_id)
                    & (BusinessRecord.record_type == ImportanceScore.object_type))
              .join(File, File.id == BusinessRecord.file_id).filter(File.period_id == period_id).all())
    score_list = [{"object_type": s.object_type, "object_id": s.object_id,
                    "total_score": s.total_score, "level": s.level, "reason": s.reason}
                   for s in scores]

    exception_report = generate_exception_report(val_list, score_list)

    save_income_statement(db, period_id, income_statement["lines"])
    db.commit()

    return {
        "period_id": period_id,
        "period_label": period.label,
        "income_statement": income_statement,
        "trial_balance": trial_balance,
        "exception_report": exception_report,
    }


@router.get("/income/{period_id}")
def get_income_statement(period_id: int, db: Session = Depends(get_db)):
    """Retrieve latest income statement."""
    fs = db.query(FinancialStatement).filter(
        FinancialStatement.period_id == period_id,
        FinancialStatement.statement_type == "income_statement"
    ).order_by(FinancialStatement.id.desc()).first()

    if not fs:
        raise HTTPException(404, "No income statement generated yet.")

    lines = db.query(StatementLine).filter(StatementLine.statement_id == fs.id).all()
    return {
        "statement_id": fs.id,
        "period_id": period_id,
        "generated_at": str(fs.generated_at),
        "ontology_review": review_state(db, period_id),
        "lines": [
            {"line_name": l.line_name, "amount": l.amount,
             "account_code": l.account_code, "line_type": l.line_type,
             "evidence_count": l.evidence_count, "evidence_key": _evidence_key(l)}
            for l in lines
        ],
    }


@router.get("/trial-balance/{period_id}")
def get_trial_balance(period_id: int, db: Session = Depends(get_db)):
    """Retrieve trial balance for a period from journal entries."""
    entries = _load_entries(period_id, db)
    return {"period_id": period_id, "trial_balance": generate_trial_balance(entries),
            "ontology_review": review_state(db, period_id)}


@router.get("/exceptions/{period_id}")
def get_exceptions(period_id: int, db: Session = Depends(get_db)):
    """Retrieve validation exceptions sorted by severity."""
    results = db.query(ValidationResult).filter(
        ValidationResult.period_id == period_id
    ).all()
    severity_order = {"critical": 0, "warning": 1, "info": 2}
    sorted_results = sorted(results, key=lambda r: severity_order.get(r.severity, 3))
    return [
        {"id": r.id, "validation_type": r.validation_type, "status": r.status,
         "severity": r.severity, "message": r.message,
         "business_record_id": r.business_record_id}
        for r in sorted_results
    ]


# ── Balance Sheet ─────────────────────────────────────────────────────────────

def _load_entries(period_id: int, db: Session):
    entries = (db.query(JournalEntry).options(selectinload(JournalEntry.lines))
               .filter_by(period_id=period_id, status="posted").order_by(JournalEntry.id).all())
    if not entries:
        raise HTTPException(404, "No posted journals for this period")
    output = []
    for entry in entries:
        lines = [{"account_code": line.account_code, "account_name": line.account_name,
                  "debit": line.debit, "credit": line.credit} for line in entry.lines]
        try:
            amounts = [(journal_cents(line["debit"]), journal_cents(line["credit"])) for line in lines]
        except (InvalidOperation, ValueError, OverflowError):
            raise HTTPException(409, f"Journal {entry.id} contains an invalid amount.")
        if any(not line["account_code"] for line in lines) or any(d < 0 or c < 0 or (d and c) for d, c in amounts):
            raise HTTPException(409, f"Journal {entry.id} contains an invalid account, debit or credit.")
        debit = sum(d for d, _ in amounts)
        credit = sum(c for _, c in amounts)
        if not debit or debit != credit:
            raise HTTPException(409, f"Journal {entry.id} does not balance. Review it before issuing statements.")
        output.append({"id": entry.id, "source_record_id": entry.source_record_id, "date": entry.date,
                       "description": entry.description, "lines": lines})
    return output


def _evidence_key(line):
    return next((key for key, (_, code, kind, _) in INCOME_LINES.items()
                 if (code, kind) == (line.account_code or "", line.line_type)), None)


@router.get("/income/{period_id}/evidence/{key}")
def income_evidence(period_id: int, key: str, db: Session = Depends(get_db),
                    offset: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=100)] = 25):
    """Reconcile an issued amount to signed journal lines, including legacy lines without source links."""
    if key not in INCOME_LINES:
        raise HTTPException(404, "Unknown income statement line")
    name, code, kind, signs = INCOME_LINES[key]
    issued = (db.query(StatementLine).join(FinancialStatement)
              .filter(FinancialStatement.period_id == period_id, FinancialStatement.statement_type == "income_statement",
                      StatementLine.account_code == code, StatementLine.line_type == kind)
              .order_by(FinancialStatement.id.desc(), StatementLine.id).first())
    if issued is None:
        raise HTTPException(404, "No issued statement line for this period")
    net = JournalLine.debit - JournalLine.credit
    contribution = case(signs, value=JournalLine.account_code) * net
    base = (db.query(JournalLine).join(JournalEntry).filter(
        JournalEntry.period_id == period_id, JournalEntry.status == "posted", JournalLine.account_code.in_(signs),
        (JournalLine.debit != 0) | (JournalLine.credit != 0)))
    total, net_amount = base.with_entities(func.count(JournalLine.id), func.sum(contribution)).one()
    sources = source_query(db, period_id).subquery()
    page = (base.outerjoin(sources, sources.c.id == JournalEntry.source_record_id)
            .with_entities(JournalEntry.id.label("entry_id"), JournalEntry.date, JournalLine.id.label("line_id"),
                           JournalLine.account_code, contribution.label("line_contribution"), sources)
            .order_by(JournalEntry.id, JournalLine.id).offset(offset).limit(limit).all())
    items = [{**evidence_reference(period_id, row.entry_id, row if row.id is not None else None),
              "line_id": row.line_id, "date": row.date, "account_code": row.account_code,
              "amount": round(row.line_contribution, 2)} for row in page]
    return {"statement_id": issued.statement_id, "line_key": key, "line_name": name, "statement_amount": issued.amount,
            "journal_amount": round(net_amount or 0, 2), "reconciled": journal_cents(issued.amount) == journal_cents(net_amount or 0),
            "total": total, "offset": offset, "limit": limit, "items": items}


@router.get("/balance-sheet/{period_id}")
def get_balance_sheet(period_id: int, db: Session = Depends(get_db)):
    """Derive a Balance Sheet from journal entries for the given period."""
    period = db.get(Period, period_id)
    if not period:
        raise HTTPException(404, "Period not found")

    entries = _load_entries(period_id, db)

    # Need net profit — compute from IS
    is_data = generate_income_statement(entries, period.label)
    net_profit = is_data["summary"]["net_profit"]

    bs = generate_balance_sheet(entries, period.label, net_profit)
    return {"period_id": period_id, "ontology_review": review_state(db, period_id), **bs}


# ── PDF Export ────────────────────────────────────────────────────────────────

@router.get("/export-pdf/{period_id}")
def export_pdf(
    period_id: int,
    type: str = "income_statement",
    db: Session = Depends(get_db),
):
    """
    Generate and stream a PDF for the given statement type.
    ?type = income_statement | balance_sheet | trial_balance
    """
    period = db.get(Period, period_id)
    if not period:
        raise HTTPException(404, "Period not found")

    # Resolve company name + currency
    company = db.query(Company).filter(Company.id == period.company_id).first()
    company_name = company.name if company else "Your Company"
    currency = company.currency if company else "THB"

    entries = _load_entries(period_id, db)

    if type == "income_statement":
        is_data = generate_income_statement(entries, period.label)
        data = {"period_label": period.label, "lines": is_data["lines"]}
    elif type == "balance_sheet":
        is_data = generate_income_statement(entries, period.label)
        data = generate_balance_sheet(entries, period.label, is_data["summary"]["net_profit"])
    elif type == "trial_balance":
        data = {"period_label": period.label, "trial_balance": generate_trial_balance(entries)}
    else:
        raise HTTPException(400, f"Unknown statement type: {type}")

    review = review_state(db, period_id)
    if review["status"] in {"needs_interpretation", "needs_ontology_approval"}:
        data["review_note"] = "Source changes await approval. This export shows the last posted ledger."
    try:
        pdf_bytes = generate_pdf_report(type, data, company_name, currency)
    except RuntimeError as e:
        raise HTTPException(500, str(e))

    filename = f"{company_name.replace(' ','_')}_{period.label.replace(' ','_')}_{type}.pdf"
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename, safe="")},
    )
