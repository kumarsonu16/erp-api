from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, PlainSerializer

Money = Annotated[
    Decimal, PlainSerializer(lambda v: f"{v:.2f}", return_type=str, when_used="json")
]


class DueOverdue(BaseModel):
    due: Money
    overdue: Money


class GstMonth(BaseModel):
    month: str  # YYYY-MM
    collected: Money
    paid: Money
    paid_to_govt: Money
    to_pay: Money
    credit_carried: Money


class CashBank(BaseModel):
    cash: Money
    bank: Money


class RecentCashRow(BaseModel):
    date: date
    label: str
    source_type: str | None
    source_id: str | None
    account: Literal["cash", "bank"]
    money_in: Money
    money_out: Money


class BusinessSummary(BaseModel):
    as_of: date
    receivables: DueOverdue
    payables: DueOverdue
    gst: GstMonth
    cash: CashBank
    gst_months: list[GstMonth]
    recent_cash: list[RecentCashRow]
