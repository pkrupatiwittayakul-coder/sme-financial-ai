"""Management reports based on the signed-in user's posted period data."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from backend.database import Company, Period, User, get_db
from backend.services.auth_service import get_current_user
from backend.services.predictive_report import build_predictive_report

router = APIRouter()


@router.get("/{period_id}/predictive")
def predictive_report(
    period_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    period = (
        db.query(Period)
        .join(Company, Period.company_id == Company.id)
        .filter(Period.id == period_id, Company.user_id == current_user.id)
        .one_or_none()
    )
    if period is None:
        raise HTTPException(404, "Period not found")
    return build_predictive_report(db, period)
