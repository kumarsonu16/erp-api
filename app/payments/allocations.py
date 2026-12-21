"""Where each rupee of a receipt sits (order advance / invoice / customer
credit) and every move between those places. All money moves go through
`add` (new money) or `move`; both write a `PaymentAllocationMove` row, its
journal (`posting.post_move`: only moves on / off an invoice post) and an
audit entry. Figures are computed from live allocation rows, never stored.

Lock order, everywhere: order rows -> invoice rows -> customer_payments rows
(by id) -> payment_allocations rows. Every writer of a payment's allocation
rows first locks that payment, so writers of one payment serialise on its
row and allocation-row locks can't deadlock. Lock with ONE `lock_for` call
per transaction step (it collects every payment needed and locks them in a
single id-ordered statement): never call `lock_payments` / `lock_for` twice
in one transaction for payments of overlapping customers. `add` and `move`
raise ValueError unless the payment is locked in the current transaction
(including an enclosing one).
Functions flush; routers commit."""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from weakref import WeakKeyDictionary

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, SessionTransaction, object_session

from app.accounting.posting import post_move
from app.audit.service import record
from app.auth.models import User
from app.common.time import today_ist
from app.invoices.models import SalesInvoice
from app.openings.due import opening_due
from app.payments.models import (
    ALLOC_TARGETS,
    CustomerPayment,
    PaymentAllocation,
    PaymentAllocationMove,
)
from app.sales.models import SalesOrder
from app.sales.quotations import QuotationError
from app.settlements.models import DocumentSettlement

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


def invoice_settled(db: Session, invoice_id: uuid.UUID) -> Decimal:
    """Σ active settlements of the invoice ("settled for less")."""
    total = db.scalar(
        select(func.sum(DocumentSettlement.amount)).where(
            DocumentSettlement.doc_type == "sales_invoice",
            DocumentSettlement.doc_id == invoice_id,
            DocumentSettlement.status == "active",
        )
    )
    return Decimal(total or 0).quantize(ZERO)


def settled_by_invoice():
    """Subquery (iid, settled): Σ active settlements per sales invoice."""
    return (
        select(
            DocumentSettlement.doc_id.label("iid"),
            func.sum(DocumentSettlement.amount).label("settled"),
        )
        .where(
            DocumentSettlement.doc_type == "sales_invoice",
            DocumentSettlement.status == "active",
        )
        .group_by(DocumentSettlement.doc_id)
        .subquery()
    )


def invoice_due(
    db: Session,
    inv: SalesInvoice,
    paid: Decimal | None = None,
    settled: Decimal | None = None,
) -> Decimal:
    """grand total - paid - settled for an issued invoice; 0 for drafts /
    cancelled. `paid` / `settled` default to the live figures."""
    if inv.status != "issued":
        return ZERO
    if paid is None:
        paid = invoice_paid(db, inv.id)
    if settled is None:
        settled = invoice_settled(db, inv.id)
    return (inv.grand_total - paid - settled).quantize(ZERO)


def payment_status(
    inv: SalesInvoice,
    paid: Decimal | None = None,
    settled: Decimal | None = None,
) -> PaymentStatus | None:
    """None unless issued. `paid` / `settled` default to the live figures."""
    if inv.status != "issued":
        return None
    if paid is None or settled is None:
        db = object_session(inv)
        assert db is not None, "invoice must be attached to a session"
        paid = invoice_paid(db, inv.id) if paid is None else paid
        settled = invoice_settled(db, inv.id) if settled is None else settled
    got = paid + settled
    if got <= 0:
        return "unpaid"
    return "paid" if got >= inv.grand_total else "partly_paid"


def order_advance(db: Session, order_id: uuid.UUID) -> Decimal:
    return _sum(
        db,
        PaymentAllocation.target == "order",
        PaymentAllocation.sales_order_id == order_id,
    )


def order_received(db: Session, order: SalesOrder) -> Decimal:
    """Advance on the order + money on any of its invoices."""
    return _sum(db, _received_cond(order))


