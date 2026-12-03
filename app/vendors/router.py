import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.rbac.deps import require
from app.vendors.models import Vendor

router = APIRouter(prefix="/api/crm/vendors", tags=["vendors"])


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


@router.get("", response_model=list[VendorOut])
def list_vendors(
    user: Annotated[User, Depends(require("vendors.view"))],
    db: Annotated[Session, Depends(get_db)],
) -> list[Vendor]:
    return list(db.scalars(select(Vendor).order_by(Vendor.name)))
