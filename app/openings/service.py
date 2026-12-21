"""Optional opening balances (one per vendor / customer). we_owe / they_owe
become an "opening" payable / receivable that payments can be applied to;
advance / credit are held by a payment row of kind 'opening' (no cash
journal, its entry is the party_opening one) with one advance / credit
allocation, so auto-pay, Apply credit, refunds and moves treat it like any
money.

Lock order: party opening row, then the party's payment rows (one
`lock_for`), the numbering sequence, the journal counter last. Functions
flush; routers commit."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.accounting.models import JournalEntry
from app.accounting.posting import post_party_opening
from app.accounting.service import reverse_journal
from app.audit.service import record
from app.auth.models import User
from app.common.time import now_utc, today_ist
from app.customers.models import Customer
from app.invoices.models import SalesInvoice
from app.numbering.service import next_number
from app.openings.due import OWED, ZERO, applied_to_opening, get_opening, opening_due
from app.openings.models import PartyOpeningBalance
from app.payments import allocations as palloc
from app.payments.models import CustomerPayment, PaymentAllocation
from app.purchases.models import PurchaseInvoice
from app.sales.quotations import QuotationError
from app.vendor_payments import allocations as valloc
from app.vendor_payments.models import VendorPayment, VendorPaymentAllocation
from app.vendors.models import Vendor

__all__ = [
    "delete_opening",
    "opening_due",
    "opening_view",
    "opening_warning",
    "set_opening",
]

IN_USE = (
    "Money has already been applied to this opening balance or drawn from it; "
    "undo that first"
)
DIRECTIONS = {"vendor": ("we_owe", "advance"), "customer": ("they_owe", "credit")}
# the allocation target an advance / credit holder keeps its money on
HELD = {"vendor": "advance", "customer": "credit"}


class OpeningError(QuotationError):
    pass


def _check_party(db: Session, party_type: str, party_id: uuid.UUID) -> None:
    model = Vendor if party_type == "vendor" else Customer
    if db.get(model, party_id) is None:
        raise OpeningError(f"{party_type.capitalize()} not found", 404)


def _holder_model(party_type: str):
    return VendorPayment if party_type == "vendor" else CustomerPayment


def _alloc_model(party_type: str):
    return VendorPaymentAllocation if party_type == "vendor" else PaymentAllocation


def _alloc_mod(party_type: str):
    return valloc if party_type == "vendor" else palloc


def _audit_after(o: PartyOpeningBalance) -> dict[str, Any]:
    return {
        "party_type": o.party_type,
        "party_id": str(o.party_id),
        "as_of": o.as_of.isoformat(),
        "amount": str(o.amount),
        "direction": o.direction,
        "holder_payment_id": str(o.holder_payment_id) if o.holder_payment_id else None,
    }


# --- figures --------------------------------------------------------------------


def _held(db: Session, o: PartyOpeningBalance) -> Decimal:
    """Money still sitting on the holder's advance / credit row."""
    if o.holder_payment_id is None:
        return ZERO
    A = _alloc_model(o.party_type)
    total = db.scalar(
        select(func.sum(A.amount)).where(
            A.payment_id == o.holder_payment_id, A.target == HELD[o.party_type]
        )
    )
    return Decimal(total or 0).quantize(ZERO)


def opening_warning(db: Session, o: PartyOpeningBalance) -> bool:
    """The party has confirmed bills / issued invoices dated before `as_of`."""
    if o.party_type == "vendor":
        q = select(PurchaseInvoice.id).where(
            PurchaseInvoice.vendor_id == o.party_id,
            PurchaseInvoice.status == "confirmed",
            PurchaseInvoice.invoice_date < o.as_of,
        )
    else:
        q = select(SalesInvoice.id).where(
            SalesInvoice.customer_id == o.party_id,
            SalesInvoice.status == "issued",
            SalesInvoice.invoice_date < o.as_of,
        )
    return db.scalar(q.limit(1)) is not None