def _received_cond(order: SalesOrder) -> Any:
    on_invoices = select(SalesInvoice.id).where(SalesInvoice.sales_order_id == order.id)
    return or_(
        (PaymentAllocation.target == "order")
        & (PaymentAllocation.sales_order_id == order.id),
        (PaymentAllocation.target == "invoice")
        & PaymentAllocation.sales_invoice_id.in_(on_invoices),
    )


def order_open_for_advance(db: Session, order: SalesOrder) -> Decimal:
    """Room for more advance: grand total - Σ grand totals of its issued
    invoices (those are paid as invoice targets) - current advance; never
    below 0."""
    room = order.grand_total - issued_total(db, order.id) - order_advance(db, order.id)
    return max(ZERO, Decimal(room).quantize(ZERO))


def issued_total(db: Session, order_id: uuid.UUID) -> Decimal:
    """Σ grand totals of the order's issued invoices."""
    total = db.scalar(
        select(func.sum(SalesInvoice.grand_total)).where(
            SalesInvoice.sales_order_id == order_id,
            SalesInvoice.status == "issued",
        )
    )
    return Decimal(total or 0).quantize(ZERO)


def oldest_first(P: Any = CustomerPayment) -> tuple[Any, ...]:
    """ORDER BY for "oldest payment first" (deterministic on one day):
    payment date, then when it was recorded, then its number."""
    return (P.payment_date, P.created_at, P.number)


def _payments_on(db: Session, *conds) -> list[dict[str, Any]]:
    """Money from each payment on the matching allocation rows, oldest
    payment first: {id, number, payment_date, mode, amount}."""
    P = CustomerPayment
    rows = db.execute(
        select(
            P.id, P.number, P.payment_date, P.mode, func.sum(PaymentAllocation.amount)
        )
        .join(PaymentAllocation, PaymentAllocation.payment_id == P.id)
        .where(*conds)
        .group_by(P.id, P.number, P.payment_date, P.mode, P.created_at)
        .order_by(*oldest_first(P))
    ).all()
    return [
        {
            "id": pid,
            "number": number,
            "payment_date": day,
            "mode": mode,
            "amount": Decimal(amount).quantize(ZERO),
        }
        for pid, number, day, mode, amount in rows
    ]


def invoice_payments(db: Session, invoice_id: uuid.UUID) -> list[dict[str, Any]]:
    """Payments with money on the invoice."""
    return _payments_on(
        db,
        PaymentAllocation.target == "invoice",
        PaymentAllocation.sales_invoice_id == invoice_id,
    )


def order_payments(db: Session, order: SalesOrder) -> list[dict[str, Any]]:
    """Payments counted in `order_received`: advance on the order plus money
    on any of its invoices."""
    return _payments_on(db, _received_cond(order))


def customer_credit(db: Session, customer_id: uuid.UUID) -> Decimal:
    return _sum(
        db,
        PaymentAllocation.target == "credit",
        PaymentAllocation.payment_id.in_(
            select(CustomerPayment.id).where(CustomerPayment.customer_id == customer_id)
        ),
    )


def customer_advance(db: Session, customer_id: uuid.UUID) -> Decimal:
    """Σ order allocations of the customer's payments."""
    return _sum(
        db,
        PaymentAllocation.target == "order",
        PaymentAllocation.payment_id.in_(
            select(CustomerPayment.id).where(CustomerPayment.customer_id == customer_id)
        ),
    )


def customer_opening_due(db: Session, customer_id: uuid.UUID) -> Decimal:
    """What is still owed on the customer's opening balance (0 when none, or
    a credit)."""
    return opening_due(db, "customer", customer_id)


