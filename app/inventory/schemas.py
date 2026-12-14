import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Tracking = Literal["quantity", "serialized"]
WarrantyMonths = Annotated[int, Field(ge=0, le=120)]
Price = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
GstRate = Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]


class ProductMovementRow(BaseModel):
    created_at: datetime
    type: str
    qty: Decimal
    unit_cost: Decimal
    vendor_name: str | None
    invoice_id: uuid.UUID | None
    invoice_number: str | None
    opening_stock_entry_id: uuid.UUID | None = None
    opening_stock_number: str | None = None
    sales_invoice_id: uuid.UUID | None = None
    sales_invoice_number: str | None = None
    stock_adjustment_id: uuid.UUID | None = None
    stock_adjustment_number: str | None = None
    credit_note_id: uuid.UUID | None = None
    credit_note_number: str | None = None
    debit_note_id: uuid.UUID | None = None
    debit_note_number: str | None = None


class Ref(BaseModel):
    id: uuid.UUID
    name: str


class HsnRef(BaseModel):
    id: uuid.UUID
    code: str
    current_rate: Decimal | None


class OpenOrderRow(BaseModel):
    """An open sales order with lines for the product (totals per order)."""

    id: uuid.UUID
    number: str
    customer_name: str
    qty: Decimal = Field(description="Still to invoice (ordered - invoiced)")
    reserved_qty: Decimal


class ProductDetail(BaseModel):
    id: uuid.UUID
    name: str
    part_code: str | None
    brand: Ref | None
    category: Ref | None
    subcategory: Ref | None
    hsn: HsnRef | None
    unit: str
    gst_rate: Decimal
    status: str
    tracking_type: str
    warranty_months: int | None
    selling_price: Decimal | None
    serials_pending: int
    serial_count: int
    on_hand: Decimal
    reserved: Decimal
    available: Decimal
    avg_cost: Decimal
    can_delete: bool
    movements: list[ProductMovementRow]
    # true when a from/to filter matched more rows than the 500 returned
    movements_truncated: bool = False
    open_orders: list[OpenOrderRow]


class ProductUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    part_code: str | None = None
    brand_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    subcategory_id: uuid.UUID | None = None
    hsn_code_id: uuid.UUID | None = None
    unit: str | None = None
    gst_rate: GstRate | None = None
    status: Literal["active", "inactive"] | None = None
    tracking_type: Tracking | None = None
    warranty_months: WarrantyMonths | None = None
    selling_price: Price | None = None


class ProductCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    part_code: str | None = None
    unit: str
    gst_rate: GstRate
    hsn_code_id: uuid.UUID | None = None
    brand_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    subcategory_id: uuid.UUID | None = None
    tracking_type: Tracking = "quantity"
    warranty_months: WarrantyMonths | None = None
    selling_price: Price | None = None
