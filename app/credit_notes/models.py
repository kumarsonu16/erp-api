import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk

STATUSES = ("draft", "confirmed", "cancelled")
CREDIT_REASONS = REASONS = ("returned", "damaged", "wrong_item", "other")
REASON_LABELS = {
    "returned": "Goods returned",
    "damaged": "Damaged in transit",
    "wrong_item": "Wrong item sent",
    "other": "Other",
}


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _money() -> Mapped[Decimal]:
    return mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal(0), server_default="0"
    )


class CreditNote(UUIDPk, Timestamps, Base):
    """A credit note against one sales invoice; draft until confirmed (the
    number is taken at confirm)."""

    __tablename__ = "credit_notes"
    __table_args__ = (
        CheckConstraint(_in("status", STATUSES), name="ck_credit_notes_status"),
        CheckConstraint(_in("reason", REASONS), name="ck_credit_notes_reason"),
        CheckConstraint("total >= 0", name="ck_credit_notes_total"),
    )

    number: Mapped[str | None] = mapped_column(String(30), unique=True)
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_invoices.id"), nullable=False, index=True
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("customers.id"), nullable=False, index=True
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


class CreditNoteLine(UUIDPk, Base):
    __tablename__ = "credit_note_lines"
    __table_args__ = (
        UniqueConstraint(
            "credit_note_id", "position", name="uq_credit_note_lines_position"
        ),
        CheckConstraint("qty > 0", name="ck_credit_note_lines_qty"),
        CheckConstraint("unit_taxable >= 0", name="ck_credit_note_lines_unit"),
    )

    credit_note_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("credit_notes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    invoice_line_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sales_invoice_lines.id"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id"), nullable=False, index=True
    )
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 3), nullable=False)
    # goods came back into stock (a restock movement and Dr 1200 / Cr 5000)
    back_in_stock: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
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


class CreditNoteLineSerial(UUIDPk, Base):
    """A serial unit picked on (draft) or taken back by (confirmed /
    cancelled) a credit note line."""

    __tablename__ = "credit_note_line_serials"
    __table_args__ = (
        UniqueConstraint(
            "credit_note_line_id", "serial_unit_id", name="uq_credit_note_line_serials"
        ),
    )

    credit_note_line_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("credit_note_lines.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    serial_unit_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("serial_units.id"), nullable=False, index=True
    )
