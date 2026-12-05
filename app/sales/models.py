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
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk

QUOTATION_STATUSES = (
    "draft",
    "sent",
    "accepted",
    "rejected",
    "converted",
    "cancelled",
)
ORDER_STATUSES = (
    "draft",
    "confirmed",
    "cancelled",
    "partly_invoiced",
    "invoiced",
    "closed",
)
# Orders that hold reservations and can still be edited / invoiced.
OPEN_ORDER_STATUSES = ("confirmed", "partly_invoiced")
INVOICE_STATUSES = ("draft", "issued", "cancelled")
RESERVATION_REASONS = (
    "confirm",
    "top_up",
    "edit",
    "release",
    "invoice",
    "invoice_cancel",
)


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _fk(target: str, *, index: bool = False, **kw: Any) -> Mapped[Any]:
    return mapped_column(UUID(as_uuid=True), ForeignKey(target, **kw), index=index)


def _money() -> Mapped[Decimal]:
    return mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal(0), server_default="0"
    )


class _Totals:
    taxable_total: Mapped[Decimal] = _money()
    cgst_total: Mapped[Decimal] = _money()
    sgst_total: Mapped[Decimal] = _money()
    igst_total: Mapped[Decimal] = _money()
    round_off: Mapped[Decimal] = _money()
    grand_total: Mapped[Decimal] = _money()


class _Line:
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    hsn_code: Mapped[str | None] = mapped_column(String(20))
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 3), nullable=False)
    unit: Mapped[str] = mapped_column(String(20), nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    discount_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal(0), server_default="0"
    )
    taxable_value: Mapped[Decimal] = _money()
    gst_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal(0), server_default="0"
    )
    gst_rate_manual: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    cgst: Mapped[Decimal] = _money()
    sgst: Mapped[Decimal] = _money()
    igst: Mapped[Decimal] = _money()
    line_total: Mapped[Decimal] = _money()


class Quotation(UUIDPk, Timestamps, _Totals, Base):
    __tablename__ = "quotations"
    __table_args__ = (
        CheckConstraint(_in("status", QUOTATION_STATUSES), name="ck_quotations_status"),
    )

    number: Mapped[str] = mapped_column(String(30), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), default="draft", server_default="draft", nullable=False
    )
    quote_date: Mapped[date] = mapped_column(Date, nullable=False)
    valid_until: Mapped[date] = mapped_column(Date, nullable=False)
    include_gst: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    customer_id: Mapped[uuid.UUID] = _fk("customers.id", index=True)
    customer_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    place_of_supply: Mapped[str | None] = mapped_column(String(2))
    seller_state_code: Mapped[str | None] = mapped_column(String(2))
    notes: Mapped[str | None] = mapped_column(Text)
    terms: Mapped[str | None] = mapped_column(Text)
    sales_order_id: Mapped[uuid.UUID | None] = _fk(
        "sales_orders.id", name="fk_quotations_sales_order", use_alter=True
    )
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")


class QuotationLine(UUIDPk, _Line, Base):
    __tablename__ = "quotation_lines"
    __table_args__ = (
        UniqueConstraint("quotation_id", "line_no", name="uq_quotation_lines_no"),
        CheckConstraint("qty > 0", name="ck_quotation_lines_qty"),
        CheckConstraint("unit_price >= 0", name="ck_quotation_lines_price"),
        CheckConstraint(
            "discount_pct BETWEEN 0 AND 100", name="ck_quotation_lines_discount"
        ),
    )

    quotation_id: Mapped[uuid.UUID] = _fk(
        "quotations.id", index=True, ondelete="CASCADE"
    )
    product_id: Mapped[uuid.UUID] = _fk("products.id", index=True)


class SalesOrder(UUIDPk, Timestamps, _Totals, Base):
    __tablename__ = "sales_orders"
    __table_args__ = (
        CheckConstraint(_in("status", ORDER_STATUSES), name="ck_sales_orders_status"),
        Index(
            "uq_sales_orders_quotation_id",
            "quotation_id",
            unique=True,
            postgresql_where=text("quotation_id IS NOT NULL"),
        ),
    )

    number: Mapped[str] = mapped_column(String(30), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), default="draft", server_default="draft", nullable=False
    )
    order_date: Mapped[date] = mapped_column(Date, nullable=False)
    customer_id: Mapped[uuid.UUID] = _fk("customers.id", index=True)
    customer_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    place_of_supply: Mapped[str | None] = mapped_column(String(2))
    seller_state_code: Mapped[str | None] = mapped_column(String(2))
    quotation_id: Mapped[uuid.UUID | None] = _fk("quotations.id")
    customer_po_number: Mapped[str | None] = mapped_column(String(100))
    expected_dispatch_date: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")
    confirmed_by: Mapped[uuid.UUID | None] = _fk("users.id")
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[uuid.UUID | None] = _fk("users.id")
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(Text)
    closed_by: Mapped[uuid.UUID | None] = _fk("users.id")
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    close_reason: Mapped[str | None] = mapped_column(Text)


class SalesOrderLine(UUIDPk, _Line, Base):
    __tablename__ = "sales_order_lines"
    __table_args__ = (
        UniqueConstraint("sales_order_id", "line_no", name="uq_sales_order_lines_no"),
        CheckConstraint("qty > 0", name="ck_sales_order_lines_qty"),
        CheckConstraint("unit_price >= 0", name="ck_sales_order_lines_price"),
        CheckConstraint(
            "discount_pct BETWEEN 0 AND 100", name="ck_sales_order_lines_discount"
        ),
        CheckConstraint(
            "invoiced_qty >= 0 AND invoiced_qty <= qty",
            name="ck_sales_order_lines_invoiced",
        ),
        CheckConstraint(
            "reserved_qty >= 0 AND reserved_qty <= qty - invoiced_qty",
            name="ck_sales_order_lines_reserved",
        ),
    )

    sales_order_id: Mapped[uuid.UUID] = _fk(
        "sales_orders.id", index=True, ondelete="CASCADE"
    )
    product_id: Mapped[uuid.UUID] = _fk("products.id", index=True)
    reserved_qty: Mapped[Decimal] = mapped_column(
        Numeric(14, 3), nullable=False, default=Decimal(0), server_default="0"
    )
    invoiced_qty: Mapped[Decimal] = mapped_column(
        Numeric(14, 3), nullable=False, default=Decimal(0), server_default="0"
    )


class StockReservation(UUIDPk, Base):
    """Audit trail of reservation changes; never touches stock_movements."""

    __tablename__ = "stock_reservations"
    __table_args__ = (
        CheckConstraint("qty_delta <> 0", name="ck_stock_reservations_delta"),
        CheckConstraint(
            _in("reason", RESERVATION_REASONS), name="ck_stock_reservations_reason"
        ),
    )

    sales_order_id: Mapped[uuid.UUID] = _fk("sales_orders.id", index=True)
    # SET NULL: a line removed from a confirmed order keeps its trail rows.
    order_line_id: Mapped[uuid.UUID | None] = _fk(
        "sales_order_lines.id", index=True, ondelete="SET NULL"
    )
    product_id: Mapped[uuid.UUID] = _fk("products.id", index=True)
    qty_delta: Mapped[Decimal] = mapped_column(Numeric(14, 3), nullable=False)
    reason: Mapped[str] = mapped_column(String(20), nullable=False)
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# Register the invoice tables whenever sales models load: stock_movements and
# sales_order_lines reference them (circular, hence the late import).
import app.invoices.models  # noqa: F401
