import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.masters.models import Brand
from app.masters.schemas import (
    BrandCreate,
    BrandOut,
    BrandPage,
    BrandUpdate,
)
from app.masters.service import (
    MastersError,
    brand_product_count,
    create_brand,
    delete_or_deactivate_brand,
    list_brands,
    update_brand,
)
from app.rbac.deps import require, require_any

router = APIRouter(prefix="/api/crm/brands", tags=["brands"])

_ERRORS = {
    409: {"description": "A brand with this name already exists"},
    422: {"description": "Invalid input; field errors carry loc ['body', field]"},
}


def _http(e: MastersError) -> HTTPException:
    if e.field is not None:
        detail = [{"type": "value_error", "loc": ["body", e.field], "msg": str(e)}]
        return HTTPException(e.status_code, detail)
    return HTTPException(e.status_code, str(e))


def _get(db: Session, brand_id: uuid.UUID) -> Brand:
    b = db.get(Brand, brand_id)
    if b is None:
        raise HTTPException(404, "Brand not found")
    return b


def _out(db: Session, b: Brand) -> BrandOut:
    out = BrandOut.model_validate(b)
    out.product_count = brand_product_count(db, b.id)
    return out


@router.get("", response_model=BrandPage)
def get_brands(
    _: Annotated[User, Depends(require_any("brands.view", "products.edit"))],
    db: Annotated[Session, Depends(get_db)],
    q: Annotated[str | None, Query(max_length=200)] = None,
    status: Annotated[Literal["active", "inactive", "all"], Query()] = "active",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> BrandPage:
    """Brands by name; `total` counts every match."""
    rows, total = list_brands(db, q=q, status=status, limit=limit, offset=offset)
    return BrandPage(items=[_out(db, r) for r in rows], total=total)


@router.get("/{brand_id}", response_model=BrandOut)
def get_brand(
    brand_id: uuid.UUID,
    _: Annotated[User, Depends(require_any("brands.view", "products.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> BrandOut:
    return _out(db, _get(db, brand_id))


@router.post("", response_model=BrandOut, status_code=201, responses=_ERRORS)
def post_brand(
    body: BrandCreate,
    user: Annotated[User, Depends(require("brands.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> BrandOut:
    try:
        b = create_brand(db, user, body)
        db.commit()
    except MastersError as e:
        db.rollback()
        raise _http(e) from e
    return _out(db, b)


@router.patch("/{brand_id}", response_model=BrandOut, responses=_ERRORS)
def patch_brand(
    brand_id: uuid.UUID,
    body: BrandUpdate,
    user: Annotated[User, Depends(require("brands.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> BrandOut:
    b = _get(db, brand_id)
    try:
        update_brand(db, b, body, user)
        db.commit()
    except MastersError as e:
        db.rollback()
        raise _http(e) from e
    return _out(db, b)


@router.delete("/{brand_id}")
def delete_brand(
    brand_id: uuid.UUID,
    user: Annotated[User, Depends(require("brands.delete"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, str]:
    b = _get(db, brand_id)
    result = delete_or_deactivate_brand(db, b, user)
    db.commit()
    return {"result": result}
