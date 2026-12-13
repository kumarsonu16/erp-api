import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.payments.schemas import Money

OpeningDirection = Literal["we_owe", "advance", "they_owe", "credit"]


class OpeningIn(BaseModel):
    """PUT body. Vendor: `we_owe` | `advance`; customer: `they_owe` |
    `credit` (422 otherwise). `as_of` dates the journal entry."""

    model_config = ConfigDict(extra="forbid")

    as_of: date
    amount: Money
    direction: OpeningDirection


class OpeningOut(BaseModel):
    """`due`: still owed on a `we_owe` / `they_owe` balance (0 for advance /
    credit); `used`: money already applied to the due or drawn from the
    advance / credit; `editable`: nothing used, so it may be replaced or
    deleted; `holder_payment_id`: the 'opening' payment holding an advance /
    credit; `warning`: the party has bills / invoices dated before `as_of`
    (the same debt may be counted twice)."""

    id: uuid.UUID
    as_of: date
    amount: Decimal
    direction: OpeningDirection
    due: Decimal
    used: Decimal
    editable: bool
    holder_payment_id: uuid.UUID | None
    warning: bool
