import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

QuotationStatus = Literal[
    "draft", "sent", "accepted", "rejected", "converted", "cancelled"
]
QuotationFilter = Literal[
    "draft", "sent", "accepted", "rejected", "converted", "cancelled", "expired"
]


class QuotationLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: uuid.UUID
    description: Annotated[str | None, Field(max_length=500)] = None
    qty: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=3)]
    unit_price: Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
    discount_pct: Annotated[
        Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)
    ] = Decimal(0)

    @field_validator("description")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None


class QuotationIn(BaseModel):
    """POST/PUT body (PUT replaces the whole document)."""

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
        if v is None:
            return None
        return v.strip()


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
    grand_total: Decimal


class QuotationPage(BaseModel):
    items: list[QuotationRow]
    total: int
