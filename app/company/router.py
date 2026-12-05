from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.auth.deps import CurrentUser
from app.auth.models import User
from app.company.schemas import CompanyIn, CompanyOut
from app.company.service import CompanyError, get_profile, update_profile
from app.db import get_db
from app.rbac.deps import require

router = APIRouter(prefix="/api/crm/company", tags=["company"])


@router.get("", response_model=CompanyOut)
def get_company(_: CurrentUser, db: Annotated[Session, Depends(get_db)]) -> CompanyOut:
    return CompanyOut.model_validate(get_profile(db), from_attributes=True)


@router.put(
    "",
    response_model=CompanyOut,
    responses={422: {"description": "Invalid GSTIN, state code or logo"}},
)
def put_company(
    body: CompanyIn,
    user: Annotated[User, Depends(require("settings.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> CompanyOut:
    try:
        row = update_profile(db, user, body)
        db.commit()
    except CompanyError as e:
        db.rollback()
        loc = ["body", e.field] if e.field else None
        detail = [{"type": "value_error", "loc": loc, "msg": str(e)}] if loc else str(e)
        raise HTTPException(e.status_code, detail) from e
    return CompanyOut.model_validate(row, from_attributes=True)
