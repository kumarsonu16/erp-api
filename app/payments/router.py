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
from app.payments import pdf as pdf_svc
from app.payments import service as svc
from app.payments.schemas import (
    ApplyCreditIn,
    ApplyCreditOut,
    CancelIn,
    CustomerPaymentSummary,
    PaymentKind,
    PaymentMode,
    PaymentOut,
    PaymentPage,
    PaymentsSummary,
    PaymentStatusName,
    ReallocateIn,
    ReceiptIn,
    RefundIn,
)
from app.rbac.deps import require
from app.sales.http import KNOWN_ERRORS, http_error
from app.sales.pdf import PdfEngineUnavailable

router = APIRouter(prefix="/api/crm/customer-payments", tags=["customer-payments"])
# apply credit on invoices / orders, refunds, the customer summary
crm_router = APIRouter(prefix="/api/crm", tags=["customer-payments"])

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


@router.get("/summary", response_model=PaymentsSummary)
def get_summary(
    _: Annotated[User, Depends(require("payments.view"))], db: Db
) -> PaymentsSummary:
    """Dashboard figures: outstanding receivables (Σ due on issued invoices),
    total customer credit, and receipts recorded this month."""
    return PaymentsSummary.model_validate(svc.payments_summary(db))


_PDF = {
    200: {"content": {"application/pdf": {}}},
    401: {"description": "Not signed in"},
    403: {"description": "Missing permission"},
    503: {"description": "PDF engine is not available on this server"},
}


