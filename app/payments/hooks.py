"""Automatic money moves when invoices and orders change state. Called inside
the invoicing / order transaction, at the end of the state change and after
its locks (order row -> invoice row), so each hook's single `lock_for` call
continues the global lock order (payments by id -> allocation rows). They
need no payments permission; every move is audited by `allocations.move`.
A rolled-back caller moves nothing."""

from decimal import Decimal
from typing import Literal

from sqlalchemy.orm import Session

from app.auth.models import User
from app.invoices.models import SalesInvoice
from app.payments import allocations as alloc
from app.payments.allocations import ZERO
from app.sales.models import OPEN_ORDER_STATUSES, SalesOrder

OrderDoneSource = Literal["order_close", "order_cancel"]


def on_invoice_issued(db: Session, actor: User | None, inv: SalesInvoice) -> None:
    """The order's advance pays the new invoice, oldest payment first, up to
    its due; if the order is now fully invoiced, what's left of the advance
    becomes customer credit (`order_close`)."""
    o = db.get(SalesOrder, inv.sales_order_id)
    assert o is not None
    rows = alloc.lock_for(db, order_ids=(o.id,)).on_order(o.id)
    left = alloc.spill(
        db,
        actor,
        rows,
        alloc.invoice_due(db, inv),
        "invoice",
        invoice_id=inv.id,
        source="auto_issue",
        entry_date=inv.invoice_date,
    )
    if o.status == "invoiced":
        alloc.spill(db, actor, left, None, "credit", source="order_close")


def on_invoice_cancelled(
    db: Session,
    actor: User | None,
    inv: SalesInvoice,
    order: SalesOrder,
    *,
    order_was: str | None = None,
) -> None:
    """Money on the (now cancelled) invoice goes back to its order as advance
    (`invoice_cancel`), oldest payment first, up to the order's room for
    advance; the rest - all of it if the order was closed / cancelled before
    the cancel (cancelling reopens a closed order) - becomes credit.
    `order_was` is the order's status before the cancel touched it."""
    was = order_was or order.status
    rows = alloc.lock_for(db, invoice_ids=(inv.id,)).on_invoice(inv.id)
    if not rows:
        return
    still_open = was in (*OPEN_ORDER_STATUSES, "invoiced")
    if still_open and order.status in OPEN_ORDER_STATUSES:
        rows = alloc.spill(
            db,
            actor,
            rows,
            alloc.order_open_for_advance(db, order),
            "order",
            order_id=order.id,
            source="invoice_cancel",
        )
    alloc.spill(db, actor, rows, None, "credit", source="invoice_cancel")


def on_order_closed_or_done(
    db: Session, actor: User | None, order: SalesOrder, source: OrderDoneSource
) -> None:
    """Closed (Close remaining), cancelled or fully invoiced: the order's
    remaining advance becomes customer credit."""
    rows = alloc.lock_for(db, order_ids=(order.id,)).on_order(order.id)
    alloc.spill(db, actor, rows, None, "credit", source=source)


def on_order_edited(db: Session, actor: User | None, order: SalesOrder) -> Decimal:
    """An edit left the advance above what's left to invoice (grand total -
    Σ issued invoice totals): the excess becomes credit (`order_edit`), taken
    from the newest payment first so the oldest advance stays on the order.
    Returns the amount actually moved (never more than the locked rows
    held). The caller holds the order row, so the advance can't change
    between the check and the lock."""
    left = order.grand_total - alloc.issued_total(db, order.id)
    over = (alloc.order_advance(db, order.id) - left).quantize(ZERO)
    if over <= 0:
        return ZERO
    rows = alloc.lock_for(db, order_ids=(order.id,)).on_order(order.id)
    moved = min(over, sum((r.amount for r in rows), ZERO))
    alloc.spill(db, actor, rows[::-1], moved, "credit", source="order_edit")
    return moved
