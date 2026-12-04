import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.masters.http import get_or_404, http_error
from app.masters.models import Category
from app.masters.schemas import (
    CategoryCreate,
    CategoryNode,
    CategoryOut,
    CategoryUpdate,
)
from app.masters.service import (
    MastersError,
    category_tree,
    create_category,
    delete_or_deactivate_category,
    update_category,
)
from app.rbac.deps import require, require_any

router = APIRouter(prefix="/api/crm/categories", tags=["categories"])

_ERRORS = {
    409: {"description": "Duplicate name under the same parent"},
    422: {"description": "Invalid input; field errors carry loc ['body', field]"},
}


def _get(db: Session, category_id: uuid.UUID) -> Category:
    return get_or_404(db, Category, category_id, "Category")


@router.get("", response_model=list[CategoryNode])
def get_categories(
    _: Annotated[User, Depends(require_any("categories.view", "products.edit"))],
    db: Annotated[Session, Depends(get_db)],
    status: Annotated[Literal["active", "inactive", "all"], Query()] = "active",
) -> list[CategoryNode]:
    """The two-level category tree, each node with its `product_count`."""
    return category_tree(db, status=status)


@router.post("", response_model=CategoryOut, status_code=201, responses=_ERRORS)
def post_category(
    body: CategoryCreate,
    user: Annotated[User, Depends(require("categories.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> Category:
    try:
        c = create_category(db, user, body.name, body.parent_id)
        db.commit()
    except MastersError as e:
        db.rollback()
        raise http_error(e) from e
    return c


@router.patch("/{category_id}", response_model=CategoryOut, responses=_ERRORS)
def patch_category(
    category_id: uuid.UUID,
    body: CategoryUpdate,
    user: Annotated[User, Depends(require("categories.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> Category:
    c = _get(db, category_id)
    try:
        update_category(db, c, body, user)
        db.commit()
    except MastersError as e:
        db.rollback()
        raise http_error(e) from e
    return c


@router.delete(
    "/{category_id}",
    responses={409: {"description": "Delete or move its subcategories first"}},
)
def delete_category(
    category_id: uuid.UUID,
    user: Annotated[User, Depends(require("categories.delete"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, str]:
    c = _get(db, category_id)
    try:
        result = delete_or_deactivate_category(db, c, user)
        db.commit()
    except MastersError as e:
        db.rollback()
        raise http_error(e) from e
    return {"result": result}
