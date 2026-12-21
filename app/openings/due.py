"""Figures and the row lock for a party's opening balance. Kept free of
service imports so the payment allocation modules can use them."""

import uuid
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.openings.models import PartyOpeningBalance
from app.payments.models import CustomerPayment, PaymentAllocation
from app.vendor_payments.models import VendorPayment, VendorPaymentAllocation

ZERO = Decimal("0.00")
OWED = {"vendor": "we_owe", "customer": "they_owe"}


def get_opening(
    db: Session, party_type: str, party_id: uuid.UUID, *, lock: bool = False
) -> PartyOpeningBalance | None:
    """The party's opening balance row; `lock` takes it FOR UPDATE with fresh
    values (after document rows, before payment rows)."""
    q = select(PartyOpeningBalance).where(
        PartyOpeningBalance.party_type == party_type,
        PartyOpeningBalance.party_id == party_id,
    )
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    return db.scalar(q)


def applied_to_opening(
    db: Session, party_type: str, party_id: uuid.UUID, holder_id: uuid.UUID | None
) -> Decimal:
    """Σ money allocated to the party's opening balance due (holder
    excluded)."""
    if party_type == "vendor":
        A, P, owner = VendorPaymentAllocation, VendorPayment, VendorPayment.vendor_id
    else:
        A, P, owner = PaymentAllocation, CustomerPayment, CustomerPayment.customer_id
    q = (
        select(func.sum(A.amount))
        .join(P, P.id == A.payment_id)
        .where(A.target == "opening", owner == party_id)
    )
    if holder_id is not None:
        q = q.where(P.id != holder_id)
    return Decimal(db.scalar(q) or 0).quantize(ZERO)


def opening_due(db: Session, party_type: str, party_id: uuid.UUID) -> Decimal:
    """What is still owed on the party's opening balance (we_owe / they_owe):
    amount - money applied to it. 0 when none, or an advance / credit."""
    row = get_opening(db, party_type, party_id)
    if row is None or row.direction != OWED[party_type]:
        return ZERO
    return max(
        ZERO,
        (row.amount - applied_to_opening(db, party_type, party_id, None)).quantize(
            ZERO
        ),
    )
