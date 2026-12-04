import uuid
from datetime import datetime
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
