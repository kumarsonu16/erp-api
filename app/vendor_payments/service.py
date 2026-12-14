"""Vendor payments: record a payment (allocations to bills / the opening
balance, remainder to vendor advance), proof, views and list. Functions
flush; routers commit."""

import uuid
from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from app.accounting.posting import post_vendor_payment, reverse_source
from app.audit.service import record
from app.auth.models import User
from app.common.time import now_utc
from app.files.models import StoredFile
from app.files.service import save_upload
from app.files.storage import Storage
from app.numbering.service import next_number
from app.openings.due import get_opening
from app.payments.service import check_payment_date
from app.purchases.models import PurchaseInvoice
from app.sales.quotations import escape_like
from app.vendor_payments import allocations as alloc
from app.vendor_payments.allocations import ZERO, PaymentError
from app.vendor_payments.models import (
    VendorPayment,
    VendorPaymentAllocation,
    VendorPaymentMove,
)
from app.vendor_payments.schemas import ReallocateIn, VendorPaymentIn
from app.vendors.models import Vendor

NOT_PAYABLE_BILL = "Not a confirmed bill of this vendor"


def get_payment(db: Session, pid: uuid.UUID, *, lock: bool = False) -> VendorPayment:
    p = db.get(VendorPayment, pid, with_for_update=lock, populate_existing=lock)
    if p is None:
        raise PaymentError("Payment not found", 404)
    if lock:
        alloc.mark_locked(db, [p.id])
    return p


def is_proof_missing(p: VendorPayment) -> bool:
    return p.kind == "payment" and p.mode != "cash" and p.proof_file_id is None


