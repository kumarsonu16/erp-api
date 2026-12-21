import uuid
from datetime import date
from typing import Annotated
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from sqlalchemy.orm import Session

from app.auth.models import User
from app.config import get_settings
from app.db import get_db
from app.files.errors import STORAGE_ERROR_RESPONSES, storage_http_error
from app.files.models import StoredFile
from app.files.service import FileError
from app.files.storage import Storage, StorageError, get_storage
from app.payments.schemas import CancelIn, PaymentMode, PaymentStatusName
from app.purchases.models import PurchaseInvoice
from app.rbac.deps import require
from app.sales.http import KNOWN_ERRORS, http_error
from app.sales.pdf import PdfEngineUnavailable
from app.vendor_payments import allocations as alloc
from app.vendor_payments import pdf as pdf_svc
from app.vendor_payments import service as svc
from app.vendor_payments.allocations import PaymentError
from app.vendor_payments.models import VendorPayment
from app.vendor_payments.schemas import (
    ApplyAdvanceOut,
    ReallocateIn,
    VendorPaymentIn,
    VendorPaymentKind,
    VendorPaymentOut,
    VendorPaymentPage,
)

router = APIRouter(prefix="/api/crm/vendor-payments", tags=["vendor-payments"])

_ERRORS = {
    403: {"description": "Missing permission"},
    404: {"description": "Payment not found"},
    409: {"description": "Payment status doesn't allow this"},
    422: {"description": "Invalid date, amounts or allocation targets"},
}

crm_router = APIRouter(prefix="/api/crm", tags=["vendor-payments"])

Db = Annotated[Session, Depends(get_db)]


def _out(db: Session, p: VendorPayment) -> VendorPaymentOut:
    return VendorPaymentOut.model_validate(svc.payment_view(db, p))


@router.post("", response_model=VendorPaymentOut, status_code=201, responses=_ERRORS)
def post_payment(
    body: VendorPaymentIn,
    user: Annotated[User, Depends(require("vendor_payments.create"))],
    db: Db,
) -> VendorPaymentOut:
    """Record money paid to a vendor. `allocations` put it on the vendor's
    confirmed bills (up to the due) or the opening balance (up to what is
    due; no `id`); the rest becomes vendor advance. Takes the next `VPAY`
    number."""
    try:
        p = svc.record_payment(db, user, body)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    except Exception:
        db.rollback()  # e.g. a posting failure: nothing stays, no number used
        raise
    return _out(db, p)


@router.get("", response_model=VendorPaymentPage)
def get_payments(
    _: Annotated[User, Depends(require("vendor_payments.view"))],
    db: Db,
    kind: VendorPaymentKind | None = None,
    mode: PaymentMode | None = None,
    vendor_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    proof_missing: bool | None = None,
    status: PaymentStatusName | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> VendorPaymentPage:
    """Newest first. `q` matches number, reference and vendor name."""
    items, total = svc.list_payments(
        db,
        kind=kind,
        mode=mode,
        vendor_id=vendor_id,
        date_from=date_from,
        date_to=date_to,
        proof_missing=proof_missing,
        status=status,
        q=q,
        limit=limit,
        offset=offset,
    )
    return VendorPaymentPage.model_validate({"items": items, "total": total})


@router.get("/{payment_id}", response_model=VendorPaymentOut, responses=_ERRORS)
def get_one(
    payment_id: uuid.UUID,
    _: Annotated[User, Depends(require("vendor_payments.view"))],
    db: Db,
) -> VendorPaymentOut:
    try:
        return _out(db, svc.get_payment(db, payment_id))
    except KNOWN_ERRORS as e:
        raise http_error(e) from e


@router.get(
    "/{payment_id}/proof",
    response_class=Response,
    responses={**_ERRORS, 404: {"description": "Payment or its proof not found"}},
)
def get_proof(
    payment_id: uuid.UUID,
    _: Annotated[User, Depends(require("vendor_payments.view"))],
    db: Db,
    storage: Annotated[Storage, Depends(get_storage)],
) -> Response:
    """Stream the proof file inline; gated by `vendor_payments.view`, not
    `files.download`."""
    try:
        p = svc.get_payment(db, payment_id)
    except KNOWN_ERRORS as e:
        raise http_error(e) from e
    f = db.get(StoredFile, p.proof_file_id) if p.proof_file_id else None
    if f is None:
        raise HTTPException(404, "Payment has no proof")
    try:
        content = storage.get(f.key)
    except FileNotFoundError as e:
        raise HTTPException(404, "File content not found") from e
    name = quote(f.original_name, safe="")
    return Response(
        content=content,
        media_type=f.content_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f"inline; filename*=UTF-8''{name}",
            "Cache-Control": "private, no-store",
        },
    )


