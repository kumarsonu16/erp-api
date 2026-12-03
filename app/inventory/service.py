import re
import uuid
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.inventory.models import Product, StockBalance, StockMovement, Warehouse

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
    hsn: str | None,
    unit: str,
    gst_rate: Decimal,
) -> Product:
    product = Product(
        name=name,
        part_code=normalise_part_code(part_code),
        hsn=hsn,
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
            "hsn": product.hsn,
            "unit": product.unit,
            "gst_rate": str(product.gst_rate),
        },
    )
    return product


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
        type="purchase_receipt",
        qty=qty,
        unit_cost=unit_cost.quantize(_COST_Q),
        vendor_id=vendor_id,
        purchase_invoice_id=purchase_invoice_id,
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
) -> StockMovement:
    """Take `qty` (> 0) out at `unit_cost`; writes a movement of `-qty`.

    The balance is locked FOR UPDATE; the weighted average is reversed
    (`(on_hand·avg − qty·cost)/(on_hand − qty)`, quantised like receive_stock)
    and is 0 once nothing is left. Raises InsufficientStock if on_hand < qty.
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
        created_by=actor.id if actor else None,
    )
    db.add(movement)
    db.flush()
    return movement
