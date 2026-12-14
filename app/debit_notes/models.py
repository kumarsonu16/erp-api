import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk

STATUSES = ("draft", "confirmed", "cancelled")
DEBIT_REASONS = REASONS = ("returned", "damaged", "excess", "other")
REASON_LABELS = {
    "returned": "Goods returned",
    "damaged": "Damaged / defective",
    "excess": "Excess quantity",
    "other": "Other",
}


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _money() -> Mapped[Decimal]:
    return mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal(0), server_default="0"
    )


class DebitNote(UUIDPk, Timestamps, Base):
    """A debit note against one purchase bill; draft until confirmed (the
    number is taken at confirm)."""

    __tablename__ = "debit_notes"
    __table_args__ = (
        CheckConstraint(_in("status", STATUSES), name="ck_debit_notes_status"),
        CheckConstraint(_in("reason", REASONS), name="ck_debit_notes_reason"),
        CheckConstraint("total >= 0", name="ck_debit_notes_total"),
    )

    number: Mapped[str | None] = mapped_column(String(30), unique=True)
    bill_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("purchase_invoices.id"),
        nullable=False,
        index=True,
    )
    vendor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("vendors.id"), nullable=False, index=True
    )
    note_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    reason: Mapped[str] = mapped_column(String(30), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(20), default="draft", server_default="draft", nullable=False
    )
    taxable_total: Mapped[Decimal] = _money()
    cgst: Mapped[Decimal] = _money()
    sgst: Mapped[Decimal] = _money()
    igst: Mapped[Decimal] = _money()
    cess: Mapped[Decimal] = _money()
    round_off: Mapped[Decimal] = _money()
    total: Mapped[Decimal] = _money()
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id")
    )
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id")
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id")
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(Text)


class DebitNoteLine(UUIDPk, Base):
    __tablename__ = "debit_note_lines"
    __table_args__ = (
        UniqueConstraint(
            "debit_note_id", "position", name="uq_debit_note_lines_position"
        ),
        CheckConstraint("qty > 0", name="ck_debit_note_lines_qty"),
        CheckConstraint("unit_taxable >= 0", name="ck_debit_note_lines_unit"),
    )

    debit_note_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("debit_notes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    bill_line_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("purchase_invoice_lines.id"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id"), nullable=False, index=True
    )
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 3), nullable=False)
    # per unit, from the source line (taxable / qty)
    unit_taxable: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    gst_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal(0), server_default="0"
    )
    taxable: Mapped[Decimal] = _money()
    cgst: Mapped[Decimal] = _money()
    sgst: Mapped[Decimal] = _money()
    igst: Mapped[Decimal] = _money()
    cess: Mapped[Decimal] = _money()
    total: Mapped[Decimal] = _money()
    # inventory value of the stock moved, set when the note is confirmed
    stock_value: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class DebitNoteLineSerial(UUIDPk, Base):
    """A serial unit picked on (draft) or taken back by (confirmed /
    cancelled) a debit note line."""

    __tablename__ = "debit_note_line_serials"
    __table_args__ = (
        UniqueConstraint(
            "debit_note_line_id", "serial_unit_id", name="uq_debit_note_line_serials"
        ),
    )

    debit_note_line_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("debit_note_lines.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    serial_unit_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("serial_units.id"), nullable=False, index=True
    )
