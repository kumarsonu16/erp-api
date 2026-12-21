import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.openings.schemas import OpeningOut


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
    payment_terms_days: int | None
    bank_account_name: str | None
    bank_account_number: str | None
    bank_ifsc: str | None
    bank_name: str | None
    bank_upi: str | None


class VendorInvoiceRow(BaseModel):
    id: uuid.UUID
    number: str | None
    status: str
    vendor_invoice_no: str | None
    invoice_date: date | None
    grand_total: Decimal | None


class VendorDetail(VendorOut):
    """`opening_balance`: the optional opening balance (null when none);
    `opening_warning`: the vendor has bills dated before its `as_of`."""

    confirmed_invoice_count: int
    can_delete: bool
    recent_invoices: list[VendorInvoiceRow]
    opening_balance: OpeningOut | None = None
    opening_warning: bool = False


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
    payment_terms_days: int | None = Field(default=None, ge=0, le=365)
    bank_account_name: str | None = None
    bank_account_number: str | None = None
    bank_ifsc: str | None = None
    bank_name: str | None = None
    bank_upi: str | None = None