@router.put(
    "/{payment_id}/proof",
    response_model=VendorPaymentOut,
    responses={**_ERRORS, **STORAGE_ERROR_RESPONSES},
)
def put_proof(
    request: Request,
    payment_id: uuid.UUID,
    file: Annotated[UploadFile, File()],
    user: Annotated[User, Depends(require("vendor_payments.create"))],
    db: Db,
    storage: Annotated[Storage, Depends(get_storage)],
) -> VendorPaymentOut:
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


@router.delete(
    "/{payment_id}/proof", response_model=VendorPaymentOut, responses=_ERRORS
)
def delete_proof(
    payment_id: uuid.UUID,
    user: Annotated[User, Depends(require("vendor_payments.create"))],
    db: Db,
) -> VendorPaymentOut:
    """Remove the proof (the stored file is kept). Active payments only."""
    try:
        p = svc.get_payment(db, payment_id, lock=True)
        svc.remove_proof(db, user, p)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, p)


def _run(db: Session, fn, *args):
    """Run a service call and commit; known errors -> rollback + HTTP."""
    try:
        out = fn(db, *args)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    except Exception:
        db.rollback()
        raise
    return out


@router.post(
    "/{payment_id}/reallocate", response_model=VendorPaymentOut, responses=_ERRORS
)
def post_reallocate(
    payment_id: uuid.UUID,
    body: ReallocateIn,
    user: Annotated[User, Depends(require("vendor_payments.create"))],
    db: Db,
) -> VendorPaymentOut:
    """Move part of the payment's advance onto a confirmed bill of the same
    vendor (within its due) or the opening balance. Money on a bill or the
    opening balance can't be moved (422); cancel the payment instead."""
    return _out(db, _run(db, svc.reallocate, user, payment_id, body))


@router.post("/{payment_id}/cancel", response_model=VendorPaymentOut, responses=_ERRORS)
def post_cancel(
    payment_id: uuid.UUID,
    body: CancelIn,
    user: Annotated[User, Depends(require("vendor_payments.delete"))],
    db: Db,
) -> VendorPaymentOut:
    """Cancel a payment (reason required): all its money leaves its bills,
    opening balance and advance; bills become unpaid / partly paid again;
    history is kept and the number stays used."""
    return _out(db, _run(db, svc.cancel_payment, user, payment_id, body.reason))


_PDF = {
    200: {"content": {"application/pdf": {}}},
    401: {"description": "Not signed in"},
    403: {"description": "Missing permission"},
    404: {"description": "Payment not found"},
    503: {"description": "PDF engine is not available on this server"},
}


@router.get("/{payment_id}/pdf", responses=_PDF, response_class=Response)
def get_voucher_pdf(
    payment_id: uuid.UUID,
    _: Annotated[User, Depends(require("vendor_payments.view"))],
    __: Annotated[User, Depends(require("vendor_payments.download"))],
    db: Db,
) -> Response:
    """Needs vendor_payments.view and vendor_payments.download. Payment
    Voucher PDF; a cancelled payment carries a CANCELLED banner and where
    its money sat before."""
    try:
        p = svc.get_payment(db, payment_id)
        if p.kind != "payment":
            raise PaymentError("Payment not found", 404)
    except KNOWN_ERRORS as e:
        raise http_error(e) from e
    try:
        body = pdf_svc.render_voucher_pdf(db, p)
    except PdfEngineUnavailable as e:
        raise HTTPException(503, "PDF engine is not available on this server") from e
    return Response(
        body,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{pdf_svc.filename(p)}"'
        },
    )


@crm_router.post(
    "/purchase-invoices/{bill_id}/apply-advance",
    response_model=ApplyAdvanceOut,
    responses={**_ERRORS, 404: {"description": "Bill not found"}},
)
def post_apply_advance(
    bill_id: uuid.UUID,
    user: Annotated[User, Depends(require("vendor_payments.create"))],
    db: Db,
) -> ApplyAdvanceOut:
    """The vendor's advance pays the confirmed bill, oldest payment first, up
    to its due. 422 when the bill is paid or the vendor has no advance."""

    def go(db: Session) -> dict:
        applied = svc.apply_advance(db, user, bill_id)
        bill = db.get(PurchaseInvoice, bill_id)
        assert bill is not None
        return {
            "applied": applied,
            "advance_left": alloc.vendor_advance(db, bill.vendor_id),
            "due": alloc.bill_due(db, bill),
        }

    return ApplyAdvanceOut.model_validate(_run(db, go))
