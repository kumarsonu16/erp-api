"""Thin layer over the journal engine used by business services to post
source-linked entries. Runs in the caller's transaction."""

import logging
import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounting.models import JournalEntry
from app.accounting.service import LineIn, post_journal, reverse_journal
from app.auth.models import User

log = logging.getLogger(__name__)

SOURCE_TYPES: tuple[str, ...] = (
    "purchase_invoice",
    "opening_stock",
    "sales_invoice",
    "sales_invoice_cost",
    "customer_payment",
    "customer_refund",
    "payment_move",
)

_CASH_ACCOUNTS = {
    "cash": "1000",
    "upi": "1010",
    "bank_transfer": "1010",
    "cheque": "1010",
}


def cash_account(mode: str) -> str:
    try:
        return _CASH_ACCOUNTS[mode]
    except KeyError:
        raise ValueError(f"Unknown payment mode {mode!r}") from None


def system_actor(db: Session) -> User:
    user = db.scalar(
        select(User)
        .where(User.is_superadmin.is_(True), User.is_active.is_(True))
        .order_by(User.created_at, User.id)
        .limit(1)
    )
    if user is None:
        raise RuntimeError("No active superadmin available to post journals")
    return user


def post(
    db: Session,
    *,
    entry_date: date,
    narration: str,
    lines: list[LineIn],
    actor: User | None,
    source_type: str,
    source_id: uuid.UUID,
) -> JournalEntry:
    kept = [ln for ln in lines if ln.debit or ln.credit]
    if len(kept) < 2:
        raise ValueError("A journal needs at least 2 non-zero lines")
    return post_journal(
        db,
        entry_date=entry_date,
        narration=narration,
        lines=kept,
        actor=actor or system_actor(db),
        source_type=source_type,
        source_id=source_id,
    )


def original_entry(
    db: Session, source_type: str, source_id: uuid.UUID
) -> JournalEntry | None:
    return db.scalar(
        select(JournalEntry)
        .where(
            JournalEntry.source_type == source_type,
            JournalEntry.source_id == source_id,
            JournalEntry.reverses_id.is_(None),
        )
        .order_by(JournalEntry.posted_at, JournalEntry.id)
        .limit(1)
    )


def reverse_source(
    db: Session,
    source_type: str,
    source_id: uuid.UUID,
    *,
    actor: User | None,
    reason: str,
    entry_date: date | None = None,
) -> JournalEntry | None:
    orig = original_entry(db, source_type, source_id)
    if orig is None:
        log.warning("No journal to reverse for %s %s", source_type, source_id)
        return None
    if orig.reversed_by_id is not None:
        return None
    return reverse_journal(
        db,
        orig.id,
        actor=actor or system_actor(db),
        reason=reason,
        entry_date=entry_date,
    )
