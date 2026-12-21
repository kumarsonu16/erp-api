from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.auth.models import User
from app.common.time import today_ist
from app.db import get_db
from app.gst import report as svc
from app.gst.report_schemas import GstReport
from app.rbac.deps import require

router = APIRouter(prefix="/api/crm", tags=["gst-report"])

_ERR = {
    401: {"description": "Not signed in"},
    403: {"description": "Missing permission"},
    422: {"description": "Bad period or month"},
}
Period = Annotated[Literal["month", "quarter", "fy"], Query()]
MonthQ = Annotated[
    str | None, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="YYYY-MM")
]


def _month(month: str | None) -> date:
    if month is None:
        return today_ist().replace(day=1)
    return date(int(month[:4]), int(month[5:]), 1)


@router.get("/gst-report", response_model=GstReport, responses=_ERR)
def get_gst_report(
    _: Annotated[User, Depends(require("reports.view"))],
    db: Annotated[Session, Depends(get_db)],
    period: Period = "month",
    month: MonthQ = None,
) -> dict:
    """Needs reports.view. GST for the month, quarter (Apr-Jun, Jul-Sep, Oct-Dec,
    Jan-Mar) or financial year containing `month` (default this month); months
    after the current one are left out. `credit_in` is the carry into the first
    month. Payments to the government count in the month they settle, other
    entries in the month of their date. `documents` lists every journal entry
    touching GST accounts, cancelled documents with their reversals."""
    try:
        return svc.build_report(db, period, _month(month), today_ist())
    except svc.ReportError as e:
        raise HTTPException(422, str(e)) from e


@router.get(
    "/gst-report.csv",
    responses={**_ERR, 200: {"content": {"text/csv": {}}}},
)
def get_gst_report_csv(
    _: Annotated[User, Depends(require("reports.view"))],
    db: Annotated[Session, Depends(get_db)],
    period: Period = "month",
    month: MonthQ = None,
) -> Response:
    """The document list of the same report, as CSV."""
    rep = svc.build_report(db, period, _month(month), today_ist())
    return Response(
        svc.report_csv(rep),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="gst-report.csv"'},
    )
