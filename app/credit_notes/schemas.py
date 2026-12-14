import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

NoteStatus = Literal["draft", "confirmed", "cancelled"]
Reason = Literal["returned", "damaged", "wrong_item", "other"]


def _blank(v: str | None) -> str | None:
    v = (v or "").strip()
    return v or None


class CreditNoteLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoice_line_id: uuid.UUID
    qty: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=3)]
    # the goods come back into stock (else: not resaleable; serials go to
    # defective, no stock movement)
    back_in_stock: bool = True
    # serial-tracked lines: the units coming back, sold on that invoice line
    # (exactly qty of them by confirm)
    serial_ids: Annotated[list[uuid.UUID], Field(max_length=1000)] = []


class _Header(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note_date: date | None = None  # defaults to today (IST) on create
    reason: Reason
    notes: Annotated[str | None, Field(max_length=2000)] = None
    lines: Annotated[list[CreditNoteLineIn], Field(min_length=1, max_length=500)]

    @field_validator("notes")
    @classmethod
    def _blank_notes(cls, v: str | None) -> str | None:
        return _blank(v)


class CreditNoteIn(_Header):
    """POST body: a draft against an issued invoice."""

    invoice_id: uuid.UUID


class CreditNoteUpdateIn(_Header):
    """PUT body: replaces the date, reason, notes and all lines of a draft
    (the invoice can't change)."""


class CreditNoteCancelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str, Field(min_length=1, max_length=1000)]

    @field_validator("reason")
    @classmethod
    def _need_reason(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("A reason is required")
        return v


class CreditNoteProduct(BaseModel):
    id: uuid.UUID
    name: str
    tracking_type: str


class CreditNoteSerial(BaseModel):
    id: uuid.UUID
    serial: str
    imei: str | None
    status: str


class CreditNoteInvoice(BaseModel):
    id: uuid.UUID
    number: str | None
    invoice_date: date | None
    grand_total: Decimal
    status: str


class CreditNoteLineOut(BaseModel):
    id: uuid.UUID
    line_no: int
    invoice_line_id: uuid.UUID
    invoice_line_no: int
    product: CreditNoteProduct
    description: str
    hsn_code: str | None
    unit: str
    qty: Decimal
    back_in_stock: bool
    unit_taxable: Decimal
    gst_rate: Decimal
    taxable: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    cess: Decimal
    total: Decimal
    # value of the stock that came back (back-in-stock lines, once confirmed)
    stock_value: Decimal | None
    # draft: the units picked; confirmed / cancelled: the units it took back
    serials: list[CreditNoteSerial]
    serials_required: bool


class CreditNoteWarning(BaseModel):
    code: str
    line_no: int | None
    message: str


class CreditNoteOut(BaseModel):
    id: uuid.UUID
    number: str | None
    status: NoteStatus
    invoice: CreditNoteInvoice
    customer_id: uuid.UUID
    customer_name: str
    note_date: date
    reason: Reason
    reason_label: str
    notes: str | None
    taxable_total: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    cess: Decimal
    round_off: Decimal
    total: Decimal
    # money: the customer payment entry (kind 'credit_note') holding the
    # credit, what of it is on the original invoice now and what is still
    # unapplied customer credit. Null on a draft.
    payment_id: uuid.UUID | None
    applied: Decimal | None
    credit_left: Decimal | None
    # the note's journal entry and its reversal (cancelled)
    journal_entry_id: uuid.UUID | None
    reversal_entry_id: uuid.UUID | None
    lines: list[CreditNoteLineOut]
    # draft only: what would stop confirm now
    warnings: list[CreditNoteWarning]
    created_at: datetime
    created_by: uuid.UUID | None
    confirmed_at: datetime | None
    confirmed_by: uuid.UUID | None
    cancelled_at: datetime | None
    cancelled_by: uuid.UUID | None
    cancel_reason: str | None


class CreditNoteRow(BaseModel):
    id: uuid.UUID
    number: str | None
    status: NoteStatus
    note_date: date
    invoice_id: uuid.UUID
    invoice_number: str | None
    customer_id: uuid.UUID
    customer_name: str
    reason: Reason
    total: Decimal
    created_at: datetime


class CreditNotePage(BaseModel):
    items: list[CreditNoteRow]
    total: int


class InvoiceReturnableLine(BaseModel):
    invoice_line_id: uuid.UUID
    line_no: int
    product: CreditNoteProduct
    description: str
    hsn_code: str | None
    unit: str
    unit_price: Decimal
    unit_taxable: Decimal
    gst_rate: Decimal
    invoiced_qty: Decimal
    returned_qty: Decimal  # on confirmed credit notes
    returnable_qty: Decimal
    # serial-tracked: units sold on this line that can come back now
    serials_returnable: list[CreditNoteSerial]
    # true when a note must pick serials for this line (units were sold on it)
    serials_required: bool


class InvoiceReturnable(BaseModel):
    invoice_id: uuid.UUID
    invoice_number: str | None
    invoice_date: date | None
    status: str
    customer_id: uuid.UUID
    customer_name: str
    lines: list[InvoiceReturnableLine]
