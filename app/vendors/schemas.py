import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


class VendorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    gstin: str | None
    pan: str | None
    state: str | None
    state_code: str | None
    address: str | None
    city: str | None
    pin: str | None
    phone: str | None
    email: str | None
    status: str
    notes: str | None


class VendorInvoiceRow(BaseModel):
    id: uuid.UUID
    number: str | None
    status: str
    vendor_invoice_no: str | None
    invoice_date: date | None
    grand_total: Decimal | None


class VendorDetail(VendorOut):
    confirmed_invoice_count: int
    can_delete: bool
    recent_invoices: list[VendorInvoiceRow]


class VendorUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    gstin: str | None = None
    pan: str | None = None
    state: str | None = None
    state_code: str | None = None
    address: str | None = None
    city: str | None = None
    pin: str | None = None
    phone: str | None = None
    email: str | None = None
    notes: str | None = None
    status: Literal["active", "inactive"] | None = None
