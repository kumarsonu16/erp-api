import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.openings import service as svc
from app.openings.schemas import OpeningIn, OpeningOut
from app.rbac.deps import require
from app.sales.http import KNOWN_ERRORS, http_error

router = APIRouter(prefix="/api/crm", tags=["opening-balances"])

Db = Annotated[Session, Depends(get_db)]

_ERRORS = {
    403: {"description": "Missing permission"},
    404: {"description": "Party (or, on delete, its opening balance) not found"},
    409: {"description": "Money is already applied to it or drawn from it"},
    422: {"description": "Direction doesn't fit the party, or invalid amount"},
}


def _put(
    db: Session, user: User, party_type: str, party_id: uuid.UUID, body: OpeningIn
):
    try:
        svc.set_opening(
            db, user, party_type, party_id, body.as_of, body.amount, body.direction
        )
        out = svc.opening_view(db, party_type, party_id)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    except Exception:
        db.rollback()
        raise
    return OpeningOut.model_validate(out)


def _delete(db: Session, user: User, party_type: str, party_id: uuid.UUID) -> Response:
    try:
        svc.delete_opening(db, user, party_type, party_id)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    except Exception:
        db.rollback()
        raise
    return Response(status_code=204)


@router.put(
    "/vendors/{vendor_id}/opening-balance",
    response_model=OpeningOut,
    responses=_ERRORS,
)
def put_vendor_opening(
    vendor_id: uuid.UUID,
    body: OpeningIn,
    user: Annotated[User, Depends(require("vendor_payments.create"))],
    db: Db,
) -> OpeningOut:
    """Set the vendor's opening balance (`we_owe` | `advance`), or replace it
    while nothing is applied to it (409 otherwise): the old entry is reversed
    and the new one posted, dated `as_of`."""
    return _put(db, user, "vendor", vendor_id, body)


@router.delete(
    "/vendors/{vendor_id}/opening-balance", status_code=204, responses=_ERRORS
)
def delete_vendor_opening(
    vendor_id: uuid.UUID,
    user: Annotated[User, Depends(require("vendor_payments.create"))],
    db: Db,
) -> Response:
    """Remove the vendor's opening balance (reverses its entry); 409 once
    money is applied to it or drawn from it."""
    return _delete(db, user, "vendor", vendor_id)


@router.put(
    "/customers/{customer_id}/opening-balance",
    response_model=OpeningOut,
    responses=_ERRORS,
)
def put_customer_opening(
    customer_id: uuid.UUID,
    body: OpeningIn,
    user: Annotated[User, Depends(require("payments.create"))],
    db: Db,
) -> OpeningOut:
    """Set the customer's opening balance (`they_owe` | `credit`), or replace
    it while nothing is applied to it (409 otherwise)."""
    return _put(db, user, "customer", customer_id, body)


@router.delete(
    "/customers/{customer_id}/opening-balance", status_code=204, responses=_ERRORS
)
def delete_customer_opening(
    customer_id: uuid.UUID,
    user: Annotated[User, Depends(require("payments.create"))],
    db: Db,
) -> Response:
    """Remove the customer's opening balance (reverses its entry); 409 once
    money is applied to it or drawn from it."""
    return _delete(db, user, "customer", customer_id)