def _audit(
    db: Session,
    actor: User | None,
    p: VendorPayment,
    action: str,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    record(
        db,
        actor=actor,
        action=f"vendor_payment.{action}",
        entity_type="vendor_payment",
        entity_id=p.id,
        before=before,
        after=after,
    )


# --- record ---------------------------------------------------------------------


def lock_bills(
    db: Session, bill_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, PurchaseInvoice]:
    """Bill rows FOR UPDATE in id order (the start of the lock order), fresh
    values. Missing ids are left out."""
    ids = sorted(set(bill_ids))
    if not ids:
        return {}
    return {
        b.id: b
        for b in db.scalars(
            select(PurchaseInvoice)
            .where(PurchaseInvoice.id.in_(ids))
            .order_by(PurchaseInvoice.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }


def _validate(
    db: Session, data: VendorPaymentIn, bills: dict[uuid.UUID, PurchaseInvoice]
) -> None:
    """Targets belong to the vendor and are open; caps against live figures
    (read under the bill locks)."""
    seen: set[tuple[str, uuid.UUID | None]] = set()
    for i, a in enumerate(data.allocations):
        here: list[str | int] = ["body", "allocations", i]
        key = (a.target, a.id if a.target == "bill" else None)
        if key in seen:
            raise PaymentError("Listed twice", 422, [*here, "id"])
        seen.add(key)
        if a.target == "bill":
            bill = bills.get(a.id)  # type: ignore[arg-type]
            if (
                bill is None
                or bill.vendor_id != data.vendor_id
                or bill.status != "confirmed"
            ):
                raise PaymentError(NOT_PAYABLE_BILL, 422, [*here, "id"])
            due = alloc.bill_due(db, bill)
            if due <= 0:
                raise PaymentError("Bill is already paid", 422, [*here, "id"])
            if a.amount > due:
                raise PaymentError(
                    f"More than the bill's due of ₹{due}", 422, [*here, "amount"]
                )
        else:
            due = alloc.vendor_opening_due(db, data.vendor_id)
            if due <= 0:
                raise PaymentError("No opening balance due", 422, [*here, "amount"])
            if a.amount > due:
                raise PaymentError(
                    f"More than the opening balance due of ₹{due}",
                    422,
                    [*here, "amount"],
                )


def record_payment(
    db: Session, actor: User | None, data: VendorPaymentIn
) -> VendorPayment:
    if db.get(Vendor, data.vendor_id) is None:
        raise PaymentError("Vendor not found", 422, ["body", "vendor_id"])
    check_payment_date(data.payment_date)
    allocated = sum((a.amount for a in data.allocations), ZERO)
    if allocated > data.amount:
        raise PaymentError(
            f"Applied ₹{allocated} is more than the amount paid",
            422,
            ["body", "allocations"],
        )
    bills = lock_bills(db, (a.id for a in data.allocations if a.target == "bill"))  # type: ignore[misc]
    if any(a.target == "opening" for a in data.allocations):
        # bills -> opening row -> payments: a replace / delete of the opening
        # balance waits for this payment (and vice versa)
        get_opening(db, "vendor", data.vendor_id, lock=True)
    _validate(db, data, bills)

    cheque = data.mode == "cheque"
    p = VendorPayment(
        number=next_number(db, "vendor_payment", data.payment_date),
        kind="payment",
        vendor_id=data.vendor_id,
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
    # every contended lock is held (bills, this payment); the allocation rows
    # below are the new payment's own, nobody else can see them yet. Posting
    # takes the journal counter, the last lock.
    post_vendor_payment(db, p, actor)
    day = data.payment_date  # money applied with the payment: its date
    for a in data.allocations:
        alloc.add(
            db,
            actor,
            p,
            a.amount,
            a.target,
            bill_id=a.id if a.target == "bill" else None,
            source="manual",
            entry_date=day,
        )
    if data.amount > allocated:
        alloc.add(
            db,
            actor,
            p,
            data.amount - allocated,
            "advance",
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
            "vendor_id": str(p.vendor_id),
            "payment_date": p.payment_date.isoformat(),
            "mode": p.mode,
            "reference": p.reference,
            "amount": str(p.amount),
        },
    )
    return p


# --- apply advance / re-allocate / cancel ---------------------------------------

CHANGED = "The payment changed meanwhile; reload and try again"


def _reason(reason: str | None) -> str:
    r = (reason or "").strip()
    if not r:
        raise PaymentError("Give a reason", 422, ["body", "reason"])
    return r


def apply_advance(db: Session, actor: User | None, bill_id: uuid.UUID) -> Decimal:
    """The vendor's advance pays the confirmed bill, oldest payment first, up
    to its due (`apply_advance`). Returns the amount applied."""
    bill = lock_bills(db, [bill_id]).get(bill_id)
    if bill is None:
        raise PaymentError("Bill not found", 404)
    if bill.status != "confirmed":
        raise PaymentError("Only a confirmed bill can take advance", 422)
    due = alloc.bill_due(db, bill)
    if due <= 0:
        raise PaymentError("Bill is already paid", 422)
    rows = alloc.lock_for(db, advance_of=bill.vendor_id).advance
    advance = sum((r.amount for r in rows), ZERO)
    if advance <= 0:
        raise PaymentError("The vendor has no advance", 422)
    applied = min(advance, due)
    alloc.spill(
        db, actor, rows, applied, "bill", bill_id=bill.id, source="apply_advance"
    )
    return applied


OPENING_SCREEN = "Use the opening balance screen"
_HOLDER_ACTION = {
    "opening": OPENING_SCREEN,
    "debit_note": "This advance comes from a debit note; cancel the debit note",
}
ADVANCE_HOLDERS = ("opening", "debit_note")


def _active_payment(p: VendorPayment, *, allow_holder: bool = False) -> None:
    """Payments are active and real. An advance holder (an opening balance
    or a debit note: no money of its own) is allowed only where a vendor's
    advance may move (`allow_holder`: re-allocate); it is never cancelled as
    a payment - its own document does that."""
    if p.kind in ADVANCE_HOLDERS and not allow_holder:
        raise PaymentError(_HOLDER_ACTION[p.kind], 409)
    if p.kind not in ("payment", *ADVANCE_HOLDERS):
        raise PaymentError(OPENING_SCREEN, 409)
    if p.status != "active":
        raise PaymentError(f"Payment is {p.status}", 409)


def reallocate(
    db: Session, actor: User | None, payment_id: uuid.UUID, data: ReallocateIn
) -> VendorPayment:
    """Move part of the payment's advance onto a confirmed bill of the same
    vendor (up to its due) or the opening balance (up to what is due). Money
    on a bill or the opening balance only leaves by cancelling the payment."""
    p = get_payment(db, payment_id)  # unlocked: bills come first
    _active_payment(p, allow_holder=True)
    a = db.get(VendorPaymentAllocation, data.from_allocation_id)
    here: list[str | int] = ["body", "from_allocation_id"]
    if a is None or a.payment_id != p.id:
        raise PaymentError("Not an allocation of this payment", 422, here)
    if a.target != "advance":
        raise PaymentError(
            "Money on a bill or the opening balance can't be moved", 422, here
        )
    if (data.target == "bill") != (data.id is not None):
        msg = "Give the bill's id" if data.target == "bill" else "No id needed"
        raise PaymentError(msg, 422, ["body", "id"])
    if data.target == "advance":
        raise PaymentError("It's already advance", 422, ["body", "target"])
    bills = lock_bills(db, [data.id] if data.id else [])
    if data.target == "opening":
        get_opening(db, "vendor", p.vendor_id, lock=True)
    alloc.lock_payments(db, [p.id])  # refreshes p
    _active_payment(p, allow_holder=True)
    a = db.scalar(
        select(VendorPaymentAllocation)
        .where(VendorPaymentAllocation.id == data.from_allocation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if a is None or a.target != "advance":
        raise PaymentError(CHANGED, 409)
    if data.amount > a.amount:
        raise PaymentError(
            f"More than the ₹{a.amount} on that allocation", 422, ["body", "amount"]
        )
    if data.target == "bill":
        bill = bills.get(data.id)  # type: ignore[arg-type]
        if bill is None or bill.vendor_id != p.vendor_id or bill.status != "confirmed":
            raise PaymentError(NOT_PAYABLE_BILL, 422, ["body", "id"])
        due = alloc.bill_due(db, bill)
        if data.amount > due:
            raise PaymentError(
                f"More than the bill's due of ₹{due}", 422, ["body", "amount"]
            )
    else:
        due = alloc.vendor_opening_due(db, p.vendor_id)
        if data.amount > due:
            raise PaymentError(
                f"More than the opening balance due of ₹{due}", 422, ["body", "amount"]
            )
    alloc.move(
        db,
        actor,
        a,
        data.amount,
        data.target,
        bill_id=data.id,
        source="reallocate",
    )
    return p


def cancel_payment(
    db: Session, actor: User | None, payment_id: uuid.UUID, reason: str | None
) -> VendorPayment:
    """All its money leaves its bills / opening balance / advance (history
    kept; money on a bill reverses Dr 1400 / Cr 2000, then the payment entry
    is reversed); the number stays used."""
    reason = _reason(reason)
    p = get_payment(db, payment_id)  # unlocked: bills come first
    _active_payment(p)
    bids = set(
        db.scalars(
            select(VendorPaymentAllocation.purchase_invoice_id).where(
                VendorPaymentAllocation.payment_id == p.id,
                VendorPaymentAllocation.purchase_invoice_id.is_not(None),
            )
        )
    )
    lock_bills(db, bids)
    alloc.lock_payments(db, [p.id])  # refreshes p
    _active_payment(p)
    rows = list(
        db.scalars(
            select(VendorPaymentAllocation)
            .where(VendorPaymentAllocation.payment_id == p.id)
            .order_by(VendorPaymentAllocation.created_at, VendorPaymentAllocation.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if any(r.purchase_invoice_id and r.purchase_invoice_id not in bids for r in rows):
        raise PaymentError(CHANGED, 409)
    alloc.spill(db, actor, rows, None, None, source="payment_cancel")
    reverse_source(db, "vendor_payment", p.id, actor=actor, reason=reason)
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
    return p


# --- proof ----------------------------------------------------------------------


def _require_active(p: VendorPayment) -> None:
    if p.status != "active":
        raise PaymentError(f"Payment is {p.status}; proof can't be changed", 409)
    if p.kind != "payment":
        raise PaymentError("This entry has no proof", 409)


def set_proof(
    db: Session,
    actor: User,
    p: VendorPayment,
    data: bytes,
    filename: str,
    storage: Storage | None = None,
    ip: str | None = None,
) -> VendorPayment:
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


def remove_proof(db: Session, actor: User, p: VendorPayment) -> VendorPayment:
    _require_active(p)
    before = str(p.proof_file_id) if p.proof_file_id else None
    p.proof_file_id = None
    db.flush()
    _audit(db, actor, p, "proof", {"proof_file_id": before}, {"proof_file_id": None})
    return p


# --- views ----------------------------------------------------------------------


def _bill_numbers(db: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, str | None]:
    if not ids:
        return {}
    return dict(
        db.execute(
            select(PurchaseInvoice.id, PurchaseInvoice.number).where(
                PurchaseInvoice.id.in_(ids)
            )
        ).all()
    )


def _user_names(db: Session, ids: Iterable[uuid.UUID | None]) -> dict[uuid.UUID, str]:
    want = {i for i in ids if i is not None}
    if not want:
        return {}
    return dict(
        db.execute(select(User.id, User.full_name).where(User.id.in_(want))).all()
    )


_TARGET_RANK = {"bill": 0, "opening": 1}


def applied_sort_key(target: str, number: str | None) -> tuple[int, str]:
    """Bills first (by number), then the opening balance, advance last."""
    return (_TARGET_RANK.get(target, 2), number or "")


def payment_view(db: Session, p: VendorPayment) -> dict[str, Any]:
    allocs = list(
        db.scalars(
            select(VendorPaymentAllocation)
            .where(VendorPaymentAllocation.payment_id == p.id)
            .order_by(VendorPaymentAllocation.created_at, VendorPaymentAllocation.id)
        )
    )
    moves = list(
        db.scalars(
            select(VendorPaymentMove)
            .where(VendorPaymentMove.payment_id == p.id)
            .order_by(VendorPaymentMove.seq)
        )
    )
    bids = {a.purchase_invoice_id for a in allocs if a.purchase_invoice_id} | {
        x for m in moves for x in (m.from_bill_id, m.to_bill_id) if x
    }
    nums = _bill_numbers(db, bids)
    names = _user_names(
        db, {p.created_by, p.cancelled_by, *(m.created_by for m in moves)}
    )
    v = db.get(Vendor, p.vendor_id)
    f = db.get(StoredFile, p.proof_file_id) if p.proof_file_id else None
    return {
        "id": p.id,
        "number": p.number,
        "kind": p.kind,
        "debit_note_id": p.debit_note_id,
        "vendor_id": p.vendor_id,
        "vendor_name": v.name if v else "",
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
                "purchase_invoice_id": a.purchase_invoice_id,
                "bill_number": nums.get(a.purchase_invoice_id)
                if a.purchase_invoice_id
                else None,
                "amount": a.amount,
                "source": a.source,
                "created_at": a.created_at,
            }
            for a in sorted(
                allocs,
                key=lambda a: applied_sort_key(
                    a.target,
                    nums.get(a.purchase_invoice_id) if a.purchase_invoice_id else None,
                ),
            )
        ],
        "moves": [
            {
                "id": m.id,
                "from_target": m.from_target,
                "from_bill_id": m.from_bill_id,
                "from_bill_number": nums.get(m.from_bill_id)
                if m.from_bill_id
                else None,
                "to_target": m.to_target,
                "to_bill_id": m.to_bill_id,
                "to_bill_number": nums.get(m.to_bill_id) if m.to_bill_id else None,
                "amount": m.amount,
                "source": m.source,
                "created_at": m.created_at,
                "created_by": m.created_by,
                "created_by_name": names.get(m.created_by) if m.created_by else None,
            }
            for m in moves
        ],
    }


# --- list -----------------------------------------------------------------------


def list_payments(
    db: Session,
    *,
    kind: str | None = None,
    mode: str | None = None,
    vendor_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    proof_missing: bool | None = None,
    status: str | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """Newest first. `q` matches number, reference and vendor name."""
    P = VendorPayment
    conds: list[Any] = []
    if kind is not None:
        conds.append(P.kind == kind)
    if mode is not None:
        conds.append(P.mode == mode)
    if vendor_id is not None:
        conds.append(P.vendor_id == vendor_id)
    if date_from is not None:
        conds.append(P.payment_date >= date_from)
    if date_to is not None:
        conds.append(P.payment_date <= date_to)
    if status is not None:
        conds.append(P.status == status)
    missing = (P.kind == "payment") & (P.mode != "cash") & P.proof_file_id.is_(None)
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
                Vendor.name.ilike(pat, escape="\\"),
            )
        )
    total = (
        db.scalar(
            select(func.count())
            .select_from(P)
            .join(Vendor, Vendor.id == P.vendor_id)
            .where(*conds)
        )
        or 0
    )
    rows = db.execute(
        select(P, Vendor.name)
        .join(Vendor, Vendor.id == P.vendor_id)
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
            "debit_note_id": p.debit_note_id,
            "vendor_id": p.vendor_id,
            "vendor_name": vname,
            "payment_date": p.payment_date,
            "mode": p.mode,
            "reference": p.reference,
            "amount": p.amount,
            "status": p.status,
            "proof_missing": is_proof_missing(p),
            "applied_to": applied.get(p.id, []),
        }
        for p, vname in rows
    ], total


def _applied(
    db: Session, pids: list[uuid.UUID]
) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """Each payment's allocations as (target, bill number, amount)."""
    out: dict[uuid.UUID, list[dict[str, Any]]] = {}
    if not pids:
        return out
    b = aliased(PurchaseInvoice)
    A = VendorPaymentAllocation
    rows = db.execute(
        select(A, b.number)
        .outerjoin(b, b.id == A.purchase_invoice_id)
        .where(A.payment_id.in_(pids))
        .order_by(A.created_at, A.id)
    ).all()
    rows = sorted(rows, key=lambda r: applied_sort_key(r[0].target, r[1]))
    for a, number in rows:
        out.setdefault(a.payment_id, []).append(
            {"target": a.target, "number": number, "amount": a.amount}
        )
    return out
