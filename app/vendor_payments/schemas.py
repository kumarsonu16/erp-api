import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.payments.schemas import Money, PaymentMode, PaymentStatusName

VendorPaymentKind = Literal["payment", "opening", "debit_note"]
AllocTarget = Literal["bill", "opening", "advance"]
AllocSource = Literal[
    "manual",
    "auto_confirm",
    "bill_cancel",
    "apply_advance",
    "reallocate",
    "payment_cancel",
]


class AllocIn(BaseModel):
    """Part of a payment applied to one of the vendor's confirmed bills, or
    to the vendor's opening balance (`id` is then ignored / omitted)."""

    model_config = ConfigDict(extra="forbid")

    target: Literal["bill", "opening"]
    id: uuid.UUID | None = None
    amount: Money

    @model_validator(mode="after")
    def _bill_needs_id(self) -> Self:
        if self.target == "bill" and self.id is None:
            raise ValueError("A bill allocation needs the bill's id")
        return self


class VendorPaymentIn(BaseModel):
    """POST body. Whatever `allocations` leave of `amount` becomes vendor
    advance. `payment_date`: not in the future, this or the previous
    financial year. `cheque_date` / `bank_name` are kept for cheques only."""

    model_config = ConfigDict(extra="forbid")

    vendor_id: uuid.UUID
    payment_date: date
    mode: PaymentMode
    reference: Annotated[str | None, Field(max_length=100)] = None
    cheque_date: date | None = None
    bank_name: Annotated[str | None, Field(max_length=200)] = None
    amount: Money
    notes: Annotated[str | None, Field(max_length=5000)] = None
    allocations: Annotated[list[AllocIn], Field(max_length=200)] = []

    @field_validator("reference", "bank_name", "notes")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None


class ReallocateIn(BaseModel):
    """Move `amount` of the payment's advance allocation onto a confirmed bill
    (`id` = the bill) or the opening balance (no `id`)."""

    model_config = ConfigDict(extra="forbid")

    from_allocation_id: uuid.UUID
    amount: Money
    target: AllocTarget
    id: uuid.UUID | None = None


class ApplyAdvanceOut(BaseModel):
    applied: Decimal
    advance_left: Decimal
    due: Decimal


class ProofOut(BaseModel):
    id: uuid.UUID
    original_name: str
    content_type: str
    size_bytes: int


class AllocationOut(BaseModel):
    id: uuid.UUID
    target: AllocTarget
    purchase_invoice_id: uuid.UUID | None
    bill_number: str | None
    amount: Decimal
    source: AllocSource
    created_at: datetime


class MoveOut(BaseModel):
    """`from_target` null = money arriving (recorded with the payment);
    `to_target` null = money leaving (payment cancelled)."""

    id: uuid.UUID
    from_target: AllocTarget | None
    from_bill_id: uuid.UUID | None
    from_bill_number: str | None
    to_target: AllocTarget | None
    to_bill_id: uuid.UUID | None
    to_bill_number: str | None
    amount: Decimal
    source: AllocSource
    created_at: datetime
    created_by: uuid.UUID | None
    created_by_name: str | None


class VendorPaymentOut(BaseModel):
    id: uuid.UUID
    number: str
    kind: VendorPaymentKind
    # kind 'debit_note': the debit note whose advance this entry holds
    debit_note_id: uuid.UUID | None = None
    vendor_id: uuid.UUID
    vendor_name: str
    payment_date: date
    mode: PaymentMode | None
    reference: str | None
    cheque_date: date | None
    bank_name: str | None
    amount: Decimal
    notes: str | None
    status: PaymentStatusName
    cancel_reason: str | None
    cancelled_at: datetime | None
    cancelled_by: uuid.UUID | None
    cancelled_by_name: str | None
    proof: ProofOut | None
    proof_missing: bool
    created_at: datetime
    created_by: uuid.UUID | None
    created_by_name: str | None
    allocations: list[AllocationOut]
    moves: list[MoveOut]


class AppliedOut(BaseModel):
    """A payment's allocation: bill (with its number), opening balance or
    advance."""

    target: AllocTarget
    number: str | None
    amount: Decimal


class VendorPaymentRow(BaseModel):
    id: uuid.UUID
    number: str
    kind: VendorPaymentKind
    debit_note_id: uuid.UUID | None = None
    vendor_id: uuid.UUID
    vendor_name: str
    payment_date: date
    mode: PaymentMode | None
    reference: str | None
    amount: Decimal
    status: PaymentStatusName
    proof_missing: bool
    applied_to: list[AppliedOut]


class VendorPaymentPage(BaseModel):
    items: list[VendorPaymentRow]
    total: int
