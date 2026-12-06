"""Where each rupee of a receipt sits (order advance / invoice / customer
credit) and every move between those places. All money moves go through
`add` (new money) or `move`; both write a `PaymentAllocationMove` row and an
audit entry. Figures are computed from live allocation rows, never stored.

Lock order (callers): order rows -> invoice rows -> payment rows (by id) ->
allocation rows (`lock_rows`, by id). Functions flush; routers commit."""

import uuid
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, object_session

from app.audit.service import record
from app.auth.models import User
from app.invoices.models import SalesInvoice
from app.payments.models import (
    ALLOC_TARGETS,
    CustomerPayment,
    PaymentAllocation,
    PaymentAllocationMove,
)
from app.sales.models import SalesOrder
from app.sales.quotations import QuotationError

ZERO = Decimal("0.00")
PaymentStatus = Literal["unpaid", "partly_paid", "paid"]


class PaymentError(QuotationError):
    """Same shape as QuotationError (status code, optional body loc)."""


# --- figures --------------------------------------------------------------------


def _sum(db: Session, *conds) -> Decimal:
    total = db.scalar(select(func.sum(PaymentAllocation.amount)).where(*conds))
    return Decimal(total or 0).quantize(ZERO)


def invoice_paid(db: Session, invoice_id: uuid.UUID) -> Decimal:
    return _sum(
        db,
        PaymentAllocation.target == "invoice",
        PaymentAllocation.sales_invoice_id == invoice_id,
    )


def invoice_due(db: Session, inv: SalesInvoice) -> Decimal:
    """grand total - paid for an issued invoice; 0 for drafts / cancelled."""
    if inv.status != "issued":
        return ZERO
    return (inv.grand_total - invoice_paid(db, inv.id)).quantize(ZERO)


def payment_status(
    inv: SalesInvoice, paid: Decimal | None = None
) -> PaymentStatus | None:
    """None unless issued. `paid` defaults to the live figure."""
    if inv.status != "issued":
        return None
    if paid is None:
        db = object_session(inv)
        assert db is not None, "invoice must be attached to a session"
        paid = invoice_paid(db, inv.id)
    if paid <= 0:
        return "unpaid"
    return "paid" if paid >= inv.grand_total else "partly_paid"


def order_advance(db: Session, order_id: uuid.UUID) -> Decimal:
    return _sum(
        db,
        PaymentAllocation.target == "order",
        PaymentAllocation.sales_order_id == order_id,
    )


def order_received(db: Session, order: SalesOrder) -> Decimal:
    """Advance on the order + money on any of its invoices."""
    on_invoices = select(SalesInvoice.id).where(SalesInvoice.sales_order_id == order.id)
    return _sum(
        db,
        or_(
            (PaymentAllocation.target == "order")
            & (PaymentAllocation.sales_order_id == order.id),
            (PaymentAllocation.target == "invoice")
            & PaymentAllocation.sales_invoice_id.in_(on_invoices),
        ),
    )


def order_balance(db: Session, order: SalesOrder) -> Decimal:
    """What an order can still take: grand total - received (never < 0)."""
    return max(ZERO, (order.grand_total - order_received(db, order)).quantize(ZERO))


def customer_credit(db: Session, customer_id: uuid.UUID) -> Decimal:
    return _sum(
        db,
        PaymentAllocation.target == "credit",
        PaymentAllocation.payment_id.in_(
            select(CustomerPayment.id).where(CustomerPayment.customer_id == customer_id)
        ),
    )


def customer_outstanding(db: Session, customer_id: uuid.UUID) -> Decimal:
    """Σ due over the customer's issued invoices."""
    paid = (
        select(
            PaymentAllocation.sales_invoice_id.label("iid"),
            func.sum(PaymentAllocation.amount).label("paid"),
        )
        .where(PaymentAllocation.target == "invoice")
        .group_by(PaymentAllocation.sales_invoice_id)
        .subquery()
    )
    total = db.scalar(
        select(func.sum(SalesInvoice.grand_total - func.coalesce(paid.c.paid, 0)))
        .select_from(SalesInvoice)
        .outerjoin(paid, paid.c.iid == SalesInvoice.id)
        .where(
            SalesInvoice.customer_id == customer_id,
            SalesInvoice.status == "issued",
        )
    )
    return Decimal(total or 0).quantize(ZERO)


# --- locking --------------------------------------------------------------------


