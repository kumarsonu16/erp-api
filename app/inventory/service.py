import re
import uuid
from decimal import Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.inventory.models import Product, StockBalance, StockMovement, Warehouse
from app.inventory.schemas import ProductCreate, ProductUpdate
from app.masters.models import Brand, Category, HsnCode
from app.opening_stock.models import OpeningStockLine
from app.purchases.models import PurchaseInvoiceLine
from app.serials.models import SerialUnit

_COST_Q = Decimal("0.0001")


def normalise_part_code(s: str | None) -> str | None:
    if s is None:
        return None
    out = re.sub(r"\s+", " ", s.strip()).upper()
    return out or None


def find_product_by_part_code(db: Session, part_code: str | None) -> Product | None:
    code = normalise_part_code(part_code)
    if code is None:
        return None
    return db.scalar(select(Product).where(Product.part_code == code))


def create_product(
    db: Session,
    *,
    actor: User | None,
    name: str,
    part_code: str | None,
    hsn_code_id: uuid.UUID | None,
    unit: str,
    gst_rate: Decimal,
) -> Product:
    product = Product(
        name=name,
        part_code=normalise_part_code(part_code),
        hsn_code_id=hsn_code_id,
        unit=unit,
        gst_rate=gst_rate,
    )
    db.add(product)
    db.flush()
    record(
        db,
        actor=actor,
        action="product.created",
        entity_type="product",
        entity_id=product.id,
        after={
            "name": product.name,
            "part_code": product.part_code,
            "hsn_code_id": product.hsn_code_id,
            "unit": product.unit,
            "gst_rate": str(product.gst_rate),
        },
    )
    return product


def fill_product_hsn(
    db: Session, product: Product, hsn_code_id: uuid.UUID, actor: User | None
) -> None:
    """Set the HSN of a product that has none (invoice confirm). A product that
    already has an HSN, and its gst_rate, are left alone. Flushes only."""
    if product.hsn_code_id is not None:
        return
    product.hsn_code_id = hsn_code_id
    db.flush()
    record(
        db,
        actor=actor,
        action="product.updated",
        entity_type="product",
        entity_id=product.id,
        before={"hsn_code_id": None},
        after={"hsn_code_id": str(hsn_code_id)},
    )


def main_warehouse(db: Session) -> Warehouse:
    return db.scalars(select(Warehouse).where(Warehouse.code == "MAIN")).one()


def receive_stock(
    db: Session,
    *,
    actor: User | None,
    product: Product,
    warehouse: Warehouse,
    qty: Decimal,
    unit_cost: Decimal,
    vendor_id: uuid.UUID | None,
    purchase_invoice_id: uuid.UUID | None,
    movement_type: str = "purchase_receipt",
    opening_stock_entry_id: uuid.UUID | None = None,
    sales_invoice_id: uuid.UUID | None = None,
    stock_adjustment_id: uuid.UUID | None = None,
    credit_note_id: uuid.UUID | None = None,
    debit_note_id: uuid.UUID | None = None,
) -> StockMovement:
    if qty <= 0:
        raise ValueError("Received quantity must be positive")
    if unit_cost < 0:
        raise ValueError("Unit cost cannot be negative")
    bal = db.scalar(
        select(StockBalance)
        .where(
            StockBalance.product_id == product.id,
            StockBalance.warehouse_id == warehouse.id,
        )
        .with_for_update()
    )
    if bal is None:
        bal = StockBalance(
            product_id=product.id,
            warehouse_id=warehouse.id,
            on_hand=Decimal(0),
            reserved=Decimal(0),
            damaged=Decimal(0),
            avg_cost=Decimal(0),
        )
        db.add(bal)
        db.flush()
    new_total = bal.on_hand + qty
    bal.avg_cost = (
        (bal.on_hand * bal.avg_cost + qty * unit_cost) / new_total
    ).quantize(_COST_Q)
    bal.on_hand = new_total
    movement = StockMovement(
        product_id=product.id,
        warehouse_id=warehouse.id,
        type=movement_type,
        qty=qty,
        unit_cost=unit_cost.quantize(_COST_Q),
        vendor_id=vendor_id,
        purchase_invoice_id=purchase_invoice_id,
        opening_stock_entry_id=opening_stock_entry_id,
        sales_invoice_id=sales_invoice_id,
        stock_adjustment_id=stock_adjustment_id,
        credit_note_id=credit_note_id,
        debit_note_id=debit_note_id,
        created_by=actor.id if actor else None,
    )
    db.add(movement)
    db.flush()
    return movement


