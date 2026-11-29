"""Seed RBAC, the chart of accounts and the initial superadmin. Idempotent.

Usage: SEED_ADMIN_EMAIL=... SEED_ADMIN_PASSWORD=... uv run python scripts/seed.py
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounting.seed import seed_chart_of_accounts
from app.audit.service import record
from app.auth.models import User
from app.auth.service import create_user, normalize_email
from app.db import get_db
from app.rbac.models import Role
from app.rbac.seed import seed_rbac
from app.rbac.service import set_user_roles

MIN_PASSWORD_LENGTH = 12
PLACEHOLDER = "replace_me"


class SeedError(Exception):
    """Invalid seed input or unsafe state; the script exits non-zero."""


def validate_admin_credentials(email: str, password: str) -> None:
    local, at, domain = email.partition("@")
    if not (
        at
        and local
        and "@" not in domain
        and "." in domain
        and not domain.startswith(".")
        and not domain.endswith(".")
    ):
        raise SeedError(f"SEED_ADMIN_EMAIL {email!r} is not a valid email address")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SeedError(
            f"SEED_ADMIN_PASSWORD must be at least {MIN_PASSWORD_LENGTH} characters"
        )
    if PLACEHOLDER in (email.lower(), password.lower()):
        raise SeedError("SEED_ADMIN_EMAIL / SEED_ADMIN_PASSWORD still hold REPLACE_ME")


def seed(db: Session, email: str, password: str) -> str:
    """Seed RBAC, chart of accounts and (optionally) the superadmin. Commits.

    Raises SeedError, having written nothing, on invalid input or when the
    email belongs to an existing non-superadmin user.
    """
    email = email.strip()
    has_admin = bool(email and password)
    if has_admin:
        validate_admin_credentials(email, password)
        existing = db.scalar(select(User).where(User.email == normalize_email(email)))
        if existing is not None and not existing.is_superadmin:
            raise SeedError(
                f"{existing.email} already exists and is not a superadmin; "
                "refusing to grant Super Admin. Use a different SEED_ADMIN_EMAIL."
            )
    seed_rbac(db)
    seed_chart_of_accounts(db)
    if not has_admin:
        db.commit()
        return (
            "RBAC and chart of accounts seeded. SEED_ADMIN_EMAIL / SEED_ADMIN_PASSWORD "
            "not set; skipping superadmin."
        )
    user = existing
    if user is None:
        user = create_user(
            db, email, "Super Admin", password, is_superadmin=True, commit=False
        )
        role = db.scalar(select(Role).where(Role.name == "Super Admin"))
        set_user_roles(db, user, [role.id])
        record(
            db,
            actor=None,
            action="user.create",
            entity_type="user",
            entity_id=user.id,
            after={"email": user.email, "source": "seed"},
        )
    db.commit()
    return (
        f"RBAC and chart of accounts seeded. Superadmin {user.email} "
        f"{'exists' if existing else 'created'}."
    )


def main() -> int:
    db = next(get_db())
    try:
        print(
            seed(
                db,
                os.environ.get("SEED_ADMIN_EMAIL", ""),
                os.environ.get("SEED_ADMIN_PASSWORD", ""),
            )
        )
        return 0
    except SeedError as e:
        db.rollback()
        print(f"seed failed: {e}", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
