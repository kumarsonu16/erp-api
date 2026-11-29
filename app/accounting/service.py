import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounting.models import PARTY_TYPES, Account, JournalEntry, JournalLine
from app.audit import service as audit
from app.auth.models import User
from app.common.time import today_ist
from app.numbering.service import next_number

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
MAX_AMOUNT = Decimal("9999999999999999.99")  # NUMERIC(18,2)


class UnbalancedJournalError(ValueError):
    pass


@dataclass
class LineIn:
    account_code: str
    debit: Decimal = Decimal(0)
    credit: Decimal = Decimal(0)
    party_type: str | None = None
    party_id: uuid.UUID | None = None


def _amount(value: object, label: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | Decimal):
        raise TypeError(f"{label} must be Decimal or int, not {type(value).__name__}")
    d = Decimal(value)
    if not d.is_finite():
        raise ValueError(f"{label} must be a finite number")
    if d < 0:
        raise ValueError(f"{label} must not be negative")
    if d > MAX_AMOUNT:
        raise ValueError(f"{label} is too large")
    if d != d.quantize(CENT):
        raise ValueError(f"{label} has more than 2 decimal places")
    return d.quantize(CENT)


def _validate(
    db: Session, lines: list[LineIn]
) -> list[tuple[LineIn, Account, Decimal, Decimal]]:
    if len(lines) < 2:
        raise ValueError("A journal needs at least 2 lines")
    amounts: list[tuple[Decimal, Decimal]] = []
    for i, ln in enumerate(lines, 1):
        debit = _amount(ln.debit, f"Line {i} debit")
        credit = _amount(ln.credit, f"Line {i} credit")
        if (debit > 0) == (credit > 0):
            raise ValueError(f"Line {i} must have exactly one of debit or credit > 0")
        if ln.party_type is not None and ln.party_type not in PARTY_TYPES:
            raise ValueError(f"Line {i} has invalid party_type {ln.party_type!r}")
        if (ln.party_type is None) != (ln.party_id is None):
            raise ValueError(f"Line {i}: party_id is required iff party_type is set")
        amounts.append((debit, credit))
    codes = {ln.account_code for ln in lines}
    accounts = {
        a.code: a
        for a in db.scalars(
            select(Account).where(Account.code.in_(codes), Account.is_active.is_(True))
        )
    }
    missing = sorted(codes - accounts.keys())
    if missing:
        raise ValueError(f"Unknown or inactive account codes: {', '.join(missing)}")
    total_debit = sum((d for d, _ in amounts), ZERO)
    total_credit = sum((c for _, c in amounts), ZERO)
    if total_debit != total_credit:
        raise UnbalancedJournalError(
            f"Journal is unbalanced: debit {total_debit} != credit {total_credit}"
        )
    return [(ln, accounts[ln.account_code], d, c) for ln, (d, c) in zip(lines, amounts)]


def _create(
    db: Session,
    *,
    entry_date: date,
    narration: str,
    rows: list[tuple[LineIn, Account, Decimal, Decimal]],
    actor: User,
    source_type: str | None,
    source_id: uuid.UUID | None,
    reverses_id: uuid.UUID | None = None,
) -> JournalEntry:
    entry = JournalEntry(
        number=next_number(db, "journal", entry_date),
        entry_date=entry_date,
        narration=narration,
        source_type=source_type,
        source_id=source_id,
        reverses_id=reverses_id,
        posted_by_id=actor.id,
    )
    db.add(entry)
    db.flush()
    for i, (ln, account, debit, credit) in enumerate(rows, 1):
        db.add(
            JournalLine(
                entry_id=entry.id,
                line_no=i,
                account_id=account.id,
                debit=debit,
                credit=credit,
                party_type=ln.party_type,
                party_id=ln.party_id,
            )
        )
    db.flush()
    db.refresh(entry, attribute_names=["lines", "posted_at"])
    return entry


def _audit_lines(entry: JournalEntry) -> list[dict[str, Any]]:
    return [
        {"account_code": ln.account.code, "debit": ln.debit, "credit": ln.credit}
        for ln in entry.lines
    ]


def post_journal(
    db: Session,
    *,
    entry_date: date,
    narration: str,
    lines: list[LineIn],
    actor: User,
    source_type: str | None = None,
    source_id: uuid.UUID | None = None,
) -> JournalEntry:
    """Validate, number and insert a balanced entry. Flushes; caller commits."""
    rows = _validate(db, lines)  # all validation precedes any write
    entry = _create(
        db,
        entry_date=entry_date,
        narration=narration,
        rows=rows,
        actor=actor,
        source_type=source_type,
        source_id=source_id,
    )
    audit.record(
        db,
        actor=actor,
        action="journal.post",
        entity_type="journal_entry",
        entity_id=entry.id,
        after={
            "number": entry.number,
            "entry_date": entry.entry_date,
            "lines": _audit_lines(entry),
        },
    )
    return entry


def reverse_journal(
    db: Session,
    entry_id: uuid.UUID,
    *,
    actor: User,
    reason: str,
    entry_date: date | None = None,
) -> JournalEntry:
    """Post a mirror entry (debit/credit swapped) and link both ways."""
    orig = db.scalar(
        select(JournalEntry)
        .where(JournalEntry.id == entry_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if orig is None:
        raise ValueError(f"Journal entry {entry_id} not found")
    if orig.reverses_id is not None:
        raise ValueError(f"{orig.number} is itself a reversal and cannot be reversed")
    if orig.reversed_by_id is not None:
        raise ValueError(f"{orig.number} has already been reversed")
    rows = [
        (
            LineIn(
                ln.account.code,
                party_type=ln.party_type,
                party_id=ln.party_id,
            ),
            ln.account,
            ln.credit,
            ln.debit,
        )
        for ln in orig.lines
    ]
    rev = _create(
        db,
        entry_date=entry_date or today_ist(),
        narration=f"Reversal of {orig.number}: {reason}",
        rows=rows,
        actor=actor,
        source_type=orig.source_type,
        source_id=orig.source_id,
        reverses_id=orig.id,
    )
    orig.reversed_by_id = rev.id
    db.flush()
    audit.record(
        db,
        actor=actor,
        action="journal.reverse",
        entity_type="journal_entry",
        entity_id=rev.id,
        before={"reversed_entry": orig.number},
        after={
            "number": rev.number,
            "entry_date": rev.entry_date,
            "reason": reason,
            "lines": _audit_lines(rev),
        },
    )
    return rev
