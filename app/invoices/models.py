import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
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
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk
from app.sales.models import INVOICE_STATUSES, _fk, _in, _money, _Totals


class SalesInvoice(UUIDPk, Timestamps, _Totals, Base):
    __tablename__ = "sales_invoices"
    __table_args__ = (
        CheckConstraint(
            _in("status", INVOICE_STATUSES), name="ck_sales_invoices_status"
        ),
        CheckConstraint(
            "status = 'draft' OR invoice_date IS NOT NULL",
            name="ck_sales_invoices_date",
        ),
        Index(
            "uq_sales_invoices_one_draft",
            "sales_order_id",
            unique=True,
            postgresql_where=text("status = 'draft'"),
        ),
    )

    number: Mapped[str | None] = mapped_column(String(30), unique=True)
    status: Mapped[str] = mapped_column(
        String(20), default="draft", server_default="draft", nullable=False
    )
    sales_order_id: Mapped[uuid.UUID] = _fk("sales_orders.id", index=True)
    customer_id: Mapped[uuid.UUID] = _fk("customers.id", index=True)
    customer_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    ship_to: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    place_of_supply: Mapped[str | None] = mapped_column(String(2))
    seller_state_code: Mapped[str | None] = mapped_column(String(2))
    # company details frozen at issue (the PDF of an issued invoice uses them)
    seller_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # bank account printed on the invoice; null on a draft = the default at
    # issue (issue stores the one it used)
    bank_account_id: Mapped[uuid.UUID | None] = _fk(
        "company_bank_accounts.id", index=True
    )
    # a draft keeps only a date the user chose; issue always sets one
    invoice_date: Mapped[date | None] = mapped_column(Date)
    # invoice_date + the customer's payment terms, set at issue
    due_date: Mapped[date | None] = mapped_column(Date)
    customer_po_number: Mapped[str | None] = mapped_column(String(100))
    irn: Mapped[str | None] = mapped_column(String(64))
    irn_ack_no: Mapped[str | None] = mapped_column(String(30))
    irn_ack_date: Mapped[date | None] = mapped_column(Date)
    eway_bill_number: Mapped[str | None] = mapped_column(String(20))
    eway_bill_date: Mapped[date | None] = mapped_column(Date)
    transporter_name: Mapped[str | None] = mapped_column(String(200))
    vehicle_number: Mapped[str | None] = mapped_column(String(30))
    notes: Mapped[str | None] = mapped_column(Text)
    terms: Mapped[str | None] = mapped_column(Text)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    issued_by: Mapped[uuid.UUID | None] = _fk("users.id")
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[uuid.UUID | None] = _fk("users.id")
    cancel_reason: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")
    updated_by: Mapped[uuid.UUID | None] = _fk("users.id")


class SalesInvoiceLine(UUIDPk, Base):
    __tablename__ = "sales_invoice_lines"
    __table_args__ = (
        UniqueConstraint("invoice_id", "line_no", name="uq_sales_invoice_lines_no"),
        CheckConstraint("qty > 0", name="ck_sales_invoice_lines_qty"),
        CheckConstraint("unit_price >= 0", name="ck_sales_invoice_lines_price"),
        CheckConstraint(
            "discount_pct BETWEEN 0 AND 100", name="ck_sales_invoice_lines_discount"
        ),
    )

    invoice_id: Mapped[uuid.UUID] = _fk(
        "sales_invoices.id", index=True, ondelete="CASCADE"
    )
    sales_order_line_id: Mapped[uuid.UUID] = _fk("sales_order_lines.id", index=True)
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    product_id: Mapped[uuid.UUID] = _fk("products.id", index=True)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    hsn_code: Mapped[str | None] = mapped_column(String(20))
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 3), nullable=False)
    unit: Mapped[str] = mapped_column(String(20), nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    discount_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal(0), server_default="0"
    )
    gst_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal(0), server_default="0"
    )
    gst_rate_manual: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    taxable_value: Mapped[Decimal] = _money()
    cgst: Mapped[Decimal] = _money()
    sgst: Mapped[Decimal] = _money()
    igst: Mapped[Decimal] = _money()
    line_total: Mapped[Decimal] = _money()
    unit_cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 4))


class SalesInvoiceLineSerial(UUIDPk, Base):
    __tablename__ = "sales_invoice_line_serials"
    __table_args__ = (
        UniqueConstraint(
            "line_id", "serial_unit_id", name="uq_sales_invoice_line_serial"
        ),
    )

    line_id: Mapped[uuid.UUID] = _fk(
        "sales_invoice_lines.id", index=True, ondelete="CASCADE"
    )
    serial_unit_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("serial_units.id"), index=True, nullable=False
    )
