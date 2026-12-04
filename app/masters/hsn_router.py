import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.masters import hsn as svc
from app.masters.http import get_or_404, http_error
from app.masters.models import HsnCode, HsnRate
from app.masters.schemas import (
    HsnCreate,
    HsnDetail,
    HsnOut,
    HsnPage,
    HsnRateCreate,
    HsnRateOut,
    HsnRateUpdate,
    HsnUpdate,
)
from app.masters.service import MastersError
from app.rbac.deps import require, require_any

router = APIRouter(prefix="/api/crm/hsn", tags=["hsn"])

_ERRORS = {
    409: {"description": "This HSN/SAC code already exists"},
    422: {"description": "Invalid input; field errors carry loc ['body', field]"},
}
_RATE_ERRORS = {
    404: {"description": "HSN code or rate not found"},
    422: {"description": "Invalid rate, or the period overlaps an existing rate"},
}
_VIEW = require_any("hsn.view", "products.edit")


def _get(db: Session, hsn_id: uuid.UUID) -> HsnCode:
    return get_or_404(db, HsnCode, hsn_id, "HSN code")


def _out(db: Session, c: HsnCode) -> HsnOut:
    out = HsnOut.model_validate(c)
    out.current_rate = svc.current_rate(db, c.id)
    return out


def _detail(db: Session, c: HsnCode) -> HsnDetail:
    d = HsnDetail.model_validate(c)
    d.current_rate = svc.current_rate(db, c.id)
    d.rates = [HsnRateOut.model_validate(r) for r in svc.list_rates(db, c.id)]
    return d


def _rate_of(db: Session, hsn_id: uuid.UUID, rate_id: uuid.UUID) -> HsnRate:
    r = db.get(HsnRate, rate_id)
    if r is None or r.hsn_code_id != hsn_id:
        raise HTTPException(404, "Rate not found")
    return r


@router.get("", response_model=HsnPage)
def get_codes(
    _: Annotated[User, Depends(_VIEW)],
    db: Annotated[Session, Depends(get_db)],
    q: Annotated[str | None, Query(max_length=200)] = None,
    kind: Annotated[Literal["hsn", "sac"] | None, Query()] = None,
    status: Annotated[Literal["active", "inactive", "all"], Query()] = "active",
    needs_review: Annotated[bool | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> HsnPage:
    """Codes by number; `q` matches a code prefix or the description."""
    rows, total = svc.list_codes(
        db,
        q=q,
        kind=kind,
        status=status,
        needs_review=needs_review,
        limit=limit,
        offset=offset,
    )
    return HsnPage(items=[_out(db, r) for r in rows], total=total)


@router.get("/{hsn_id}", response_model=HsnDetail)
def get_code(
    hsn_id: uuid.UUID,
    _: Annotated[User, Depends(_VIEW)],
    db: Annotated[Session, Depends(get_db)],
) -> HsnDetail:
    return _detail(db, _get(db, hsn_id))


@router.post("", response_model=HsnDetail, status_code=201, responses=_ERRORS)
def post_code(
    body: HsnCreate,
    user: Annotated[User, Depends(require("hsn.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> HsnDetail:
    try:
        c = svc.create_code(db, user, body)
        db.commit()
    except MastersError as e:
        db.rollback()
        raise http_error(e) from e
    return _detail(db, c)


@router.patch("/{hsn_id}", response_model=HsnDetail, responses=_ERRORS)
def patch_code(
    hsn_id: uuid.UUID,
    body: HsnUpdate,
    user: Annotated[User, Depends(require("hsn.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> HsnDetail:
    c = _get(db, hsn_id)
    try:
        svc.update_code(db, c, body, user)
        db.commit()
    except MastersError as e:
        db.rollback()
        raise http_error(e) from e
    return _detail(db, c)


@router.delete("/{hsn_id}")
def delete_code(
    hsn_id: uuid.UUID,
    user: Annotated[User, Depends(require("hsn.delete"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, str]:
    c = _get(db, hsn_id)
    result = svc.delete_or_deactivate_code(db, c, user)
    db.commit()
    return {"result": result}


@router.post(
    "/{hsn_id}/rates",
    response_model=HsnRateOut,
    status_code=201,
    responses=_RATE_ERRORS,
)
def post_rate(
    hsn_id: uuid.UUID,
    body: HsnRateCreate,
    user: Annotated[User, Depends(require("hsn.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> HsnRateOut:
    c = _get(db, hsn_id)
    try:
        r = svc.add_rate(
            db, user, c, body.gst_rate, body.effective_from, body.effective_to
        )
        db.commit()
    except MastersError as e:
        db.rollback()
        raise http_error(e) from e
    return HsnRateOut.model_validate(r)


@router.patch(
    "/{hsn_id}/rates/{rate_id}", response_model=HsnRateOut, responses=_RATE_ERRORS
)
def patch_rate(
    hsn_id: uuid.UUID,
    rate_id: uuid.UUID,
    body: HsnRateUpdate,
    user: Annotated[User, Depends(require("hsn.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> HsnRateOut:
    c = _get(db, hsn_id)
    r = _rate_of(db, hsn_id, rate_id)
    try:
        svc.update_rate(db, user, c, r, body)
        db.commit()
    except MastersError as e:
        db.rollback()
        raise http_error(e) from e
    return HsnRateOut.model_validate(r)


@router.delete("/{hsn_id}/rates/{rate_id}", status_code=204, responses=_RATE_ERRORS)
def delete_rate(
    hsn_id: uuid.UUID,
    rate_id: uuid.UUID,
    user: Annotated[User, Depends(require("hsn.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    _get(db, hsn_id)
    r = _rate_of(db, hsn_id, rate_id)
    svc.delete_rate(db, user, r)
    db.commit()
    return Response(status_code=204)
