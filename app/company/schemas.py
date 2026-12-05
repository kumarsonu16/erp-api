import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.vendors.gstin import is_valid_gstin, normalise_gstin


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
    quotation_terms: str | None
    quotation_validity_days: int
    updated_at: datetime
