import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk

STATUSES = ("draft", "confirmed", "cancelled")


def _money() -> Mapped[Decimal | None]:
    return mapped_column(Numeric(14, 2))


class PurchaseInvoice(UUIDPk, Timestamps, Base):
    __tablename__ = "purchase_invoices"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft','confirmed','cancelled')",
            name="ck_purchase_invoices_status",
        ),
        Index(
            "uq_purchase_invoices_vendor_invoice_no",
            "vendor_id",
            "vendor_invoice_no_norm",
            unique=True,
            postgresql_where=text("status = 'confirmed'"),
        ),
    )

    number: Mapped[str | None] = mapped_column(String(30), unique=True)
    file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("stored_files.id"), nullable=True
    )
    corrects_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("purchase_invoices.id"), index=True
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="draft", server_default="draft"
    )
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("vendors.id"), index=True
    )
    vendor_invoice_no: Mapped[str | None] = mapped_column(String(100))
    vendor_invoice_no_norm: Mapped[str | None] = mapped_column(String(100))
    invoice_date: Mapped[date | None] = mapped_column(Date)
    due_date: Mapped[date | None] = mapped_column(Date)
    place_of_supply: Mapped[str | None] = mapped_column(String(100))
    irn: Mapped[str | None] = mapped_column(String(100))
    taxable: Mapped[Decimal | None] = _money()
    cgst: Mapped[Decimal | None] = _money()
    sgst: Mapped[Decimal | None] = _money()
    igst: Mapped[Decimal | None] = _money()
    other_charges: Mapped[Decimal | None] = _money()
    round_off: Mapped[Decimal | None] = _money()
    grand_total: Mapped[Decimal | None] = _money()
    # Raw provider output (ExtractedInvoice JSON); written only by extraction.
    extracted: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # Admin corrections: {"data": InvoiceData, "vendor_id", "line_product_ids"}.
    corrected: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    extraction_error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=False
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


class PurchaseInvoiceLine(UUIDPk, Base):
    __tablename__ = "purchase_invoice_lines"
    __table_args__ = (
        UniqueConstraint(
            "purchase_invoice_id", "line_no", name="uq_purchase_invoice_line_no"
        ),
    )

    purchase_invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("purchase_invoices.id", ondelete="CASCADE"),
        nullable=False,
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id"), nullable=False, index=True
    )
    description: Mapped[str] = mapped_column(Text, nullable=False)
    hsn: Mapped[str | None] = mapped_column(String(20))
    hsn_code_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("hsn_codes.id"), index=True
    )
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 3), nullable=False)
    unit: Mapped[str | None] = mapped_column(String(20))
    rate: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    discount: Mapped[Decimal | None] = _money()
    taxable: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    cgst_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    cgst_amount: Mapped[Decimal | None] = _money()
    sgst_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    sgst_amount: Mapped[Decimal | None] = _money()
    igst_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    igst_amount: Mapped[Decimal | None] = _money()
    cess: Mapped[Decimal | None] = _money()
    total: Mapped[Decimal | None] = _money()
