import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
)
from pydantic_core import PydanticCustomError

from app.customers.gst import STATES, CustomerType, RegistrationType
from app.openings.schemas import OpeningOut
from app.vendors.gstin import (
    is_valid_gstin,
    is_valid_pan,
    normalise_gstin,
    normalise_pan,
)

MAX_NUMBERS = 5
MAX_RAW_NUMBERS = 20  # entries accepted before de-duplication
MAX_RAW_NUMBER_LEN = 30  # characters per entry before stripping
_PHONE = re.compile(r"^\+?[0-9]{10,15}$")
_PHONE_STRIP = re.compile(r"[\s-]")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PIN = re.compile(r"^[0-9]{6}$")


def _blank_none(v: object) -> object:
    if isinstance(v, str):
        return v.strip() or None
    return v


def _opt(max_len: int):
    """Optional text: trimmed, blank → None, at most `max_len` characters."""
    return Annotated[
        Annotated[str, Field(max_length=max_len)] | None, BeforeValidator(_blank_none)
    ]


def _err(msg: str) -> PydanticCustomError:
    return PydanticCustomError("value_error", msg)


def _state(v: str | None, label: str) -> str | None:
    if v is not None and v not in STATES:
        raise _err(f"{label}: unknown state code '{v}'")
    return v


def cap_raw_phones(values: object, label: str) -> object:
    """Bound the raw input before any normalising; never echo a long value."""
    if isinstance(values, list):
        if len(values) > MAX_RAW_NUMBERS:
            raise _err(f"{label}: at most {MAX_RAW_NUMBERS} entries")
        for raw in values:
            if isinstance(raw, str) and len(raw) > MAX_RAW_NUMBER_LEN:
                raise _err(
                    f"{label}: each number must be at most "
                    f"{MAX_RAW_NUMBER_LEN} characters (got '{raw[:12]}…')"
                )
    return values


def normalise_phones(values: list[str], label: str) -> list[str]:
    """Strip spaces/dashes, require 10–15 digits with an optional leading +,
    drop duplicates (first wins), at most MAX_NUMBERS."""
    out: list[str] = []
    for raw in values:
        n = _PHONE_STRIP.sub("", raw)
        if not _PHONE.match(n):
            raise _err(
                f"{label}: invalid phone number '{raw}' "
                "(10–15 digits, optional leading +)"
            )
        if n not in out:
            out.append(n)
    if len(out) > MAX_NUMBERS:
        raise _err(f"{label}: at most {MAX_NUMBERS} numbers")
    return out


# The caps are enforced (with the field as loc) by the before-validators on
# _CustomerFields; the constraints here document them in OpenAPI.
_RawNumbers = Annotated[
    list[Annotated[str, Field(max_length=MAX_RAW_NUMBER_LEN)]],
    Field(max_length=MAX_RAW_NUMBERS),
]


