import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.vendors.gstin import is_valid_gstin, normalise_gstin

_IFSC = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_UPI = re.compile(r"^[\w.\-]+@[\w]+$")


class CompanyIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    legal_name: Annotated[str | None, Field(max_length=300)] = None
    trade_name: Annotated[str | None, Field(max_length=300)] = None
    gstin: Annotated[str | None, Field(max_length=15)] = None
    state_code: Annotated[str | None, Field(max_length=2)] = None
    address_line1: Annotated[str | None, Field(max_length=200)] = None
    address_line2: Annotated[str | None, Field(max_length=200)] = None
    city: Annotated[str | None, Field(max_length=100)] = None
    pin: Annotated[str | None, Field(max_length=10)] = None
    state: Annotated[str | None, Field(max_length=100)] = None
    phone: Annotated[str | None, Field(max_length=30)] = None
    email: Annotated[str | None, Field(max_length=200)] = None
    logo_file_id: uuid.UUID | None = None
    invoice_terms: Annotated[str | None, Field(max_length=5000)] = None
    quotation_terms: Annotated[str | None, Field(max_length=5000)] = None
    quotation_validity_days: Annotated[int, Field(ge=1, le=365)] = 15

    @field_validator("gstin", mode="before")
    @classmethod
    def _norm(cls, v: object) -> object:
        if isinstance(v, str):
            return normalise_gstin(v)
        return v

    @field_validator("gstin")
    @classmethod
    def _valid(cls, v: str | None) -> str | None:
        if v is not None and not is_valid_gstin(v):
            raise ValueError("Enter a valid 15-character GSTIN")
        return v


class CompanyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    legal_name: str | None
    trade_name: str | None
    gstin: str | None
    state_code: str | None
    address_line1: str | None
    address_line2: str | None
    city: str | None
    pin: str | None
    state: str | None
    phone: str | None
    email: str | None
    logo_file_id: uuid.UUID | None
    invoice_terms: str | None
    quotation_terms: str | None
    quotation_validity_days: int
    updated_at: datetime


AccountType = Literal["savings", "current"]


class BankUpiIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    upi_id: Annotated[str, Field(min_length=1, max_length=100)]
    is_primary: bool = False

    @field_validator("upi_id")
    @classmethod
    def _upi_valid(cls, v: str) -> str:
        if not _UPI.match(v):
            raise ValueError("Enter a valid UPI ID (name@handle)")
        return v


class BankAccountIn(BaseModel):
    """POST/PUT body. `upis` replaces the account's UPI list; at most one is
    primary (printed on invoices); none marked = the first. `is_default` on
    POST/PUT makes this the default (the first account always is)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    nickname: Annotated[str | None, Field(max_length=100)] = None
    account_name: Annotated[str, Field(min_length=1, max_length=200)]
    bank_name: Annotated[str, Field(min_length=1, max_length=200)]
    account_number: Annotated[str, Field(min_length=4, max_length=40)]
    ifsc: Annotated[str, Field(max_length=11)]
    branch: Annotated[str | None, Field(max_length=200)] = None
    account_type: AccountType
    is_default: bool = False
    upis: Annotated[list[BankUpiIn], Field(max_length=20)] = []

    @field_validator("nickname", "branch")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        return v or None

    @field_validator("account_number", mode="before")
    @classmethod
    def _acc_norm(cls, v: object) -> object:
        return "".join(v.split()) if isinstance(v, str) else v

    @field_validator("account_number")
    @classmethod
    def _acc_valid(cls, v: str) -> str:
        if not v.isalnum():
            raise ValueError("Account number can only have letters and digits")
        return v.upper()

    @field_validator("ifsc", mode="before")
    @classmethod
    def _ifsc_norm(cls, v: object) -> object:
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("ifsc")
    @classmethod
    def _ifsc_valid(cls, v: str) -> str:
        if not _IFSC.match(v):
            raise ValueError("Enter a valid 11-character IFSC (e.g. HDFC0001234)")
        return v

    @field_validator("upis")
    @classmethod
    def _upis(cls, v: list[BankUpiIn]) -> list[BankUpiIn]:
        seen: set[str] = set()
        for u in v:
            key = u.upi_id.lower()
            if key in seen:
                raise ValueError(f"UPI ID {u.upi_id} is listed twice")
            seen.add(key)
        if sum(u.is_primary for u in v) > 1:
            raise ValueError("Only one UPI ID can be printed on invoices")
        return v


class BankUpiOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    upi_id: str
    is_primary: bool


class BankAccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    nickname: str | None
    account_name: str | None
    bank_name: str | None
    account_number: str | None
    ifsc: str | None
    branch: str | None
    account_type: AccountType
    is_default: bool
    is_active: bool
    upis: list[BankUpiOut]
    label: str = Field(
        description="Short name for pickers: nickname, else bank + last 4"
    )
    in_use: bool = Field(description="Some invoice uses it (delete refused)")
    created_at: datetime
    updated_at: datetime
