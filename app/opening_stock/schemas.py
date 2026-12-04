import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

EntryStatus = Literal["draft", "confirmed", "cancelled"]


class LineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: uuid.UUID
    qty: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=3)]
    unit_cost: Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=4)]
    vendor_id: uuid.UUID | None = None
    notes: Annotated[str | None, Field(max_length=2000)] = None

    @field_validator("notes")
    @classmethod
    def _blank_notes(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None


class EntryIn(BaseModel):
    """POST body and PUT body (the PUT replaces all lines)."""

    model_config = ConfigDict(extra="forbid")

    entry_date: date | None = None  # defaults to today (IST) on create
    notes: Annotated[str | None, Field(max_length=2000)] = None
    lines: Annotated[list[LineIn], Field(max_length=500)] = []

    @field_validator("notes")
    @classmethod
    def _blank_notes(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None


class CancelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str | None, Field(max_length=1000)] = None


class ProductRef(BaseModel):
    id: uuid.UUID
    name: str
    tracking_type: str


class VendorRef(BaseModel):
    id: uuid.UUID
    name: str


class LineOut(BaseModel):
    id: uuid.UUID
    line_no: int
    product: ProductRef
    qty: Decimal
    unit_cost: Decimal
    vendor: VendorRef | None
    notes: str | None
    # Only once the entry is confirmed.
    serials_entered: int | None
    serials_pending: int | None


class Warning(BaseModel):
    code: str
    line_no: int
    message: str


class EntryOut(BaseModel):
    id: uuid.UUID
    number: str | None
    status: EntryStatus
    entry_date: date
    notes: str | None
    value: Decimal
    line_count: int
    lines: list[LineOut]
    warnings: list[Warning]
    created_at: datetime
    confirmed_at: datetime | None
    cancelled_at: datetime | None
    cancel_reason: str | None


class EntryRow(BaseModel):
    id: uuid.UUID
    number: str | None
    status: EntryStatus
    entry_date: date
    notes: str | None
    line_count: int
    value: Decimal
    created_at: datetime


class EntryPage(BaseModel):
    items: list[EntryRow]
    total: int