def _pdf(db: Session, payment_id: uuid.UUID, kind: str) -> Response:
    try:
        p = pdf_svc.get_of_kind(db, payment_id, kind)
    except KNOWN_ERRORS as e:
        raise http_error(e) from e
    name = pdf_svc.filename(p)
    try:
        body = pdf_svc.render_payment_pdf(db, p)
    except PdfEngineUnavailable as e:
        raise HTTPException(503, "PDF engine is not available on this server") from e
    return Response(
        body,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get(
    "/{payment_id}/pdf",
    responses={**_PDF, 404: {"description": "Receipt not found"}},
    response_class=Response,
)
def get_receipt_pdf(
    payment_id: uuid.UUID,
    _: Annotated[User, Depends(require("payments.view"))],
    __: Annotated[User, Depends(require("payments.download"))],
    db: Db,
) -> Response:
    """Needs payments.view and payments.download. Payment Receipt PDF
    (active refunds drawn from it are listed as "Refunded" lines; a
    cancelled one carries a CANCELLED banner and
    where its money sat before). A refund id -> 404."""
    return _pdf(db, payment_id, "receipt")


@crm_router.get(
    "/customer-refunds/{refund_id}/pdf",
    responses={**_PDF, 404: {"description": "Refund not found"}},
    response_class=Response,
)
def get_refund_pdf(
    refund_id: uuid.UUID,
    _: Annotated[User, Depends(require("payments.view"))],
    __: Annotated[User, Depends(require("payments.download"))],
    db: Db,
) -> Response:
    """Needs payments.view and payments.download. Refund Voucher PDF with
    the receipts it was paid out of. A receipt id -> 404."""
    return _pdf(db, refund_id, "refund")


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


@router.get(
    "/{payment_id}/proof",
    response_class=Response,
    responses={**_ERRORS, 404: {"description": "Payment or its proof not found"}},
)
def get_proof(
    payment_id: uuid.UUID,
    _: Annotated[User, Depends(require("payments.view"))],
    db: Db,
    storage: Annotated[Storage, Depends(get_storage)],
) -> Response:
    """Stream the proof file inline (receipts and refunds); gated by
    `payments.view`, not `files.download`."""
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


def _run(db: Session, fn, *args):
    """Run a service call and commit; known errors -> rollback + HTTP."""
    try:
        out = fn(db, *args)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return out


@router.post("/{payment_id}/reallocate", response_model=PaymentOut, responses=_ERRORS)
def post_reallocate(
    payment_id: uuid.UUID,
    body: ReallocateIn,
    user: Annotated[User, Depends(require("payments.create"))],
    db: Db,
) -> PaymentOut:
    """Move part of a credit / order allocation to another open order
    (advance, within its room), issued invoice (within its due) of the same
    customer, or to credit. Money on an invoice can't be moved (422)."""
    return _out(db, _run(db, svc.reallocate, user, payment_id, body))


@router.post("/{payment_id}/cancel", response_model=PaymentOut, responses=_ERRORS)
def post_cancel(
    payment_id: uuid.UUID,
    body: CancelIn,
    user: Annotated[User, Depends(require("payments.delete"))],
    db: Db,
) -> PaymentOut:
    """Cancel a receipt (reason required): all its money leaves its orders,
    invoices and credit; history is kept and the number stays used. 409 if
    a refund drew from it (cancel the refund first) or it's a refund."""
    return _out(db, _run(db, svc.cancel_payment, user, payment_id, body.reason))


@crm_router.post(
    "/sales-invoices/{invoice_id}/apply-credit",
    response_model=ApplyCreditOut,
    responses={**_ERRORS, 404: {"description": "Invoice not found"}},
)
def post_invoice_apply_credit(
    invoice_id: uuid.UUID,
    user: Annotated[User, Depends(require("payments.create"))],
    db: Db,
    body: ApplyCreditIn | None = None,
) -> ApplyCreditOut:
    """Customer credit pays the issued invoice, oldest credit first; `amount`
    defaults to min(credit, due)."""
    amount = body.amount if body else None
    got = _run(db, svc.apply_credit_to_invoice, user, invoice_id, amount)
    return ApplyCreditOut.model_validate(got)


@crm_router.post(
    "/sales-orders/{order_id}/apply-credit",
    response_model=ApplyCreditOut,
    responses={**_ERRORS, 404: {"description": "Order not found"}},
)
def post_order_apply_credit(
    order_id: uuid.UUID,
    user: Annotated[User, Depends(require("payments.create"))],
    db: Db,
    body: ApplyCreditIn | None = None,
) -> ApplyCreditOut:
    """Customer credit becomes advance on the open order, oldest credit
    first; `amount` defaults to min(credit, the order's room for advance)."""
    amount = body.amount if body else None
    got = _run(db, svc.apply_credit_to_order, user, order_id, amount)
    return ApplyCreditOut.model_validate(got)


@crm_router.post(
    "/customer-refunds", response_model=PaymentOut, status_code=201, responses=_ERRORS
)
def post_refund(
    body: RefundIn,
    user: Annotated[User, Depends(require("payments.create"))],
    db: Db,
) -> PaymentOut:
    """Pay money back from the customer's credit (amount ≤ credit, else 422),
    oldest credit first. Takes the next `RFND` number. Proof: the
    `/customer-payments/{id}/proof` routes."""
    return _out(db, _run(db, svc.record_refund, user, body))


@crm_router.post(
    "/customer-refunds/{refund_id}/cancel",
    response_model=PaymentOut,
    responses={**_ERRORS, 404: {"description": "Refund not found"}},
)
def post_cancel_refund(
    refund_id: uuid.UUID,
    body: CancelIn,
    user: Annotated[User, Depends(require("payments.delete"))],
    db: Db,
) -> PaymentOut:
    """Cancel a refund (reason required): the credit goes back on the
    receipts it drew from."""
    return _out(db, _run(db, svc.cancel_refund, user, refund_id, body.reason))


@crm_router.get(
    "/customers/{customer_id}/payment-summary",
    response_model=CustomerPaymentSummary,
    responses={404: {"description": "Customer not found"}},
)
def get_customer_summary(
    customer_id: uuid.UUID,
    _: Annotated[User, Depends(require("payments.view"))],
    db: Db,
) -> CustomerPaymentSummary:
    """Outstanding, advance on orders, credit, open invoices (oldest first)
    and receipts + refunds (newest first)."""
    try:
        return CustomerPaymentSummary.model_validate(
            svc.customer_summary(db, customer_id)
        )
    except KNOWN_ERRORS as e:
        raise http_error(e) from e