def opening_view(
    db: Session, party_type: str, party_id: uuid.UUID
) -> dict[str, Any] | None:
    o = get_opening(db, party_type, party_id)
    if o is None:
        return None
    if o.direction == OWED[party_type]:
        due = opening_due(db, party_type, party_id)
        used = (o.amount - due).quantize(ZERO)
    else:
        due = ZERO
        used = (o.amount - _held(db, o)).quantize(ZERO)
    return {
        "id": o.id,
        "as_of": o.as_of,
        "amount": o.amount,
        "direction": o.direction,
        "due": due,
        "used": used,
        "editable": used == 0,
        "holder_payment_id": o.holder_payment_id,
        "warning": opening_warning(db, o),
    }


# --- journal --------------------------------------------------------------------


def _reverse_live(
    db: Session, actor: User, o: PartyOpeningBalance, reason: str
) -> None:
    """Reverse the opening's live entry (the same source id may carry earlier,
    already reversed entries from earlier replacements)."""
    entry = db.scalar(
        select(JournalEntry).where(
            JournalEntry.source_type == "party_opening",
            JournalEntry.source_id == o.id,
            JournalEntry.reverses_id.is_(None),
            JournalEntry.reversed_by_id.is_(None),
        )
    )
    if entry is not None:
        reverse_journal(db, entry.id, actor=actor, reason=reason)


# --- holder ---------------------------------------------------------------------


def _new_holder(
    db: Session, actor: User, o: PartyOpeningBalance
) -> VendorPayment | CustomerPayment:
    alloc = _alloc_mod(o.party_type)
    common = {
        "number": next_number(db, "opening_balance", o.as_of),
        "kind": "opening",
        "payment_date": o.as_of,
        "mode": None,
        "amount": o.amount,
        "notes": "Opening balance",
        "status": "active",
        "created_by": actor.id,
    }
    if o.party_type == "vendor":
        p = VendorPayment(vendor_id=o.party_id, **common)
    else:
        p = CustomerPayment(customer_id=o.party_id, **common)
    db.add(p)
    db.flush()
    alloc.lock_payments(db, [p.id])  # new row: lock order rule, no wait
    o.holder_payment_id = p.id
    alloc.add(
        db, actor, p, o.amount, HELD[o.party_type], source="manual", entry_date=o.as_of
    )
    return p


def _holder_untouched(db: Session, o: PartyOpeningBalance) -> bool:
    """The holder still has its one advance / credit row for its whole amount
    (nothing moved off it, nothing refunded)."""
    p = db.get(_holder_model(o.party_type), o.holder_payment_id)
    A = _alloc_model(o.party_type)
    rows = list(db.scalars(select(A).where(A.payment_id == o.holder_payment_id)))
    return (
        p is not None
        and len(rows) == 1
        and rows[0].target == HELD[o.party_type]
        and rows[0].amount == p.amount
    )


