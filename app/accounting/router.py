import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, field_serializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounting.models import Account, JournalEntry
from app.auth.models import User
from app.db import get_db
from app.rbac.deps import require

router = APIRouter(prefix="/api/crm", tags=["accounting"])


class AccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    type: str
    parent_id: uuid.UUID | None
    is_system: bool
    is_active: bool


class JournalLineOut(BaseModel):
    account_code: str
    account_name: str
    debit: Decimal
    credit: Decimal
    party_type: str | None
    party_id: uuid.UUID | None

    @field_serializer("debit", "credit")
    def _money(self, v: Decimal) -> str:
        return f"{v:.2f}"


class JournalEntryOut(BaseModel):
    id: uuid.UUID
    number: str
    entry_date: date
    narration: str
    source_type: str | None
    source_id: uuid.UUID | None
    reverses_id: uuid.UUID | None
    reversed_by_id: uuid.UUID | None
    posted_by_id: uuid.UUID
    posted_at: datetime
    lines: list[JournalLineOut]


@router.get("/accounts", response_model=list[AccountOut])
def list_accounts(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(require("accounts.view"))],
) -> list[Account]:
    return list(db.scalars(select(Account).order_by(Account.code)))


@router.get("/journals/{entry_id}", response_model=JournalEntryOut)
def get_journal(
    entry_id: uuid.UUID,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(require("journals.view"))],
) -> JournalEntryOut:
    e = db.get(JournalEntry, entry_id)
    if e is None:
        raise HTTPException(404, detail="Journal entry not found")
    return JournalEntryOut(
        **{
            f: getattr(e, f)
            for f in [
                "id",
                "number",
                "entry_date",
                "narration",
                "source_type",
                "source_id",
                "reverses_id",
                "reversed_by_id",
                "posted_by_id",
                "posted_at",
            ]
        },
        lines=[
            JournalLineOut(
                account_code=ln.account.code,
                account_name=ln.account.name,
                debit=ln.debit,
                credit=ln.credit,
                party_type=ln.party_type,
                party_id=ln.party_id,
            )
            for ln in e.lines
        ],
    )
