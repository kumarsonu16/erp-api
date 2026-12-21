from datetime import date
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer

Money = Annotated[
    Decimal, PlainSerializer(lambda v: f"{v:.2f}", return_type=str, when_used="json")
]


class GstPeriod(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: date = Field(alias="from", serialization_alias="from")
    to: date
    label: str


class GstHeadRow(BaseModel):
    head: str  # cgst | sgst | igst | cess
    collected: Money
    paid: Money
    paid_to_govt: Money


class GstMonthRow(BaseModel):
    month: str  # YYYY-MM
    collected: Money
    paid: Money
    paid_to_govt: Money
    credit_in: Money
    available: Money
    to_pay: Money
    credit_carried: Money


class GstDocumentRow(BaseModel):
    date: date
    kind: str
    label: str
    source_type: str | None
    source_id: str | None
    party: str | None
    gstin: str | None
    taxable: Money
    cgst: Money
    sgst: Money
    igst: Money
    cess: Money
    total: Money
    group: str  # Sales | Purchases | Payments | Other


class GstReport(BaseModel):
    period: GstPeriod
    heads: list[GstHeadRow]
    credit_in: Money
    available: Money
    to_pay: Money
    credit_carried: Money
    months: list[GstMonthRow]
    documents: list[GstDocumentRow]
