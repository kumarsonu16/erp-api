import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class SettleIn(BaseModel):
    amount: Decimal = Field(gt=0, decimal_places=2, max_digits=14)
    reason: Reason


class UndoIn(BaseModel):
    reason: str | None = None


class SettlementOut(BaseModel):
    """A bill / invoice closed for less than it was worth."""

    id: uuid.UUID
    doc_type: str
    doc_id: uuid.UUID
    amount: Decimal
    reason: str | None
    status: str
    created_at: datetime
    created_by: uuid.UUID | None
    reversed_at: datetime | None = None
    reversed_by: uuid.UUID | None = None

    model_config = {"from_attributes": True}
