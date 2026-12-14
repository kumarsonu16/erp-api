import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

PartyKind = Literal["vendor", "customer"]
DocKind = Literal[
    "purchase_invoice",
    "sales_invoice",
    "vendor_payment",
    "customer_payment",
    "credit_note",
    "debit_note",
]


class LedgerParty(BaseModel):
    id: uuid.UUID
    kind: PartyKind
    name: str
    gstin: str | None
    address: list[str]


class LedgerPeriod(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: date = Field(alias="from")
    to: date


class LedgerRow(BaseModel):
    date: date
    doc_type: str  # "Bill", "Payment cancelled", "Settled for less", ...
    doc_kind: DocKind | None  # what `doc_id` is, for linking
    doc_number: str | None
    doc_id: uuid.UUID | None
    narration: str
    increase: Decimal  # raises what is owed (Bill / Invoice / Refund)
    decrease: Decimal  # lowers it (Paid / Received)
    balance: Decimal  # running; + = you owe (vendor) / owes you (customer)


class LedgerCurrent(BaseModel):
    due: Decimal
    overdue: Decimal
    advance: Decimal  # customers: advance on orders + credit


class OpenDocument(BaseModel):
    id: uuid.UUID | None  # None for the opening balance
    kind: DocKind | None
    number: str  # "Opening balance" for the opening due
    date: date | None
    due_date: date | None
    due: Decimal
    overdue: bool


class Ledger(BaseModel):
    party: LedgerParty
    period: LedgerPeriod
    opening_balance: Decimal
    rows: list[LedgerRow]
    closing_balance: Decimal
    current: LedgerCurrent
    open_documents: list[OpenDocument]


class SummaryRow(BaseModel):
    party_id: uuid.UUID
    name: str
    due: Decimal
    overdue: Decimal
    advance: Decimal  # customers: advance on orders + credit
    oldest_unpaid_date: date | None


class SummaryTotals(BaseModel):
    due: Decimal
    overdue: Decimal
    advance: Decimal


class SummaryPage(BaseModel):
    items: list[SummaryRow]
    total: int
    limit: int
    offset: int
    totals: SummaryTotals  # over every matching party, not just this page
