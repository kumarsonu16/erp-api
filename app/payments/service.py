"""Customer payments: record a receipt (allocations to orders / invoices,
remainder to credit), proof, views and list. Functions flush; routers
commit."""

import uuid
from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from app.accounting.posting import post_receipt, post_refund, reverse_source
from app.audit.service import record
from app.auth.models import User
from app.common.time import now_utc, today_ist
from app.customers.models import Customer
from app.files.models import StoredFile
from app.files.service import save_upload
from app.files.storage import Storage
from app.invoices.models import SalesInvoice
from app.invoices.service import _fy_bounds
from app.numbering.service import next_number
from app.openings.due import get_opening
from app.payments import allocations as alloc
from app.payments.allocations import ZERO, PaymentError
from app.payments.models import (
    CustomerPayment,
    PaymentAllocation,
    PaymentAllocationMove,
    RefundSource,
)
from app.payments.schemas import ReallocateIn, ReceiptIn, RefundIn
from app.sales.models import OPEN_ORDER_STATUSES, SalesOrder
from app.sales.quotations import customer_name, escape_like

FY_BOUND = "Payment date must be in this or the previous financial year"
NOT_OPEN_TARGET = "Not an open order or issued invoice of this customer"


def get_payment(db: Session, pid: uuid.UUID, *, lock: bool = False) -> CustomerPayment:
    p = db.get(CustomerPayment, pid, with_for_update=lock, populate_existing=lock)
    if p is None:
        raise PaymentError("Payment not found", 404)
    if lock:
        alloc.mark_locked(db, [p.id])
    return p


def customer_name_sql() -> Any:
    """SQL twin of `quotations.customer_name`: blank names count as missing."""
    return func.coalesce(
        func.nullif(Customer.company_name, ""),
        func.nullif(Customer.contact_name, ""),
        Customer.client_id,
    )


def is_proof_missing(p: CustomerPayment) -> bool:
    return (
        p.kind not in ("opening", "credit_note")
        and p.mode != "cash"
        and p.proof_file_id is None
    )


def check_payment_date(d: date) -> None:
    loc: list[str | int] = ["body", "payment_date"]
    today = today_ist()
    if d > today:
        raise PaymentError("Payment date can't be in the future", 422, loc)
    this_start, _ = _fy_bounds(today)
    if d < date(this_start.year - 1, 4, 1):
        raise PaymentError(FY_BOUND, 422, loc)


