"""Company management endpoints (scoped per authenticated user)."""
from datetime import date
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, update
from sqlalchemy.orm import Session, joinedload
from pydantic import BaseModel, Field, field_validator
from typing import Optional
from backend.database import get_db, Company, Period, ReportingWindow, Account
from backend.services.accounting_mapper import build_default_accounts
from backend.services.auth_service import get_current_user

router = APIRouter()


class CompanyCreate(BaseModel):
    name: str
    industry: Optional[str] = "Retail"
    currency: Optional[str] = "THB"


# ── Internal helper (no auth, used by upload) ────────────────────────────────

def _get_or_create_period(company_id: int, db: Session) -> Period:
    """Choose the latest active period for clients that omit an explicit period."""
    period = (
        db.query(Period)
        .filter(Period.company_id == company_id, Period.status != "closed")
        .order_by(Period.id.desc())
        .first()
    )
    if not period:
        # Serialize competing first uploads before allocating an automatic period.
        db.execute(update(Company).where(Company.id == company_id).values(name=Company.name))
        period = (db.query(Period).filter(Period.company_id == company_id, Period.status != "closed")
                  .order_by(Period.id.desc()).first())
        if period is None:
            period = _new_period(db, company_id, "Auto-detected", "", "")
        db.commit()
    return period


def _new_period(db, company_id, label, start, end):
    period = Period(company_id=company_id, label=label, start_date=start, end_date=end, status="open")
    db.add(period)
    db.flush()
    db.add_all(Account(**account) for account in build_default_accounts(period.id))
    return period


class PeriodCreate(BaseModel):
    label: str = Field(min_length=1, max_length=100)
    start_date: date
    end_date: date

    @field_validator("label")
    @classmethod
    def clean_label(cls, value):
        if not value.strip():
            raise ValueError("Give the period a label.")
        return value.strip()


def _period_view(period):
    return {"id": period.id, "label": period.label, "start_date": period.start_date,
            "end_date": period.end_date, "status": period.status}


@router.get("/{company_id}/periods")
def list_periods(company_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not db.query(Company.id).filter_by(id=company_id, user_id=user.id).first():
        raise HTTPException(404, "Company not found")
    return [_period_view(p) for p in db.query(Period).filter_by(company_id=company_id).order_by(Period.id.desc())]


@router.post("/{company_id}/periods")
def create_period(company_id: int, data: PeriodCreate, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not db.execute(update(Company).where(Company.id == company_id, Company.user_id == user.id)
                      .values(name=Company.name)).rowcount:
        raise HTTPException(404, "Company not found")
    if data.end_date < data.start_date:
        raise HTTPException(422, "The end date must be on or after the start date.")
    start, end = data.start_date.isoformat(), data.end_date.isoformat()
    window = db.query(ReportingWindow).filter_by(company_id=company_id, start_date=start, end_date=end).first()
    if window:
        return _period_view(db.get(Period, window.period_id))
    period = _new_period(db, company_id, data.label, start, end)
    db.add(ReportingWindow(company_id=company_id, period_id=period.id, start_date=start, end_date=end))
    db.commit()
    return _period_view(period)


# ── Endpoints ────────────────────────────────────────────────────────────────

@router.post("/")
def create_company(
    data: CompanyCreate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    company = Company(
        name=data.name,
        industry=data.industry,
        currency=data.currency,
        user_id=current_user.id,
    )
    db.add(company)
    db.commit()
    db.refresh(company)
    return {"id": company.id, "name": company.name, "industry": company.industry, "currency": company.currency}


@router.get("/")
def list_companies(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    companies = db.query(Company).filter(Company.user_id == current_user.id).all()
    return [
        {"id": c.id, "name": c.name, "industry": c.industry, "currency": c.currency}
        for c in companies
    ]


@router.post("/{company_id}/ensure-period")
def ensure_period(
    company_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Get or create the default period when opening a company."""
    company = db.query(Company).filter(
        Company.id == company_id,
        Company.user_id == current_user.id,
    ).first()
    if not company:
        raise HTTPException(404, "Company not found")
    period = _get_or_create_period(company_id, db)
    return {
        "id": period.id,
        "label": period.label,
        "start_date": period.start_date,
        "end_date": period.end_date,
        "status": period.status,
    }


@router.get("/{company_id}/summary")
def company_summary(
    company_id: int,
    period_id: int | None = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Return the latest period + file count + statement summary for a company."""
    from backend.database import File as FileModel, FinancialStatement, Entity
    from backend.api.statements import get_income_statement
    company = db.query(Company).filter(
        Company.id == company_id,
        Company.user_id == current_user.id,
    ).first()
    if not company:
        raise HTTPException(404, "Company not found")

    if period_id is None:
        period = _get_or_create_period(company_id, db)
    else:
        period = db.query(Period).filter_by(id=period_id, company_id=company_id).first()
        if period is None:
            raise HTTPException(404, "Period not found")

    files = db.query(FileModel).options(joinedload(FileModel.interpretation)).filter(FileModel.period_id == period.id).order_by(FileModel.id).all()
    file_list = [{"id": f.id, "filename": f.filename, "file_type": f.effective_kind,
                  "row_count": f.row_count} for f in files]

    fs = (
        db.query(FinancialStatement)
        .filter(FinancialStatement.period_id == period.id, FinancialStatement.statement_type == "income_statement")
        .order_by(FinancialStatement.id.desc())
        .first()
    )
    income = None
    if fs:
        issued = get_income_statement(period.id, db)
        lines = issued["lines"]
        totals = {line["line_type"]: line["amount"] for line in lines if line["line_type"] != "expense"}
        income = {**totals, "operating_expenses": sum(l["amount"] for l in lines if l["evidence_key"] == "operating_expenses"),
                  "waste": sum(l["amount"] for l in lines if l["evidence_key"] == "waste"),
                  "statement_id": fs.id, "lines": lines}

    from backend.services.ontology_review import review_state
    entity_counts = dict(db.query(Entity.entity_type, func.count(Entity.id))
                         .filter_by(period_id=period.id).group_by(Entity.entity_type).all())

    return {
        "company": {"id": company.id, "name": company.name, "industry": company.industry, "currency": company.currency},
        "period": {"id": period.id, "label": period.label, "start_date": period.start_date, "end_date": period.end_date},
        "files": file_list,
        "income_statement": income,
        "review": review_state(db, period.id),
        "entity_counts": entity_counts,
    }
