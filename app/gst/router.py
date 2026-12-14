import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.gst import service as svc
from app.gst.schemas import (
    GstCancelIn,
    GstPaymentIn,
    GstPaymentOut,
    GstPaymentStatus,
)
from app.gst.service import GstError
from app.rbac.deps import require

router = APIRouter(prefix="/api/crm/gst-payments", tags=["gst-payments"])

Db = Annotated[Session, Depends(get_db)]

_ERRORS = {
    403: {"description": "Missing permission"},
    404: {"description": "GST payment not found"},
    409: {"description": "Already cancelled"},
    422: {"description": "Invalid month, date or amounts"},
}


def _http(e: GstError) -> HTTPException:
    if e.loc is not None:
        detail = [{"type": "value_error", "loc": e.loc, "msg": str(e)}]
        return HTTPException(e.status_code, detail)
    return HTTPException(e.status_code, str(e))


@router.get("", response_model=list[GstPaymentOut])
def get_payments(
    _: Annotated[User, Depends(require("gst.view"))],
    db: Db,
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
    status: GstPaymentStatus | None = None,
    for_month_from: Annotated[
        str | None, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    ] = None,
    for_month_to: Annotated[
        str | None, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    ] = None,
) -> list[GstPaymentOut]:
    """Newest first. `from` / `to` bound the date paid (inclusive);
    `for_month_from` / `for_month_to` (YYYY-MM) bound the month settled."""
    rows = svc.list_payments(
        db,
        date_from=date_from,
        date_to=date_to,
        status=status,
        for_month_from=for_month_from,
        for_month_to=for_month_to,
    )
    return [GstPaymentOut.model_validate(r) for r in rows]


@router.post("", response_model=GstPaymentOut, status_code=201, responses=_ERRORS)
def post_payment(
    body: GstPaymentIn,
    user: Annotated[User, Depends(require("gst.create"))],
    db: Db,
) -> GstPaymentOut:
    """Record GST paid to the government against `for_month`. Posts Dr output
    CGST / SGST / IGST, Cr cash (mode cash) or bank (other modes)."""
    try:
        p = svc.create_payment(db, user, body)
        db.commit()
    except GstError as e:
        db.rollback()
        raise _http(e) from e
    return GstPaymentOut.model_validate(p)


@router.get("/{payment_id}", response_model=GstPaymentOut, responses=_ERRORS)
def get_one(
    payment_id: uuid.UUID,
    _: Annotated[User, Depends(require("gst.view"))],
    db: Db,
) -> GstPaymentOut:
    try:
        return GstPaymentOut.model_validate(svc.get_payment(db, payment_id))
    except GstError as e:
        raise _http(e) from e


@router.post("/{payment_id}/cancel", response_model=GstPaymentOut, responses=_ERRORS)
def post_cancel(
    payment_id: uuid.UUID,
    body: GstCancelIn,
    user: Annotated[User, Depends(require("gst.delete"))],
    db: Db,
) -> GstPaymentOut:
    """Cancel (reason required): its journal is reversed dated today (IST);
    the number stays used."""
    try:
        p = svc.cancel_payment(db, user, payment_id, body.reason)
        db.commit()
    except GstError as e:
        db.rollback()
        raise _http(e) from e
    return GstPaymentOut.model_validate(p)
