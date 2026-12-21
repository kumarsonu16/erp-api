import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
)

from app.payments.schemas import PaymentMode

GstPaymentStatus = Literal["confirmed", "cancelled"]
Month = Annotated[str, Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")]
Head = Annotated[
    Decimal,
    Field(ge=0, max_digits=14, decimal_places=2),
    AfterValidator(lambda v: v.quantize(Decimal("0.01"))),
]


class GstPaymentIn(BaseModel):
    """POST body. `for_month` ('YYYY-MM') is the month's GST being paid: not
    after the current month, not before the previous financial year. `paid_on`:
    not in the future, not before the first day of `for_month`, not before the
    previous financial year. At least one head must be above zero; `cess` must
    be 0 (there is no output cess account)."""

    model_config = ConfigDict(extra="forbid")

    for_month: Month
    paid_on: date
    mode: PaymentMode
    reference: Annotated[str | None, Field(max_length=100)] = None
    cgst: Head = Decimal("0.00")
    sgst: Head = Decimal("0.00")
    igst: Head = Decimal("0.00")
    cess: Head = Decimal("0.00")

    @field_validator("reference")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None


class GstCancelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str, Field(max_length=2000)]


class GstPaymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    number: str
    for_month: date
    paid_on: date
    mode: PaymentMode
    reference: str | None
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    cess: Decimal
    total: Decimal
    status: GstPaymentStatus
    cancel_reason: str | None
    cancelled_at: datetime | None
    created_at: datetime
    created_by: uuid.UUID | None

    @field_serializer("for_month")
    def _month(self, v: date) -> str:
        return v.strftime("%Y-%m")
