import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.models import User
from app.credit_notes import pdf as pdf_svc
from app.credit_notes.models import REASONS
from app.credit_notes.schemas import (
    CreditNoteCancelIn,
    CreditNoteIn,
    CreditNoteOut,
    CreditNotePage,
    CreditNoteUpdateIn,
    InvoiceReturnable,
    NoteStatus,
    Reason,
)
from app.credit_notes.service import (
    CreditNoteError,
    cancel_note,
    confirm_note,
    create_note,
    delete_note,
    get_note,
    list_notes,
    note_out,
    returnable,
    update_note,
)
from app.db import get_db
from app.inventory.service import InsufficientStock, ReservedStockConflict
from app.purchases.service import CancelBlocked
from app.rbac.deps import require
from app.sales.pdf import PdfEngineUnavailable

assert set(REASONS) == set(Reason.__args__)  # type: ignore[attr-defined]

router = APIRouter(prefix="/api/crm/credit-notes", tags=["credit-notes"])
invoice_router = APIRouter(prefix="/api/crm/sales-invoices", tags=["credit-notes"])

Db = Annotated[Session, Depends(get_db)]

_ERRORS = {
    404: {"description": "Credit note not found"},
    409: {"description": "Wrong status, or stock / serials / money block it"},
    422: {"description": "Invalid invoice, date, lines or serial picks"},
}


def _http(e: CreditNoteError) -> HTTPException:
    if e.loc is not None:
        detail = [{"type": "value_error", "loc": e.loc, "msg": str(e)}]
        return HTTPException(e.status_code, detail)
    return HTTPException(e.status_code, str(e))


@router.get("", response_model=CreditNotePage)
def get_notes(
    _: Annotated[User, Depends(require("credit_notes.view"))],
    db: Db,
    status: NoteStatus | None = None,
    customer_id: uuid.UUID | None = None,
    invoice_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> CreditNotePage:
    """Newest first. `q` matches the note number, invoice number or customer
    name."""
    items, total = list_notes(
        db,
        status=status,
        customer_id=customer_id,
        invoice_id=invoice_id,
        date_from=date_from,
        date_to=date_to,
        q=q,
        limit=limit,
        offset=offset,
    )
    return CreditNotePage(items=items, total=total)


@router.post("", response_model=CreditNoteOut, status_code=201, responses=_ERRORS)
def post_note(
    body: CreditNoteIn,
    user: Annotated[User, Depends(require("credit_notes.create"))],
    db: Db,
) -> CreditNoteOut:
    """Draft credit note against an issued invoice, priced from its lines."""
    try:
        note = create_note(db, user, body)
        db.commit()
    except CreditNoteError as e:
        db.rollback()
        raise _http(e) from e
    return note_out(db, note)


@router.get("/{note_id}", response_model=CreditNoteOut, responses={404: _ERRORS[404]})
def get_one(
    note_id: uuid.UUID,
    _: Annotated[User, Depends(require("credit_notes.view"))],
    db: Db,
) -> CreditNoteOut:
    try:
        return note_out(db, get_note(db, note_id))
    except CreditNoteError as e:
        raise _http(e) from e


@router.put("/{note_id}", response_model=CreditNoteOut, responses=_ERRORS)
def put_note(
    note_id: uuid.UUID,
    body: CreditNoteUpdateIn,
    user: Annotated[User, Depends(require("credit_notes.create"))],
    db: Db,
) -> CreditNoteOut:
    """Replace the date, reason, notes and all lines of a draft."""
    try:
        note = update_note(db, user, note_id, body)
        db.commit()
    except CreditNoteError as e:
        db.rollback()
        raise _http(e) from e
    return note_out(db, note)


@router.delete(
    "/{note_id}",
    status_code=204,
    response_class=Response,
    responses={404: _ERRORS[404], 409: _ERRORS[409]},
)
def delete_one(
    note_id: uuid.UUID,
    user: Annotated[User, Depends(require("credit_notes.create"))],
    db: Db,
) -> Response:
    try:
        delete_note(db, user, note_id)
        db.commit()
    except CreditNoteError as e:
        db.rollback()
        raise _http(e) from e
    return Response(status_code=204)


@router.get(
    "/{note_id}/pdf",
    responses={
        200: {"content": {"application/pdf": {}}},
        404: _ERRORS[404],
        409: {"description": "Draft: confirm the credit note first"},
        503: {"description": "PDF engine is not available on this server"},
    },
    response_class=Response,
)
def get_pdf(
    note_id: uuid.UUID,
    _: Annotated[User, Depends(require("credit_notes.view"))],
    db: Db,
) -> Response:
    """Credit note PDF (confirmed or cancelled; cancelled is watermarked)."""
    try:
        note = get_note(db, note_id)
    except CreditNoteError as e:
        raise _http(e) from e
    if note.status == "draft":
        raise HTTPException(409, "Confirm the credit note first")
    try:
        body = pdf_svc.render_credit_note_pdf(db, note)
    except PdfEngineUnavailable as e:
        raise HTTPException(503, "PDF engine is not available on this server") from e
    name = pdf_svc.filename(note)
    return Response(
        body,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.post("/{note_id}/confirm", response_model=CreditNoteOut, responses=_ERRORS)
def confirm(
    note_id: uuid.UUID,
    user: Annotated[User, Depends(require("credit_notes.create"))],
    db: Db,
) -> CreditNoteOut:
    """Take the next CN number, bring back-in-stock goods in at the cost
    they left at, take back the picked serials, post the journal and apply
    the credit to the invoice up to its due (the rest is customer credit)."""
    try:
        note = confirm_note(db, user, note_id)
    except CreditNoteError as e:
        raise _http(e) from e
    except (InsufficientStock, ReservedStockConflict) as e:
        raise HTTPException(409, str(e)) from e
    except IntegrityError as e:
        raise HTTPException(409, "Could not confirm; please retry") from e
    return note_out(db, note)


@router.post("/{note_id}/cancel", response_model=CreditNoteOut, responses=_ERRORS)
def cancel(
    note_id: uuid.UUID,
    body: CreditNoteCancelIn,
    user: Annotated[User, Depends(require("credit_notes.delete"))],
    db: Db,
) -> CreditNoteOut:
    """Reverse the credit (refused while it is used elsewhere or refunded),
    the stock, the serials and the journal (dated today)."""
    try:
        note = cancel_note(db, user, note_id, body.reason)
    except CreditNoteError as e:
        raise _http(e) from e
    except (CancelBlocked, ReservedStockConflict, InsufficientStock) as e:
        raise HTTPException(409, str(e)) from e
    return note_out(db, note)


@invoice_router.get(
    "/{invoice_id}/returnable",
    response_model=InvoiceReturnable,
    responses={404: {"description": "Invoice not found"}},
)
def get_returnable(
    invoice_id: uuid.UUID,
    _: Annotated[User, Depends(require("credit_notes.view"))],
    db: Db,
) -> InvoiceReturnable:
    """What each invoice line can still take back on a credit note."""
    try:
        return returnable(db, invoice_id)
    except CreditNoteError as e:
        raise _http(e) from e
