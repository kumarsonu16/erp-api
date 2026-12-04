import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.rbac.deps import require
from app.serials.schemas import (
    SerialBatchIn,
    SerialOut,
    SerialPage,
    SerialUpdate,
    SourceLineOut,
    SourceType,
    UnitStatus,
)
from app.serials.service import (
    SerialError,
    create_units,
    delete_unit,
    list_units,
    source_lines_with_room,
    unit_out,
    units_out,
    update_unit,
)

router = APIRouter(prefix="/api/crm/serials", tags=["serials"])

RACE_MESSAGE = (
    "Already on file: a serial in this batch was just added by someone else; "
    "reload and try again"
)

_ERRORS = {
    404: {"description": "Serial or source line not found"},
    409: {"description": "Duplicate serial/IMEI, or the unit's status forbids it"},
    422: {"description": "Invalid input, source not confirmed, or no room"},
}


def _http(e: SerialError) -> HTTPException:
    if e.field is not None:
        detail = [{"type": "value_error", "loc": ["body", e.field], "msg": str(e)}]
        return HTTPException(e.status_code, detail)
    return HTTPException(e.status_code, str(e))


@router.get("", response_model=SerialPage)
def get_serials(
    _: Annotated[User, Depends(require("inventory.view"))],
    db: Annotated[Session, Depends(get_db)],
    q: Annotated[str | None, Query(max_length=100)] = None,
    product_id: uuid.UUID | None = None,
    status: UnitStatus | None = None,
    source_type: SourceType | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> SerialPage:
    """Serial lookup. `q` matches serial or IMEI by prefix (case-insensitive)."""
    items, total = list_units(
        db,
        q=q,
        product_id=product_id,
        status=status,
        source_type=source_type,
        limit=limit,
        offset=offset,
    )
    return SerialPage(items=items, total=total)


@router.get("/source-lines", response_model=list[SourceLineOut])
def get_source_lines(
    product_id: uuid.UUID,
    _: Annotated[User, Depends(require("inventory.view"))],
    db: Annotated[Session, Depends(get_db)],
) -> list[SourceLineOut]:
    """A serialized product's confirmed purchase / opening stock lines that
    still take serials (entered < qty); empty for quantity-tracked products."""
    return source_lines_with_room(db, product_id)


@router.post(
    "/batch", response_model=list[SerialOut], status_code=201, responses=_ERRORS
)
def post_serial_batch(
    body: SerialBatchIn,
    user: Annotated[User, Depends(require("inventory.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> list[SerialOut]:
    """Add serials to one source line, all or nothing. Blank serials are skipped."""
    try:
        rows = create_units(db, user, body.source, body.units)
        ids = [r.id for r in rows]
        db.commit()
    except SerialError as e:
        db.rollback()
        raise _http(e) from e
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(409, RACE_MESSAGE) from e
    return units_out(db, ids)


def _get_out(db: Session, unit_id: uuid.UUID) -> SerialOut:
    try:
        return unit_out(db, unit_id)
    except SerialError as e:
        raise _http(e) from e


@router.get("/{unit_id}", response_model=SerialOut, responses={404: _ERRORS[404]})
def get_serial(
    unit_id: uuid.UUID,
    _: Annotated[User, Depends(require("inventory.view"))],
    db: Annotated[Session, Depends(get_db)],
) -> SerialOut:
    return _get_out(db, unit_id)


@router.patch("/{unit_id}", response_model=SerialOut, responses=_ERRORS)
def patch_serial(
    unit_id: uuid.UUID,
    body: SerialUpdate,
    user: Annotated[User, Depends(require("inventory.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> SerialOut:
    """Edit serial, IMEI, warranty or notes; status only in_stock <-> defective."""
    try:
        update_unit(db, user, unit_id, body)
        db.commit()
    except SerialError as e:
        db.rollback()
        raise _http(e) from e
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(409, RACE_MESSAGE) from e
    return _get_out(db, unit_id)


@router.delete(
    "/{unit_id}",
    status_code=204,
    response_class=Response,
    responses={404: _ERRORS[404], 409: _ERRORS[409]},
)
def delete_serial(
    unit_id: uuid.UUID,
    user: Annotated[User, Depends(require("inventory.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    """Hard delete an in-stock/defective unit not sold to a customer."""
    try:
        delete_unit(db, user, unit_id)
        db.commit()
    except SerialError as e:
        db.rollback()
        raise _http(e) from e
    return Response(status_code=204)
