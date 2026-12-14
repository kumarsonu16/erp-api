import uuid
from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk

SERIAL_STATUSES = ("in_stock", "sold", "returned", "defective", "written_off")


class SerialUnit(UUIDPk, Timestamps, Base):
    __tablename__ = "serial_units"
    __table_args__ = (
        UniqueConstraint("product_id", "serial", name="uq_serial_units_product_serial"),
        Index(
            "uq_serial_units_product_imei",
            "product_id",
            "imei",
            unique=True,
            postgresql_where="imei IS NOT NULL",
        ),
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in SERIAL_STATUSES) + ")",
            name="ck_serial_units_status",
        ),
        CheckConstraint(
            "num_nonnulls(purchase_invoice_line_id, opening_stock_line_id,"
            " stock_adjustment_line_id) = 1",
            name="ck_serial_units_one_source",
        ),
        CheckConstraint(
            "imei IS NULL OR imei ~ '^[0-9]{15}$'", name="ck_serial_units_imei"
        ),
    )

    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id"), nullable=False, index=True
    )
    serial: Mapped[str] = mapped_column(String(100), nullable=False)
    imei: Mapped[str | None] = mapped_column(String(15))
    status: Mapped[str] = mapped_column(
        String(20), default="in_stock", server_default="in_stock", nullable=False
    )
    purchase_invoice_line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("purchase_invoice_lines.id", ondelete="RESTRICT"),
        index=True,
    )
    opening_stock_line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opening_stock_lines.id"), index=True
    )
    stock_adjustment_line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("stock_adjustment_lines.id"), index=True
    )
    # the adjustment 'out' line that took this unit out of stock (not a source)
    removed_by_adjustment_line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("stock_adjustment_lines.id"), index=True
    )
    # the credit note line that took this unit back from a customer (not a
    # source: the unit keeps its original one)
    credit_note_line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("credit_note_lines.id"), index=True
    )
    # the debit note line that sent this unit back to the vendor (not a source)
    returned_by_debit_note_line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("debit_note_lines.id"), index=True
    )
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("vendors.id")
    )
    purchase_date: Mapped[date | None] = mapped_column(Date)
    vendor_warranty_until: Mapped[date | None] = mapped_column(Date)
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("customers.id")
    )
    sold_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id")
    )
