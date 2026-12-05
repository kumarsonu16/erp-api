import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.inventory.service import ReservedStockConflict
from app.opening_stock.schemas import CancelIn, EntryIn, EntryOut, EntryPage
from app.opening_stock.service import (
    OpeningError,
    cancel_entry,
    confirm_entry,
    create_entry,
    delete_draft,
    entry_out,
    get_entry,
    list_entries,
    update_draft,
)
from app.purchases.service import CancelBlocked
from app.rbac.deps import require

router = APIRouter(prefix="/api/crm/opening-stock", tags=["opening-stock"])

_ERRORS = {
    404: {"description": "Opening stock entry not found"},
    409: {"description": "Wrong status, or stock/serials block the change"},
    422: {"description": "Invalid lines"},
}


def _http(e: OpeningError) -> HTTPException:
    if e.loc is not None:
        detail = [{"type": "value_error", "loc": e.loc, "msg": str(e)}]
        return HTTPException(e.status_code, detail)
    return HTTPException(e.status_code, str(e))


def _get(db: Session, entry_id: uuid.UUID):
    try:
        return get_entry(db, entry_id)
    except OpeningError as e:
        raise _http(e) from e


@router.get("", response_model=EntryPage)
def get_entries(
    _: Annotated[User, Depends(require("inventory.view"))],
    db: Annotated[Session, Depends(get_db)],
    status: Literal["draft", "confirmed", "cancelled"] | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> EntryPage:
    items, total = list_entries(db, status=status, q=q, limit=limit, offset=offset)
    return EntryPage(items=items, total=total)


@router.post("", response_model=EntryOut, status_code=201, responses=_ERRORS)
def post_entry(
    body: EntryIn,
    user: Annotated[User, Depends(require("inventory.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> EntryOut:
    try:
        entry = create_entry(db, user, body)
        db.commit()
    except OpeningError as e:
        db.rollback()
        raise _http(e) from e
    return entry_out(db, entry)


@router.get("/{entry_id}", response_model=EntryOut, responses={404: _ERRORS[404]})
def get_one(
    entry_id: uuid.UUID,
    _: Annotated[User, Depends(require("inventory.view"))],
    db: Annotated[Session, Depends(get_db)],
) -> EntryOut:
    return entry_out(db, _get(db, entry_id))


@router.put("/{entry_id}", response_model=EntryOut, responses=_ERRORS)
def put_entry(
    entry_id: uuid.UUID,
    body: EntryIn,
    user: Annotated[User, Depends(require("inventory.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> EntryOut:
    """Replace the date, notes and all lines of a draft."""
    entry = _get(db, entry_id)
    try:
        update_draft(db, user, entry, body)
        db.commit()
    except OpeningError as e:
        db.rollback()
        raise _http(e) from e
    return entry_out(db, entry)


@router.delete(
    "/{entry_id}",
    status_code=204,
    response_class=Response,
    responses={404: _ERRORS[404], 409: _ERRORS[409]},
)
def delete_entry(
    entry_id: uuid.UUID,
    user: Annotated[User, Depends(require("inventory.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    try:
        delete_draft(db, user, entry_id)
        db.commit()
    except OpeningError as e:
        db.rollback()
        raise _http(e) from e
    return Response(status_code=204)


@router.post("/{entry_id}/confirm", response_model=EntryOut, responses=_ERRORS)
def confirm(
    entry_id: uuid.UUID,
    user: Annotated[User, Depends(require("inventory.approve"))],
    db: Annotated[Session, Depends(get_db)],
) -> EntryOut:
    """Number the entry and post its stock as opening_stock movements."""
    try:
        entry = confirm_entry(db, user, entry_id)
    except OpeningError as e:
        raise _http(e) from e
    except IntegrityError as e:
        raise HTTPException(409, "Could not confirm; please retry") from e
    return entry_out(db, entry)


@router.post("/{entry_id}/cancel", response_model=EntryOut, responses=_ERRORS)
def cancel(
    entry_id: uuid.UUID,
    user: Annotated[User, Depends(require("inventory.delete"))],
    db: Annotated[Session, Depends(get_db)],
    body: Annotated[CancelIn | None, Body()] = None,
) -> EntryOut:
    """Reverse the entry's stock and remove its serial numbers."""
    try:
        entry = cancel_entry(db, user, entry_id, body.reason if body else None)
    except OpeningError as e:
        raise _http(e) from e
    except (CancelBlocked, ReservedStockConflict) as e:
        raise HTTPException(409, str(e)) from e
    return entry_out(db, entry)
