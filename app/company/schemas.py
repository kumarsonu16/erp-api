import re
import uuid
from datetime import datetime
from typing import Annotated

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
    bank_account_name: Annotated[str | None, Field(max_length=200)] = None
    bank_name: Annotated[str | None, Field(max_length=200)] = None
    bank_account_number: Annotated[str | None, Field(max_length=40)] = None
    bank_ifsc: Annotated[str | None, Field(max_length=11)] = None
    bank_branch: Annotated[str | None, Field(max_length=200)] = None
    upi_id: Annotated[str | None, Field(max_length=100)] = None
    invoice_terms: Annotated[str | None, Field(max_length=5000)] = None
    quotation_terms: Annotated[str | None, Field(max_length=5000)] = None
    quotation_validity_days: Annotated[int, Field(ge=1, le=365)] = 15

    @field_validator("gstin", mode="before")
    @classmethod
    def _norm(cls, v: object) -> object:
        if isinstance(v, str):
            return normalise_gstin(v)
        return v

    @field_validator(
        "bank_account_name", "bank_name", "bank_account_number", "bank_branch"
    )
    @classmethod
    def _bank_blank(cls, v: str | None) -> str | None:
        return v or None  # whitespace already stripped

    @field_validator("bank_ifsc", mode="before")
    @classmethod
    def _ifsc_norm(cls, v: object) -> object:
        if isinstance(v, str):
            return v.strip().upper() or None
        return v

    @field_validator("bank_ifsc")
    @classmethod
    def _ifsc_valid(cls, v: str | None) -> str | None:
        if v is not None and not _IFSC.match(v):
            raise ValueError("Enter a valid 11-character IFSC (e.g. HDFC0001234)")
        return v

    @field_validator("upi_id")
    @classmethod
    def _upi_valid(cls, v: str | None) -> str | None:
        if v and not _UPI.match(v):
            raise ValueError("Enter a valid UPI ID (name@handle)")
        return v or None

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
    bank_account_name: str | None
    bank_name: str | None
    bank_account_number: str | None
    bank_ifsc: str | None
    bank_branch: str | None
    upi_id: str | None
    invoice_terms: str | None
    quotation_terms: str | None
    quotation_validity_days: int
    updated_at: datetime
