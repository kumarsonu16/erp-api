"""Customer payments: record a receipt (allocations to orders / invoices,
remainder to credit), proof, views and list. Functions flush; routers
commit."""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from app.audit.service import record
from app.auth.models import User
from app.common.time import today_ist
from app.customers.models import Customer
from app.files.models import StoredFile
from app.files.service import save_upload
from app.files.storage import Storage
from app.invoices.models import SalesInvoice
from app.invoices.service import _fy_bounds
from app.numbering.service import next_number
from app.payments import allocations as alloc
from app.payments.allocations import ZERO, PaymentError
from app.payments.models import (
    CustomerPayment,
    PaymentAllocation,
    PaymentAllocationMove,
)
from app.payments.schemas import ReceiptIn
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
    return p.mode != "cash" and p.proof_file_id is None


def _check_date(d: date) -> None:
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


def _lock_targets(
    db: Session, data: ReceiptIn
) -> tuple[dict[uuid.UUID, SalesOrder], dict[uuid.UUID, SalesInvoice]]:
    """Lock every order (named, or behind a named invoice), then every
    invoice, each in id order (the global lock order)."""
    inv_ids = sorted({a.id for a in data.allocations if a.target == "invoice"})
    order_ids = {a.id for a in data.allocations if a.target == "order"}
    if inv_ids:
        order_ids |= set(
            db.scalars(
                select(SalesInvoice.sales_order_id).where(SalesInvoice.id.in_(inv_ids))
            )
        )
    orders = {
        o.id: o
        for o in db.scalars(
            select(SalesOrder)
            .where(SalesOrder.id.in_(sorted(order_ids)))
            .order_by(SalesOrder.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    invoices = {
        i.id: i
        for i in db.scalars(
            select(SalesInvoice)
            .where(SalesInvoice.id.in_(inv_ids))
            .order_by(SalesInvoice.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    return orders, invoices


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
        if a.target == "invoice":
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
    _check_date(data.payment_date)
    allocated = sum((a.amount for a in data.allocations), ZERO)
    if allocated > data.amount:
        raise PaymentError(
            f"Applied ₹{allocated} is more than the amount received",
            422,
            ["body", "allocations"],
        )
    orders, invoices = _lock_targets(db, data)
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
        )
    if data.amount > allocated:
        alloc.add(db, actor, p, data.amount - allocated, "credit", source="manual")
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
    c = db.get(Customer, p.customer_id)
    f = db.get(StoredFile, p.proof_file_id) if p.proof_file_id else None
    return {
        "id": p.id,
        "number": p.number,
        "kind": p.kind,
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
            for a in allocs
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
            }
            for m in moves
        ],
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
    missing = (P.mode != "cash") & P.proof_file_id.is_(None)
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
    """Each payment's allocations as (target, document number, amount)."""
    out: dict[uuid.UUID, list[dict[str, Any]]] = {}
    if not pids:
        return out
    o, i = aliased(SalesOrder), aliased(SalesInvoice)
    rows = db.execute(
        select(PaymentAllocation, o.number, i.number)
        .outerjoin(o, o.id == PaymentAllocation.sales_order_id)
        .outerjoin(i, i.id == PaymentAllocation.sales_invoice_id)
        .where(PaymentAllocation.payment_id.in_(pids))
        .order_by(PaymentAllocation.created_at, PaymentAllocation.id)
    ).all()
    for a, onum, inum in rows:
        out.setdefault(a.payment_id, []).append(
            {"target": a.target, "number": onum or inum, "amount": a.amount}
        )
    return out