class InsufficientStock(Exception):
    """Removing the quantity would take on_hand below zero."""

    def __init__(self, product_name: str) -> None:
        super().__init__(f"Insufficient stock for {product_name}")
        self.product_name = product_name


def fmt_qty(q: Decimal) -> str:
    """Quantity without trailing zeros: 5.000 -> "5", 2.500 -> "2.5"."""
    if q == q.to_integral_value():
        return str(q.quantize(Decimal(1)))
    return format(q.normalize(), "f")


class ReservedStockConflict(Exception):
    """Removing the quantity would eat into stock reserved for sales orders.

    Distinct from InsufficientStock (not a subclass) so callers can map it to
    its own message."""

    def __init__(self, product_name: str, reserved: Decimal) -> None:
        super().__init__(
            f"{fmt_qty(reserved)} units of {product_name} are reserved for "
            "sales orders — release them first"
        )
        self.product_name = product_name
        self.reserved = reserved


def remove_stock(
    db: Session,
    *,
    actor: User | None,
    product: Product,
    warehouse: Warehouse,
    qty: Decimal,
    unit_cost: Decimal,
    vendor_id: uuid.UUID | None,
    purchase_invoice_id: uuid.UUID | None,
    movement_type: str = "purchase_return",
    opening_stock_entry_id: uuid.UUID | None = None,
    sales_invoice_id: uuid.UUID | None = None,
    stock_adjustment_id: uuid.UUID | None = None,
    credit_note_id: uuid.UUID | None = None,
    debit_note_id: uuid.UUID | None = None,
) -> StockMovement:
    """Take `qty` (> 0) out at `unit_cost`; writes a movement of `-qty`.

    The balance is locked FOR UPDATE; the weighted average is reversed
    (`(on_hand·avg − qty·cost)/(on_hand − qty)`, quantised like receive_stock)
    and is 0 once nothing is left. Raises InsufficientStock if on_hand < qty,
    and ReservedStockConflict if what remains would be below what's reserved.
    """
    if qty <= 0:
        raise ValueError("Removed quantity must be positive")
    if unit_cost < 0:
        raise ValueError("Unit cost cannot be negative")
    bal = db.scalar(
        select(StockBalance)
        .where(
            StockBalance.product_id == product.id,
            StockBalance.warehouse_id == warehouse.id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if bal is None or bal.on_hand < qty:
        raise InsufficientStock(product.name)
    # damaged stock can't cover reservations: keep available >= 0
    if bal.on_hand - qty - bal.damaged < bal.reserved:
        raise ReservedStockConflict(product.name, bal.reserved)
    cost = unit_cost.quantize(_COST_Q)
    new_total = bal.on_hand - qty
    if new_total == 0:
        bal.avg_cost = Decimal(0)
    else:
        # Clamped at 0: after sales at average cost, removing a unit that cost
        # more than the remaining average would otherwise go negative.
        bal.avg_cost = max(
            ((bal.on_hand * bal.avg_cost - qty * cost) / new_total).quantize(_COST_Q),
            Decimal(0),
        )
    bal.on_hand = new_total
    movement = StockMovement(
        product_id=product.id,
        warehouse_id=warehouse.id,
        type=movement_type,
        qty=-qty,
        unit_cost=cost,
        vendor_id=vendor_id,
        purchase_invoice_id=purchase_invoice_id,
        opening_stock_entry_id=opening_stock_entry_id,
        sales_invoice_id=sales_invoice_id,
        stock_adjustment_id=stock_adjustment_id,
        credit_note_id=credit_note_id,
        debit_note_id=debit_note_id,
        created_by=actor.id if actor else None,
    )
    db.add(movement)
    db.flush()
    return movement


_MAX_LEN = {"name": 300, "part_code": 100, "unit": 20}

# Master link field -> (model, label used in messages).
_LINKS: dict[str, tuple[type[Brand] | type[Category] | type[HsnCode], str]] = {
    "brand_id": (Brand, "Brand"),
    "category_id": (Category, "Category"),
    "subcategory_id": (Category, "Subcategory"),
    "hsn_code_id": (HsnCode, "HSN/SAC code"),
}


class ProductError(Exception):
    """`field` set -> a 422 tied to that body field; else a plain message."""

    def __init__(
        self, message: str, status_code: int, field: str | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.field = field


def _check_links(db: Session, product: Product, fields: dict) -> None:
    """Validate master ids in `fields` and keep category/subcategory a pair.

    A new id must exist and be active (resending the current one is allowed even
    if that master has since been deactivated). A subcategory sent without a
    category fills the category from its parent; one sent with a different
    category is a 422. Changing only the category drops a subcategory that does
    not belong to it. Mutates `fields`."""
    for key, (model, label) in _LINKS.items():
        val = fields.get(key)
        if val is None or val == getattr(product, key):
            continue
        row = db.get(model, val)
        if row is None:
            raise ProductError(f"{label} not found", 422, key)
        if row.status != "active":
            raise ProductError(f"{label} is inactive", 422, key)
        if key == "category_id" and row.parent_id is not None:
            raise ProductError(
                "This is a subcategory; choose a top-level category", 422, key
            )
        if key == "subcategory_id" and row.parent_id is None:
            raise ProductError(
                "This is a top-level category, not a subcategory", 422, key
            )
    if "category_id" not in fields and "subcategory_id" not in fields:
        return
    sub_id = fields.get("subcategory_id", product.subcategory_id)
    if sub_id is None:
        return
    sub = db.get(Category, sub_id)
    assert sub is not None  # FK
    if "subcategory_id" in fields and fields.get("category_id") is None:
        fields["category_id"] = sub.parent_id
    elif sub.parent_id != fields.get("category_id", product.category_id):
        if "subcategory_id" in fields:
            raise ProductError(
                "Subcategory does not belong to the chosen category",
                422,
                "subcategory_id",
            )
        fields["subcategory_id"] = None


def _integrity_error(e: IntegrityError) -> ProductError:
    """Map a flush failure to the right message by constraint name: a part code
    clash (409), a master deleted since the check (422 naming the field), else a
    generic 409."""
    name = getattr(getattr(e.orig, "diag", None), "constraint_name", None) or ""
    if "part_code" in name:
        return ProductError("Another product already has this part code", 409)
    for key, (_, label) in _LINKS.items():
        if name in (f"products_{key}_fkey", f"fk_products_{key}"):
            return ProductError(f"{label} no longer exists", 422, key)
    return ProductError("Could not save the product; please retry", 409)


def update_product(
    db: Session, product: Product, upd: ProductUpdate, actor: User
) -> Product:
    """Apply only the fields present in `upd`. Flushes; the caller commits.

    Raises ProductError (422 invalid input, 409 part code clash), nothing written.
    """
    fields = upd.model_dump(exclude_unset=True)
    for key in ("name", "unit"):
        if key in fields:
            val = (fields[key] or "").strip()
            if not val:
                raise ProductError(f"{key.capitalize()} is required", 422)
            fields[key] = val
    for key in ("status", "gst_rate", "tracking_type"):
        if key in fields and fields[key] is None:
            raise ProductError(f"Invalid {key}", 422)
    if "part_code" in fields:
        fields["part_code"] = normalise_part_code(fields["part_code"])
        if fields["part_code"] is not None:
            clash = db.scalar(
                select(Product.id).where(
                    Product.part_code == fields["part_code"],
                    Product.id != product.id,
                )
            )
            if clash is not None:
                raise ProductError("Another product already has this part code", 409)
    for key, limit in _MAX_LEN.items():
        val = fields.get(key)
        if isinstance(val, str) and len(val) > limit:
            raise ProductError(f"{key} must be at most {limit} characters", 422)
    _check_links(db, product, fields)
    if fields.get("tracking_type") == "quantity":
        # Serialises with create_units, which holds this row FOR SHARE.
        db.execute(
            select(Product.id)
            .where(Product.id == product.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        db.refresh(product)
    if (
        fields.get("tracking_type") == "quantity"
        and product.tracking_type == "serialized"
        and db.scalar(
            select(SerialUnit.id).where(SerialUnit.product_id == product.id).limit(1)
        )
        is not None
    ):
        raise ProductError("Remove this product's serial numbers first", 409)
    before = {
        k: getattr(product, k) for k in fields if getattr(product, k) != fields[k]
    }
    after = {k: fields[k] for k in before}
    if not before:
        return product
    for k, val in after.items():
        setattr(product, k, val)
    try:
        db.flush()
    except IntegrityError as e:
        db.rollback()
        raise _integrity_error(e) from e

    def _jsonable(d: dict) -> dict:
        return {
            k: str(v) if isinstance(v, Decimal | uuid.UUID) else v for k, v in d.items()
        }

    record(
        db,
        actor=actor,
        action="product.updated",
        entity_type="product",
        entity_id=product.id,
        before=_jsonable(before),
        after=_jsonable(after),
    )
    return product


def create_product_from_form(db: Session, actor: User, data: ProductCreate) -> Product:
    """POST /products: validate like PATCH, insert, audit. Flushes; the caller
    commits. Raises ProductError (422 invalid input, 409 part code clash)."""
    fields = data.model_dump()
    for key in ("name", "unit"):
        fields[key] = (fields[key] or "").strip()
        if not fields[key]:
            raise ProductError(f"{key.capitalize()} is required", 422, key)
    fields["part_code"] = normalise_part_code(fields["part_code"])
    for key, limit in _MAX_LEN.items():
        val = fields.get(key)
        if isinstance(val, str) and len(val) > limit:
            raise ProductError(f"{key} must be at most {limit} characters", 422, key)
    if fields["part_code"] is not None and db.scalar(
        select(Product.id).where(Product.part_code == fields["part_code"])
    ):
        raise ProductError("Another product already has this part code", 409)
    product = Product()
    _check_links(db, product, fields)
    for k, val in fields.items():
        setattr(product, k, val)
    db.add(product)
    try:
        db.flush()
    except IntegrityError as e:
        db.rollback()
        raise _integrity_error(e) from e
    record(
        db,
        actor=actor,
        action="product.created",
        entity_type="product",
        entity_id=product.id,
        after={
            k: str(v) if isinstance(v, Decimal | uuid.UUID) else v
            for k, v in fields.items()
        },
    )
    return product


def product_in_use(db: Session, product_id: uuid.UUID) -> bool:
    """Whether any movement, invoice/opening/quotation/sales order line or
    serial unit references it."""
    from app.sales.models import QuotationLine, SalesOrderLine  # avoid a cycle

    mv = db.scalar(
        select(StockMovement.id).where(StockMovement.product_id == product_id).limit(1)
    )
    ln = db.scalar(
        select(PurchaseInvoiceLine.id)
        .where(PurchaseInvoiceLine.product_id == product_id)
        .limit(1)
    )
    os_ln = db.scalar(
        select(OpeningStockLine.id)
        .where(OpeningStockLine.product_id == product_id)
        .limit(1)
    )
    su = db.scalar(
        select(SerialUnit.id).where(SerialUnit.product_id == product_id).limit(1)
    )
    sales = [
        db.scalar(select(m.id).where(m.product_id == product_id).limit(1))
        for m in (QuotationLine, SalesOrderLine)
    ]
    return any(x is not None for x in (mv, ln, os_ln, su, *sales))


def delete_or_deactivate_product(
    db: Session, product: Product, actor: User
) -> Literal["deleted", "deactivated"]:
    """Hard-delete an unused product, else mark it inactive. Flushes only."""
    snap = {"name": product.name, "part_code": product.part_code}
    if not product_in_use(db, product.id):
        pid = product.id
        try:
            with db.begin_nested():
                db.delete(product)
                db.flush()
        except IntegrityError:
            # A reference landed after the usage check: deactivate instead.
            db.refresh(product)
        else:
            record(
                db,
                actor=actor,
                action="product.deleted",
                entity_type="product",
                entity_id=pid,
                before=snap,
            )
            return "deleted"
    before_status = product.status
    product.status = "inactive"
    db.flush()
    record(
        db,
        actor=actor,
        action="product.deactivated",
        entity_type="product",
        entity_id=product.id,
        before={"status": before_status},
        after={"status": "inactive"},
    )
    return "deactivated"