def _retire_holder(
    db: Session, actor: User, o: PartyOpeningBalance, reason: str
) -> None:
    """Its money leaves (history kept) and the holder is cancelled."""
    alloc = _alloc_mod(o.party_type)
    A = _alloc_model(o.party_type)
    p = db.get(_holder_model(o.party_type), o.holder_payment_id)
    assert p is not None
    rows = list(
        db.scalars(
            select(A)
            .where(A.payment_id == p.id)
            .order_by(A.created_at, A.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    alloc.spill(db, actor, rows, None, None, source="payment_cancel")
    p.status = "cancelled"
    p.cancel_reason = reason
    p.cancelled_at = now_utc()
    p.cancelled_by = actor.id
    db.flush()
    record(
        db,
        actor=actor,
        action=f"{o.party_type}_payment.cancel",
        entity_type=f"{o.party_type}_payment",
        entity_id=p.id,
        before={"status": "active"},
        after={"status": "cancelled", "reason": reason},
    )


def _lock_and_check_unused(
    db: Session, o: PartyOpeningBalance
) -> VendorPayment | CustomerPayment | None:
    """Lock the party's payments (one `lock_for`) and refuse (409) when money
    is on the opening balance's due or has left its holder. Returns the
    locked holder, if any."""
    alloc = _alloc_mod(o.party_type)
    if o.party_type == "vendor":
        got = alloc.lock_for(db, advance_of=o.party_id, opening_of=o.party_id)
    else:
        got = alloc.lock_for(db, credit_of=o.party_id, opening_of=o.party_id)
    if o.direction == OWED[o.party_type]:
        if got.opening or applied_to_opening(db, o.party_type, o.party_id, None) > 0:
            raise OpeningError(IN_USE, 409)
        return None
    if not _holder_untouched(db, o):
        raise OpeningError(IN_USE, 409)
    return got.payments.get(o.holder_payment_id)


# --- set / replace / delete -----------------------------------------------------


def set_opening(
    db: Session,
    actor: User,
    party_type: str,
    party_id: uuid.UUID,
    as_of: date,
    amount: Decimal,
    direction: str,
) -> PartyOpeningBalance:
    """Create the party's opening balance, or replace it (refused 409 once
    money is applied to its due or drawn from its holder): the old entry is
    reversed, the row / holder updated, the new entry posted."""
    if direction not in DIRECTIONS[party_type]:
        raise OpeningError(
            f"A {party_type}'s opening balance is "
            f"{' or '.join(DIRECTIONS[party_type])}",
            422,
            ["body", "direction"],
        )
    if as_of > today_ist():
        raise OpeningError(
            "Opening balance date can't be in the future", 422, ["body", "as_of"]
        )
    _check_party(db, party_type, party_id)
    o = get_opening(db, party_type, party_id, lock=True)
    if o is None:
        o = PartyOpeningBalance(
            party_type=party_type,
            party_id=party_id,
            as_of=as_of,
            amount=amount,
            direction=direction,
            created_by=actor.id,
        )
        db.add(o)
        try:
            with db.begin_nested():
                db.flush()  # the unique index serialises two creators
        except IntegrityError:
            raise OpeningError(
                "An opening balance was just set; reload and try again", 409
            ) from None
        if direction == HELD[party_type]:
            _new_holder(db, actor, o)
        post_party_opening(db, o, actor)
        record(
            db,
            actor=actor,
            action="party_opening.set",
            entity_type="party_opening",
            entity_id=o.id,
            after=_audit_after(o),
        )
        return o

    before = _audit_after(o)
    holder = _lock_and_check_unused(db, o)
    held = HELD[party_type]
    reason = "Opening balance changed"
    if o.direction == held and direction == held:
        # same holder: its money leaves and the new amount lands (history kept)
        assert holder is not None
        alloc = _alloc_mod(party_type)
        A = _alloc_model(party_type)
        rows = list(
            db.scalars(
                select(A)
                .where(A.payment_id == holder.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        alloc.spill(db, actor, rows, None, None, source="payment_cancel")
        holder.amount = amount
        holder.payment_date = as_of
        db.flush()
        alloc.add(db, actor, holder, amount, held, source="manual", entry_date=as_of)
    elif o.direction == held:
        _retire_holder(db, actor, o, reason)
        o.holder_payment_id = None
    o.as_of, o.amount, o.direction = as_of, amount, direction
    db.flush()
    if direction == held and o.holder_payment_id is None:
        _new_holder(db, actor, o)
    # every row lock is held: the journal counter comes last
    _reverse_live(db, actor, o, reason)
    post_party_opening(db, o, actor)
    record(
        db,
        actor=actor,
        action="party_opening.replace",
        entity_type="party_opening",
        entity_id=o.id,
        before=before,
        after=_audit_after(o),
    )
    return o


def delete_opening(
    db: Session, actor: User, party_type: str, party_id: uuid.UUID
) -> None:
    """Remove the opening balance (same refusal rule as replacing): its entry
    is reversed and an advance / credit holder is cancelled."""
    _check_party(db, party_type, party_id)
    o = get_opening(db, party_type, party_id, lock=True)
    if o is None:
        raise OpeningError("No opening balance set", 404)
    before = _audit_after(o)
    _lock_and_check_unused(db, o)
    reason = "Opening balance deleted"
    if o.holder_payment_id is not None:
        _retire_holder(db, actor, o, reason)
    _reverse_live(db, actor, o, reason)
    db.delete(o)
    db.flush()
    record(
        db,
        actor=actor,
        action="party_opening.delete",
        entity_type="party_opening",
        entity_id=o.id,
        before=before,
    )
