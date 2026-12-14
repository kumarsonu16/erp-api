import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator

from app.invoice_ai.schema import ExtractedInvoice, InvoiceData
from app.purchases.validation import Issue
from app.settlements.schemas import SettlementOut


class DraftUpdate(BaseModel):
    data: InvoiceData
    vendor_id: uuid.UUID | None = None
    line_product_ids: list[uuid.UUID | None] = []
    # Explicit "create new" overrides: beat any auto match (GSTIN/PAN, part code).
    new_vendor: bool = False
    line_new_product: list[bool] | None = None

    @model_validator(mode="after")
    def _choices_match_lines(self) -> Self:
        n = len(self.data.lines)
        if len(self.line_product_ids) != n:
            raise ValueError(
                "line_product_ids must have one entry per line "
                f"({len(self.line_product_ids)} given, {n} lines)"
            )
        if self.new_vendor and self.vendor_id is not None:
            raise ValueError("vendor_id must be null when new_vendor is true")
        if self.line_new_product is not None:
            if len(self.line_new_product) != n:
                raise ValueError(
                    "line_new_product must have one entry per line "
                    f"({len(self.line_new_product)} given, {n} lines)"
                )
            for i, (new, pid) in enumerate(
                zip(self.line_new_product, self.line_product_ids, strict=True)
            ):
                if new and pid is not None:
                    raise ValueError(
                        f"line_product_ids[{i}] must be null when "
                        f"line_new_product[{i}] is true"
                    )
        return self


class NameMatch(BaseModel):
    id: uuid.UUID
    name: str


class VendorSuggestion(BaseModel):
    vendor_id: uuid.UUID | None = None
    name: str | None = None
    matched_by: Literal["gstin", "pan", "chosen"] | None = None
    gstin_differs: bool = False
    inactive: bool = False
    name_matches: list[NameMatch] = []


class LineSuggestion(BaseModel):
    product_id: uuid.UUID | None = None
    product_name: str | None = None
    matched_by: Literal["part_code", "chosen"] | None = None
    inactive: bool = False
    # None when the line's HSN is blank or not a valid 4/6/8 digit code.
    hsn_in_master: bool | None = None
    hsn_code_id: uuid.UUID | None = None
    # Confirmed invoices only (false / 0 otherwise): the booked product is
    # serialized, units entered on the line, and qty - entered (never < 0).
    serialized: bool = False
    serials_entered: int = 0
    serials_pending: int = 0


InvoiceStatus = Literal["draft", "confirmed", "cancelled"]
BillPaymentStatus = Literal["unpaid", "partly_paid", "paid"]
BillRowPaymentStatus = Literal["unpaid", "partly_paid", "paid", "overdue"]
PaymentModeName = Literal["cash", "upi", "bank_transfer", "cheque"]


class BillPaymentOut(BaseModel):
    """Money from one vendor payment on the bill."""

    id: uuid.UUID
    number: str
    payment_date: date
    mode: PaymentModeName | None
    amount: Decimal


class DueDateIn(BaseModel):
    """`due_date` null clears it."""

    due_date: date | None


class CancelRequest(BaseModel):
    reason: str | None = None


class DebitNoteRef(BaseModel):
    id: uuid.UUID
    number: str | None  # null on a draft
    date: date
    total: Decimal
    status: Literal["draft", "confirmed", "cancelled"]


class DraftOut(BaseModel):
    id: uuid.UUID
    status: InvoiceStatus
    number: str | None
    file_id: uuid.UUID | None
    has_file: bool
    # Google Drive web link when the bill is stored there; null otherwise.
    file_url: str | None
    # booked at confirm; null on drafts (the extracted one is in `data`)
    due_date: date | None = None
    data: InvoiceData
    extracted: ExtractedInvoice | None
    extraction_error: str | None
    vendor: VendorSuggestion
    lines: list[LineSuggestion]
    errors: list[Issue]
    warnings: list[Issue]
    duplicate_of: str | None
    # Saved admin state, so the review screen can restore it exactly.
    has_corrections: bool
    new_vendor: bool
    line_new_product: list[bool]
    # Null unless status is "cancelled".
    cancelled_at: datetime | None
    cancelled_by_name: str | None
    cancel_reason: str | None
    # Cancel & correct links: the number of the invoice this draft/invoice
    # corrects, and the newest invoice correcting this one (its number, or
    # "Draft" while it is unconfirmed). Null when there is no such link.
    corrects_number: str | None
    corrected_by_number: str | None
    # Ids of the same two invoices, for linking.
    corrects_id: uuid.UUID | None
    corrected_by_id: uuid.UUID | None
    # Payment figures, null on drafts: paid / settled so far, what is still
    # due (0 once cancelled), status (confirmed only), and the vendor's
    # unapplied advance. `payments`: null when not loaded or the caller lacks
    # vendor_payments.view.
    paid: Decimal | None = None
    settled: Decimal | None = None
    due: Decimal | None = None
    payment_status: BillPaymentStatus | None = None
    overdue: bool = False
    vendor_advance: Decimal | None = None
    payments: list[BillPaymentOut] | None = None
    settlements: list[SettlementOut] | None = None
    debit_notes: list[DebitNoteRef] = Field(
        default_factory=list,
        description="Debit notes against this bill (any status), oldest first; "
        "empty on drafts",
    )


class CorrectRequest(BaseModel):
    reason: str | None = None


class CorrectOut(BaseModel):
    cancelled: DraftOut
    draft: DraftOut


class PurchaseInvoiceRow(BaseModel):
    id: uuid.UUID
    number: str | None
    status: InvoiceStatus
    vendor_name: str | None
    vendor_invoice_no: str | None
    invoice_date: date | None
    # booked at confirm (extracted / entered date, else vendor terms); null on drafts
    due_date: date | None = None
    grand_total: Decimal | None
    # confirmed bills only: what is still due, and the status ("overdue" =
    # due > 0 past the due date)
    due: Decimal | None = None
    payment_status: BillRowPaymentStatus | None = None
    created_at: datetime
    has_file: bool
    file_url: str | None


class PurchaseInvoicePage(BaseModel):
    items: list[PurchaseInvoiceRow]
    total: int
