import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.payments.schemas import DocPayment

QuotationStatus = Literal[
    "draft", "sent", "accepted", "rejected", "converted", "cancelled"
]
QuotationFilter = Literal[
    "draft", "sent", "accepted", "rejected", "converted", "cancelled", "expired"
]


class QuotationLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # A stored line of this document (kept in place, with its rate and any
    # reservation); omitted for new lines.
    id: uuid.UUID | None = None
    product_id: uuid.UUID
    description: Annotated[str | None, Field(max_length=500)] = None
    qty: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=3)]
    unit_price: Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
    discount_pct: Annotated[
        Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)
    ] = Decimal(0)
    # Overrides the HSN/product rate for this line; null/omitted = automatic.
    gst_rate: Annotated[
        Decimal | None, Field(ge=0, le=100, max_digits=5, decimal_places=2)
    ] = None

    @field_validator("description")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None


class QuotationIn(BaseModel):
    """POST/PUT body. Lines are replaced. `notes` / `terms` left out keep
    their stored value on PUT (`terms` takes the company default on create);
    null or blank clears them."""

    model_config = ConfigDict(extra="forbid")

    customer_id: uuid.UUID
    quote_date: date | None = None
    valid_until: date | None = None
    include_gst: bool = True
    notes: Annotated[str | None, Field(max_length=5000)] = None
    terms: Annotated[str | None, Field(max_length=5000)] = None
    lines: Annotated[list[QuotationLineIn], Field(min_length=1, max_length=500)]

    @field_validator("notes", "terms")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None


class DocWarning(BaseModel):
    code: str
    line_no: int
    message: str


class QuotationLineOut(BaseModel):
    id: uuid.UUID | None = None
    line_no: int
    product_id: uuid.UUID
    description: str
    hsn_code: str | None
    qty: Decimal
    unit: str
    unit_price: Decimal
    discount_pct: Decimal
    taxable_value: Decimal
    gst_rate: Decimal
    gst_rate_manual: bool
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    line_total: Decimal
    cost: Decimal | None
    margin_pct: Decimal | None


class QuotationPreviewIn(QuotationIn):
    quotation_id: uuid.UUID | None = None


class QuotationPreview(BaseModel):
    quote_date: date
    valid_until: date
    include_gst: bool
    customer_id: uuid.UUID
    customer_name: str
    customer_snapshot: dict[str, Any] | None
    place_of_supply: str | None
    seller_state_code: str | None
    notes: str | None
    terms: str | None
    taxable_total: Decimal
    cgst_total: Decimal
    sgst_total: Decimal
    igst_total: Decimal
    round_off: Decimal
    grand_total: Decimal
    lines: list[QuotationLineOut]
    warnings: list[DocWarning]


class OrderRef(BaseModel):
    id: uuid.UUID
    number: str


class QuotationOut(QuotationPreview):
    id: uuid.UUID
    number: str
    status: QuotationStatus
    is_expired: bool
    sales_order: OrderRef | None
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class QuotationRow(BaseModel):
    id: uuid.UUID
    number: str
    quote_date: date
    valid_until: date
    customer_id: uuid.UUID
    customer_name: str
    status: QuotationStatus
    is_expired: bool
    include_gst: bool
    grand_total: Decimal  # excludes GST when include_gst is false


class QuotationPage(BaseModel):
    items: list[QuotationRow]
    total: int


# --- sales orders -----------------------------------------------------------

OrderStatus = Literal[
    "draft", "confirmed", "cancelled", "partly_invoiced", "invoiced", "closed"
]


class SalesOrderLineIn(QuotationLineIn):
    pass


class SalesOrderIn(BaseModel):
    """POST/PUT body. On PUT, header fields left out keep their stored value
    (null clears the optional ones); lines are replaced."""

    model_config = ConfigDict(extra="forbid")

    customer_id: uuid.UUID
    order_date: date | None = None
    customer_po_number: Annotated[str | None, Field(max_length=100)] = None
    expected_dispatch_date: date | None = None
    notes: Annotated[str | None, Field(max_length=5000)] = None
    lines: Annotated[list[SalesOrderLineIn], Field(min_length=1, max_length=500)]

    @field_validator("customer_po_number", "notes")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None


class SalesOrderPreviewIn(SalesOrderIn):
    sales_order_id: uuid.UUID | None = None


class SalesOrderCancelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str | None, Field(max_length=1000)] = None


class SalesOrderCloseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str | None, Field(max_length=1000)] = None


class SalesOrderLineOut(QuotationLineOut):
    reserved_qty: Decimal
    short_qty: Decimal
    available_now: Decimal
    invoiced_qty: Decimal
    remaining_qty: Decimal
    can_invoice_now: Decimal


class QuotationRef(BaseModel):
    id: uuid.UUID
    number: str


class SalesOrderPreview(BaseModel):
    order_date: date
    customer_id: uuid.UUID
    customer_name: str
    customer_snapshot: dict[str, Any] | None
    place_of_supply: str | None
    seller_state_code: str | None
    customer_po_number: str | None
    expected_dispatch_date: date | None
    notes: str | None
    taxable_total: Decimal
    cgst_total: Decimal
    sgst_total: Decimal
    igst_total: Decimal
    round_off: Decimal
    grand_total: Decimal
    lines: list[SalesOrderLineOut]
    warnings: list[DocWarning]
    has_shortfall: bool


class OrderInvoiceRef(BaseModel):
    id: uuid.UUID
    number: str | None
    status: Literal["draft", "issued", "cancelled"]
    invoice_date: date | None
    grand_total: Decimal


class SalesOrderOut(SalesOrderPreview):
    id: uuid.UUID
    number: str
    status: OrderStatus
    quotation: QuotationRef | None
    created_by: uuid.UUID | None
    confirmed_by: uuid.UUID | None
    confirmed_at: datetime | None
    cancelled_by: uuid.UUID | None
    cancelled_at: datetime | None
    cancel_reason: str | None
    closed_by: uuid.UUID | None
    closed_at: datetime | None
    close_reason: str | None
    invoices: list[OrderInvoiceRef]
    invoiced_total: Decimal  # sum of issued invoices
    # payment figures: all null when the caller lacks payments.view
    advance: Decimal | None = Field(description="Money held on the order as advance")
    received: Decimal | None = Field(
        description="Advance + money on this order's invoices"
    )
    payments: list[DocPayment] | None
    room_for_advance: Decimal | None = Field(
        description="Grand total - issued invoices - advance (≥ 0); 0 unless open"
    )
    unpaid_invoices_due: Decimal | None = Field(
        description="Σ due of this order's issued invoices"
    )
    customer_credit: Decimal | None = Field(
        description="The customer's unapplied credit (for Use credit as advance)"
    )
    open_draft_invoice_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class SalesOrderRow(BaseModel):
    id: uuid.UUID
    number: str
    order_date: date
    customer_id: uuid.UUID
    customer_name: str
    customer_po_number: str | None
    status: OrderStatus
    grand_total: Decimal
    has_shortfall: bool
    quotation_id: uuid.UUID | None


class SalesOrderPage(BaseModel):
    items: list[SalesOrderRow]
    total: int
