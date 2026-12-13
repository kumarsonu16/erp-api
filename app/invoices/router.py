import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.invoices import pdf as pdf_svc
from app.invoices import service as svc
from app.invoices.schemas import (
    InvoiceCancelIn,
    InvoiceIn,
    InvoiceIssueIn,
    InvoiceOut,
    InvoicePage,
    InvoicePreview,
    InvoicePreviewIn,
    InvoiceReferencesIn,
    InvoiceStatus,
)
from app.payments.schemas import InvoiceRowPaymentStatus
from app.rbac.deps import require
from app.rbac.service import user_permissions
from app.sales import orders as osvc
from app.sales.http import KNOWN_ERRORS, http_error
from app.sales.pdf import PdfEngineUnavailable

router = APIRouter(prefix="/api/crm", tags=["sales-invoices"])

_ERRORS = {
    403: {"description": "Missing permission"},
    404: {"description": "Invoice or order not found"},
    409: {"description": "Order or invoice status doesn't allow this"},
    422: {"description": "Invalid lines, quantities or serials"},
}

Db = Annotated[Session, Depends(get_db)]


def _sees_payments(db: Session, user: User) -> bool:
    return "payments.view" in user_permissions(db, user)


def _out(db: Session, inv, user: User) -> InvoiceOut:
    """Payment figures only for callers with payments.view."""
    view = svc.invoice_view(db, inv, payments=_sees_payments(db, user))
    return InvoiceOut.model_validate(view)


@router.post(
    "/sales-orders/{order_id}/invoices",
    response_model=InvoiceOut,
    status_code=201,
    responses=_ERRORS,
)
def post_draft(
    order_id: uuid.UUID,
    body: InvoiceIn,
    user: Annotated[User, Depends(require("invoices.create"))],
    db: Db,
) -> InvoiceOut:
    """Draft invoice for part or all of what's left on an open order."""
    try:
        o = osvc.get_order(db, order_id, lock=True)
        inv = svc.create_draft(db, user, o, body)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, inv, user)


@router.get(
    "/sales-invoices",
    response_model=InvoicePage,
    responses={403: {"description": "Missing permission"}},
)
def get_invoices(
    user: Annotated[User, Depends(require("invoices.view"))],
    db: Db,
    status: InvoiceStatus | None = None,
    payment_status: InvoiceRowPaymentStatus | None = None,
    customer_id: uuid.UUID | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> InvoicePage:
    """`q` matches invoice number, customer name and order number. Newest
    first; undated drafts sort on top and are left out once `date_from` or
    `date_to` is set. `payment_status` keeps issued invoices only; "overdue" = due > 0
    past the due date, the other three exclude overdue invoices. Without
    payments.view: `due` / `payment_status` are null and filtering by
    `payment_status` is 403."""
    sees = _sees_payments(db, user)
    if payment_status is not None and not sees:
        raise HTTPException(403, "Missing permission: payments.view")
    items, total = svc.list_invoices(
        db,
        status=status,
        payment_status=payment_status,
        customer_id=customer_id,
        date_from=date_from,
        date_to=date_to,
        q=q,
        limit=limit,
        offset=offset,
        payments=sees,
    )
    return InvoicePage.model_validate({"items": items, "total": total})


@router.post(
    "/sales-invoices/preview", response_model=InvoicePreview, responses=_ERRORS
)
def post_preview(
    body: InvoicePreviewIn,
    _: Annotated[User, Depends(require("invoices.create"))],
    db: Db,
) -> InvoicePreview:
    """Price a draft without saving it."""
    try:
        view = svc.preview(db, body.sales_order_id, body)
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return InvoicePreview.model_validate(view)


@router.get(
    "/sales-invoices/{invoice_id}", response_model=InvoiceOut, responses=_ERRORS
)
def get_one(
    invoice_id: uuid.UUID,
    user: Annotated[User, Depends(require("invoices.view"))],
    db: Db,
) -> InvoiceOut:
    try:
        return _out(db, svc.get_invoice(db, invoice_id), user)
    except KNOWN_ERRORS as e:
        raise http_error(e) from e


@router.get(
    "/sales-invoices/{invoice_id}/pdf",
    responses={
        200: {"content": {"application/pdf": {}}},
        401: {"description": "Not signed in"},
        403: {"description": "Missing permission"},
        404: {"description": "Invoice not found"},
        503: {"description": "PDF engine is not available on this server"},
    },
    response_class=Response,
)
def get_pdf(
    invoice_id: uuid.UUID,
    _: Annotated[User, Depends(require("invoices.download"))],
    db: Db,
    copy: Literal["original", "duplicate", "triplicate"] = "original",
) -> Response:
    """Tax invoice PDF; `copy` picks the recipient/transporter/supplier label.
    Never shows cost or margin."""
    try:
        inv = svc.get_invoice(db, invoice_id)
    except KNOWN_ERRORS as e:
        raise http_error(e) from e
    name = pdf_svc.filename(inv)
    try:
        body = pdf_svc.render_invoice_pdf(db, inv, copy)
    except PdfEngineUnavailable as e:
        raise HTTPException(503, "PDF engine is not available on this server") from e
    return Response(
        body,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.put(
    "/sales-invoices/{invoice_id}", response_model=InvoiceOut, responses=_ERRORS
)
def put_draft(
    invoice_id: uuid.UUID,
    body: InvoiceIn,
    user: Annotated[User, Depends(require("invoices.create"))],
    db: Db,
) -> InvoiceOut:
    """Drafts only: replace lines and header (an issued or cancelled invoice
    -> 409; use `/references` after issue)."""
    try:
        inv = svc.get_invoice(db, invoice_id)
        o = osvc.get_order(db, inv.sales_order_id, lock=True)  # order, then invoice
        inv = svc.get_invoice(db, invoice_id, lock=True)
        inv = svc.update_draft(db, user, o, inv, body)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, inv, user)


@router.put(
    "/sales-invoices/{invoice_id}/references",
    response_model=InvoiceOut,
    responses=_ERRORS,
)
def put_references(
    invoice_id: uuid.UUID,
    body: InvoiceReferencesIn,
    user: Annotated[User, Depends(require("invoices.edit"))],
    db: Db,
) -> InvoiceOut:
    """Issued invoices only: IRN, ack, e-way bill, transporter, vehicle,
    notes; fields left out keep their value (a draft or cancelled invoice
    -> 409)."""
    try:
        inv = svc.get_invoice(db, invoice_id, lock=True)
        inv = svc.update_references(db, user, inv, body)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, inv, user)


