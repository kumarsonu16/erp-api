import uuid
from datetime import date
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.ledgers import pdf as pdf_svc
from app.ledgers import service as svc
from app.ledgers.schemas import Ledger, SummaryPage
from app.rbac.deps import require
from app.sales.http import KNOWN_ERRORS, http_error
from app.sales.pdf import PdfEngineUnavailable

router = APIRouter(prefix="/api/crm", tags=["ledgers"])

Db = Annotated[Session, Depends(get_db)]
From = Annotated[
    date | None,
    Query(alias="from", description="Start date (default: start of this FY)"),
]
To = Annotated[date | None, Query(description="End date (default: today, IST)")]

_ERRORS = {
    401: {"description": "Not signed in"},
    403: {"description": "Missing permission"},
    404: {"description": "Party not found"},
    422: {"description": "'from' is after 'to'"},
}
_PDF = {
    **_ERRORS,
    200: {"content": {"application/pdf": {}}},
    503: {"description": "PDF engine is not available on this server"},
}


def _ledger(db: Session, kind: str, pid: uuid.UUID, d_from, d_to) -> Ledger:
    try:
        return Ledger.model_validate(svc.ledger(db, kind, pid, d_from, d_to))
    except KNOWN_ERRORS as e:
        raise http_error(e) from e


def _pdf(db: Session, kind: str, pid: uuid.UUID, d_from, d_to) -> Response:
    try:
        body, name = pdf_svc.render_statement_pdf(db, kind, pid, d_from, d_to)
    except KNOWN_ERRORS as e:
        raise http_error(e) from e
    except PdfEngineUnavailable as e:
        raise HTTPException(503, "PDF engine is not available on this server") from e
    return Response(
        body,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"},
    )


@router.get("/vendors/{vendor_id}/ledger", response_model=Ledger, responses=_ERRORS)
def get_vendor_ledger(
    vendor_id: uuid.UUID,
    _: Annotated[User, Depends(require("vendor_payments.view"))],
    db: Db,
    from_: From = None,
    to: To = None,
) -> Ledger:
    """Needs vendor_payments.view. Statement from journal lines: opening
    balance at `from`, one row per document (moves between advance and bills
    are hidden), closing balance, current due / overdue / advance and the
    open bills. Positive balance = you owe the vendor."""
    return _ledger(db, "vendor", vendor_id, from_, to)


@router.get("/vendors/{vendor_id}/ledger/pdf", responses=_PDF, response_class=Response)
def get_vendor_ledger_pdf(
    vendor_id: uuid.UUID,
    _: Annotated[User, Depends(require("vendor_payments.view"))],
    __: Annotated[User, Depends(require("vendor_payments.download"))],
    db: Db,
    from_: From = None,
    to: To = None,
) -> Response:
    """Needs vendor_payments.view and vendor_payments.download."""
    return _pdf(db, "vendor", vendor_id, from_, to)


@router.get("/customers/{customer_id}/ledger", response_model=Ledger, responses=_ERRORS)
def get_customer_ledger(
    customer_id: uuid.UUID,
    _: Annotated[User, Depends(require("payments.view"))],
    db: Db,
    from_: From = None,
    to: To = None,
) -> Ledger:
    """Needs payments.view. Same shape as the vendor ledger; positive
    balance = the customer owes you."""
    return _ledger(db, "customer", customer_id, from_, to)


@router.get(
    "/customers/{customer_id}/ledger/pdf", responses=_PDF, response_class=Response
)
def get_customer_ledger_pdf(
    customer_id: uuid.UUID,
    _: Annotated[User, Depends(require("payments.view"))],
    __: Annotated[User, Depends(require("payments.download"))],
    db: Db,
    from_: From = None,
    to: To = None,
) -> Response:
    """Needs payments.view and payments.download."""
    return _pdf(db, "customer", customer_id, from_, to)


Only = Annotated[
    Literal["due", "overdue"] | None,
    Query(description="Only parties with a due / an overdue amount"),
]
Q = Annotated[str | None, Query(description="Party name contains")]
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]


@router.get("/payables", response_model=SummaryPage, responses=_ERRORS)
def get_payables(
    _: Annotated[User, Depends(require("vendor_payments.view"))],
    db: Db,
    only: Only = None,
    q: Q = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> SummaryPage:
    """Needs vendor_payments.view. Vendors with a due or an advance: due,
    overdue, advance, oldest unpaid bill date; totals cover every match."""
    return SummaryPage.model_validate(
        svc.summary(db, "vendor", only=only, q=q, limit=limit, offset=offset)
    )


@router.get("/receivables", response_model=SummaryPage, responses=_ERRORS)
def get_receivables(
    _: Annotated[User, Depends(require("payments.view"))],
    db: Db,
    only: Only = None,
    q: Q = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> SummaryPage:
    """Needs payments.view. Customers with a due or an advance / credit
    (advance = advance on orders + credit)."""
    return SummaryPage.model_validate(
        svc.summary(db, "customer", only=only, q=q, limit=limit, offset=offset)
    )
