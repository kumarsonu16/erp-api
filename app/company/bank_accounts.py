"""Company bank accounts: many accounts, one default, many UPI IDs each.

Every write flushes; the caller commits. Writes lock the accounts table rows
they touch so two admins changing the default at once can't race past the
one-default index."""

import uuid
from typing import Any

from sqlalchemy import exists, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.company.models import CompanyBankAccount, CompanyBankUpi
from app.company.schemas import BankAccountIn

UPI_TAKEN = "uq_company_bank_upis_upi_id"
ONE_DEFAULT = "uq_company_bank_accounts_one_default"


class BankAccountError(Exception):
    def __init__(self, message: str, status_code: int = 422, field: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.field = field


def label(acc: CompanyBankAccount) -> str:
    if acc.nickname:
        return acc.nickname
    last4 = (acc.account_number or "")[-4:]
    bank = acc.bank_name or "Bank account"
    return f"{bank} ••{last4}" if last4 else bank


def primary_upi(acc: CompanyBankAccount) -> str | None:
    for u in acc.upis:
        if u.is_primary:
            return u.upi_id
    return acc.upis[0].upi_id if acc.upis else None


def in_use_ids(db: Session, ids: list[uuid.UUID]) -> set[uuid.UUID]:
    from app.invoices.models import SalesInvoice

    if not ids:
        return set()
    return set(
        db.scalars(
            select(SalesInvoice.bank_account_id)
            .where(SalesInvoice.bank_account_id.in_(ids))
            .distinct()
        )
    )


def view(acc: CompanyBankAccount, in_use: bool) -> dict[str, Any]:
    return {
        "id": acc.id,
        "nickname": acc.nickname,
        "account_name": acc.account_name,
        "bank_name": acc.bank_name,
        "account_number": acc.account_number,
        "ifsc": acc.ifsc,
        "branch": acc.branch,
        "account_type": acc.account_type,
        "is_default": acc.is_default,
        "is_active": acc.is_active,
        "upis": [
            {"id": u.id, "upi_id": u.upi_id, "is_primary": u.is_primary}
            for u in acc.upis
        ],
        "label": label(acc),
        "in_use": in_use,
        "created_at": acc.created_at,
        "updated_at": acc.updated_at,
    }


def list_accounts(
    db: Session, *, include_inactive: bool = True
) -> list[CompanyBankAccount]:
    """Default first, then active, then by bank name / creation."""
    q = select(CompanyBankAccount)
    if not include_inactive:
        q = q.where(CompanyBankAccount.is_active)
    q = q.order_by(
        CompanyBankAccount.is_default.desc(),
        CompanyBankAccount.is_active.desc(),
        func.lower(
            func.coalesce(CompanyBankAccount.nickname, CompanyBankAccount.bank_name)
        ),
        CompanyBankAccount.created_at,
    )
    return list(db.scalars(q))


def get_account(
    db: Session, aid: uuid.UUID, *, lock: bool = False
) -> CompanyBankAccount:
    q = select(CompanyBankAccount).where(CompanyBankAccount.id == aid)
    if lock:
        q = q.with_for_update()
    acc = db.scalar(q)
    if acc is None:
        raise BankAccountError("Bank account not found", 404)
    return acc


def default_account(db: Session, *, share: bool = False) -> CompanyBankAccount | None:
    """`share`: FOR SHARE, so a concurrent delete waits for the invoice
    write that is about to reference the account."""
    q = select(CompanyBankAccount).where(CompanyBankAccount.is_default)
    if share:
        q = q.with_for_update(read=True)
    return db.scalar(q)


def _lock_all(db: Session) -> None:
    """Serialise every bank-account write (an advisory lock also covers an
    empty table, where row locks would lock nothing)."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('company_bank_accounts'))"))


def _audit_state(acc: CompanyBankAccount) -> dict[str, Any]:
    return {
        "nickname": acc.nickname,
        "account_name": acc.account_name,
        "bank_name": acc.bank_name,
        "account_number": acc.account_number,
        "ifsc": acc.ifsc,
        "branch": acc.branch,
        "account_type": acc.account_type,
        "is_default": acc.is_default,
        "is_active": acc.is_active,
        "upis": [u.upi_id + (" (primary)" if u.is_primary else "") for u in acc.upis],
    }


def _audit(
    db: Session,
    actor: User,
    acc: CompanyBankAccount,
    action: str,
    before: dict[str, Any] | None = None,
) -> None:
    record(
        db,
        actor=actor,
        action=f"bank_account.{action}",
        entity_type="company_bank_account",
        entity_id=acc.id,
        before=before,
        after=_audit_state(acc) if action != "deleted" else None,
    )


def _check_duplicate(db: Session, data: BankAccountIn, skip: uuid.UUID | None) -> None:
    q = select(CompanyBankAccount.id).where(
        CompanyBankAccount.ifsc == data.ifsc,
        CompanyBankAccount.account_number == data.account_number,
    )
    if skip is not None:
        q = q.where(CompanyBankAccount.id != skip)
    if db.scalar(q) is not None:
        raise BankAccountError(
            "This account number and IFSC are already saved", 409, "account_number"
        )


def _set_upis(db: Session, acc: CompanyBankAccount, data: BankAccountIn) -> None:
    others = db.scalars(
        select(CompanyBankUpi.upi_id).where(
            func.lower(CompanyBankUpi.upi_id).in_(
                [u.upi_id.lower() for u in data.upis]
            ),
            CompanyBankUpi.bank_account_id != acc.id,
        )
    ).first()
    if others is not None:
        raise BankAccountError(
            f"UPI ID {others} is already on another account", 409, "upis"
        )
    acc.upis.clear()
    db.flush()  # free the unique UPI ids before re-adding them
    primary = next((i for i, u in enumerate(data.upis) if u.is_primary), 0)
    for i, u in enumerate(data.upis):
        acc.upis.append(
            CompanyBankUpi(upi_id=u.upi_id, is_primary=i == primary, position=i)
        )


def _apply(acc: CompanyBankAccount, data: BankAccountIn) -> None:
    acc.nickname = data.nickname
    acc.account_name = data.account_name
    acc.bank_name = data.bank_name
    acc.account_number = data.account_number
    acc.ifsc = data.ifsc
    acc.branch = data.branch
    acc.account_type = data.account_type


def _make_default(db: Session, acc: CompanyBankAccount) -> None:
    db.execute(
        update(CompanyBankAccount)
        .where(CompanyBankAccount.is_default, CompanyBankAccount.id != acc.id)
        .values(is_default=False)
        .execution_options(synchronize_session="fetch")
    )
    db.flush()
    acc.is_default = True


def _flush(db: Session) -> None:
    try:
        db.flush()
    except IntegrityError as e:  # a concurrent writer took a UPI id
        if UPI_TAKEN in str(e.orig):
            raise BankAccountError(
                "One of these UPI IDs is already on another account", 409, "upis"
            ) from e
        if ONE_DEFAULT in str(e.orig):
            raise BankAccountError(
                "Another account was made the default just now. Try again.", 409
            ) from e
        raise


def create_account(db: Session, actor: User, data: BankAccountIn) -> CompanyBankAccount:
    _lock_all(db)
    _check_duplicate(db, data, None)
    acc = CompanyBankAccount(is_active=True, is_default=False)
    _apply(acc, data)
    db.add(acc)
    db.flush()
    _set_upis(db, acc, data)
    _flush(db)
    has_default = default_account(db) is not None
    if data.is_default or not has_default:
        _make_default(db, acc)
    _flush(db)
    _audit(db, actor, acc, "created")
    return acc


def update_account(
    db: Session, actor: User, aid: uuid.UUID, data: BankAccountIn
) -> CompanyBankAccount:
    _lock_all(db)
    acc = get_account(db, aid)
    before = _audit_state(acc)
    _check_duplicate(db, data, acc.id)
    _apply(acc, data)
    _set_upis(db, acc, data)
    _flush(db)
    if data.is_default and not acc.is_default:
        if not acc.is_active:
            raise BankAccountError(
                "Reactivate this account before making it the default", 409
            )
        _make_default(db, acc)
    _flush(db)
    _audit(db, actor, acc, "updated", before)
    return acc


def set_default(db: Session, actor: User, aid: uuid.UUID) -> CompanyBankAccount:
    _lock_all(db)
    acc = get_account(db, aid)
    if not acc.is_active:
        raise BankAccountError(
            "Reactivate this account before making it the default", 409
        )
    if not acc.is_default:
        before = _audit_state(acc)
        _make_default(db, acc)
        _flush(db)
        _audit(db, actor, acc, "made_default", before)
    return acc


def set_active(
    db: Session, actor: User, aid: uuid.UUID, active: bool
) -> CompanyBankAccount:
    _lock_all(db)
    acc = get_account(db, aid)
    if acc.is_active == active:
        return acc
    if not active and acc.is_default:
        raise BankAccountError(
            "This is the default account. Make another account the default first.",
            409,
        )
    before = _audit_state(acc)
    acc.is_active = active
    if active and default_account(db) is None:
        _make_default(db, acc)
    _flush(db)
    _audit(db, actor, acc, "activated" if active else "deactivated", before)
    return acc


def delete_account(db: Session, actor: User, aid: uuid.UUID) -> None:
    from app.invoices.models import SalesInvoice

    _lock_all(db)
    acc = get_account(db, aid)
    used = db.scalar(select(exists().where(SalesInvoice.bank_account_id == acc.id)))
    if used:
        raise BankAccountError(
            "Invoices use this account, so it can't be deleted. Deactivate it instead.",
            409,
        )
    if acc.is_default and db.scalar(
        select(func.count())
        .select_from(CompanyBankAccount)
        .where(CompanyBankAccount.is_active, CompanyBankAccount.id != acc.id)
    ):
        raise BankAccountError(
            "This is the default account. Make another account the default first.",
            409,
        )
    before = _audit_state(acc)
    record(
        db,
        actor=actor,
        action="bank_account.deleted",
        entity_type="company_bank_account",
        entity_id=acc.id,
        before=before,
    )
    db.delete(acc)
    db.flush()


# --- invoices ---------------------------------------------------------------

BANK_SNAPSHOT_KEYS = (
    "bank_account_name",
    "bank_name",
    "bank_account_number",
    "bank_ifsc",
    "bank_branch",
    "bank_account_type",
    "upi_id",
)


def bank_fields(acc: CompanyBankAccount | None) -> dict[str, Any]:
    """The bank keys of an invoice's seller snapshot."""
    if acc is None:
        return dict.fromkeys(BANK_SNAPSHOT_KEYS)
    return {
        "bank_account_name": acc.account_name,
        "bank_name": acc.bank_name,
        "bank_account_number": acc.account_number,
        "bank_ifsc": acc.ifsc,
        "bank_branch": acc.branch,
        "bank_account_type": acc.account_type,
        "upi_id": primary_upi(acc),
    }


def check_pickable(db: Session, aid: uuid.UUID | None) -> CompanyBankAccount | None:
    """An account an invoice may name: must exist and be active."""
    if aid is None:
        return None
    acc = db.scalar(
        select(CompanyBankAccount)
        .where(CompanyBankAccount.id == aid)
        .with_for_update(read=True)
    )
    if acc is None or not acc.is_active:
        raise BankAccountError("Pick an active bank account", 422, "bank_account_id")
    return acc


def resolve_for_invoice(
    db: Session, aid: uuid.UUID | None, *, share: bool = False
) -> CompanyBankAccount | None:
    """The account a draft prints: its own pick, else the default (None when
    the company has no accounts yet). `share`: FOR SHARE (issue)."""
    if aid is not None:
        q = select(CompanyBankAccount).where(CompanyBankAccount.id == aid)
        if share:
            q = q.with_for_update(read=True)
        acc = db.scalar(q)
        if acc is not None:
            return acc
    return default_account(db, share=share)
