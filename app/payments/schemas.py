import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

PaymentMode = Literal["cash", "upi", "bank_transfer", "cheque"]
PaymentKind = Literal["receipt", "refund"]
PaymentStatusName = Literal["active", "cancelled"]
AllocTarget = Literal["order", "invoice", "credit"]
AllocSource = Literal[
    "manual",
    "auto_issue",
    "invoice_cancel",
    "order_close",
    "order_cancel",
    "apply_credit",
    "reallocate",
    "order_edit",
    "refund",
    "refund_cancel",
    "payment_cancel",
]
InvoicePaymentStatus = Literal["unpaid", "partly_paid", "paid"]
Money = Annotated[
    Decimal,
    Field(gt=0, max_digits=14, decimal_places=2),
    AfterValidator(lambda v: v.quantize(Decimal("0.01"))),
]


class AllocIn(BaseModel):
    """Part of a receipt applied to one of the customer's open orders
    (advance) or issued invoices."""

    model_config = ConfigDict(extra="forbid")

    target: Literal["order", "invoice"]
    id: uuid.UUID
    amount: Money


class ReceiptIn(BaseModel):
    """POST body. Whatever `allocations` leave of `amount` becomes customer
    credit. `payment_date`: not in the future, this or the previous financial
    year. `cheque_date` / `bank_name` are kept for cheques only."""

    model_config = ConfigDict(extra="forbid")

    customer_id: uuid.UUID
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


class ApplyCreditIn(BaseModel):
    """`amount` defaults to the most that can go: min(customer credit, the
    invoice's due / the order's room for advance)."""

    model_config = ConfigDict(extra="forbid")

    amount: Money | None = None


class ApplyCreditOut(BaseModel):
    applied: Decimal
    credit_left: Decimal


class ReallocateIn(BaseModel):
    """Move `amount` of one of the payment's credit / order allocations to
    an open order (advance), an issued invoice or credit. `id`: the order /
    invoice; none for credit."""

    model_config = ConfigDict(extra="forbid")

    from_allocation_id: uuid.UUID
    amount: Money
    target: AllocTarget
    id: uuid.UUID | None = None


class CancelIn(BaseModel):
    """`reason` is required (422 when missing or blank)."""

    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str | None, Field(max_length=1000)] = None


class RefundIn(BaseModel):
    """Money paid back out of the customer's credit (at most the credit).
    `payment_date`: as for receipts."""

    model_config = ConfigDict(extra="forbid")

    customer_id: uuid.UUID
    payment_date: date
    mode: PaymentMode
    reference: Annotated[str | None, Field(max_length=100)] = None
    amount: Money
    notes: Annotated[str | None, Field(max_length=5000)] = None

    @field_validator("reference", "notes")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None


class RefundLinkOut(BaseModel):
    """On a refund: a receipt it drew credit from; on a receipt: a refund
    that drew from it. `amount` drawn; `status` of the linked record."""

    id: uuid.UUID
    number: str
    payment_date: date
    amount: Decimal
    status: PaymentStatusName


class ProofOut(BaseModel):
    id: uuid.UUID
    original_name: str
    content_type: str
    size_bytes: int


class AllocationOut(BaseModel):
    id: uuid.UUID
    target: AllocTarget
    sales_order_id: uuid.UUID | None
    order_number: str | None
    sales_invoice_id: uuid.UUID | None
    invoice_number: str | None
    amount: Decimal
    source: AllocSource
    created_at: datetime


class MoveOut(BaseModel):
    """`from_target` null = money arriving (recorded with the payment, or
    credit given back by a cancelled refund); `to_target` null = money
    leaving (payment cancelled, or paid out by a refund)."""

    id: uuid.UUID
    from_target: AllocTarget | None
    from_order_id: uuid.UUID | None
    from_order_number: str | None
    from_invoice_id: uuid.UUID | None
    from_invoice_number: str | None
    to_target: AllocTarget | None
    to_order_id: uuid.UUID | None
    to_order_number: str | None
    to_invoice_id: uuid.UUID | None
    to_invoice_number: str | None
    amount: Decimal
    source: AllocSource
    created_at: datetime
    created_by: uuid.UUID | None


class PaymentOut(BaseModel):
    id: uuid.UUID
    number: str
    kind: PaymentKind
    customer_id: uuid.UUID
    customer_name: str
    payment_date: date
    mode: PaymentMode
    reference: str | None
    cheque_date: date | None
    bank_name: str | None
    amount: Decimal
    notes: str | None
    status: PaymentStatusName
    cancel_reason: str | None
    cancelled_at: datetime | None
    cancelled_by: uuid.UUID | None
    proof: ProofOut | None
    proof_missing: bool
    created_at: datetime
    created_by: uuid.UUID | None
    allocations: list[AllocationOut]
    moves: list[MoveOut]
    refund_links: list[RefundLinkOut]


class AppliedOut(BaseModel):
    target: AllocTarget
    number: str | None
    amount: Decimal


class PaymentRow(BaseModel):
    id: uuid.UUID
    number: str
    kind: PaymentKind
    customer_id: uuid.UUID
    customer_name: str
    payment_date: date
    mode: PaymentMode
    reference: str | None
    amount: Decimal
    status: PaymentStatusName
    proof_missing: bool
    applied_to: list[AppliedOut]


class PaymentPage(BaseModel):
    items: list[PaymentRow]
    total: int


class DocPayment(BaseModel):
    """Money from one payment on an invoice (or, on an order, on the order
    and its invoices)."""

    id: uuid.UUID
    number: str
    payment_date: date
    mode: PaymentMode
    amount: Decimal


class OpenInvoiceOut(BaseModel):
    id: uuid.UUID
    number: str
    invoice_date: date
    total: Decimal
    paid: Decimal
    due: Decimal


class HistoryOut(BaseModel):
    id: uuid.UUID
    number: str
    kind: PaymentKind
    payment_date: date
    mode: PaymentMode
    reference: str | None
    amount: Decimal
    status: PaymentStatusName
    proof_missing: bool


class CustomerPaymentSummary(BaseModel):
    """`outstanding`: Σ due over issued invoices; `advance_on_orders`: money
    on the customer's orders; `credit`: unapplied money. `open_invoices`:
    issued with due > 0, oldest first; `history`: receipts and refunds,
    newest first."""

    outstanding: Decimal
    advance_on_orders: Decimal
    credit: Decimal
    open_invoices: list[OpenInvoiceOut]
    history: list[HistoryOut]


class PaymentsSummary(BaseModel):
    """Dashboard: Σ due over issued invoices, Σ unapplied customer credit,
    active receipts dated this month."""

    outstanding_receivables: Decimal
    credit_total: Decimal
    receipts_this_month: Decimal
