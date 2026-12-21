from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.auth.models import User
from app.cash_report import service as svc
from app.cash_report.schemas import Account, CashReport
from app.common.time import today_ist
from app.db import get_db
from app.rbac.deps import require

router = APIRouter(prefix="/api/crm", tags=["cash-report"])

_ERR = {
    401: {"description": "Not signed in"},
    403: {"description": "Missing permission"},
    422: {"description": "`from` is after `to`"},
}


def _build(db: Session, date_from: date | None, date_to: date | None, account: str):
    today = today_ist()
    start = date_from or today.replace(day=1)
    end = min(date_to or today, today)
    if start > end:
        raise HTTPException(422, "`from` must not be after `to`")
    return svc.build_report(db, start, end, account)


@router.get("/cash-report", response_model=CashReport, responses=_ERR)
def get_cash_report(
    _: Annotated[User, Depends(require("reports.view"))],
    db: Annotated[Session, Depends(get_db)],
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
    account: Account = "both",
) -> dict:
    """Needs reports.view. Money in and out of Cash in Hand and Bank between
    `from` and `to` (default: this month so far; `to` is capped at today), oldest first with a running
    balance that starts at `opening`. `by_kind` totals the period by source.
    Over 5000 rows the list is cut and `truncated` is true; totals stay full."""
    return _build(db, date_from, date_to, account)


@router.get("/cash-report.csv", responses={**_ERR, 200: {"content": {"text/csv": {}}}})
def get_cash_report_csv(
    _: Annotated[User, Depends(require("reports.view"))],
    db: Annotated[Session, Depends(get_db)],
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
    account: Account = "both",
) -> Response:
    """The rows of the same report, as CSV."""
    return Response(
        svc.report_csv(_build(db, date_from, date_to, account)),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="cash-report.csv"'},
    )
