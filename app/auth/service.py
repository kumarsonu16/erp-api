import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import RefreshToken, User
from app.auth.security import (
    create_access_token,
    hash_password,
    hash_refresh_token,
    new_refresh_token,
    verify_password,
)
from app.common.time import now_utc
from app.config import get_settings

# Verified against when the email is unknown, to keep timing similar.
_DUMMY_HASH = hash_password("dummy-password-for-timing")


class AuthError(Exception):
    """Authentication failed; message is safe to show to the client."""


INVALID_CREDENTIALS = "Invalid email or password"
INVALID_SESSION = "Invalid or expired session"
MAX_AUDIT_EMAIL = 100


def normalize_email(email: str) -> str:
    return email.strip().lower()


def create_user(
    db: Session,
    email: str,
    full_name: str,
    password: str,
    *,
    is_superadmin: bool = False,
    commit: bool = True,
) -> User:
    user = User(
        email=normalize_email(email),
        full_name=full_name,
        password_hash=hash_password(password),
        is_superadmin=is_superadmin,
    )
    db.add(user)
    if commit:
        db.commit()
    else:
        db.flush()
    return user


def _issue_refresh(
    db: Session, user_id: uuid.UUID, family_id: uuid.UUID
) -> tuple[str, RefreshToken]:
    raw = new_refresh_token()
    row = RefreshToken(
        user_id=user_id,
        token_hash=hash_refresh_token(raw),
        family_id=family_id,
        expires_at=now_utc() + timedelta(days=get_settings().refresh_token_days),
    )
    db.add(row)
    db.flush()
    return raw, row


def _revoke_family(db: Session, family_id: uuid.UUID) -> None:
    now = now_utc()
    rows = db.scalars(
        select(RefreshToken).where(
            RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None)
        )
    )
    for r in rows:
        r.revoked_at = now


def _login_failed(db: Session, email: str, ip: str | None) -> AuthError:
    # Committed here so the failed attempt persists even though the caller 401s.
    record(
        db,
        actor=None,
        action="auth.login_failed",
        entity_type="user",
        entity_id=None,
        after={"email": email[:MAX_AUDIT_EMAIL]},
        ip=ip,
    )
    db.commit()
    return AuthError(INVALID_CREDENTIALS)


def record_login_locked(db: Session, email: str, ip: str | None = None) -> None:
    """Audit a rate-limited login. Commits so the row survives the 429."""
    record(
        db,
        actor=None,
        action="auth.login_locked",
        entity_type="user",
        entity_id=None,
        after={"email": normalize_email(email)[:MAX_AUDIT_EMAIL]},
        ip=ip,
    )
    db.commit()


def login(
    db: Session, email: str, password: str, ip: str | None = None
) -> tuple[str, str]:
    email = normalize_email(email)
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        verify_password(password, _DUMMY_HASH)
        raise _login_failed(db, email, ip)
    if not verify_password(password, user.password_hash) or not user.is_active:
        raise _login_failed(db, email, ip)
    user.last_login_at = now_utc()
    raw, _ = _issue_refresh(db, user.id, uuid.uuid4())
    record(
        db,
        actor=user,
        action="auth.login",
        entity_type="user",
        entity_id=user.id,
        ip=ip,
    )
    db.commit()
    return create_access_token(user.id), raw


def rotate_refresh(db: Session, raw: str, ip: str | None = None) -> tuple[str, str]:
    row = db.scalar(
        select(RefreshToken)
        .where(RefreshToken.token_hash == hash_refresh_token(raw))
        .with_for_update()
    )
    if row is None:
        raise AuthError(INVALID_SESSION)
    if row.revoked_at is not None or row.replaced_by_id is not None:
        # Reuse of a spent token: assume theft, kill the whole family.
        _revoke_family(db, row.family_id)
        record(
            db,
            actor=db.get(User, row.user_id),
            action="auth.refresh_reuse",
            entity_type="user",
            entity_id=row.user_id,
            after={"family_id": row.family_id},
            ip=ip,
        )
        db.commit()
        raise AuthError(INVALID_SESSION)
    user = db.get(User, row.user_id)
    if row.expires_at <= now_utc() or user is None or not user.is_active:
        _revoke_family(db, row.family_id)
        db.commit()
        raise AuthError(INVALID_SESSION)
    new_raw, new_row = _issue_refresh(db, row.user_id, row.family_id)
    row.revoked_at = now_utc()
    row.replaced_by_id = new_row.id
    db.commit()
    return create_access_token(row.user_id), new_raw


def logout(db: Session, raw: str, ip: str | None = None) -> None:
    row = db.scalar(
        select(RefreshToken).where(RefreshToken.token_hash == hash_refresh_token(raw))
    )
    if row is not None:
        _revoke_family(db, row.family_id)
        record(
            db,
            actor=db.get(User, row.user_id),
            action="auth.logout",
            entity_type="user",
            entity_id=row.user_id,
            ip=ip,
        )
        db.commit()


def revoke_user_sessions(db: Session, user_id: uuid.UUID) -> None:
    """Revoke every live refresh token of a user (caller commits)."""
    now = now_utc()
    rows = db.scalars(
        select(RefreshToken).where(
            RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None)
        )
    )
    for r in rows:
        r.revoked_at = now
