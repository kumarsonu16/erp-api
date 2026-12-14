import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.serials.schemas import UnitIn

AdjStatus = Literal["draft", "confirmed", "cancelled"]
Reason = Literal["count_correction", "damaged", "lost", "found", "other"]
Direction = Literal["in", "out"]


def _blank(v: str | None) -> str | None:
    v = (v or "").strip()
    return v or None


class LineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: uuid.UUID
    direction: Direction
    qty: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=3)]
    # required for 'in' lines, not allowed on 'out' lines (they leave at the
    # product's average cost when the adjustment is confirmed)
    unit_cost: Annotated[
        Decimal | None, Field(ge=0, max_digits=14, decimal_places=4)
    ] = None
    note: Annotated[str | None, Field(max_length=2000)] = None

    @field_validator("note")
    @classmethod
    def _blank_note(cls, v: str | None) -> str | None:
        return _blank(v)


class AdjustmentIn(BaseModel):
    """POST body and PUT body (the PUT replaces all lines)."""

    model_config = ConfigDict(extra="forbid")

    adj_date: date | None = None  # defaults to today (IST) on create
    reason: Reason
    notes: Annotated[str | None, Field(max_length=2000)] = None
    lines: Annotated[list[LineIn], Field(max_length=500)] = []

    @field_validator("notes")
    @classmethod
    def _blank_notes(cls, v: str | None) -> str | None:
        return _blank(v)


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # draft line id -> the serial units leaving, for out lines of
    # serial-tracked products (exactly qty each)
    serials: dict[uuid.UUID, list[uuid.UUID]] = {}


class CancelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str, Field(min_length=1, max_length=1000)]

    @field_validator("reason")
    @classmethod
    def _need_reason(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("A reason is required")
        return v


class SerialsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    units: Annotated[list[UnitIn], Field(min_length=1, max_length=1000)]


class ProductRef(BaseModel):
    id: uuid.UUID
    name: str
    tracking_type: str


class SerialRef(BaseModel):
    id: uuid.UUID
    serial: str
    imei: str | None
    status: str


class LineOut(BaseModel):
    id: uuid.UUID
    line_no: int
    product: ProductRef
    direction: Direction
    qty: Decimal
    unit_cost: Decimal | None  # out lines: set at confirm
    value: Decimal | None  # set at confirm
    note: str | None
    # in lines: units entered; out lines: units that left. Confirmed only.
    serials: list[SerialRef]
    # in lines of serial-tracked products, once confirmed; else null
    serials_entered: int | None
    serials_pending: int | None


class Warning(BaseModel):
    code: str
    line_no: int
    message: str


class AdjustmentOut(BaseModel):
    id: uuid.UUID
    number: str | None
    status: AdjStatus
    adj_date: date
    reason: Reason
    notes: str | None
    value_in: Decimal
    value_out: Decimal
    line_count: int
    lines: list[LineOut]
    warnings: list[Warning]
    created_at: datetime
    confirmed_at: datetime | None
    cancelled_at: datetime | None
    cancel_reason: str | None


class AdjustmentRow(BaseModel):
    id: uuid.UUID
    number: str | None
    status: AdjStatus
    adj_date: date
    reason: Reason
    notes: str | None
    line_count: int
    value_in: Decimal
    value_out: Decimal
    created_at: datetime


class AdjustmentPage(BaseModel):
    items: list[AdjustmentRow]
    total: int
