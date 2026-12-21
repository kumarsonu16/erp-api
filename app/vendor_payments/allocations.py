"""Where each rupee paid to a vendor sits (a bill / the opening balance /
vendor advance) and every move between those places. The vendor-side twin of
`app/payments/allocations.py`: all money moves go through `add` (new money) or
`move`; both write a `VendorPaymentMove` row, its journal
(`posting.post_vendor_move`: only moves on / off a bill or the opening balance
post) and an audit entry. Figures are computed from live allocation rows (and
active settlements), never stored.

Lock order, everywhere: bill rows -> vendor_payments rows (by id) ->
vendor_payment_allocations rows; journal posting after every lock (the journal
counter is the last lock). Lock with ONE `lock_for` call per transaction step
(it collects every payment needed and locks them in a single id-ordered
statement): never call `lock_payments` / `lock_for` twice in one transaction
for payments of overlapping vendors. `add` and `move` raise ValueError unless
the payment is locked in the current transaction (including an enclosing one).
Functions flush; routers commit."""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, object_session

from app.accounting.posting import post_vendor_move
from app.audit.service import record
from app.auth.models import User
from app.common.time import today_ist
from app.openings.due import opening_due
from app.payments.allocations import (
    ZERO,
    PaymentError,
    locked_payment_ids,
    mark_locked,
    oldest_first,
)
from app.purchases.models import PurchaseInvoice
from app.settlements.models import DocumentSettlement
from app.vendor_payments.models import (
    ALLOC_TARGETS,
    VendorPayment,
    VendorPaymentAllocation,
    VendorPaymentMove,
)

__all__ = ["ZERO", "PaymentError", "oldest_first"]

BillStatus = Literal["unpaid", "partly_paid", "paid"]
A = VendorPaymentAllocation


# --- figures --------------------------------------------------------------------


def _sum(db: Session, *conds) -> Decimal:
    total = db.scalar(select(func.sum(A.amount)).where(*conds))
    return Decimal(total or 0).quantize(ZERO)


def bill_paid(db: Session, bill_id: uuid.UUID) -> Decimal:
    return _sum(db, A.target == "bill", A.purchase_invoice_id == bill_id)


def bill_settled(db: Session, bill_id: uuid.UUID) -> Decimal:
    """Σ active settlements of the bill ("settled for less")."""
    total = db.scalar(
        select(func.sum(DocumentSettlement.amount)).where(
            DocumentSettlement.doc_type == "purchase_invoice",
            DocumentSettlement.doc_id == bill_id,
            DocumentSettlement.status == "active",
        )
    )
    return Decimal(total or 0).quantize(ZERO)


def bill_due(
    db: Session,
    bill: PurchaseInvoice,
    paid: Decimal | None = None,
    settled: Decimal | None = None,
) -> Decimal:
    """grand total - paid - settled for a confirmed bill; 0 for drafts /
    cancelled. `paid` / `settled` default to the live figures."""
    if bill.status != "confirmed":
        return ZERO
    if paid is None:
        paid = bill_paid(db, bill.id)
    if settled is None:
        settled = bill_settled(db, bill.id)
    return ((bill.grand_total or ZERO) - paid - settled).quantize(ZERO)


def bill_payment_status(
    bill: PurchaseInvoice,
    paid: Decimal | None = None,
    settled: Decimal | None = None,
) -> BillStatus | None:
    """None unless confirmed. `paid` / `settled` default to the live figures."""
    if bill.status != "confirmed":
        return None
    if paid is None or settled is None:
        db = object_session(bill)
        assert db is not None, "bill must be attached to a session"
        paid = bill_paid(db, bill.id) if paid is None else paid
        settled = bill_settled(db, bill.id) if settled is None else settled
    if paid + settled <= 0:
        return "unpaid"
    return "paid" if paid + settled >= (bill.grand_total or ZERO) else "partly_paid"


def _vendor_payment_ids(vendor_id: uuid.UUID) -> Any:
    return select(VendorPayment.id).where(VendorPayment.vendor_id == vendor_id)


def vendor_advance(db: Session, vendor_id: uuid.UUID) -> Decimal:
    """Σ advance allocations of the vendor's payments."""
    return _sum(
        db, A.target == "advance", A.payment_id.in_(_vendor_payment_ids(vendor_id))
    )


def vendor_opening_due(db: Session, vendor_id: uuid.UUID) -> Decimal:
    """What is still owed on the vendor's opening balance (0 when none, or
    an advance)."""
    return opening_due(db, "vendor", vendor_id)


