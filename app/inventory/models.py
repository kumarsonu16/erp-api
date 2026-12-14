import uuid
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk

MOVEMENT_TYPES = (
    "purchase_receipt",
    "sales_dispatch",
    "purchase_return",
    "sales_return",
    "manual_adjustment",
    "warehouse_transfer",
    "pc_assembly",
    "pc_disassembly",
    "opening_stock",
    "sales_cancel",
)


class Product(UUIDPk, Timestamps, Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint(
            "tracking_type IN ('quantity','serialized')",
            name="ck_products_tracking_type",
        ),
        CheckConstraint(
            "selling_price IS NULL OR selling_price >= 0",
            name="ck_products_selling_price",
        ),
        CheckConstraint(
            "warranty_months IS NULL OR (warranty_months BETWEEN 0 AND 120)",
            name="ck_products_warranty_months",
        ),
    )

    name: Mapped[str] = mapped_column(String(300), nullable=False)
    part_code: Mapped[str | None] = mapped_column(String(100), unique=True)
    brand_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brands.id"), index=True
    )
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("categories.id"), index=True
    )
    subcategory_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("categories.id"), index=True
    )
    hsn_code_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("hsn_codes.id"), index=True
    )
    unit: Mapped[str] = mapped_column(String(20), nullable=False, default="nos")
    gst_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal(0)
    )
    tracking_type: Mapped[str] = mapped_column(
        String(20), default="quantity", server_default="quantity", nullable=False
    )
    warranty_months: Mapped[int | None] = mapped_column(Integer)
    selling_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", nullable=False
    )


class Warehouse(UUIDPk, Timestamps, Base):
    __tablename__ = "warehouses"

    code: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)


class StockMovement(UUIDPk, Base):
    __tablename__ = "stock_movements"
    __table_args__ = (
        CheckConstraint("qty <> 0", name="ck_stock_movements_qty_nonzero"),
        CheckConstraint(
            "type IN (" + ", ".join(f"'{t}'" for t in MOVEMENT_TYPES) + ")",
            name="ck_stock_movements_type",
        ),
    )

    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id"), nullable=False, index=True
    )
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("warehouses.id"), nullable=False
    )
    type: Mapped[str] = mapped_column(String(30), nullable=False)
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 3), nullable=False)
    unit_cost: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("vendors.id")
    )
    purchase_invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("purchase_invoices.id")
    )
    opening_stock_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opening_stock_entries.id")
    )
    sales_invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sales_invoices.id", name="fk_stock_movements_sales_invoice_id"),
    )
    stock_adjustment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "stock_adjustments.id", name="fk_stock_movements_stock_adjustment_id"
        ),
        index=True,
    )
    credit_note_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("credit_notes.id", name="fk_stock_movements_credit_note_id"),
        index=True,
    )
    debit_note_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("debit_notes.id", name="fk_stock_movements_debit_note_id"),
        index=True,
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id")
    )
    created_at = Timestamps.created_at


class StockBalance(UUIDPk, Base):
    __tablename__ = "stock_balances"
    __table_args__ = (
        UniqueConstraint("product_id", "warehouse_id", name="uq_stock_balance"),
    )

    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id"), nullable=False
    )
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("warehouses.id"), nullable=False
    )
    on_hand: Mapped[Decimal] = mapped_column(
        Numeric(14, 3), nullable=False, default=Decimal(0), server_default="0"
    )
    reserved: Mapped[Decimal] = mapped_column(
        Numeric(14, 3), nullable=False, default=Decimal(0), server_default="0"
    )
    damaged: Mapped[Decimal] = mapped_column(
        Numeric(14, 3), nullable=False, default=Decimal(0), server_default="0"
    )
    avg_cost: Mapped[Decimal] = mapped_column(
        Numeric(14, 4), nullable=False, default=Decimal(0), server_default="0"
    )
