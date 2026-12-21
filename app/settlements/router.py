import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.rbac.deps import require, require_any
from app.rbac.service import user_permissions
from app.sales.http import KNOWN_ERRORS, http_error
from app.settlements import service as svc
from app.settlements.models import DocumentSettlement
from app.settlements.schemas import SettleIn, SettlementOut, UndoIn

router = APIRouter(prefix="/api/crm", tags=["settlements"])

Db = Annotated[Session, Depends(get_db)]

_ERRORS = {
    403: {"description": "Missing permission"},
    404: {"description": "Document or settlement not found"},
    409: {"description": "The document's status doesn't allow this"},
    422: {"description": "Amount above the due, or no reason"},
}

_UNDO_PERM = {
    "purchase_invoice": "vendor_payments.create",
    "sales_invoice": "payments.create",
}


def _run(db: Session, fn, *args) -> SettlementOut:
    try:
        row = fn(db, *args)
        out = SettlementOut.model_validate(row)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    except Exception:
        db.rollback()
        raise
    return out


@router.post(
    "/purchase-invoices/{bill_id}/settle",
    response_model=SettlementOut,
    status_code=201,
    responses=_ERRORS,
)
def post_settle_bill(
    bill_id: uuid.UUID,
    body: SettleIn,
    user: Annotated[User, Depends(require("vendor_payments.create"))],
    db: Db,
) -> SettlementOut:
    """Close part of a confirmed bill's due that won't be paid, as a discount
    received (Dr 2000 / Cr 4200). 422 when above the due or nothing is due."""
    return _run(
        db, svc.settle, user, "purchase_invoice", bill_id, body.amount, body.reason
    )


@router.post(
    "/sales-invoices/{invoice_id}/settle",
    response_model=SettlementOut,
    status_code=201,
    responses=_ERRORS,
)
def post_settle_invoice(
    invoice_id: uuid.UUID,
    body: SettleIn,
    user: Annotated[User, Depends(require("payments.create"))],
    db: Db,
) -> SettlementOut:
    """Close part of an issued invoice's due that won't be collected, as a
    discount allowed (Dr 5300 / Cr 1100). 422 when above the due or nothing
    is due."""
    return _run(
        db, svc.settle, user, "sales_invoice", invoice_id, body.amount, body.reason
    )


@router.post(
    "/settlements/{settlement_id}/undo",
    response_model=SettlementOut,
    responses=_ERRORS,
)
def post_undo(
    settlement_id: uuid.UUID,
    user: Annotated[
        User, Depends(require_any("vendor_payments.create", "payments.create"))
    ],
    db: Db,
    body: UndoIn | None = None,
) -> SettlementOut:
    """Undo an active settlement while its bill / invoice is still active:
    the entry is reversed and the due returns. Needs `vendor_payments.create`
    for a bill's, `payments.create` for an invoice's."""
    row = db.get(DocumentSettlement, settlement_id)
    if row is None:
        raise HTTPException(404, "Settlement not found")
    if _UNDO_PERM[row.doc_type] not in user_permissions(db, user):
        raise HTTPException(403, f"Missing permission: {_UNDO_PERM[row.doc_type]}")
    return _run(
        db, svc.undo_settlement, user, settlement_id, body.reason if body else None
    )