def _audit(
    db: Session,
    actor: User | None,
    p: CustomerPayment,
    action: str,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    record(
        db,
        actor=actor,
        action=f"customer_payment.{action}",
        entity_type="customer_payment",
        entity_id=p.id,
        before=before,
        after=after,
    )


# --- record ---------------------------------------------------------------------


def lock_docs(
    db: Session, order_ids: Iterable[uuid.UUID], invoice_ids: Iterable[uuid.UUID]
) -> tuple[dict[uuid.UUID, SalesOrder], dict[uuid.UUID, SalesInvoice]]:
    """Order rows, then invoice rows, each FOR UPDATE in id order (the start
    of the global lock order). Missing ids are left out."""
    oids, iids = sorted(set(order_ids)), sorted(set(invoice_ids))
    orders = (
        {
            o.id: o
            for o in db.scalars(
                select(SalesOrder)
                .where(SalesOrder.id.in_(oids))
                .order_by(SalesOrder.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        }
        if oids
        else {}
    )
    invoices = (
        {
            i.id: i
            for i in db.scalars(
                select(SalesInvoice)
                .where(SalesInvoice.id.in_(iids))
                .order_by(SalesInvoice.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        }
        if iids
        else {}
    )
    return orders, invoices


def _orders_of(db: Session, invoice_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    ids = list(invoice_ids)
    if not ids:
        return set()
    return set(
        db.scalars(select(SalesInvoice.sales_order_id).where(SalesInvoice.id.in_(ids)))
    )


def _lock_targets(
    db: Session, data: ReceiptIn
) -> tuple[dict[uuid.UUID, SalesOrder], dict[uuid.UUID, SalesInvoice]]:
    """Lock every order (named, or behind a named invoice), then every
    invoice, each in id order (the global lock order)."""
    inv_ids = {a.id for a in data.allocations if a.target == "invoice"}
    order_ids = {a.id for a in data.allocations if a.target == "order"}
    return lock_docs(db, order_ids | _orders_of(db, inv_ids), inv_ids)


def _validate(
    db: Session,
    data: ReceiptIn,
    orders: dict[uuid.UUID, SalesOrder],
    invoices: dict[uuid.UUID, SalesInvoice],
) -> None:
    """Targets belong to the customer and are open; caps against live
    figures (read under the locks). Invoice: at most its due. Order (each
    listed once): at most `order_open_for_advance` - the part of the order not
    yet on an issued invoice, less advance already held; invoices are paid
    as invoice targets, so they never widen it."""
    seen: set[tuple[str, uuid.UUID]] = set()
    for i, a in enumerate(data.allocations):
        here: list[str | int] = ["body", "allocations", i]
        if (a.target, a.id) in seen:
            raise PaymentError("Listed twice", 422, [*here, "id"])
        seen.add((a.target, a.id))
        if a.target == "opening":
            due = alloc.customer_opening_due(db, data.customer_id)
            if due <= 0:
                raise PaymentError("No opening balance due", 422, [*here, "amount"])
            if a.amount > due:
                raise PaymentError(
                    f"More than the opening balance due of ₹{due}",
                    422,
                    [*here, "amount"],
                )
        elif a.target == "invoice":
            inv = invoices.get(a.id)
            if (
                inv is None
                or inv.customer_id != data.customer_id
                or inv.status != "issued"
            ):
                raise PaymentError(NOT_OPEN_TARGET, 422, [*here, "id"])
            due = alloc.invoice_due(db, inv)
            if due <= 0:
                raise PaymentError("Invoice is already paid", 422, [*here, "id"])
            if a.amount > due:
                raise PaymentError(
                    f"More than the invoice's due of ₹{due}", 422, [*here, "amount"]
                )
        else:
            o = orders.get(a.id)
            if (
                o is None
                or o.customer_id != data.customer_id
                or o.status not in OPEN_ORDER_STATUSES
            ):
                raise PaymentError(NOT_OPEN_TARGET, 422, [*here, "id"])
            room = alloc.order_open_for_advance(db, o)
            if a.amount > room:
                raise PaymentError(
                    f"More than the ₹{room} of this order not yet invoiced or "
                    "paid in advance",
                    422,
                    [*here, "amount"],
                )


def record_receipt(db: Session, actor: User | None, data: ReceiptIn) -> CustomerPayment:
    if db.get(Customer, data.customer_id) is None:
        raise PaymentError("Customer not found", 422, ["body", "customer_id"])
    check_payment_date(data.payment_date)
    allocated = sum((a.amount for a in data.allocations), ZERO)
    if allocated > data.amount:
        raise PaymentError(
            f"Applied ₹{allocated} is more than the amount received",
            422,
            ["body", "allocations"],
        )
    orders, invoices = _lock_targets(db, data)
    if any(a.target == "opening" for a in data.allocations):
        # orders -> invoices -> opening row -> payments
        get_opening(db, "customer", data.customer_id, lock=True)
    _validate(db, data, orders, invoices)

    cheque = data.mode == "cheque"
    p = CustomerPayment(
        number=next_number(db, "payment_received", data.payment_date),
        kind="receipt",
        customer_id=data.customer_id,
        payment_date=data.payment_date,
        mode=data.mode,
        reference=data.reference,
        cheque_date=data.cheque_date if cheque else None,
        bank_name=data.bank_name if cheque else None,
        amount=data.amount,
        notes=data.notes,
        status="active",
        created_by=actor.id if actor else None,
    )
    db.add(p)
    db.flush()
    alloc.lock_payments(db, [p.id])  # new row: lock order rule, no wait
    # every contended lock is held: the journal counter comes last
    post_receipt(db, p, actor)
    day = data.payment_date  # money applied with the receipt: its date
    for a in data.allocations:
        alloc.add(
            db,
            actor,
            p,
            a.amount,
            a.target,
            order_id=a.id if a.target == "order" else None,
            invoice_id=a.id if a.target == "invoice" else None,
            source="manual",
            entry_date=day,
        )
    if data.amount > allocated:
        alloc.add(
            db,
            actor,
            p,
            data.amount - allocated,
            "credit",
            source="manual",
            entry_date=day,
        )
    _audit(
        db,
        actor,
        p,
        "create",
        after={
            "number": p.number,
            "customer_id": str(p.customer_id),
            "payment_date": p.payment_date.isoformat(),
            "mode": p.mode,
            "reference": p.reference,
            "amount": str(p.amount),
        },
    )
    return p


# --- proof ----------------------------------------------------------------------


def _require_active(p: CustomerPayment) -> None:
    if p.status != "active":
        raise PaymentError(f"Payment is {p.status}; proof can't be changed", 409)
    if p.kind in ("opening", "credit_note"):
        raise PaymentError("This entry has no proof", 409)


def set_proof(
    db: Session,
    actor: User,
    p: CustomerPayment,
    data: bytes,
    filename: str,
    storage: Storage | None = None,
    ip: str | None = None,
) -> CustomerPayment:
    """Attach or replace the proof (callers lock the payment). File errors
    propagate (FileError / StorageError) for the router to map."""
    _require_active(p)
    before = str(p.proof_file_id) if p.proof_file_id else None
    f = save_upload(
        db,
        data=data,
        original_name=filename,
        purpose="document",
        actor=actor,
        storage=storage,
        ip=ip,
    )
    p.proof_file_id = f.id
    db.flush()
    _audit(
        db, actor, p, "proof", {"proof_file_id": before}, {"proof_file_id": str(f.id)}
    )
    return p


def remove_proof(db: Session, actor: User, p: CustomerPayment) -> CustomerPayment:
    _require_active(p)
    before = str(p.proof_file_id) if p.proof_file_id else None
    p.proof_file_id = None
    db.flush()
    _audit(db, actor, p, "proof", {"proof_file_id": before}, {"proof_file_id": None})
    return p


# --- apply credit / re-allocate -------------------------------------------------


def _reason(reason: str | None) -> str:
    r = (reason or "").strip()
    if not r:
        raise PaymentError("Give a reason", 422, ["body", "reason"])
    return r


def _use_credit(
    db: Session,
    actor: User | None,
    customer_id: uuid.UUID,
    room: Decimal,
    amount: Decimal | None,
    what: str,
    **target: Any,
) -> dict[str, Decimal]:
    """Customer credit, oldest payment first, onto one target (`target` is
    the move's to_target / order_id / invoice_id), up to min(credit, room).
    The caller holds the target's order / invoice row."""
    rows = alloc.lock_for(db, credit_of=customer_id).credit
    credit = sum((r.amount for r in rows), ZERO)
    if credit <= 0:
        raise PaymentError("The customer has no credit", 422, ["body", "amount"])
    if amount is None:
        amount = min(credit, room)
    elif amount > credit:
        raise PaymentError(
            f"More than the customer's credit of ₹{credit}", 422, ["body", "amount"]
        )
    elif amount > room:
        raise PaymentError(f"More than {what} of ₹{room}", 422, ["body", "amount"])
    alloc.spill(
        db,
        actor,
        rows,
        amount,
        target.pop("to_target"),
        source="apply_credit",
        **target,
    )
    return {"applied": amount, "credit_left": credit - amount}


def apply_credit_to_invoice(
    db: Session, actor: User | None, invoice_id: uuid.UUID, amount: Decimal | None
) -> dict[str, Decimal | None]:
    """Credit pays an issued invoice, up to its due (default: all it can).
    Returns applied, credit_left and the invoice's new due."""
    _, invoices = lock_docs(db, _orders_of(db, [invoice_id]), [invoice_id])
    inv = invoices.get(invoice_id)
    if inv is None:
        raise PaymentError("Invoice not found", 404)
    if inv.status != "issued":
        raise PaymentError("Only an issued invoice can take credit", 422)
    due = alloc.invoice_due(db, inv)
    if due <= 0:
        raise PaymentError("Invoice is already paid", 422)
    got = _use_credit(
        db,
        actor,
        inv.customer_id,
        due,
        amount,
        "the invoice's due",
        to_target="invoice",
        invoice_id=inv.id,
    )
    return {**got, "due": alloc.invoice_due(db, inv), "advance": None}


def apply_credit_to_order(
    db: Session, actor: User | None, order_id: uuid.UUID, amount: Decimal | None
) -> dict[str, Decimal | None]:
    """Credit becomes advance on an open order, up to `order_open_for_advance`
    (default: all it can). Returns applied, credit_left and the order's new
    advance."""
    orders, _ = lock_docs(db, [order_id], [])
    o = orders.get(order_id)
    if o is None:
        raise PaymentError("Order not found", 404)
    if o.status not in OPEN_ORDER_STATUSES:
        raise PaymentError("Only an open order can take credit as advance", 422)
    room = alloc.order_open_for_advance(db, o)
    if room <= 0:
        raise PaymentError("Nothing left on this order to pay in advance", 422)
    got = _use_credit(
        db,
        actor,
        o.customer_id,
        room,
        amount,
        "this order's room for advance",
        to_target="order",
        order_id=o.id,
    )
    return {**got, "due": None, "advance": alloc.order_advance(db, o.id)}


OPENING_SCREEN = "Use the opening balance screen"
_HOLDER_ACTION = {
    "opening": OPENING_SCREEN,
    "credit_note": "This credit comes from a credit note; cancel the credit note",
}


CREDIT_HOLDERS = ("opening", "credit_note")


def _active_receipt(p: CustomerPayment, *, allow_holder: bool = False) -> None:
    """Receipts are active and real. A credit holder (an opening balance or
    a credit note: no money of its own) is allowed only where a customer's
    credit may move (`allow_holder`: re-allocate); it is never cancelled as
    a payment - its own document does that."""
    if p.kind in CREDIT_HOLDERS and not allow_holder:
        raise PaymentError(_HOLDER_ACTION[p.kind], 409)
    if p.kind == "refund":
        raise PaymentError("This is a refund; use the refund actions", 409)
    if p.status != "active":
        raise PaymentError(f"Payment is {p.status}", 409)


CHANGED = "The payment changed meanwhile; reload and try again"


def reallocate(
    db: Session, actor: User | None, payment_id: uuid.UUID, data: ReallocateIn
) -> CustomerPayment:
    """Move part of a credit / order allocation to an open order of the same
    customer (up to its room), an issued invoice (up to its due) or credit.
    Money on an invoice only leaves by cancelling the payment."""
    p = get_payment(db, payment_id)  # unlocked: orders / invoices come first
    _active_receipt(p, allow_holder=True)
    a = db.get(PaymentAllocation, data.from_allocation_id)
    here: list[str | int] = ["body", "from_allocation_id"]
    if a is None or a.payment_id != p.id:
        raise PaymentError("Not an allocation of this payment", 422, here)
    if a.target in ("invoice", "opening"):
        raise PaymentError(
            "Money on an invoice or the opening balance can't be moved; "
            "cancel the payment instead",
            422,
            here,
        )
    if (data.target in ("credit", "opening")) != (data.id is None):
        msg = "Give the id" if data.id is None else "No id needed"
        raise PaymentError(msg, 422, ["body", "id"])
    src = (a.target, a.sales_order_id)
    order_ids = {a.sales_order_id} if a.sales_order_id else set()
    invoice_ids: set[uuid.UUID] = set()
    if data.target == "order":
        order_ids.add(data.id)  # type: ignore[arg-type]
    elif data.target == "invoice":
        invoice_ids.add(data.id)  # type: ignore[arg-type]
    orders, invoices = lock_docs(
        db, order_ids | _orders_of(db, invoice_ids), invoice_ids
    )
    if data.target == "opening":
        get_opening(db, "customer", p.customer_id, lock=True)
    alloc.lock_payments(db, [p.id])  # refreshes p
    _active_receipt(p, allow_holder=True)
    a = db.scalar(
        select(PaymentAllocation)
        .where(PaymentAllocation.id == data.from_allocation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if a is None or (a.target, a.sales_order_id) != src:
        raise PaymentError(CHANGED, 409)
    if data.amount > a.amount:
        raise PaymentError(
            f"More than the ₹{a.amount} on that allocation", 422, ["body", "amount"]
        )
    if data.target == "invoice":
        inv = invoices.get(data.id)  # type: ignore[arg-type]
        if inv is None or inv.customer_id != p.customer_id or inv.status != "issued":
            raise PaymentError(NOT_OPEN_TARGET, 422, ["body", "id"])
        due = alloc.invoice_due(db, inv)
        if data.amount > due:
            raise PaymentError(
                f"More than the invoice's due of ₹{due}", 422, ["body", "amount"]
            )
    elif data.target == "opening":
        due = alloc.customer_opening_due(db, p.customer_id)
        if data.amount > due:
            raise PaymentError(
                f"More than the opening balance due of ₹{due}", 422, ["body", "amount"]
            )
    elif data.target == "order":
        o = orders.get(data.id)  # type: ignore[arg-type]
        if (
            o is None
            or o.customer_id != p.customer_id
            or o.status not in OPEN_ORDER_STATUSES
        ):
            raise PaymentError(NOT_OPEN_TARGET, 422, ["body", "id"])
        if a.sales_order_id == o.id:
            raise PaymentError("It's already on this order", 422, ["body", "id"])
        room = alloc.order_open_for_advance(db, o)
        if data.amount > room:
            raise PaymentError(
                f"More than this order's room for advance of ₹{room}",
                422,
                ["body", "amount"],
            )
    elif a.target == "credit":
        raise PaymentError("It's already credit", 422, ["body", "target"])
    alloc.move(
        db,
        actor,
        a,
        data.amount,
        data.target,
        order_id=data.id if data.target == "order" else None,
        invoice_id=data.id if data.target == "invoice" else None,
        source="reallocate",
    )
    return p


# --- cancel payment -------------------------------------------------------------


def _refunds_from(db: Session, payment_id: uuid.UUID) -> list[str]:
    """Numbers of active refunds that drew from the payment."""
    R = aliased(CustomerPayment)
    return list(
        db.scalars(
            select(R.number)
            .join(RefundSource, RefundSource.refund_id == R.id)
            .where(RefundSource.payment_id == payment_id, R.status == "active")
            .order_by(R.number)
        )
    )


def _mark_cancelled(
    db: Session, actor: User | None, p: CustomerPayment, reason: str
) -> None:
    p.status = "cancelled"
    p.cancel_reason = reason
    p.cancelled_at = now_utc()
    p.cancelled_by = actor.id if actor else None
    db.flush()
    _audit(
        db,
        actor,
        p,
        "cancel",
        {"status": "active"},
        {"status": "cancelled", "reason": reason},
    )


def cancel_payment(
    db: Session, actor: User | None, payment_id: uuid.UUID, reason: str | None
) -> CustomerPayment:
    """All its money leaves its orders / invoices / credit (history kept);
    the number stays used. Refused (409) while an active refund drew from
    it."""
    reason = _reason(reason)
    p = get_payment(db, payment_id)  # unlocked: orders / invoices come first
    _active_receipt(p)
    where = db.execute(
        select(
            PaymentAllocation.sales_order_id, PaymentAllocation.sales_invoice_id
        ).where(PaymentAllocation.payment_id == p.id)
    ).all()
    iids = {i for _, i in where if i}
    oids = {o for o, _ in where if o} | _orders_of(db, iids)
    lock_docs(db, oids, iids)  # orders (incl. the invoices'), then invoices
    alloc.lock_payments(db, [p.id])  # refreshes p
    _active_receipt(p)
    refunds = _refunds_from(db, p.id)
    if refunds:
        raise PaymentError(
            f"Money from this payment was refunded ({', '.join(refunds)}); "
            "cancel the refund first",
            409,
        )
    rows = list(
        db.scalars(
            select(PaymentAllocation)
            .where(PaymentAllocation.payment_id == p.id)
            .order_by(PaymentAllocation.created_at, PaymentAllocation.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if any(
        (r.sales_order_id and r.sales_order_id not in oids)
        or (r.sales_invoice_id and r.sales_invoice_id not in iids)
        for r in rows
    ):
        raise PaymentError(CHANGED, 409)
    # invoice money goes back into advances first, then the receipt leaves
    alloc.spill(db, actor, rows, None, None, source="payment_cancel")
    reverse_source(db, "customer_payment", p.id, actor=actor, reason=reason)
    _mark_cancelled(db, actor, p, reason)
    return p


# --- refunds --------------------------------------------------------------------


def record_refund(db: Session, actor: User | None, data: RefundIn) -> CustomerPayment:
    """Pay money back out of the customer's credit (at most all of it):
    credit rows shrink oldest payment first; `refund_sources` records how
    much came from each receipt. Takes the next `RFND` number."""
    if db.get(Customer, data.customer_id) is None:
        raise PaymentError("Customer not found", 422, ["body", "customer_id"])
    check_payment_date(data.payment_date)
    rows = alloc.lock_for(db, credit_of=data.customer_id).credit
    credit = sum((r.amount for r in rows), ZERO)
    if data.amount > credit:
        raise PaymentError(
            f"More than the customer's credit of ₹{credit}", 422, ["body", "amount"]
        )
    cheque = data.mode == "cheque"
    r = CustomerPayment(
        number=next_number(db, "customer_refund", data.payment_date),
        kind="refund",
        customer_id=data.customer_id,
        payment_date=data.payment_date,
        mode=data.mode,
        reference=data.reference,
        cheque_date=data.cheque_date if cheque else None,
        bank_name=data.bank_name if cheque else None,
        amount=data.amount,
        notes=data.notes,
        status="active",
        created_by=actor.id if actor else None,
    )
    db.add(r)
    db.flush()
    drawn: dict[uuid.UUID, Decimal] = {}
    need = data.amount
    for row in rows:
        if need <= 0:
            break
        take = min(row.amount, need)
        drawn[row.payment_id] = drawn.get(row.payment_id, ZERO) + take
        alloc.move(db, actor, row, take, None, source="refund")
        need -= take
    for pid, amount in drawn.items():
        db.add(RefundSource(refund_id=r.id, payment_id=pid, amount=amount))
    db.flush()
    post_refund(db, r, actor)
    _audit(
        db,
        actor,
        r,
        "create",
        after={
            "number": r.number,
            "kind": "refund",
            "customer_id": str(r.customer_id),
            "payment_date": r.payment_date.isoformat(),
            "mode": r.mode,
            "reference": r.reference,
            "amount": str(r.amount),
            "drawn": {str(k): str(v) for k, v in drawn.items()},
        },
    )
    return r


def cancel_refund(
    db: Session, actor: User | None, refund_id: uuid.UUID, reason: str | None
) -> CustomerPayment:
    """Credit goes back on the receipts the refund drew from (merged into
    their credit rows, or new ones); the number stays used."""
    reason = _reason(reason)
    r = db.get(CustomerPayment, refund_id)
    if r is None or r.kind != "refund":
        raise PaymentError("Refund not found", 404)
    sources = db.execute(
        select(RefundSource.payment_id, RefundSource.amount).where(
            RefundSource.refund_id == r.id
        )
    ).all()
    locked = alloc.lock_payments(db, [r.id, *(pid for pid, _ in sources)])
    if r.status != "active":
        raise PaymentError(f"Refund is {r.status}", 409)
    # validate every source before the first add: nothing moves on a refusal
    for pid, _ in sources:
        src = locked.get(pid)
        if src is None or src.kind == "refund" or src.status != "active":
            raise PaymentError(
                "A payment this refund drew from is no longer an active receipt",
                409,
            )
    back = sorted(
        sources,
        key=lambda s: (
            locked[s[0]].payment_date,
            locked[s[0]].created_at,
            locked[s[0]].number,
        ),
    )
    for pid, amount in back:
        alloc.add(db, actor, locked[pid], amount, "credit", source="refund_cancel")
    reverse_source(db, "customer_refund", r.id, actor=actor, reason=reason)
    _mark_cancelled(db, actor, r, reason)
    return r


# --- customer summary -----------------------------------------------------------


HISTORY_LIMIT = 50


def _open_orders(db: Session, customer_id: uuid.UUID) -> list[dict[str, Any]]:
    """The customer's confirmed / partly invoiced orders, oldest first, with
    what's invoiced, the advance held and the room for more advance."""
    out = []
    for o in db.scalars(
        select(SalesOrder)
        .where(
            SalesOrder.customer_id == customer_id,
            SalesOrder.status.in_(OPEN_ORDER_STATUSES),
        )
        .order_by(SalesOrder.order_date, SalesOrder.number)
    ):
        invoiced = alloc.issued_total(db, o.id)
        advance = alloc.order_advance(db, o.id)
        room = max(ZERO, (o.grand_total - invoiced - advance).quantize(ZERO))
        out.append(
            {
                "id": o.id,
                "number": o.number,
                "order_date": o.order_date,
                "grand_total": o.grand_total,
                "invoiced_total": invoiced,
                "advance": advance,
                "room_for_advance": room,
            }
        )
    return out


def customer_summary(db: Session, customer_id: uuid.UUID) -> dict[str, Any]:
    if db.get(Customer, customer_id) is None:
        raise PaymentError("Customer not found", 404)
    paid = (
        select(
            PaymentAllocation.sales_invoice_id.label("iid"),
            func.sum(PaymentAllocation.amount).label("paid"),
        )
        .where(PaymentAllocation.target == "invoice")
        .group_by(PaymentAllocation.sales_invoice_id)
        .subquery()
    )
    settled = alloc.settled_by_invoice()
    got = func.coalesce(paid.c.paid, 0)
    off = got + func.coalesce(settled.c.settled, 0)
    invoices = db.execute(
        select(
            SalesInvoice.id,
            SalesInvoice.number,
            SalesInvoice.invoice_date,
            SalesInvoice.grand_total,
            got,
            off,
        )
        .outerjoin(paid, paid.c.iid == SalesInvoice.id)
        .outerjoin(settled, settled.c.iid == SalesInvoice.id)
        .where(
            SalesInvoice.customer_id == customer_id,
            SalesInvoice.status == "issued",
            SalesInvoice.grand_total > off,
        )
        .order_by(SalesInvoice.invoice_date, SalesInvoice.number)
    ).all()
    history = db.scalars(
        select(CustomerPayment)
        .where(CustomerPayment.customer_id == customer_id)
        .order_by(
            CustomerPayment.payment_date.desc(),
            CustomerPayment.created_at.desc(),
            CustomerPayment.number.desc(),
        )
        .limit(HISTORY_LIMIT)
    )
    history_total = (
        db.scalar(
            select(func.count())
            .select_from(CustomerPayment)
            .where(CustomerPayment.customer_id == customer_id)
        )
        or 0
    )
    return {
        "outstanding": alloc.customer_outstanding(db, customer_id),
        "opening_due": alloc.customer_opening_due(db, customer_id),
        "advance_on_orders": alloc.customer_advance(db, customer_id),
        "credit": alloc.customer_credit(db, customer_id),
        "open_invoices": [
            {
                "id": iid,
                "number": number,
                "invoice_date": day,
                "total": total,
                "paid": Decimal(p).quantize(ZERO),
                "settled": (Decimal(off_total) - Decimal(p)).quantize(ZERO),
                "due": (total - off_total).quantize(ZERO),
            }
            for iid, number, day, total, p, off_total in invoices
        ],
        "open_orders": _open_orders(db, customer_id),
        "history_total": history_total,
        "history": [
            {
                "id": p.id,
                "number": p.number,
                "kind": p.kind,
                "payment_date": p.payment_date,
                "mode": p.mode,
                "reference": p.reference,
                "amount": p.amount,
                "status": p.status,
                "proof_missing": is_proof_missing(p),
            }
            for p in history
        ],
    }


# --- views ----------------------------------------------------------------------


def _numbers(
    db: Session, order_ids: set[uuid.UUID], invoice_ids: set[uuid.UUID]
) -> tuple[dict[uuid.UUID, str], dict[uuid.UUID, str | None]]:
    orders = (
        dict(
            db.execute(
                select(SalesOrder.id, SalesOrder.number).where(
                    SalesOrder.id.in_(order_ids)
                )
            ).all()
        )
        if order_ids
        else {}
    )
    invoices = (
        dict(
            db.execute(
                select(SalesInvoice.id, SalesInvoice.number).where(
                    SalesInvoice.id.in_(invoice_ids)
                )
            ).all()
        )
        if invoice_ids
        else {}
    )
    return orders, invoices


def _user_names(db: Session, ids: Iterable[uuid.UUID | None]) -> dict[uuid.UUID, str]:
    want = {i for i in ids if i is not None}
    if not want:
        return {}
    return dict(
        db.execute(select(User.id, User.full_name).where(User.id.in_(want))).all()
    )


def _refund_links(db: Session, p: CustomerPayment) -> list[dict[str, Any]]:
    """Refund: the receipts it drew from; receipt: the refunds that drew from
    it (any status)."""
    other = aliased(CustomerPayment)
    mine, theirs = (
        (RefundSource.refund_id, RefundSource.payment_id)
        if p.kind == "refund"
        else (RefundSource.payment_id, RefundSource.refund_id)
    )
    rows = db.execute(
        select(
            other.id,
            other.number,
            other.payment_date,
            RefundSource.amount,
            other.status,
        )
        .join(RefundSource, theirs == other.id)
        .where(mine == p.id)
        .order_by(*alloc.oldest_first(other))
    ).all()
    return [
        {"id": i, "number": n, "payment_date": d, "amount": a, "status": st}
        for i, n, d, a, st in rows
    ]


_TARGET_RANK = {"invoice": 0, "opening": 1, "order": 2}


def applied_sort_key(target: str, number: str | None) -> tuple[int, str]:
    """Invoices first (by number), then the opening balance, order advances,
    credit last."""
    return (_TARGET_RANK.get(target, 3), number or "")


def payment_view(db: Session, p: CustomerPayment) -> dict[str, Any]:
    allocs = list(
        db.scalars(
            select(PaymentAllocation)
            .where(PaymentAllocation.payment_id == p.id)
            .order_by(PaymentAllocation.created_at, PaymentAllocation.id)
        )
    )
    moves = list(
        db.scalars(
            select(PaymentAllocationMove)
            .where(PaymentAllocationMove.payment_id == p.id)
            .order_by(PaymentAllocationMove.seq)
        )
    )
    oids = {a.sales_order_id for a in allocs if a.sales_order_id} | {
        x for m in moves for x in (m.from_order_id, m.to_order_id) if x
    }
    iids = {a.sales_invoice_id for a in allocs if a.sales_invoice_id} | {
        x for m in moves for x in (m.from_invoice_id, m.to_invoice_id) if x
    }
    onum, inum = _numbers(db, oids, iids)
    names = _user_names(
        db, {p.created_by, p.cancelled_by, *(m.created_by for m in moves)}
    )
    c = db.get(Customer, p.customer_id)
    f = db.get(StoredFile, p.proof_file_id) if p.proof_file_id else None
    return {
        "id": p.id,
        "number": p.number,
        "kind": p.kind,
        "credit_note_id": p.credit_note_id,
        "customer_id": p.customer_id,
        "customer_name": customer_name(c) if c else "",
        "payment_date": p.payment_date,
        "mode": p.mode,
        "reference": p.reference,
        "cheque_date": p.cheque_date,
        "bank_name": p.bank_name,
        "amount": p.amount,
        "notes": p.notes,
        "status": p.status,
        "cancel_reason": p.cancel_reason,
        "cancelled_at": p.cancelled_at,
        "cancelled_by": p.cancelled_by,
        "cancelled_by_name": names.get(p.cancelled_by) if p.cancelled_by else None,
        "proof": (
            {
                "id": f.id,
                "original_name": f.original_name,
                "content_type": f.content_type,
                "size_bytes": f.size_bytes,
            }
            if f
            else None
        ),
        "proof_missing": is_proof_missing(p),
        "created_at": p.created_at,
        "created_by": p.created_by,
        "created_by_name": names.get(p.created_by) if p.created_by else None,
        "allocations": [
            {
                "id": a.id,
                "target": a.target,
                "sales_order_id": a.sales_order_id,
                "order_number": onum.get(a.sales_order_id)
                if a.sales_order_id
                else None,
                "sales_invoice_id": a.sales_invoice_id,
                "invoice_number": inum.get(a.sales_invoice_id)
                if a.sales_invoice_id
                else None,
                "amount": a.amount,
                "source": a.source,
                "created_at": a.created_at,
            }
            for a in sorted(
                allocs,
                key=lambda a: applied_sort_key(
                    a.target,
                    inum.get(a.sales_invoice_id)
                    if a.sales_invoice_id
                    else onum.get(a.sales_order_id)
                    if a.sales_order_id
                    else None,
                ),
            )
        ],
        "moves": [
            {
                "id": m.id,
                "from_target": m.from_target,
                "from_order_id": m.from_order_id,
                "from_order_number": onum.get(m.from_order_id)
                if m.from_order_id
                else None,
                "from_invoice_id": m.from_invoice_id,
                "from_invoice_number": inum.get(m.from_invoice_id)
                if m.from_invoice_id
                else None,
                "to_target": m.to_target,
                "to_order_id": m.to_order_id,
                "to_order_number": onum.get(m.to_order_id) if m.to_order_id else None,
                "to_invoice_id": m.to_invoice_id,
                "to_invoice_number": inum.get(m.to_invoice_id)
                if m.to_invoice_id
                else None,
                "amount": m.amount,
                "source": m.source,
                "created_at": m.created_at,
                "created_by": m.created_by,
                "created_by_name": names.get(m.created_by) if m.created_by else None,
            }
            for m in moves
        ],
        "refund_links": _refund_links(db, p),
    }


# --- list -----------------------------------------------------------------------


def list_payments(
    db: Session,
    *,
    kind: str | None,
    mode: str | None,
    customer_id: uuid.UUID | None,
    date_from: date | None,
    date_to: date | None,
    proof_missing: bool | None,
    status: str | None,
    q: str | None,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    """Newest first. `q` matches number, reference and customer name."""
    P = CustomerPayment
    name = customer_name_sql()
    conds: list[Any] = []
    if kind is not None:
        conds.append(P.kind == kind)
    if mode is not None:
        conds.append(P.mode == mode)
    if customer_id is not None:
        conds.append(P.customer_id == customer_id)
    if date_from is not None:
        conds.append(P.payment_date >= date_from)
    if date_to is not None:
        conds.append(P.payment_date <= date_to)
    if status is not None:
        conds.append(P.status == status)
    missing = (
        P.kind.not_in(("opening", "credit_note"))
        & (P.mode != "cash")
        & P.proof_file_id.is_(None)
    )
    if proof_missing is True:
        conds.append(missing)
    elif proof_missing is False:
        conds.append(~missing)
    term = (q or "").strip()
    if term:
        pat = f"%{escape_like(term)}%"
        conds.append(
            or_(
                P.number.ilike(pat, escape="\\"),
                P.reference.ilike(pat, escape="\\"),
                name.ilike(pat, escape="\\"),
            )
        )
    total = (
        db.scalar(
            select(func.count())
            .select_from(P)
            .join(Customer, Customer.id == P.customer_id)
            .where(*conds)
        )
        or 0
    )
    rows = db.execute(
        select(P, name)
        .join(Customer, Customer.id == P.customer_id)
        .where(*conds)
        .order_by(P.payment_date.desc(), P.number.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    applied = _applied(db, [p.id for p, _ in rows])
    return [
        {
            "id": p.id,
            "number": p.number,
            "kind": p.kind,
            "credit_note_id": p.credit_note_id,
            "customer_id": p.customer_id,
            "customer_name": cname,
            "payment_date": p.payment_date,
            "mode": p.mode,
            "reference": p.reference,
            "amount": p.amount,
            "status": p.status,
            "proof_missing": is_proof_missing(p),
            "applied_to": applied.get(p.id, []),
        }
        for p, cname in rows
    ], total


def _applied(
    db: Session, pids: list[uuid.UUID]
) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """Each receipt's allocations as (target, document number, amount); each
    refund's receipts drawn from as ("receipt", receipt number, amount)."""
    out: dict[uuid.UUID, list[dict[str, Any]]] = {}
    if not pids:
        return out
    src = aliased(CustomerPayment)
    drawn = db.execute(
        select(RefundSource.refund_id, src.number, RefundSource.amount)
        .join(src, src.id == RefundSource.payment_id)
        .where(RefundSource.refund_id.in_(pids))
        .order_by(RefundSource.refund_id, *alloc.oldest_first(src))
    ).all()
    for rid, number, amount in drawn:
        out.setdefault(rid, []).append(
            {"target": "receipt", "number": number, "amount": amount}
        )
    o, i = aliased(SalesOrder), aliased(SalesInvoice)
    rows = db.execute(
        select(PaymentAllocation, o.number, i.number)
        .outerjoin(o, o.id == PaymentAllocation.sales_order_id)
        .outerjoin(i, i.id == PaymentAllocation.sales_invoice_id)
        .where(PaymentAllocation.payment_id.in_(pids))
        .order_by(PaymentAllocation.created_at, PaymentAllocation.id)
    ).all()
    rows = sorted(
        rows, key=lambda r: applied_sort_key(r[0].target, r[1] or r[2])
    )  # stable: same document keeps its allocation order
    for a, onum, inum in rows:
        out.setdefault(a.payment_id, []).append(
            {"target": a.target, "number": onum or inum, "amount": a.amount}
        )
    return out


def payments_summary(db: Session) -> dict[str, Decimal]:
    """Dashboard figures: Σ due over issued invoices, unapplied credit, and
    active receipts / refunds dated this month."""
    paid = (
        select(
            PaymentAllocation.sales_invoice_id.label("iid"),
            func.sum(PaymentAllocation.amount).label("paid"),
        )
        .where(PaymentAllocation.target == "invoice")
        .group_by(PaymentAllocation.sales_invoice_id)
        .subquery()
    )
    settled = alloc.settled_by_invoice()
    outstanding = db.scalar(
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
        .where(SalesInvoice.status == "issued")
    )
    from app.ledgers.service import _opening_dues  # lazy: ledgers imports us

    opening = sum((left for _, left in _opening_dues(db, "customer").values()), ZERO)
    credit = db.scalar(
        select(func.sum(PaymentAllocation.amount)).where(
            PaymentAllocation.target == "credit"
        )
    )
    first = today_ist().replace(day=1)
    month = db.scalar(
        select(func.sum(CustomerPayment.amount)).where(
            CustomerPayment.kind == "receipt",
            CustomerPayment.status == "active",
            CustomerPayment.payment_date >= first,
            CustomerPayment.payment_date <= today_ist(),
        )
    )
    refunds = db.scalar(
        select(func.sum(CustomerPayment.amount)).where(
            CustomerPayment.kind == "refund",
            CustomerPayment.status == "active",
            CustomerPayment.payment_date >= first,
            CustomerPayment.payment_date <= today_ist(),
        )
    )
    return {
        "outstanding_receivables": (Decimal(outstanding or 0) + opening).quantize(ZERO),
        "credit_total": Decimal(credit or 0).quantize(ZERO),
        "receipts_this_month": Decimal(month or 0).quantize(ZERO),
        "refunds_this_month": Decimal(refunds or 0).quantize(ZERO),
    }
