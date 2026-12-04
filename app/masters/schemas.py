import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


def _strip(v: object) -> object:
    return v.strip() if isinstance(v, str) else v


Name = Annotated[str, BeforeValidator(_strip), Field(min_length=1, max_length=100)]


class BrandCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name


class BrandUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    status: Annotated[str, Field(pattern="^(active|inactive)$")] | None = None


class BrandOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    status: str
    product_count: int = 0
    created_at: datetime
    updated_at: datetime


class BrandPage(BaseModel):
    items: list[BrandOut]
    total: int


class CategoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    parent_id: uuid.UUID | None = None


class CategoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    parent_id: uuid.UUID | None = None
    status: Annotated[str, Field(pattern="^(active|inactive)$")] | None = None


class CategoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    parent_id: uuid.UUID | None
    status: str
    created_at: datetime
    updated_at: datetime


class CategoryNode(BaseModel):
    id: uuid.UUID
    name: str
    status: str
    product_count: int
    children: list["CategoryNode"] = []


GstRate = Annotated[Decimal, Field(ge=0, le=100, decimal_places=2)]
HsnKind = Annotated[str, Field(pattern="^(hsn|sac)$")]
HsnStatus = Annotated[str, Field(pattern="^(active|inactive)$")]


class HsnCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Annotated[str, BeforeValidator(_strip), Field(min_length=1, max_length=40)]
    kind: HsnKind | None = None
    description: (
        Annotated[str, BeforeValidator(_strip), Field(max_length=500)] | None
    ) = None
    gst_rate: GstRate | None = None
    effective_from: date | None = None


class HsnUpdate(BaseModel):
    """The code itself is immutable: `code` is rejected as an extra field."""

    model_config = ConfigDict(extra="forbid")

    description: (
        Annotated[str, BeforeValidator(_strip), Field(max_length=500)] | None
    ) = None
    kind: HsnKind | None = None
    status: HsnStatus | None = None
    needs_review: bool | None = None


class HsnRateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gst_rate: GstRate
    effective_from: date
    effective_to: date | None = None


class HsnRateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gst_rate: GstRate | None = None
    effective_from: date | None = None
    effective_to: date | None = None


class HsnRateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    gst_rate: Decimal
    effective_from: date
    effective_to: date | None
    created_at: datetime


class HsnOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    kind: str
    description: str | None
    status: str
    needs_review: bool
    source: str
    current_rate: Decimal | None = None
    created_at: datetime
    updated_at: datetime


class HsnDetail(HsnOut):
    rates: list[HsnRateOut] = []


class HsnPage(BaseModel):
    items: list[HsnOut]
    total: int
