import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.payments.schemas import (
    DocPayment,
    InvoicePaymentStatus,
    InvoiceRowPaymentStatus,
)
from app.sales.schemas import DocWarning, QuotationLineOut
from app.settlements.schemas import SettlementOut

InvoiceStatus = Literal["draft", "issued", "cancelled"]


class InvoiceLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sales_order_line_id: uuid.UUID
    qty: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=3)]
    serial_unit_ids: Annotated[list[uuid.UUID], Field(max_length=5000)] = []


class InvoiceIn(BaseModel):
    """POST/PUT body for a draft. Lines are replaced; header fields left out
    keep their stored value on PUT (`terms` takes the company default on
    create); null or blank clears them. A draft keeps only an `invoice_date`
    the client sent (null = decide at issue: body date, else today); it must
    fall in this or the previous financial year."""

    model_config = ConfigDict(extra="forbid")

    invoice_date: date | None = None
    transporter_name: Annotated[str | None, Field(max_length=200)] = None
    vehicle_number: Annotated[str | None, Field(max_length=30)] = None
    notes: Annotated[str | None, Field(max_length=5000)] = None
    terms: Annotated[str | None, Field(max_length=5000)] = None
    bank_account_id: uuid.UUID | None = Field(
        default=None,
        description="Bank account printed on the invoice; null = the default",
    )
    lines: Annotated[list[InvoiceLineIn], Field(min_length=1, max_length=500)]

    @field_validator("transporter_name", "vehicle_number", "notes", "terms")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None


class InvoiceReferencesIn(BaseModel):
    """PUT body for an issued invoice: reference fields only. Fields left out
    keep their stored value; null or blank clears them."""

    model_config = ConfigDict(extra="forbid")

    irn: Annotated[str | None, Field(max_length=64)] = None
    irn_ack_no: Annotated[str | None, Field(max_length=30)] = None
    irn_ack_date: date | None = None
    eway_bill_number: Annotated[str | None, Field(max_length=20)] = None
    eway_bill_date: date | None = None
    transporter_name: Annotated[str | None, Field(max_length=200)] = None
    vehicle_number: Annotated[str | None, Field(max_length=30)] = None
    notes: Annotated[str | None, Field(max_length=5000)] = None

    @field_validator(
        "irn",
        "irn_ack_no",
        "eway_bill_number",
        "transporter_name",
        "vehicle_number",
        "notes",
    )
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None


class InvoiceIssueIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoice_date: date | None = None


class InvoiceCancelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str | None, Field(max_length=1000)] = None


class InvoicePreviewIn(InvoiceIn):
    sales_order_id: uuid.UUID


class SerialRef(BaseModel):
    id: uuid.UUID
    serial: str
    imei: str | None
    status: str


class InvoiceLineOut(QuotationLineOut):
    sales_order_line_id: uuid.UUID
    serials: list[SerialRef]


class OrderRef(BaseModel):
    id: uuid.UUID
    number: str


class InvoicePreview(BaseModel):
    sales_order: OrderRef
    customer_id: uuid.UUID
    customer_name: str
    customer_snapshot: dict[str, Any] | None
    ship_to: dict[str, Any] | None
    place_of_supply: str | None
    seller_state_code: str | None
    invoice_date: date | None = Field(
        description="Null on a draft saved without a date (issue uses today)"
    )
    customer_po_number: str | None
    transporter_name: str | None
    vehicle_number: str | None
    notes: str | None
    terms: str | None
    bank_account_id: uuid.UUID | None = Field(
        description="The invoice's own pick (null = the default at issue); "
        "issue stores the one it used"
    )
    bank_account_label: str | None = Field(
        description="The account that prints (the pick, else the current "
        "default); null when the company has no bank account"
    )
    taxable_total: Decimal
    cgst_total: Decimal
    sgst_total: Decimal
    igst_total: Decimal
    round_off: Decimal
    grand_total: Decimal
    lines: list[InvoiceLineOut]
    warnings: list[DocWarning]


class CreditNoteRef(BaseModel):
    id: uuid.UUID
    number: str | None  # null on a draft
    date: date
    total: Decimal
    status: Literal["draft", "confirmed", "cancelled"]


class InvoiceOut(InvoicePreview):
    id: uuid.UUID
    due_date: date | None = Field(
        description="Invoice date + customer payment terms, set at issue"
    )
    # payment figures: all null when the caller lacks payments.view
    paid: Decimal | None = Field(description="Σ money applied to this invoice")
    settled: Decimal | None = Field(
        description="Σ active settlements (settled for less)"
    )
    settlements: list[SettlementOut] | None = Field(
        description="Active settlements, oldest first"
    )
    due: Decimal | None = Field(
        description="grand total - paid - settled; 0 unless issued"
    )
    payment_status: InvoicePaymentStatus | None = Field(
        description="Null unless issued (or without payments.view)"
    )
    payments: list[DocPayment] | None
    customer_credit: Decimal | None = Field(
        description="The customer's unapplied credit (for Apply credit)"
    )
    number: str | None
    status: InvoiceStatus
    irn: str | None
    irn_ack_no: str | None
    irn_ack_date: date | None
    eway_bill_number: str | None
    eway_bill_date: date | None
    issued_at: datetime | None
    issued_by: uuid.UUID | None
    cancelled_at: datetime | None
    cancelled_by: uuid.UUID | None
    cancel_reason: str | None
    credit_notes: list[CreditNoteRef] = Field(
        description="Credit notes against this invoice (any status), oldest first"
    )
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class InvoiceRow(BaseModel):
    id: uuid.UUID
    number: str | None
    status: InvoiceStatus
    invoice_date: date | None
    due_date: date | None  # invoice date + customer terms, set at issue
    customer_id: uuid.UUID
    customer_name: str
    sales_order_id: uuid.UUID
    order_number: str
    grand_total: Decimal
    due: Decimal | None  # 0 unless issued; null without payments.view
    # null unless issued; null without payments.view
    payment_status: InvoiceRowPaymentStatus | None


class InvoicePage(BaseModel):
    items: list[InvoiceRow]
    total: int
