import uuid
from typing import Literal

from sqlalchemy import func, or_, select, union_all
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.inventory.models import Product
from app.masters.models import Brand, Category, HsnCode
from app.masters.schemas import (
    BrandCreate,
    BrandUpdate,
    CategoryNode,
    CategoryUpdate,
)
from app.purchases.models import PurchaseInvoiceLine

Status = Literal["active", "inactive", "all"]


class MastersError(Exception):
    """`field` set -> a 422 tied to that body field; else a plain message."""

    def __init__(self, message: str, status_code: int, field: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.field = field


# --- usage checks -----------------------------------------------------------
# A brand/category/HSN code is "in use" when a product (or, for HSN, a purchase
# invoice line) references it; delete-vs-deactivate and the CRM counts use these.


def _exists(db: Session, q) -> bool:
    return db.scalar(select(q.exists())) is True


def brand_in_use(db: Session, brand_id: uuid.UUID) -> bool:
    return _exists(db, select(Product.id).where(Product.brand_id == brand_id))


def category_in_use(db: Session, category_id: uuid.UUID) -> bool:
    return _exists(
        db,
        select(Product.id).where(
            or_(
                Product.category_id == category_id,
                Product.subcategory_id == category_id,
            )
        ),
    )


def hsn_in_use(db: Session, hsn_code_id: uuid.UUID) -> bool:
    return _exists(
        db, select(Product.id).where(Product.hsn_code_id == hsn_code_id)
    ) or _exists(
        db,
        select(PurchaseInvoiceLine.id).where(
            PurchaseInvoiceLine.hsn_code_id == hsn_code_id
        ),
    )


def brand_product_counts(
    db: Session, brand_ids: list[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """Products per brand, in one grouped query."""
    if not brand_ids:
        return {}
    rows = db.execute(
        select(Product.brand_id, func.count())
        .where(Product.brand_id.in_(brand_ids))
        .group_by(Product.brand_id)
    ).all()
    return {bid: int(n) for bid, n in rows}


def brand_product_count(db: Session, brand_id: uuid.UUID) -> int:
    return brand_product_counts(db, [brand_id]).get(brand_id, 0)


def category_product_counts(
    db: Session, category_ids: list[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """Distinct products per category, counting both `category_id` and
    `subcategory_id` references, in one grouped query."""
    if not category_ids:
        return {}
    refs = union_all(
        select(Product.category_id.label("cid"), Product.id.label("pid")),
        select(Product.subcategory_id.label("cid"), Product.id.label("pid")),
    ).subquery()
    rows = db.execute(
        select(refs.c.cid, func.count(func.distinct(refs.c.pid)))
        .where(refs.c.cid.in_(category_ids))
        .group_by(refs.c.cid)
    ).all()
    return {cid: int(n) for cid, n in rows}


def category_product_count(db: Session, category_id: uuid.UUID) -> int:
    return category_product_counts(db, [category_id]).get(category_id, 0)


# --- shared -----------------------------------------------------------------


def _escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _delete_or_deactivate(
    db: Session,
    row: Brand | Category | HsnCode,
    actor: User,
    *,
    prefix: str,
    in_use: bool,
    snap: dict,
) -> Literal["deleted", "deactivated"]:
    if not in_use:
        rid = row.id
        try:
            with db.begin_nested():
                db.delete(row)
                db.flush()
        except IntegrityError:
            # A reference landed after the usage check: deactivate instead.
            db.refresh(row)
        else:
            record(
                db,
                actor=actor,
                action=f"{prefix}.deleted",
                entity_type=prefix,
                entity_id=rid,
                before=snap,
            )
            return "deleted"
    before_status = row.status
    row.status = "inactive"
    db.flush()
    record(
        db,
        actor=actor,
        action=f"{prefix}.deactivated",
        entity_type=prefix,
        entity_id=row.id,
        before={"status": before_status},
        after={"status": "inactive"},
    )
    return "deactivated"


# --- brands -----------------------------------------------------------------


def _brand_clash() -> MastersError:
    return MastersError("A brand with this name already exists", 409)


def _brand_name_taken(db: Session, name: str, exclude_id=None) -> bool:
    q = select(Brand.id).where(func.lower(Brand.name) == name.lower())
    if exclude_id is not None:
        q = q.where(Brand.id != exclude_id)
    return db.scalar(q) is not None


def create_brand(db: Session, actor: User, data: BrandCreate) -> Brand:
    if _brand_name_taken(db, data.name):
        raise _brand_clash()
    brand = Brand(name=data.name, status="active")
    try:
        with db.begin_nested():
            db.add(brand)
            db.flush()
    except IntegrityError as e:
        raise _brand_clash() from e
    record(
        db,
        actor=actor,
        action="brand.created",
        entity_type="brand",
        entity_id=brand.id,
        after={"name": brand.name},
    )
    return brand


def update_brand(db: Session, brand: Brand, upd: BrandUpdate, actor: User) -> Brand:
    fields = upd.model_dump(exclude_unset=True, exclude_none=True)
    changes = {k: v for k, v in fields.items() if getattr(brand, k) != v}
    if not changes:
        return brand
    if "name" in changes and _brand_name_taken(db, changes["name"], brand.id):
        raise _brand_clash()
    before = {k: getattr(brand, k) for k in changes}
    try:
        with db.begin_nested():
            for k, v in changes.items():
                setattr(brand, k, v)
            db.flush()
    except IntegrityError as e:
        raise _brand_clash() from e
    record(
        db,
        actor=actor,
        action="brand.updated",
        entity_type="brand",
        entity_id=brand.id,
        before=before,
        after=changes,
    )
    return brand


def delete_or_deactivate_brand(
    db: Session, brand: Brand, actor: User
) -> Literal["deleted", "deactivated"]:
    """Hard-delete an unused brand, else mark it inactive. Flushes only."""
    return _delete_or_deactivate(
        db,
        brand,
        actor,
        prefix="brand",
        in_use=brand_in_use(db, brand.id),
        snap={"name": brand.name, "status": brand.status},
    )


def list_brands(
    db: Session, *, q: str | None, status: Status, limit: int, offset: int
) -> tuple[list[Brand], int]:
    base = select(Brand)
    if status != "all":
        base = base.where(Brand.status == status)
    term = (q or "").strip()
    if term:
        base = base.where(Brand.name.ilike(f"%{_escape(term)}%", escape="\\"))
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    rows = db.scalars(
        base.order_by(func.lower(Brand.name), Brand.id).limit(limit).offset(offset)
    ).all()
    return list(rows), int(total or 0)


# --- categories -------------------------------------------------------------


def _cat_clash() -> MastersError:
    return MastersError(
        "A category with this name already exists under the same parent", 409
    )


def _cat_name_taken(
    db: Session, name: str, parent_id: uuid.UUID | None, exclude_id=None
) -> bool:
    q = select(Category.id).where(func.lower(Category.name) == name.lower())
    q = q.where(
        Category.parent_id.is_(None)
        if parent_id is None
        else Category.parent_id == parent_id
    )
    if exclude_id is not None:
        q = q.where(Category.id != exclude_id)
    return db.scalar(q) is not None


def _check_parent(db: Session, parent_id: uuid.UUID, self_row: Category | None) -> None:
    parent = db.get(Category, parent_id)
    if parent is None:
        raise MastersError("Parent category not found", 422, "parent_id")
    if self_row is not None and parent.id == self_row.id:
        raise MastersError("A category cannot be its own parent", 422, "parent_id")
    if parent.parent_id is not None:
        raise MastersError(
            "Only two levels are allowed; a subcategory cannot have subcategories",
            422,
            "parent_id",
        )
    if self_row is not None and db.scalar(
        select(Category.id).where(Category.parent_id == self_row.id).limit(1)
    ):
        raise MastersError(
            "A category with subcategories cannot become a subcategory",
            422,
            "parent_id",
        )


def create_category(
    db: Session, actor: User, name: str, parent_id: uuid.UUID | None
) -> Category:
    if parent_id is not None:
        _check_parent(db, parent_id, None)
    if _cat_name_taken(db, name, parent_id):
        raise _cat_clash()
    cat = Category(name=name, parent_id=parent_id, status="active")
    try:
        with db.begin_nested():
            db.add(cat)
            db.flush()
    except IntegrityError as e:
        raise _cat_clash() from e
    record(
        db,
        actor=actor,
        action="category.created",
        entity_type="category",
        entity_id=cat.id,
        after={"name": name, "parent_id": parent_id},
    )
    return cat


def _cascade_product_links(
    db: Session,
    cat: Category,
    old_parent: uuid.UUID | None,
    new_parent: uuid.UUID | None,
    actor: User,
) -> None:
    """Keep product (category, subcategory) pairs consistent after `cat` moved.
    One `product.updated` audit per affected product; flushes only."""
    if old_parent is not None:  # was a subcategory
        q = select(Product).where(Product.subcategory_id == cat.id)
        new = (
            {"category_id": new_parent}
            if new_parent is not None
            else {"category_id": cat.id, "subcategory_id": None}
        )
    elif new_parent is not None:  # leaf top-level category became a subcategory
        q = select(Product).where(Product.category_id == cat.id)
        new = {"category_id": new_parent, "subcategory_id": cat.id}
    else:
        return

    def js(d: dict) -> dict:
        return {k: str(v) if v is not None else None for k, v in d.items()}

    for p in db.scalars(q).all():
        before = {k: getattr(p, k) for k in new}
        after = {k: v for k, v in new.items() if before[k] != v}
        if not after:
            continue
        for k, v in after.items():
            setattr(p, k, v)
        db.flush()
        record(
            db,
            actor=actor,
            action="product.updated",
            entity_type="product",
            entity_id=p.id,
            before=js({k: before[k] for k in after}),
            after=js(after),
        )


def update_category(
    db: Session, cat: Category, upd: CategoryUpdate, actor: User
) -> Category:
    fields = upd.model_dump(exclude_unset=True)
    if fields.get("name") is None:
        fields.pop("name", None)
    if fields.get("status") is None:
        fields.pop("status", None)
    changes = {k: v for k, v in fields.items() if getattr(cat, k) != v}
    if not changes:
        return cat
    if changes.get("parent_id") is not None:
        _check_parent(db, changes["parent_id"], cat)
    new_name = changes.get("name", cat.name)
    new_parent = changes.get("parent_id", cat.parent_id)
    if ("name" in changes or "parent_id" in changes) and _cat_name_taken(
        db, new_name, new_parent, cat.id
    ):
        raise _cat_clash()
    before = {k: getattr(cat, k) for k in changes}
    old_parent = cat.parent_id
    try:
        with db.begin_nested():
            for k, v in changes.items():
                setattr(cat, k, v)
            db.flush()
    except IntegrityError as e:
        raise _cat_clash() from e
    if "parent_id" in changes:
        _cascade_product_links(db, cat, old_parent, changes["parent_id"], actor)
    record(
        db,
        actor=actor,
        action="category.updated",
        entity_type="category",
        entity_id=cat.id,
        before=before,
        after=changes,
    )
    return cat


def delete_or_deactivate_category(
    db: Session, cat: Category, actor: User
) -> Literal["deleted", "deactivated"]:
    """Hard-delete an unused leaf category, else mark it inactive. A category
    with subcategories is refused (409). Flushes only."""
    if db.scalar(select(Category.id).where(Category.parent_id == cat.id).limit(1)):
        raise MastersError("Delete or move its subcategories first", 409)
    return _delete_or_deactivate(
        db,
        cat,
        actor,
        prefix="category",
        in_use=category_in_use(db, cat.id),
        snap={"name": cat.name, "status": cat.status},
    )


def category_tree(db: Session, *, status: Status = "active") -> list[CategoryNode]:
    """Top-level categories (by name) with their subcategories nested.

    A subcategory matching the filter under a parent that does not still shows,
    under its parent as a shell node (with the parent's real status), so e.g.
    inactive subcategories of active categories stay reachable."""
    q = select(Category)
    if status != "all":
        q = q.where(Category.status == status)
    rows = list(db.scalars(q).all())
    have = {c.id for c in rows}
    missing = {c.parent_id for c in rows if c.parent_id and c.parent_id not in have}
    if missing:
        rows += db.scalars(select(Category).where(Category.id.in_(missing))).all()
    rows.sort(key=lambda c: (c.name.lower(), str(c.id)))
    counts = category_product_counts(db, [c.id for c in rows])
    nodes = {
        c.id: CategoryNode(
            id=c.id,
            name=c.name,
            status=c.status,
            product_count=counts.get(c.id, 0),
            children=[],
        )
        for c in rows
    }
    roots: list[CategoryNode] = []
    for c in rows:
        if c.parent_id is None:
            roots.append(nodes[c.id])
        else:
            nodes[c.parent_id].children.append(nodes[c.id])
    return roots
