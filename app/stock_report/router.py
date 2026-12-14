import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.rbac.deps import require
from app.stock_report import service as svc
from app.stock_report.schemas import StockReport

router = APIRouter(prefix="/api/crm", tags=["stock-report"])

_ERR = {
    401: {"description": "Not signed in"},
    403: {"description": "Missing permission"},
}


def _check_range(date_from: date | None, date_to: date | None) -> None:
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "`from` must not be after `to`")


@router.get(
    "/stock-report",
    response_model=StockReport,
    responses={**_ERR, 422: {"description": "`from` is after `to`"}},
)
def get_stock_report(
    _: Annotated[User, Depends(require("inventory.view"))],
    db: Annotated[Session, Depends(get_db)],
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    category_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> StockReport:
    """Needs inventory.view. Per product: opening qty (movements before `from`),
    qty in and out during the period (by kind), closing qty as of `to`, and
    closing value at the current average cost. Dates are IST days of when each
    movement was recorded. Totals cover every match, not just the page."""
    _check_range(date_from, date_to)
    return svc.build_report(
        db,
        date_from=date_from,
        date_to=date_to,
        q=q,
        category_id=category_id,
        limit=limit,
        offset=offset,
    )


@router.get("/stock-report.csv", responses={**_ERR, 200: {"content": {"text/csv": {}}}})
def get_stock_report_csv(
    _: Annotated[User, Depends(require("inventory.view"))],
    db: Annotated[Session, Depends(get_db)],
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    category_id: uuid.UUID | None = None,
) -> Response:
    """Same filters as the report; every matching product, as CSV."""
    _check_range(date_from, date_to)
    rep = svc.build_report(
        db,
        date_from=date_from,
        date_to=date_to,
        q=q,
        category_id=category_id,
        limit=None,
        offset=0,
    )
    return Response(
        svc.report_csv(rep),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="stock-report.csv"'},
    )