def _bill_dues(vendor_id: uuid.UUID):
    """Subquery rows (bill id, due date, due) over the vendor's confirmed
    bills."""
    paid = (
        select(A.purchase_invoice_id.label("bid"), func.sum(A.amount).label("paid"))
        .where(A.target == "bill")
        .group_by(A.purchase_invoice_id)
        .subquery()
    )
    settled = (
        select(
            DocumentSettlement.doc_id.label("bid"),
            func.sum(DocumentSettlement.amount).label("settled"),
        )
        .where(
            DocumentSettlement.doc_type == "purchase_invoice",
            DocumentSettlement.status == "active",
        )
        .group_by(DocumentSettlement.doc_id)
        .subquery()
    )
    due = (
        PurchaseInvoice.grand_total
        - func.coalesce(paid.c.paid, 0)
        - func.coalesce(settled.c.settled, 0)
    )
    return (
        select(PurchaseInvoice.due_date.label("due_date"), due.label("due"))
        .select_from(PurchaseInvoice)
        .outerjoin(paid, paid.c.bid == PurchaseInvoice.id)
        .outerjoin(settled, settled.c.bid == PurchaseInvoice.id)
        .where(
            PurchaseInvoice.vendor_id == vendor_id,
            PurchaseInvoice.status == "confirmed",
        )
        .subquery()
    )


def vendor_due(db: Session, vendor_id: uuid.UUID) -> Decimal:
    """Σ due over the vendor's confirmed bills plus the opening balance due."""
    d = _bill_dues(vendor_id)
    total = db.scalar(select(func.sum(d.c.due)).where(d.c.due > 0))
    return (Decimal(total or 0) + vendor_opening_due(db, vendor_id)).quantize(ZERO)


def vendor_overdue(db: Session, vendor_id: uuid.UUID, today: date) -> Decimal:
    """Σ due over the vendor's confirmed bills past their due date."""
    d = _bill_dues(vendor_id)
    total = db.scalar(
        select(func.sum(d.c.due)).where(d.c.due > 0, d.c.due_date < today)
    )
    return Decimal(total or 0).quantize(ZERO)


