import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Account = Literal["cash", "bank", "both"]


class CashReportRow(BaseModel):
    date: date
    label: str
    source_type: str | None
    source_id: uuid.UUID | None
    party: str | None
    account: Literal["cash", "bank"]
    money_in: Decimal
    money_out: Decimal
    balance: Decimal


class CashKind(BaseModel):
    kind: Literal["receipts", "refunds", "supplier_payments", "gst_paid", "other"]
    label: str
    money_in: Decimal
    money_out: Decimal


class CashReport(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: date = Field(alias="from")
    to: date
    account: Account
    opening: Decimal
    money_in: Decimal
    money_out: Decimal
    closing: Decimal
    by_kind: list[CashKind]
    rows: list[CashReportRow]
    truncated: bool
