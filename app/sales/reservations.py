"""Stock reservation for sales orders: MAIN warehouse, quantity only.

Lock order: the caller already holds the order row (FOR UPDATE); balances are
locked here in sorted product-id order. Every change writes a
`stock_reservations` row; nothing here touches `stock_movements` or average
cost. Invariant: per product, Σ reserved_qty of confirmed order lines ==
MAIN `stock_balances.reserved`.
"""

import uuid
from collections.abc import Iterable
from decimal import Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.auth.models import User
from app.common.time import now_utc
from app.inventory.models import Product, StockBalance
from app.inventory.service import main_warehouse
from app.sales.models import SalesOrder, SalesOrderLine, StockReservation

Reason = Literal["confirm", "top_up", "edit", "release", "invoice", "invoice_cancel"]
_ZERO = Decimal(0)


def available(bal: StockBalance) -> Decimal:
    """on_hand − reserved − damaged (not floored)."""
    return bal.on_hand - bal.reserved - bal.damaged


def can_invoice_now(
    line: SalesOrderLine, bal: StockBalance | None, *, order_open: bool = True
) -> Decimal:
    """min(qty - invoiced, reserved + free available); 0 on a non-open order."""
    zero = Decimal("0.000")
    if not order_open:
        return zero
    free = max(available(bal), _ZERO) if bal is not None else _ZERO
    return max(min(line.qty - line.invoiced_qty, line.reserved_qty + free), zero)


def lock_balances(
    db: Session, product_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, StockBalance]:
    """MAIN balances for `product_ids`, locked FOR UPDATE in product-id order.
    Missing rows are created first (zeroes) so there is always a row to lock."""
    ids = sorted(set(product_ids))
    if not ids:
        return {}
    wh = main_warehouse(db)
    db.execute(
        pg_insert(StockBalance)
        .values(
            [
                {
                    "id": uuid.uuid4(),
                    "product_id": pid,
                    "warehouse_id": wh.id,
                    "on_hand": _ZERO,
                    "reserved": _ZERO,
                    "damaged": _ZERO,
                    "avg_cost": _ZERO,
                }
                for pid in ids
            ]
        )
        .on_conflict_do_nothing(constraint="uq_stock_balance")
    )
    rows = db.scalars(
        select(StockBalance)
        .where(StockBalance.warehouse_id == wh.id, StockBalance.product_id.in_(ids))
        .order_by(StockBalance.product_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    return {b.product_id: b for b in rows}


def _order_lines(db: Session, order: SalesOrder) -> list[SalesOrderLine]:
    return list(
        db.scalars(
            select(SalesOrderLine)
            .where(SalesOrderLine.sales_order_id == order.id)
            .order_by(SalesOrderLine.line_no)
        )
    )


def set_line_reserved(
    db: Session,
    actor: User | None,
    line: SalesOrderLine,
    new_reserved: Decimal,
    reason: Reason,
    *,
    balances: dict[uuid.UUID, StockBalance] | None = None,
) -> Decimal:
    """Move `line.reserved_qty` to `new_reserved`, adjusting the balance and
    logging the delta. Pass `balances` from `lock_balances` when changing
    several lines; otherwise the line's balance is locked here. Returns the
    delta (0 means nothing changed)."""
    if balances is None:
        balances = lock_balances(db, [line.product_id])
    bal = balances[line.product_id]
    delta = new_reserved - line.reserved_qty
    if delta == 0:
        return delta
    if new_reserved < 0 or new_reserved > line.qty - line.invoiced_qty:
        raise ValueError(
            "Reserved quantity must be between 0 and the line qty not yet invoiced"
        )
    if delta > 0 and delta > available(bal):
        raise ValueError("Not enough available stock to reserve")
    line.reserved_qty = new_reserved
    bal.reserved = bal.reserved + delta
    db.add(
        StockReservation(
            sales_order_id=line.sales_order_id,
            order_line_id=line.id,
            product_id=line.product_id,
            qty_delta=delta,
            reason=reason,
            created_by=actor.id if actor else None,
            created_at=now_utc(),  # wall clock: rows in one transaction stay ordered
        )
    )
    return delta


def reserve_for_order(
    db: Session,
    actor: User | None,
    order: SalesOrder,
    reason: Literal["confirm", "top_up"],
) -> Decimal:
    """Reserve min(shortfall, available) for each line, in line order (a later
    line of the same product sees what earlier ones took). Lines whose product
    is inactive are skipped. Returns the total quantity newly reserved."""
    lines = _order_lines(db, order)
    inactive = set(
        db.scalars(
            select(Product.id).where(
                Product.id.in_({ln.product_id for ln in lines}),
                Product.status == "inactive",
            )
        )
    )
    lines = [ln for ln in lines if ln.product_id not in inactive]
    balances = lock_balances(db, [ln.product_id for ln in lines])
    total = _ZERO
    for ln in lines:
        short = ln.qty - ln.invoiced_qty - ln.reserved_qty  # not yet invoiced
        take = min(short, max(available(balances[ln.product_id]), _ZERO))
        if take > 0:
            total += set_line_reserved(
                db, actor, ln, ln.reserved_qty + take, reason, balances=balances
            )
    db.flush()
    return total


def release_order(db: Session, actor: User | None, order: SalesOrder) -> None:
    """Release everything the order holds (cancel)."""
    held = [ln for ln in _order_lines(db, order) if ln.reserved_qty > 0]
    balances = lock_balances(db, [ln.product_id for ln in held])
    for ln in held:
        set_line_reserved(db, actor, ln, _ZERO, "release", balances=balances)
    db.flush()