def customer_outstanding(db: Session, customer_id: uuid.UUID) -> Decimal:
    """Σ due over the customer's issued invoices plus the opening balance
    due."""
    paid = (
        select(
            PaymentAllocation.sales_invoice_id.label("iid"),
            func.sum(PaymentAllocation.amount).label("paid"),
        )
        .where(PaymentAllocation.target == "invoice")
        .group_by(PaymentAllocation.sales_invoice_id)
        .subquery()
    )
    settled = settled_by_invoice()
    total = db.scalar(
        select(
            func.sum(
                SalesInvoice.grand_total
                - func.coalesce(paid.c.paid, 0)
                - func.coalesce(settled.c.settled, 0)
            )
        )
        .select_from(SalesInvoice)
        .outerjoin(paid, paid.c.iid == SalesInvoice.id)
        .outerjoin(settled, settled.c.iid == SalesInvoice.id)
        .where(
            SalesInvoice.customer_id == customer_id,
            SalesInvoice.status == "issued",
        )
    )
    return (Decimal(total or 0) + opening_due(db, "customer", customer_id)).quantize(
        ZERO
    )


# --- locking --------------------------------------------------------------------


_LOCKS = "payment_locks"


def _txn(db: Session) -> SessionTransaction | None:
    return db.get_nested_transaction() or db.get_transaction()


def _held(db: Session) -> "WeakKeyDictionary[SessionTransaction, set[uuid.UUID]]":
    held = db.info.get(_LOCKS)
    if held is None:
        held = db.info[_LOCKS] = WeakKeyDictionary()
    return held


def locked_payment_ids(db: Session) -> set[uuid.UUID]:
    """Payments locked FOR UPDATE in the session's current transaction: the
    innermost (savepoint) transaction and every enclosing one. A lock taken
    inside a savepoint counts only while that savepoint is open (PostgreSQL
    drops it if the savepoint rolls back)."""
    held = _held(db)
    out: set[uuid.UUID] = set()
    txn = _txn(db)
    while txn is not None:
        out |= held.get(txn, set())
        txn = txn.parent
    return out


def mark_locked(db: Session, ids: Iterable[uuid.UUID]) -> None:
    """Record payments the caller has just locked FOR UPDATE."""
    txn = _txn(db)
    if txn is None:
        return
    _held(db).setdefault(txn, set()).update(ids)


def _require_locked(db: Session, payment_id: uuid.UUID) -> None:
    if payment_id not in locked_payment_ids(db):
        raise ValueError(f"payment {payment_id} must be locked (lock_for) first")


