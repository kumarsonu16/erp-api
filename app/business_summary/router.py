from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.auth.models import User
from app.business_summary import service as svc
from app.business_summary.schemas import BusinessSummary
from app.common.time import today_ist
from app.db import get_db
from app.rbac.deps import require

router = APIRouter(prefix="/api/crm", tags=["business-summary"])


@router.get(
    "/business-summary",
    response_model=BusinessSummary,
    responses={
        401: {"description": "Not signed in"},
        403: {"description": "Missing permission"},
    },
)
def get_business_summary(
    _: Annotated[User, Depends(require("reports.view"))],
    db: Annotated[Session, Depends(get_db)],
) -> BusinessSummary:
    """Needs reports.view. Receivables and payables totals, GST for this month
    and every month of the financial year (April onward, with any credit
    carried forward), cash and bank balances, and the 20 latest cash and bank
    movements. All figures come from the journals; amounts are rupees."""
    return BusinessSummary.model_validate(svc.business_summary(db, today_ist()))
