import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

GstRate = Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]


class ProductMovementRow(BaseModel):
    created_at: datetime
    type: str
    qty: Decimal
    unit_cost: Decimal
    vendor_name: str | None
    invoice_id: uuid.UUID | None
    invoice_number: str | None


class ProductDetail(BaseModel):
    id: uuid.UUID
    name: str
    part_code: str | None
    hsn: str | None
    unit: str
    gst_rate: Decimal
    status: str
    on_hand: Decimal
    avg_cost: Decimal
    can_delete: bool
    movements: list[ProductMovementRow]


class ProductUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    part_code: str | None = None
    hsn: str | None = None
    unit: str | None = None
    gst_rate: GstRate | None = None
    status: Literal["active", "inactive"] | None = None