def bill_payments(db: Session, bill_id: uuid.UUID) -> list[dict[str, Any]]:
    """Payments with money on the bill, oldest first: {id, number,
    payment_date, mode, amount}."""
    P = VendorPayment
    rows = db.execute(
        select(P.id, P.number, P.payment_date, P.mode, func.sum(A.amount))
        .join(A, A.payment_id == P.id)
        .where(A.target == "bill", A.purchase_invoice_id == bill_id)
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


# --- locking --------------------------------------------------------------------


def _require_locked(db: Session, payment_id: uuid.UUID) -> None:
    if payment_id not in locked_payment_ids(db):
        raise ValueError(f"payment {payment_id} must be locked (lock_for) first")


def lock_payments(
    db: Session, payment_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, VendorPayment]:
    """vendor_payments rows FOR UPDATE in id order, fresh values. Take them
    after any bill locks and before any allocation-row lock. Never call this
    (or `lock_for`) twice in one transaction for payments of overlapping
    vendors: collect every id first and lock once (`lock_for` does this)."""
    ids = sorted(set(payment_ids))
    if not ids:
        return {}
    rows = list(
        db.scalars(
            select(VendorPayment)
            .where(VendorPayment.id.in_(ids))
            .order_by(VendorPayment.id)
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

    bill: list[VendorPaymentAllocation] = field(default_factory=list)
    advance: list[VendorPaymentAllocation] = field(default_factory=list)
    opening: list[VendorPaymentAllocation] = field(default_factory=list)
    payments: dict[uuid.UUID, VendorPayment] = field(default_factory=dict)

    def on_bill(self, bill_id: uuid.UUID) -> list[VendorPaymentAllocation]:
        return [r for r in self.bill if r.purchase_invoice_id == bill_id]


def lock_for(
    db: Session,
    *,
    bill_ids: Iterable[uuid.UUID] = (),
    advance_of: uuid.UUID | None = None,
    opening_of: uuid.UUID | None = None,
) -> LockedRows:
    """One locking step for a money move. Collects every payment that has an
    allocation on the given bills, plus all of `advance_of` / `opening_of`'s
    payments, locks them in ONE `lock_payments` call (by id), then locks the
    allocation rows on those bills / that vendor's advance / opening balance
    FOR UPDATE (by id). Fresh values.

    Callers lock the bill rows first (lock order), so no row can appear on
    them from an unlocked payment meanwhile; for advance / opening, every
    payment of the vendor read beforehand is locked, and only rows of locked
    payments are returned. Call it once per transaction step."""
    bids = sorted(set(bill_ids))
    conds = []
    if bids:
        conds.append((A.target == "bill") & A.purchase_invoice_id.in_(bids))
    pids: set[uuid.UUID] = set()
    for vendor_id, target in ((advance_of, "advance"), (opening_of, "opening")):
        if vendor_id is not None:
            conds.append(
                (A.target == target) & A.payment_id.in_(_vendor_payment_ids(vendor_id))
            )
            pids.update(db.scalars(_vendor_payment_ids(vendor_id)))
    if not conds:
        return LockedRows()
    pids.update(db.scalars(select(A.payment_id).where(or_(*conds)).distinct()))
    payments = lock_payments(db, sorted(pids))
    rows = list(
        db.scalars(
            select(A)
            .where(or_(*conds), A.payment_id.in_(list(payments)))
            .order_by(A.id)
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


def advance_rows(db: Session, vendor_id: uuid.UUID) -> list[VendorPaymentAllocation]:
    """The vendor's advance rows, oldest payment first; all the vendor's
    payments locked."""
    return lock_for(db, advance_of=vendor_id).advance


# --- moves ----------------------------------------------------------------------


def _target_ids(target: str, bill_id: uuid.UUID | None) -> uuid.UUID | None:
    if target not in ALLOC_TARGETS:
        raise ValueError(f"unknown target {target!r}")
    if (bill_id is not None) != (target == "bill"):
        raise ValueError(f"{target} target needs exactly its own id")
    return bill_id


def _where(target: str, bid) -> dict[str, str | None]:
    return {"target": target, "purchase_invoice_id": str(bid) if bid else None}


def _land(
    db: Session,
    actor: User | None,
    payment_id: uuid.UUID,
    amount: Decimal,
    target: str,
    bid: uuid.UUID | None,
    source: str,
) -> VendorPaymentAllocation:
    """Add `amount` to the payment's row on that target (merging into an
    existing row) or create one. The payment is locked, so its rows are
    ours; FOR UPDATE only refreshes the merged row."""
    row = db.scalar(
        select(A)
        .where(
            A.payment_id == payment_id,
            A.target == target,
            A.purchase_invoice_id.is_(None)
            if bid is None
            else A.purchase_invoice_id == bid,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is not None:
        row.amount = row.amount + amount
        return row
    row = VendorPaymentAllocation(
        payment_id=payment_id,
        target=target,
        purchase_invoice_id=bid,
        amount=amount,
        source=source,
        created_by=actor.id if actor else None,
    )
    db.add(row)
    return row


def _post(
    db: Session, actor: User | None, mv: VendorPaymentMove, entry_date: date | None
) -> None:
    """Journal for a move just written (after every lock). Vendor from the
    locked payment."""
    payment = db.get(VendorPayment, mv.payment_id)
    assert payment is not None
    post_vendor_move(
        db,
        mv,
        vendor_id=payment.vendor_id,
        entry_date=entry_date or today_ist(),
        actor=actor,
    )


def add(
    db: Session,
    actor: User | None,
    payment: VendorPayment,
    amount: Decimal,
    target: str,
    *,
    bill_id: uuid.UUID | None = None,
    source: str,
    entry_date: date | None = None,
) -> VendorPaymentAllocation:
    """New money from `payment` onto a target (a move from nothing). The
    caller has checked the target and the caps under lock. `entry_date` dates
    the move's journal (default IST today)."""
    if amount <= 0:
        raise ValueError("amount must be positive")
    _require_locked(db, payment.id)
    bid = _target_ids(target, bill_id)
    row = _land(db, actor, payment.id, amount, target, bid, source)
    mv = VendorPaymentMove(
        payment_id=payment.id,
        from_target=None,
        to_target=target,
        to_bill_id=bid,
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
        action="vendor_payment.allocate",
        entity_type="vendor_payment",
        entity_id=payment.id,
        after={**_where(target, bid), "amount": str(amount), "source": source},
    )
    return row


def move(
    db: Session,
    actor: User | None,
    alloc: VendorPaymentAllocation,
    amount: Decimal,
    to_target: str | None,
    *,
    bill_id: uuid.UUID | None = None,
    source: str,
    entry_date: date | None = None,
) -> None:
    """Move `amount` of `alloc` (locked by the caller) to another target of
    the same payment: the source row shrinks (deleted at 0), the destination
    row grows or is created; history, journal and audit rows are written.
    `to_target` None = the money leaves (payment cancelled): no destination
    row, a history row with no `to` end. `entry_date` dates the move's
    journal (default IST today)."""
    _require_locked(db, alloc.payment_id)
    if to_target is None:
        if bill_id is not None:
            raise ValueError("money leaving has no target ids")
        bid = None
    else:
        bid = _target_ids(to_target, bill_id)
    if amount <= 0 or amount > alloc.amount:
        raise ValueError("amount must be positive and at most the allocation")
    src = (alloc.target, alloc.purchase_invoice_id)
    if src == (to_target, bid):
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
        _land(db, actor, payment_id, amount, to_target, bid, source)
    mv = VendorPaymentMove(
        payment_id=payment_id,
        from_target=src[0],
        from_bill_id=src[1],
        to_target=to_target,
        to_bill_id=bid,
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
        action="vendor_payment.move",
        entity_type="vendor_payment",
        entity_id=payment_id,
        before=before,
        after={
            **(_where(to_target, bid) if to_target else {"target": None}),
            "amount": str(amount),
            "source": source,
        },
    )


def spill(
    db: Session,
    actor: User | None,
    rows: Sequence[VendorPaymentAllocation],
    limit: Decimal | None,
    to_target: str | None,
    *,
    source: str,
    bill_id: uuid.UUID | None = None,
    entry_date: date | None = None,
) -> list[VendorPaymentAllocation]:
    """Move money from `rows` (locked) in their order onto one target (None:
    out of the payments), up to `limit` (None = all of it). Returns the rows
    that still hold money. `entry_date` dates the moves' journals."""
    left: list[VendorPaymentAllocation] = []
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
            bill_id=bill_id,
            source=source,
            entry_date=entry_date,
        )
        if limit is not None:
            limit -= take
        if not whole:
            left.append(r)
    return left
