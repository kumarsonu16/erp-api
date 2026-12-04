import uuid
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


class UserCreate(BaseModel):
    email: str = Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
    full_name: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=12, max_length=1024)
    role_ids: list[uuid.UUID] = []


class UserUpdate(BaseModel):
    full_name: str | None = Field(default=None, min_length=1, max_length=200)
    is_active: bool | None = None
    role_ids: list[uuid.UUID] | None = None


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    is_active: bool
    is_superadmin: bool
    roles: list[str]


class UserList(BaseModel):
    items: list[UserOut]
    total: int
    page: int
    page_size: int


class RoleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    description: str | None
    is_system: bool
    permissions: list[str]
    user_count: int = 0
    held_by_me: bool


class RolePermissionsIn(BaseModel):
    codes: list[str]


RoleName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)
]
RoleDescription = Annotated[str, StringConstraints(max_length=500)]


class RoleCreate(BaseModel):
    name: RoleName
    description: RoleDescription | None = None
    codes: list[str] = []


class RoleUpdate(BaseModel):
    name: RoleName | None = None
    description: RoleDescription | None = None


class CatalogAction(BaseModel):
    code: str
    label: str


class CatalogSection(BaseModel):
    module: str
    label: str
    group: str
    actions: list[str]


class PermissionCatalog(BaseModel):
    actions: list[CatalogAction]
    sections: list[CatalogSection]