@router.post(
    "/sales-invoices/{invoice_id}/issue", response_model=InvoiceOut, responses=_ERRORS
)
def post_issue(
    invoice_id: uuid.UUID,
    user: Annotated[User, Depends(require("invoices.create"))],
    db: Db,
    body: InvoiceIssueIn | None = None,
) -> InvoiceOut:
    """Take the next invoice number and remove the stock. `invoice_date`
    defaults to today; not in the future, not before the last issued invoice
    of its fiscal year."""
    try:
        inv = svc.get_invoice(db, invoice_id)
        osvc.get_order(db, inv.sales_order_id, lock=True)
        inv = svc.get_invoice(db, invoice_id, lock=True)
        svc.issue(db, user, inv, body.invoice_date if body else None)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, inv, user)


@router.post(
    "/sales-invoices/{invoice_id}/cancel", response_model=InvoiceOut, responses=_ERRORS
)
def post_cancel(
    invoice_id: uuid.UUID,
    user: Annotated[User, Depends(require("invoices.delete"))],
    db: Db,
    body: InvoiceCancelIn | None = None,
) -> InvoiceOut:
    """Cancel an issued invoice (reason required; number kept). Stock,
    serials and the order's reservation are restored."""
    try:
        inv = svc.get_invoice(db, invoice_id)
        osvc.get_order(db, inv.sales_order_id, lock=True)
        inv = svc.get_invoice(db, invoice_id, lock=True)
        svc.cancel(db, user, inv, body.reason if body else None)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, inv, user)


@router.delete("/sales-invoices/{invoice_id}", status_code=204, responses=_ERRORS)
def delete_draft(
    invoice_id: uuid.UUID,
    user: Annotated[User, Depends(require("invoices.create"))],
    db: Db,
) -> Response:
    try:
        inv = svc.get_invoice(db, invoice_id)
        osvc.get_order(db, inv.sales_order_id, lock=True)
        inv = svc.get_invoice(db, invoice_id, lock=True)
        svc.delete_draft(db, user, inv)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return Response(status_code=204)