def lock_rows(
    db: Session,
    *,
    order_id: uuid.UUID | None = None,
    invoice_id: uuid.UUID | None = None,
    customer_credit_of: uuid.UUID | None = None,
) -> list[PaymentAllocation]:
    """Allocation rows on the given order / invoice / customer's credit, FOR
    UPDATE in id order (last in the lock order). Fresh values."""
    conds = []
    if order_id is not None:
        conds.append(
            (PaymentAllocation.target == "order")
            & (PaymentAllocation.sales_order_id == order_id)
        )
    if invoice_id is not None:
        conds.append(
            (PaymentAllocation.target == "invoice")
            & (PaymentAllocation.sales_invoice_id == invoice_id)
        )
    if customer_credit_of is not None:
        conds.append(
            (PaymentAllocation.target == "credit")
            & PaymentAllocation.payment_id.in_(
                select(CustomerPayment.id).where(
                    CustomerPayment.customer_id == customer_credit_of
                )
            )
        )
    if not conds:
        return []
    return list(
        db.scalars(
            select(PaymentAllocation)
            .where(or_(*conds))
            .order_by(PaymentAllocation.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )


# --- moves ----------------------------------------------------------------------


def _target_ids(
    target: str, order_id: uuid.UUID | None, invoice_id: uuid.UUID | None
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    if target not in ALLOC_TARGETS:
        raise ValueError(f"unknown target {target!r}")
    want_order, want_invoice = target == "order", target == "invoice"
    if (order_id is not None) != want_order or (invoice_id is not None) != want_invoice:
        raise ValueError(f"{target} target needs exactly its own id")
    return order_id, invoice_id


def _where(alloc_target: str, oid, iid) -> dict[str, str | None]:
    return {
        "target": alloc_target,
        "sales_order_id": str(oid) if oid else None,
        "sales_invoice_id": str(iid) if iid else None,
    }


def _land(
    db: Session,
    actor: User | None,
    payment_id: uuid.UUID,
    amount: Decimal,
    target: str,
    oid: uuid.UUID | None,
    iid: uuid.UUID | None,
    source: str,
) -> PaymentAllocation:
    """Add `amount` to the payment's row on that target (merging into an
    existing row, locked first) or create one."""
    row = db.scalar(
        select(PaymentAllocation)
        .where(
            PaymentAllocation.payment_id == payment_id,
            PaymentAllocation.target == target,
            PaymentAllocation.sales_order_id.is_(None)
            if oid is None
            else PaymentAllocation.sales_order_id == oid,
            PaymentAllocation.sales_invoice_id.is_(None)
            if iid is None
            else PaymentAllocation.sales_invoice_id == iid,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is not None:
        row.amount = row.amount + amount
        return row
    row = PaymentAllocation(
        payment_id=payment_id,
        target=target,
        sales_order_id=oid,
        sales_invoice_id=iid,
        amount=amount,
        source=source,
        created_by=actor.id if actor else None,
    )
    db.add(row)
    return row


def add(
    db: Session,
    actor: User | None,
    payment: CustomerPayment,
    amount: Decimal,
    target: str,
    *,
    order_id: uuid.UUID | None = None,
    invoice_id: uuid.UUID | None = None,
    source: str,
) -> PaymentAllocation:
    """New money from `payment` onto a target (a move from nothing). The
    caller has checked the target and the caps under lock."""
    if amount <= 0:
        raise ValueError("amount must be positive")
    oid, iid = _target_ids(target, order_id, invoice_id)
    row = _land(db, actor, payment.id, amount, target, oid, iid, source)
    db.add(
        PaymentAllocationMove(
            payment_id=payment.id,
            from_target=None,
            to_target=target,
            to_order_id=oid,
            to_invoice_id=iid,
            amount=amount,
            source=source,
            created_by=actor.id if actor else None,
        )
    )
    db.flush()
    record(
        db,
        actor=actor,
        action="customer_payment.allocate",
        entity_type="customer_payment",
        entity_id=payment.id,
        after={**_where(target, oid, iid), "amount": str(amount), "source": source},
    )
    return row


def move(
    db: Session,
    actor: User | None,
    alloc: PaymentAllocation,
    amount: Decimal,
    to_target: str,
    *,
    order_id: uuid.UUID | None = None,
    invoice_id: uuid.UUID | None = None,
    source: str,
) -> None:
    """Move `amount` of `alloc` (locked by the caller) to another target of
    the same payment: the source row shrinks (deleted at 0), the destination
    row grows or is created; history and audit rows are written."""
    oid, iid = _target_ids(to_target, order_id, invoice_id)
    if amount <= 0 or amount > alloc.amount:
        raise ValueError("amount must be positive and at most the allocation")
    src = (alloc.target, alloc.sales_order_id, alloc.sales_invoice_id)
    if src == (to_target, oid, iid):
        raise ValueError("source and destination are the same")
    before = {**_where(*src), "amount": str(alloc.amount)}
    remaining = alloc.amount - amount
    if remaining == 0:
        db.delete(alloc)
    else:
        alloc.amount = remaining
    db.flush()
    _land(db, actor, alloc.payment_id, amount, to_target, oid, iid, source)
    db.add(
        PaymentAllocationMove(
            payment_id=alloc.payment_id,
            from_target=src[0],
            from_order_id=src[1],
            from_invoice_id=src[2],
            to_target=to_target,
            to_order_id=oid,
            to_invoice_id=iid,
            amount=amount,
            source=source,
            created_by=actor.id if actor else None,
        )
    )
    db.flush()
    record(
        db,
        actor=actor,
        action="customer_payment.move",
        entity_type="customer_payment",
        entity_id=alloc.payment_id,
        before=before,
        after={
            **_where(to_target, oid, iid),
            "amount": str(amount),
            "source": source,
        },
    )
