import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, UUIDPk
from app.sales.models import _fk, _in

PARTY_TYPES = ("vendor", "customer")
OPENING_DIRECTIONS = ("we_owe", "advance", "they_owe", "credit")


class PartyOpeningBalance(UUIDPk, Base):
    """What a party owed / was owed when the books started: at most one per
    party. vendor: we_owe | advance; customer: they_owe | credit. An advance
    or credit is held by a payment row of kind 'opening' (holder_payment_id)."""

    __tablename__ = "party_opening_balances"
    __table_args__ = (
        UniqueConstraint("party_type", "party_id", name="uq_party_opening_party"),
        CheckConstraint(
            _in("party_type", PARTY_TYPES), name="ck_party_opening_party_type"
        ),
        CheckConstraint(
            _in("direction", OPENING_DIRECTIONS), name="ck_party_opening_direction"
        ),
        CheckConstraint(
            "(party_type = 'vendor' AND direction IN ('we_owe', 'advance')) OR "
            "(party_type = 'customer' AND direction IN ('they_owe', 'credit'))",
            name="ck_party_opening_direction_party",
        ),
        CheckConstraint("amount > 0", name="ck_party_opening_amount"),
    )

    party_type: Mapped[str] = mapped_column(String(10), nullable=False)
    # vendors.id or customers.id by party_type, so no foreign key
    party_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    as_of: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    # the kind='opening' payment holding an advance / credit (no FK: it is a
    # vendor_payments or a customer_payments row by party_type)
    holder_payment_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")
