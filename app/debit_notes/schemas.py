import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

NoteStatus = Literal["draft", "confirmed", "cancelled"]
Reason = Literal["returned", "damaged", "excess", "other"]


def _blank(v: str | None) -> str | None:
    v = (v or "").strip()
    return v or None


class DebitNoteLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bill_line_id: uuid.UUID
    qty: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=3)]
    # serial-tracked lines: the units going back, received on that bill line
    # and still in stock (exactly qty of them by confirm)
    serial_ids: Annotated[list[uuid.UUID], Field(max_length=1000)] = []


class _Header(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note_date: date | None = None  # defaults to today (IST) on create
    reason: Reason
    notes: Annotated[str | None, Field(max_length=2000)] = None
    lines: Annotated[list[DebitNoteLineIn], Field(min_length=1, max_length=500)]

    @field_validator("notes")
    @classmethod
    def _blank_notes(cls, v: str | None) -> str | None:
        return _blank(v)


class DebitNoteIn(_Header):
    """POST body: a draft against a confirmed bill."""

    bill_id: uuid.UUID


class DebitNoteUpdateIn(_Header):
    """PUT body: replaces the date, reason, notes and all lines of a draft
    (the bill can't change)."""


class DebitNoteCancelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str, Field(min_length=1, max_length=1000)]

    @field_validator("reason")
    @classmethod
    def _need_reason(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("A reason is required")
        return v


class DebitNoteProduct(BaseModel):
    id: uuid.UUID
    name: str
    tracking_type: str


class DebitNoteSerial(BaseModel):
    id: uuid.UUID
    serial: str
    imei: str | None
    status: str


class DebitNoteBill(BaseModel):
    id: uuid.UUID
    number: str | None
    vendor_invoice_no: str | None
    invoice_date: date | None
    grand_total: Decimal | None
    status: str


class DebitNoteLineOut(BaseModel):
    id: uuid.UUID
    line_no: int
    bill_line_id: uuid.UUID
    bill_line_no: int
    product: DebitNoteProduct
    description: str
    hsn_code: str | None
    unit: str | None
    qty: Decimal
    unit_taxable: Decimal
    gst_rate: Decimal
    taxable: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    cess: Decimal
    total: Decimal
    # the bill line's unit cost: what the goods leave stock at
    unit_cost: Decimal
    # value of the stock that left (set once confirmed)
    stock_value: Decimal | None
    # draft: the units picked; confirmed / cancelled: the units it sent back
    serials: list[DebitNoteSerial]
    serials_required: bool


class DebitNoteWarning(BaseModel):
    code: str  # over_return | serials | stock | bill_not_confirmed
    line_no: int | None
    message: str


class DebitNoteOut(BaseModel):
    id: uuid.UUID
    number: str | None
    status: NoteStatus
    bill: DebitNoteBill
    vendor_id: uuid.UUID
    vendor_name: str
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
    # money: the vendor payment entry (kind 'debit_note') holding the
    # amount, what of it is on the original bill now and what is still the
    # vendor's unapplied advance. Null on a draft.
    payment_id: uuid.UUID | None
    applied: Decimal | None
    advance_left: Decimal | None
    # the note's journal entry and its reversal (cancelled)
    journal_entry_id: uuid.UUID | None
    reversal_entry_id: uuid.UUID | None
    lines: list[DebitNoteLineOut]
    # draft only: what would stop confirm now
    warnings: list[DebitNoteWarning]
    created_at: datetime
    created_by: uuid.UUID | None
    confirmed_at: datetime | None
    confirmed_by: uuid.UUID | None
    cancelled_at: datetime | None
    cancelled_by: uuid.UUID | None
    cancel_reason: str | None


class DebitNoteRow(BaseModel):
    id: uuid.UUID
    number: str | None
    status: NoteStatus
    note_date: date
    bill_id: uuid.UUID
    bill_number: str | None
    vendor_invoice_no: str | None
    vendor_id: uuid.UUID
    vendor_name: str
    reason: Reason
    total: Decimal
    created_at: datetime


class DebitNotePage(BaseModel):
    items: list[DebitNoteRow]
    total: int


class BillReturnableLine(BaseModel):
    bill_line_id: uuid.UUID
    line_no: int
    product: DebitNoteProduct
    description: str
    hsn_code: str | None
    unit: str | None
    rate: Decimal
    unit_taxable: Decimal
    gst_rate: Decimal
    billed_qty: Decimal
    returned_qty: Decimal  # on confirmed debit notes
    returnable_qty: Decimal
    # the product's stock free to send back now (on hand less reserved and
    # damaged, MAIN warehouse); a note can't take more than this
    free_qty: Decimal
    # serial-tracked: units received on this line still in stock and not on
    # another live debit note
    serials_returnable: list[DebitNoteSerial]
    # true when a note must pick serials for this line (units were received)
    serials_required: bool


class BillReturnable(BaseModel):
    bill_id: uuid.UUID
    bill_number: str | None
    vendor_invoice_no: str | None
    invoice_date: date | None
    status: str
    vendor_id: uuid.UUID | None
    vendor_name: str
    lines: list[BillReturnableLine]
