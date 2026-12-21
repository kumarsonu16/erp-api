import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Identity,
    Index,
    Numeric,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk
from app.payments.models import PAYMENT_MODES, PAYMENT_STATUSES
from app.sales.models import _fk, _in

VENDOR_PAYMENT_KINDS = ("payment", "opening", "debit_note")
ALLOC_TARGETS = ("bill", "opening", "advance")
ALLOC_SOURCES = (
    "manual",
    "auto_confirm",
    "bill_cancel",
    "apply_advance",
    "reallocate",
    "payment_cancel",
)


def _target_check(target: str, bill: str) -> str:
    return (
        f"({target} = 'bill' AND {bill} IS NOT NULL) OR "
        f"({target} IN ('opening', 'advance') AND {bill} IS NULL)"
    )


def _end_check(end: str) -> str:
    """One end of a move: NULL with no bill (from: new money arriving; to:
    money leaving), or a target with exactly its bill id."""
    return (
        f"({end}_target IS NULL AND {end}_bill_id IS NULL)"
        f" OR ({end}_target IS NOT NULL AND ("
        + _target_check(f"{end}_target", f"{end}_bill_id")
        + "))"
    )


class VendorPayment(UUIDPk, Timestamps, Base):
    """A payment to a vendor. kind='opening' is the holder of an opening
    advance (no cash moved, no mode; its journal is the party_opening entry)."""

    __tablename__ = "vendor_payments"
    __table_args__ = (
        CheckConstraint(
            _in("kind", VENDOR_PAYMENT_KINDS), name="ck_vendor_payments_kind"
        ),
        CheckConstraint(
            f"(mode IS NOT NULL AND {_in('mode', PAYMENT_MODES)}) OR "
            "(kind IN ('opening', 'debit_note') AND mode IS NULL)",
            name="ck_vendor_payments_mode",
        ),
        CheckConstraint(
            "(kind = 'debit_note') = (debit_note_id IS NOT NULL)",
            name="ck_vendor_payments_debit_note",
        ),
        CheckConstraint(
            _in("status", PAYMENT_STATUSES), name="ck_vendor_payments_status"
        ),
        CheckConstraint("amount > 0", name="ck_vendor_payments_amount"),
        Index("ix_vendor_payments_vendor_date", "vendor_id", "payment_date"),
    )

    number: Mapped[str] = mapped_column(String(30), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(
        String(10), default="payment", server_default="payment", nullable=False
    )
    vendor_id: Mapped[uuid.UUID] = _fk("vendors.id")
    payment_date: Mapped[date] = mapped_column(Date, nullable=False)
    mode: Mapped[str | None] = mapped_column(String(20))
    reference: Mapped[str | None] = mapped_column(String(100))
    cheque_date: Mapped[date | None] = mapped_column(Date)
    bank_name: Mapped[str | None] = mapped_column(String(200))
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    proof_file_id: Mapped[uuid.UUID | None] = _fk("stored_files.id")
    # set iff kind='debit_note': the note whose advance this row holds
    debit_note_id: Mapped[uuid.UUID | None] = _fk("debit_notes.id", index=True)
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", nullable=False
    )
    cancel_reason: Mapped[str | None] = mapped_column(Text)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[uuid.UUID | None] = _fk("users.id")
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")


class VendorPaymentAllocation(UUIDPk, Base):
    __tablename__ = "vendor_payment_allocations"
    __table_args__ = (
        CheckConstraint(
            _in("target", ALLOC_TARGETS), name="ck_vendor_payment_allocations_target"
        ),
        CheckConstraint(
            _in("source", ALLOC_SOURCES), name="ck_vendor_payment_allocations_source"
        ),
        CheckConstraint("amount > 0", name="ck_vendor_payment_allocations_amount"),
        CheckConstraint(
            _target_check("target", "purchase_invoice_id"),
            name="ck_vendor_payment_allocations_target_fks",
        ),
        # a vendor's advance rows, oldest first (apply advance, auto-pay)
        Index(
            "ix_vendor_payment_allocations_advance",
            "payment_id",
            postgresql_where=text("target = 'advance'"),
        ),
    )

    payment_id: Mapped[uuid.UUID] = _fk(
        "vendor_payments.id", index=True, ondelete="CASCADE"
    )
    target: Mapped[str] = mapped_column(String(10), nullable=False)
    purchase_invoice_id: Mapped[uuid.UUID | None] = _fk(
        "purchase_invoices.id", index=True
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")


class VendorPaymentMove(UUIDPk, Base):
    """Append-only history of money moving between targets. `from_target`
    NULL = money arriving; `to_target` NULL = money leaving (payment
    cancelled)."""

    __tablename__ = "vendor_payment_moves"
    __table_args__ = (
        CheckConstraint(
            _in("from_target", ALLOC_TARGETS), name="ck_vendor_payment_moves_from"
        ),
        CheckConstraint(
            _in("to_target", ALLOC_TARGETS), name="ck_vendor_payment_moves_to"
        ),
        CheckConstraint(
            _in("source", ALLOC_SOURCES), name="ck_vendor_payment_moves_source"
        ),
        CheckConstraint("amount > 0", name="ck_vendor_payment_moves_amount"),
        CheckConstraint(_end_check("from"), name="ck_vendor_payment_moves_from_fks"),
        CheckConstraint(_end_check("to"), name="ck_vendor_payment_moves_to_fks"),
    )

    # insertion order (created_at is the transaction's start time)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False)
    payment_id: Mapped[uuid.UUID] = _fk(
        "vendor_payments.id", index=True, ondelete="CASCADE"
    )
    from_target: Mapped[str | None] = mapped_column(String(10))
    from_bill_id: Mapped[uuid.UUID | None] = _fk("purchase_invoices.id")
    to_target: Mapped[str | None] = mapped_column(String(10))
    to_bill_id: Mapped[uuid.UUID | None] = _fk("purchase_invoices.id")
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")
