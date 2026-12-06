import uuid
from datetime import date
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from sqlalchemy.orm import Session

from app.auth.models import User
from app.config import get_settings
from app.db import get_db
from app.files.errors import STORAGE_ERROR_RESPONSES, storage_http_error
from app.files.service import FileError
from app.files.storage import Storage, StorageError, get_storage
from app.payments import service as svc
from app.payments.schemas import (
    PaymentKind,
    PaymentMode,
    PaymentOut,
    PaymentPage,
    PaymentStatusName,
    ReceiptIn,
)
from app.rbac.deps import require
from app.sales.http import KNOWN_ERRORS, http_error

router = APIRouter(prefix="/api/crm/customer-payments", tags=["customer-payments"])

_ERRORS = {
    403: {"description": "Missing permission"},
    404: {"description": "Payment not found"},
    409: {"description": "Payment status doesn't allow this"},
    422: {"description": "Invalid date, amounts or allocation targets"},
}

Db = Annotated[Session, Depends(get_db)]


def _out(db: Session, p) -> PaymentOut:
    return PaymentOut.model_validate(svc.payment_view(db, p))


@router.post("", response_model=PaymentOut, status_code=201, responses=_ERRORS)
def post_receipt(
    body: ReceiptIn,
    user: Annotated[User, Depends(require("payments.create"))],
    db: Db,
) -> PaymentOut:
    """Record money received. `allocations` put it on the customer's open
    orders (advance, up to the order's balance) or issued invoices (up to the
    due); the rest becomes customer credit. Takes the next `RCPT` number."""
    try:
        p = svc.record_receipt(db, user, body)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, p)


@router.get("", response_model=PaymentPage)
def get_payments(
    _: Annotated[User, Depends(require("payments.view"))],
    db: Db,
    kind: PaymentKind | None = None,
    mode: PaymentMode | None = None,
    customer_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    proof_missing: bool | None = None,
    status: PaymentStatusName | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaymentPage:
    """Newest first. `q` matches number, reference and customer name."""
    items, total = svc.list_payments(
        db,
        kind=kind,
        mode=mode,
        customer_id=customer_id,
        date_from=date_from,
        date_to=date_to,
        proof_missing=proof_missing,
        status=status,
        q=q,
        limit=limit,
        offset=offset,
    )
    return PaymentPage.model_validate({"items": items, "total": total})


@router.get("/{payment_id}", response_model=PaymentOut, responses=_ERRORS)
def get_one(
    payment_id: uuid.UUID,
    _: Annotated[User, Depends(require("payments.view"))],
    db: Db,
) -> PaymentOut:
    try:
        return _out(db, svc.get_payment(db, payment_id))
    except KNOWN_ERRORS as e:
        raise http_error(e) from e


@router.put(
    "/{payment_id}/proof",
    response_model=PaymentOut,
    responses={**_ERRORS, **STORAGE_ERROR_RESPONSES},
)
def put_proof(
    request: Request,
    payment_id: uuid.UUID,
    file: Annotated[UploadFile, File()],
    user: Annotated[User, Depends(require("payments.create"))],
    db: Db,
    storage: Annotated[Storage, Depends(get_storage)],
) -> PaymentOut:
    """Attach or replace the proof (PDF, PNG or JPEG, purchase upload size
    limit). Active payments only. A bad file -> 422 at `body.file`."""
    limit = get_settings().max_upload_mb * 1024 * 1024
    data = file.file.read(limit + 1)  # never read more than limit + 1 bytes
    try:
        p = svc.get_payment(db, payment_id, lock=True)
        svc.set_proof(
            db,
            user,
            p,
            data,
            file.filename or "proof",
            storage,
            ip=request.client.host if request.client else None,
        )
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    except FileError as e:
        db.rollback()
        detail = [{"type": "value_error", "loc": ["body", "file"], "msg": str(e)}]
        raise HTTPException(422, detail) from e
    except StorageError as e:
        db.rollback()
        raise storage_http_error(e) from e
    return _out(db, p)


@router.delete("/{payment_id}/proof", response_model=PaymentOut, responses=_ERRORS)
def delete_proof(
    payment_id: uuid.UUID,
    user: Annotated[User, Depends(require("payments.create"))],
    db: Db,
) -> PaymentOut:
    """Remove the proof (the stored file is kept). Active payments only."""
    try:
        p = svc.get_payment(db, payment_id, lock=True)
        svc.remove_proof(db, user, p)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, p)
