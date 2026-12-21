import re
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

SERIAL_MAX = 100
_WS = re.compile(r"\s+")
_IMEI = re.compile(r"^[0-9]{15}$")

SourceType = Literal["purchase_invoice", "opening_stock", "stock_adjustment"]
HandStatus = Literal["in_stock", "defective"]
UnitStatus = Literal["in_stock", "sold", "returned", "defective", "written_off"]


def normalise_serial(raw: str | None) -> str | None:
    """Trim, drop all whitespace, upper-case; None when nothing is left."""
    if raw is None:
        return None
    s = _WS.sub("", raw).upper()
    return s or None


def _serial(v: object) -> object:
    if not isinstance(v, str):
        return v
    s = normalise_serial(v)
    if s is not None and len(s) > SERIAL_MAX:
        raise ValueError(f"Serial must be at most {SERIAL_MAX} characters")
    return s


def _imei(v: object) -> object:
    if not isinstance(v, str):
        return v
    s = _WS.sub("", v)
    if not s:
        return None
    if not _IMEI.match(s):
        raise ValueError("IMEI must be exactly 15 digits")
    return s


# Length is checked after normalisation, in _serial.
Serial = Annotated[str | None, BeforeValidator(_serial)]
Imei = Annotated[str | None, BeforeValidator(_imei)]
Notes = Annotated[str | None, Field(max_length=2000)]


class SerialSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purchase_invoice_line_id: uuid.UUID | None = None
    opening_stock_line_id: uuid.UUID | None = None
    stock_adjustment_line_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> "SerialSource":
        given = [
            v is not None
            for v in (
                self.purchase_invoice_line_id,
                self.opening_stock_line_id,
                self.stock_adjustment_line_id,
            )
        ]
        if sum(given) != 1:
            raise ValueError(
                "Give exactly one of purchase_invoice_line_id, "
                "opening_stock_line_id or stock_adjustment_line_id"
            )
        return self


class UnitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Normalised; None (blank) units are skipped by the batch.
    serial: Serial = None
    imei: Imei = None
    vendor_id: uuid.UUID | None = None
    vendor_warranty_until: date | None = None
    notes: Notes = None


class SerialBatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: SerialSource
    units: Annotated[list[UnitIn], Field(min_length=1, max_length=1000)]

    @field_validator("units")
    @classmethod
    def _non_blank(cls, units: list[UnitIn]) -> list[UnitIn]:
        for u in units:
            if u.serial is None and (
                u.imei or u.vendor_id or u.vendor_warranty_until or u.notes
            ):
                raise ValueError("Every unit with details needs a serial")
        if all(u.serial is None for u in units):
            raise ValueError("Enter at least one serial")
        return units


class SerialUpdate(BaseModel):
    """Only the fields sent are changed; imei, notes and warranty accept null."""

    model_config = ConfigDict(extra="forbid")

    serial: Serial = None
    imei: Imei = None
    status: HandStatus | None = None
    vendor_warranty_until: date | None = None
    notes: Notes = None


class Ref(BaseModel):
    id: uuid.UUID
    name: str


class SourceRef(BaseModel):
    type: SourceType
    id: uuid.UUID  # the invoice / opening stock entry
    line_id: uuid.UUID
    number: str | None
    line_no: int


class SerialOut(BaseModel):
    id: uuid.UUID
    serial: str
    imei: str | None
    product: Ref
    status: UnitStatus
    vendor_id: uuid.UUID | None
    vendor_name: str | None
    purchase_date: date | None
    vendor_warranty_until: date | None
    warranty_active: bool
    source: SourceRef
    customer_id: uuid.UUID | None
    sold_at: datetime | None
    notes: str | None
    written_off_by_adjustment: bool = False
    created_at: datetime


class SerialPage(BaseModel):
    items: list[SerialOut]
    total: int


class SourceLineOut(BaseModel):
    type: SourceType
    id: uuid.UUID  # the invoice / opening stock entry
    line_id: uuid.UUID
    line_no: int
    number: str | None
    date: date | None
    vendor: str | None
    qty: Decimal
    entered: int
