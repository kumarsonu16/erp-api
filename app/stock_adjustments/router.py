import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.inventory.service import InsufficientStock, ReservedStockConflict
from app.purchases.service import CancelBlocked
from app.rbac.deps import require
from app.serials.router import RACE_MESSAGE
from app.serials.router import _http as _serial_http
from app.serials.schemas import SerialOut
from app.serials.service import SerialError, units_out
from app.stock_adjustments.models import REASONS
from app.stock_adjustments.schemas import (
    AdjStatus,
    AdjustmentIn,
    AdjustmentOut,
    AdjustmentPage,
    CancelIn,
    ConfirmIn,
    Reason,
    SerialsIn,
)
from app.stock_adjustments.service import (
    AdjustmentError,
    add_serials,
    adjustment_out,
    cancel_adjustment,
    confirm_adjustment,
    create_adjustment,
    delete_draft,
    get_adjustment,
    list_adjustments,
    update_draft,
)

assert set(REASONS) == set(Reason.__args__)  # type: ignore[attr-defined]

router = APIRouter(prefix="/api/crm/stock-adjustments", tags=["stock-adjustments"])

_ERRORS = {
    404: {"description": "Stock adjustment not found"},
    409: {"description": "Wrong status, or stock/serials block the change"},
    422: {"description": "Invalid lines or serial picks"},
}


def _http(e: AdjustmentError) -> HTTPException:
    if e.loc is not None:
        detail = [{"type": "value_error", "loc": e.loc, "msg": str(e)}]
        return HTTPException(e.status_code, detail)
    return HTTPException(e.status_code, str(e))


def _get(db: Session, adj_id: uuid.UUID):
    try:
        return get_adjustment(db, adj_id)
    except AdjustmentError as e:
        raise _http(e) from e


@router.get("", response_model=AdjustmentPage)
def get_adjustments(
    _: Annotated[User, Depends(require("stock_adjustments.view"))],
    db: Annotated[Session, Depends(get_db)],
    status: AdjStatus | None = None,
    reason: Reason | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AdjustmentPage:
    items, total = list_adjustments(
        db,
        status=status,
        reason=reason,
        date_from=date_from,
        date_to=date_to,
        q=q,
        limit=limit,
        offset=offset,
    )
    return AdjustmentPage(items=items, total=total)


@router.post("", response_model=AdjustmentOut, status_code=201, responses=_ERRORS)
def post_adjustment(
    body: AdjustmentIn,
    user: Annotated[User, Depends(require("stock_adjustments.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> AdjustmentOut:
    try:
        adj = create_adjustment(db, user, body)
        db.commit()
    except AdjustmentError as e:
        db.rollback()
        raise _http(e) from e
    return adjustment_out(db, adj)


@router.get("/{adj_id}", response_model=AdjustmentOut, responses={404: _ERRORS[404]})
def get_one(
    adj_id: uuid.UUID,
    _: Annotated[User, Depends(require("stock_adjustments.view"))],
    db: Annotated[Session, Depends(get_db)],
) -> AdjustmentOut:
    return adjustment_out(db, _get(db, adj_id))


@router.put("/{adj_id}", response_model=AdjustmentOut, responses=_ERRORS)
def put_adjustment(
    adj_id: uuid.UUID,
    body: AdjustmentIn,
    user: Annotated[User, Depends(require("stock_adjustments.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> AdjustmentOut:
    """Replace the date, reason, notes and all lines of a draft."""
    adj = _get(db, adj_id)
    try:
        update_draft(db, user, adj, body)
        db.commit()
    except AdjustmentError as e:
        db.rollback()
        raise _http(e) from e
    return adjustment_out(db, adj)


@router.delete(
    "/{adj_id}",
    status_code=204,
    response_class=Response,
    responses={404: _ERRORS[404], 409: _ERRORS[409]},
)
def delete_adjustment(
    adj_id: uuid.UUID,
    user: Annotated[User, Depends(require("stock_adjustments.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    try:
        delete_draft(db, user, adj_id)
        db.commit()
    except AdjustmentError as e:
        db.rollback()
        raise _http(e) from e
    return Response(status_code=204)


@router.post("/{adj_id}/confirm", response_model=AdjustmentOut, responses=_ERRORS)
def confirm(
    adj_id: uuid.UUID,
    user: Annotated[User, Depends(require("stock_adjustments.create"))],
    db: Annotated[Session, Depends(get_db)],
    body: Annotated[ConfirmIn | None, Body()] = None,
) -> AdjustmentOut:
    """Number the adjustment and move its stock as manual_adjustment movements.
    `serials` picks the units leaving for out lines of serial-tracked products."""
    try:
        adj = confirm_adjustment(db, user, adj_id, body.serials if body else None)
    except AdjustmentError as e:
        raise _http(e) from e
    except (InsufficientStock, ReservedStockConflict) as e:
        raise HTTPException(409, str(e)) from e
    except IntegrityError as e:
        raise HTTPException(409, "Could not confirm; please retry") from e
    return adjustment_out(db, adj)


@router.post("/{adj_id}/cancel", response_model=AdjustmentOut, responses=_ERRORS)
def cancel(
    adj_id: uuid.UUID,
    user: Annotated[User, Depends(require("stock_adjustments.delete"))],
    db: Annotated[Session, Depends(get_db)],
    body: Annotated[CancelIn | None, Body()] = None,
) -> AdjustmentOut:
    """Reverse the stock moves and the journal; serials return to stock."""
    try:
        adj = cancel_adjustment(db, user, adj_id, body.reason if body else None)
    except AdjustmentError as e:
        raise _http(e) from e
    except (CancelBlocked, ReservedStockConflict, InsufficientStock) as e:
        raise HTTPException(409, str(e)) from e
    return adjustment_out(db, adj)


@router.post(
    "/{adj_id}/lines/{line_id}/serials",
    response_model=list[SerialOut],
    status_code=201,
    responses=_ERRORS,
)
def post_line_serials(
    adj_id: uuid.UUID,
    line_id: uuid.UUID,
    body: SerialsIn,
    user: Annotated[User, Depends(require("stock_adjustments.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> list[SerialOut]:
    """Add serials to a confirmed in line, all or nothing. Blank serials are
    skipped."""
    try:
        rows = add_serials(db, user, adj_id, line_id, body.units)
        ids = [r.id for r in rows]
        db.commit()
    except AdjustmentError as e:
        db.rollback()
        raise _http(e) from e
    except SerialError as e:
        db.rollback()
        raise _serial_http(e) from e
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(409, RACE_MESSAGE) from e
    return units_out(db, ids)
