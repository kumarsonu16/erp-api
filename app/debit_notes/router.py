import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.debit_notes import pdf as pdf_svc
from app.debit_notes.models import REASONS
from app.debit_notes.schemas import (
    BillReturnable,
    DebitNoteCancelIn,
    DebitNoteIn,
    DebitNoteOut,
    DebitNotePage,
    DebitNoteUpdateIn,
    NoteStatus,
    Reason,
)
from app.debit_notes.service import (
    DebitNoteError,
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
from app.inventory.service import InsufficientStock, ReservedStockConflict
from app.purchases.service import CancelBlocked
from app.rbac.deps import require
from app.sales.pdf import PdfEngineUnavailable

assert set(REASONS) == set(Reason.__args__)  # type: ignore[attr-defined]

router = APIRouter(prefix="/api/crm/debit-notes", tags=["debit-notes"])
bill_router = APIRouter(prefix="/api/crm/purchase-invoices", tags=["debit-notes"])

Db = Annotated[Session, Depends(get_db)]

_ERRORS = {
    404: {"description": "Debit note not found"},
    409: {"description": "Wrong status, or stock / serials / money block it"},
    422: {"description": "Invalid bill, date, lines or serial picks"},
}


def _http(e: DebitNoteError) -> HTTPException:
    if e.loc is not None:
        detail = [{"type": "value_error", "loc": e.loc, "msg": str(e)}]
        return HTTPException(e.status_code, detail)
    return HTTPException(e.status_code, str(e))


@router.get("", response_model=DebitNotePage)
def get_notes(
    _: Annotated[User, Depends(require("debit_notes.view"))],
    db: Db,
    status: NoteStatus | None = None,
    vendor_id: uuid.UUID | None = None,
    bill_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DebitNotePage:
    """Newest first. `q` matches the note number, bill number, the vendor's
    bill number or the vendor name."""
    items, total = list_notes(
        db,
        status=status,
        vendor_id=vendor_id,
        bill_id=bill_id,
        date_from=date_from,
        date_to=date_to,
        q=q,
        limit=limit,
        offset=offset,
    )
    return DebitNotePage(items=items, total=total)


@router.post("", response_model=DebitNoteOut, status_code=201, responses=_ERRORS)
def post_note(
    body: DebitNoteIn,
    user: Annotated[User, Depends(require("debit_notes.create"))],
    db: Db,
) -> DebitNoteOut:
    """Draft debit note against a confirmed bill, priced from its lines."""
    try:
        note = create_note(db, user, body)
        db.commit()
    except DebitNoteError as e:
        db.rollback()
        raise _http(e) from e
    return note_out(db, note)


@router.get("/{note_id}", response_model=DebitNoteOut, responses={404: _ERRORS[404]})
def get_one(
    note_id: uuid.UUID,
    _: Annotated[User, Depends(require("debit_notes.view"))],
    db: Db,
) -> DebitNoteOut:
    try:
        return note_out(db, get_note(db, note_id))
    except DebitNoteError as e:
        raise _http(e) from e


@router.put("/{note_id}", response_model=DebitNoteOut, responses=_ERRORS)
def put_note(
    note_id: uuid.UUID,
    body: DebitNoteUpdateIn,
    user: Annotated[User, Depends(require("debit_notes.create"))],
    db: Db,
) -> DebitNoteOut:
    """Replace the date, reason, notes and all lines of a draft."""
    try:
        note = update_note(db, user, note_id, body)
        db.commit()
    except DebitNoteError as e:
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
    user: Annotated[User, Depends(require("debit_notes.create"))],
    db: Db,
) -> Response:
    try:
        delete_note(db, user, note_id)
        db.commit()
    except DebitNoteError as e:
        db.rollback()
        raise _http(e) from e
    return Response(status_code=204)


@router.get(
    "/{note_id}/pdf",
    responses={
        200: {"content": {"application/pdf": {}}},
        404: _ERRORS[404],
        409: {"description": "Draft: confirm the debit note first"},
        503: {"description": "PDF engine is not available on this server"},
    },
    response_class=Response,
)
def get_pdf(
    note_id: uuid.UUID,
    _: Annotated[User, Depends(require("debit_notes.view"))],
    db: Db,
) -> Response:
    """Debit note PDF (confirmed or cancelled; cancelled is watermarked)."""
    try:
        note = get_note(db, note_id)
    except DebitNoteError as e:
        raise _http(e) from e
    if note.status == "draft":
        raise HTTPException(409, "Confirm the debit note first")
    try:
        body = pdf_svc.render_debit_note_pdf(db, note)
    except PdfEngineUnavailable as e:
        raise HTTPException(503, "PDF engine is not available on this server") from e
    name = pdf_svc.filename(note)
    return Response(
        body,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.post("/{note_id}/confirm", response_model=DebitNoteOut, responses=_ERRORS)
def confirm(
    note_id: uuid.UUID,
    user: Annotated[User, Depends(require("debit_notes.create"))],
    db: Db,
) -> DebitNoteOut:
    """Take the next DN number, send the goods out at the bill's unit cost
    (refused when that would take reserved or missing stock: 409), mark the
    picked serials returned, post the journal and apply the amount to the
    bill up to its due (the rest is the vendor's advance)."""
    try:
        note = confirm_note(db, user, note_id)
    except DebitNoteError as e:
        raise _http(e) from e
    except (InsufficientStock, ReservedStockConflict) as e:
        raise HTTPException(409, str(e)) from e
    except IntegrityError as e:
        raise HTTPException(409, "Could not confirm; please retry") from e
    return note_out(db, note)


@router.post("/{note_id}/cancel", response_model=DebitNoteOut, responses=_ERRORS)
def cancel(
    note_id: uuid.UUID,
    body: DebitNoteCancelIn,
    user: Annotated[User, Depends(require("debit_notes.delete"))],
    db: Db,
) -> DebitNoteOut:
    """Reverse the amount (refused while its advance is used on another
    bill or the opening balance), the stock, the serials and the journal
    (dated today)."""
    try:
        note = cancel_note(db, user, note_id, body.reason)
    except DebitNoteError as e:
        raise _http(e) from e
    except (CancelBlocked, ReservedStockConflict, InsufficientStock) as e:
        raise HTTPException(409, str(e)) from e
    return note_out(db, note)


@bill_router.get(
    "/{bill_id}/returnable",
    response_model=BillReturnable,
    responses={404: {"description": "Bill not found"}},
)
def get_returnable(
    bill_id: uuid.UUID,
    _: Annotated[User, Depends(require("debit_notes.view"))],
    db: Db,
) -> BillReturnable:
    """What each bill line can still send back on a debit note."""
    try:
        return returnable(db, bill_id)
    except DebitNoteError as e:
        raise _http(e) from e