def lock_payments(
    db: Session, payment_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, CustomerPayment]:
    """customer_payments rows FOR UPDATE in id order, fresh values. Take them
    after any order / invoice locks and before any allocation-row lock.

    Never call this (or `lock_for`) twice in one transaction for payments of
    overlapping customers: two transactions each holding their first set and
    waiting on the other's second can deadlock. Collect every id first and
    lock once (`lock_for` does this)."""
    ids = sorted(set(payment_ids))
    if not ids:
        return {}
    rows = list(
        db.scalars(
            select(CustomerPayment)
            .where(CustomerPayment.id.in_(ids))
            .order_by(CustomerPayment.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    mark_locked(db, [p.id for p in rows])
    return {p.id: p for p in rows}


@dataclass
class LockedRows:
    """Allocation rows locked by `lock_for`, each list oldest payment first
    ((payment_date, created_at, number), then row age), and their locked
    payments."""

    order: list[PaymentAllocation] = field(default_factory=list)
    invoice: list[PaymentAllocation] = field(default_factory=list)
    credit: list[PaymentAllocation] = field(default_factory=list)
    opening: list[PaymentAllocation] = field(default_factory=list)
    payments: dict[uuid.UUID, CustomerPayment] = field(default_factory=dict)

    def on_order(self, order_id: uuid.UUID) -> list[PaymentAllocation]:
        return [r for r in self.order if r.sales_order_id == order_id]

    def on_invoice(self, invoice_id: uuid.UUID) -> list[PaymentAllocation]:
        return [r for r in self.invoice if r.sales_invoice_id == invoice_id]


def lock_for(
    db: Session,
    *,
    order_ids: Iterable[uuid.UUID] = (),
    invoice_ids: Iterable[uuid.UUID] = (),
    credit_of: uuid.UUID | None = None,
    opening_of: uuid.UUID | None = None,
) -> LockedRows:
    """One locking step for a money move. Collects every payment that has an
    allocation on the given orders / invoices, plus all of `credit_of`'s
    payments (and `opening_of`'s), locks them in ONE `lock_payments` call (by id),
    then locks the allocation rows on those orders / invoices / that
    customer's credit / opening balance FOR
    UPDATE (by id). Fresh values.

    Callers lock the order / invoice rows first (lock order), so no row can
    appear on them from an unlocked payment meanwhile; for credit, every
    payment of the customer read beforehand is locked, and only rows of
    locked payments are returned (credit on a receipt committed after that
    read is left out). Call it once per transaction step —
    see `lock_payments` on calling twice."""
    oids, iids = sorted(set(order_ids)), sorted(set(invoice_ids))
    conds = []
    if oids:
        conds.append(
            (PaymentAllocation.target == "order")
            & PaymentAllocation.sales_order_id.in_(oids)
        )
    if iids:
        conds.append(
            (PaymentAllocation.target == "invoice")
            & PaymentAllocation.sales_invoice_id.in_(iids)
        )
    pids: set[uuid.UUID] = set()
    for customer_id, target in ((credit_of, "credit"), (opening_of, "opening")):
        if customer_id is not None:
            mine = select(CustomerPayment.id).where(
                CustomerPayment.customer_id == customer_id
            )
            conds.append(
                (PaymentAllocation.target == target)
                & PaymentAllocation.payment_id.in_(mine)
            )
            pids.update(db.scalars(mine))
    if not conds:
        return LockedRows()
    pids.update(
        db.scalars(select(PaymentAllocation.payment_id).where(or_(*conds)).distinct())
    )
    payments = lock_payments(db, sorted(pids))
    # only rows of the payments just locked: a receipt committed after the
    # ids were read may add credit on an unlocked payment - not used now
    rows = list(
        db.scalars(
            select(PaymentAllocation)
            .where(or_(*conds), PaymentAllocation.payment_id.in_(list(payments)))
            .order_by(PaymentAllocation.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    rows.sort(
        key=lambda r: (
            payments[r.payment_id].payment_date,
            payments[r.payment_id].created_at,
            payments[r.payment_id].number,
            r.created_at,
            r.id,
        )
    )
    out = LockedRows(payments=payments)
    for r in rows:
        getattr(out, r.target).append(r)
    return out


def lock_rows(
    db: Session,
    *,
    order_id: uuid.UUID | None = None,
    invoice_id: uuid.UUID | None = None,
    customer_credit_of: uuid.UUID | None = None,
) -> list[PaymentAllocation]:
    """`lock_for` for one order / invoice / customer's credit; the rows in id
    order."""
    got = lock_for(
        db,
        order_ids=() if order_id is None else (order_id,),
        invoice_ids=() if invoice_id is None else (invoice_id,),
        credit_of=customer_credit_of,
    )
    return sorted([*got.order, *got.invoice, *got.credit], key=lambda r: r.id)


def credit_rows(db: Session, customer_id: uuid.UUID) -> list[PaymentAllocation]:
    """The customer's credit rows, oldest payment first ((payment_date,
    created_at, number), then row age); all the customer's payments locked."""
    return lock_for(db, credit_of=customer_id).credit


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
    existing row) or create one. The payment is locked, so its rows are
    ours; FOR UPDATE only refreshes the merged row."""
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


def _post(
    db: Session,
    actor: User | None,
    mv: PaymentAllocationMove,
    entry_date: date | None,
) -> None:
    """Journal for a move just written (after every lock the caller needs:
    the journal counter is the last lock). Customer from the locked
    payment."""
    payment = db.get(CustomerPayment, mv.payment_id)
    assert payment is not None
    post_move(
        db,
        mv,
        customer_id=payment.customer_id,
        entry_date=entry_date or today_ist(),
        actor=actor,
    )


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
    entry_date: date | None = None,
) -> PaymentAllocation:
    """New money from `payment` onto a target (a move from nothing). The
    caller has checked the target and the caps under lock. `entry_date`
    dates the move's journal (default IST today)."""
    if amount <= 0:
        raise ValueError("amount must be positive")
    _require_locked(db, payment.id)
    oid, iid = _target_ids(target, order_id, invoice_id)
    row = _land(db, actor, payment.id, amount, target, oid, iid, source)
    mv = PaymentAllocationMove(
        payment_id=payment.id,
        from_target=None,
        to_target=target,
        to_order_id=oid,
        to_invoice_id=iid,
        amount=amount,
        source=source,
        created_by=actor.id if actor else None,
    )
    db.add(mv)
    db.flush()
    _post(db, actor, mv, entry_date)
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
    to_target: str | None,
    *,
    order_id: uuid.UUID | None = None,
    invoice_id: uuid.UUID | None = None,
    source: str,
    entry_date: date | None = None,
) -> None:
    """Move `amount` of `alloc` (locked by the caller) to another target of
    the same payment: the source row shrinks (deleted at 0), the destination
    row grows or is created; history, journal and audit rows are written.
    `to_target` None = the money leaves (payment cancelled, refund paid out):
    no destination row, a history row with no `to` end. `entry_date` dates
    the move's journal (default IST today)."""
    _require_locked(db, alloc.payment_id)  # source and destination: one payment
    if to_target is None:
        if order_id is not None or invoice_id is not None:
            raise ValueError("money leaving has no target ids")
        oid = iid = None
    else:
        oid, iid = _target_ids(to_target, order_id, invoice_id)
    if amount <= 0 or amount > alloc.amount:
        raise ValueError("amount must be positive and at most the allocation")
    src = (alloc.target, alloc.sales_order_id, alloc.sales_invoice_id)
    if src == (to_target, oid, iid):
        raise ValueError("source and destination are the same")
    payment_id = alloc.payment_id  # alloc may be deleted below
    before = {**_where(*src), "amount": str(alloc.amount)}
    remaining = alloc.amount - amount
    if remaining == 0:
        db.delete(alloc)
    else:
        alloc.amount = remaining
    db.flush()
    if to_target is not None:
        _land(db, actor, payment_id, amount, to_target, oid, iid, source)
    mv = PaymentAllocationMove(
        payment_id=payment_id,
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
    db.add(mv)
    db.flush()
    _post(db, actor, mv, entry_date)
    record(
        db,
        actor=actor,
        action="customer_payment.move",
        entity_type="customer_payment",
        entity_id=payment_id,
        before=before,
        after={
            **(_where(to_target, oid, iid) if to_target else {"target": None}),
            "amount": str(amount),
            "source": source,
        },
    )


def spill(
    db: Session,
    actor: User | None,
    rows: Sequence[PaymentAllocation],
    limit: Decimal | None,
    to_target: str | None,
    *,
    source: str,
    order_id: uuid.UUID | None = None,
    invoice_id: uuid.UUID | None = None,
    entry_date: date | None = None,
) -> list[PaymentAllocation]:
    """Move money from `rows` (locked) in their order onto one target (None:
    out of the payments), up to `limit` (None = all of it). Returns the rows
    that still hold money. `entry_date` dates the moves' journals."""
    left: list[PaymentAllocation] = []
    for r in rows:
        take = r.amount if limit is None else min(r.amount, limit)
        if take <= 0:
            left.append(r)
            continue
        whole = take == r.amount
        move(
            db,
            actor,
            r,
            take,
            to_target,
            order_id=order_id,
            invoice_id=invoice_id,
            source=source,
            entry_date=entry_date,
        )
        if limit is not None:
            limit -= take
        if not whole:
            left.append(r)
    return left