class Address(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line1: _opt(200) = None
    line2: _opt(200) = None
    city: _opt(100) = None
    state_code: _opt(2) = None
    pincode: _opt(6) = None

    @field_validator("state_code")
    @classmethod
    def _v_state(cls, v: str | None) -> str | None:
        return _state(v, "State")

    @field_validator("pincode")
    @classmethod
    def _v_pin(cls, v: str | None) -> str | None:
        if v is not None and not _PIN.match(v):
            raise _err("PIN code must be 6 digits")
        return v


class _CustomerFields(BaseModel):
    """Fields shared by create and update. A field present in the request body
    (``model_fields_set``) is explicit: an explicit `gst_registration_type` or
    `place_of_supply` is kept on later saves; sending null returns it to the
    derived value."""

    model_config = ConfigDict(extra="forbid")

    contact_name: _opt(200) = None
    company_name: _opt(200) = None
    legal_name: _opt(200) = None
    trade_name: _opt(200) = None
    gstin: _opt(15) = None
    pan: _opt(10) = None
    gst_registration_type: RegistrationType | None = None
    gst_status: _opt(50) = None
    registered_state_code: _opt(2) = None
    # Not nullable: omit to leave unchanged, [] to clear.
    contact_numbers: _RawNumbers = Field(default_factory=list)
    company_numbers: _RawNumbers = Field(default_factory=list)
    contact_email: _opt(255) = None
    company_email: _opt(255) = None
    billing_address: Address | None = None
    shipping_address: Address | None = None
    shipping_same_as_billing: bool = False
    place_of_supply: _opt(2) = None
    other_details: _opt(5000) = None
    payment_terms_days: int | None = Field(default=None, ge=0, le=365)

    @field_validator("gstin", mode="before")
    @classmethod
    def _n_gstin(cls, v: object) -> object:
        return normalise_gstin(v) if isinstance(v, str) else v

    @field_validator("gstin")
    @classmethod
    def _v_gstin(cls, v: str | None) -> str | None:
        if v is not None and not is_valid_gstin(v):
            raise _err("Invalid GSTIN")
        return v

    @field_validator("pan", mode="before")
    @classmethod
    def _n_pan(cls, v: object) -> object:
        return normalise_pan(v) if isinstance(v, str) else v

    @field_validator("pan")
    @classmethod
    def _v_pan(cls, v: str | None) -> str | None:
        if v is not None and not is_valid_pan(v):
            raise _err("Invalid PAN")
        return v

    @field_validator("contact_numbers", mode="before")
    @classmethod
    def _cap_contact_numbers(cls, v: object) -> object:
        return cap_raw_phones(v, "Contact Number")

    @field_validator("company_numbers", mode="before")
    @classmethod
    def _cap_company_numbers(cls, v: object) -> object:
        return cap_raw_phones(v, "Company Number")

    @field_validator("contact_numbers")
    @classmethod
    def _v_contact_numbers(cls, v: list[str]) -> list[str]:
        return normalise_phones(v, "Contact Number")

    @field_validator("company_numbers")
    @classmethod
    def _v_company_numbers(cls, v: list[str]) -> list[str]:
        return normalise_phones(v, "Company Number")

    @field_validator("contact_email", "company_email")
    @classmethod
    def _v_email(cls, v: str | None) -> str | None:
        if v is not None and not _EMAIL.match(v):
            raise _err("Invalid email address")
        return v

    @field_validator("place_of_supply")
    @classmethod
    def _v_pos(cls, v: str | None) -> str | None:
        return _state(v, "Place of Supply")

    @field_validator("registered_state_code")
    @classmethod
    def _v_reg_state(cls, v: str | None) -> str | None:
        return _state(v, "Registered State")


class CustomerCreate(_CustomerFields):
    customer_type: CustomerType


class CustomerUpdate(_CustomerFields):
    """Partial update: only fields present in the body are applied."""

    # Not nullable: omit to leave unchanged.
    customer_type: CustomerType = Field(default=None)  # type: ignore[assignment]
    status: Literal["active", "inactive"] = Field(default=None)  # type: ignore[assignment]


class CustomerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    client_id: str
    customer_type: str
    contact_name: str | None
    company_name: str | None
    legal_name: str | None
    trade_name: str | None
    gstin: str | None
    pan: str | None
    gst_registration_type: str
    registration_type_manual: bool
    gst_status: str | None
    registered_state_code: str | None
    contact_numbers: list[str]
    company_numbers: list[str]
    contact_email: str | None
    company_email: str | None
    billing_address: Address | None
    shipping_address: Address | None
    shipping_same_as_billing: bool
    place_of_supply: str | None
    place_of_supply_manual: bool
    other_details: str | None
    payment_terms_days: int | None
    status: str
    created_at: datetime
    updated_at: datetime


class CustomerDetail(CustomerOut):
    """`opening_balance`: the optional opening balance (null when none);
    `opening_warning`: the customer has invoices dated before its `as_of`."""

    opening_balance: OpeningOut | None = None
    opening_warning: bool = False


class CustomerPage(BaseModel):
    items: list[CustomerOut]
    total: int


class StateOut(BaseModel):
    code: str
    name: str
