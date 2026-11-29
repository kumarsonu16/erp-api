"""Seed RBAC, the chart of accounts and the initial superadmin. Idempotent.

Usage: SEED_ADMIN_EMAIL=... SEED_ADMIN_PASSWORD=... uv run python scripts/seed.py
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select

from app.accounting.seed import seed_chart_of_accounts
from app.auth.models import User
from app.auth.service import create_user, normalize_email
from app.db import get_db
from app.rbac.models import Role
from app.rbac.seed import seed_rbac
from app.rbac.service import set_user_roles


def main() -> None:
    db = next(get_db())
    try:
        seed_rbac(db)
        seed_chart_of_accounts(db)
        email = os.environ.get("SEED_ADMIN_EMAIL", "").strip()
        password = os.environ.get("SEED_ADMIN_PASSWORD", "")
        if not email or not password:
            db.commit()
            print(
                "RBAC and chart of accounts seeded. SEED_ADMIN_EMAIL / SEED_ADMIN_PASSWORD not set; "
                "skipping superadmin."
            )
            return
        user = db.scalar(select(User).where(User.email == normalize_email(email)))
        created = user is None
        if user is None:
            user = create_user(db, email, "Super Admin", password, is_superadmin=True)
        role = db.scalar(select(Role).where(Role.name == "Super Admin"))
        set_user_roles(db, user, [role.id])
        db.commit()
        print(
            f"RBAC and chart of accounts seeded. Superadmin {user.email} {'created' if created else 'exists'}."
        )
    finally:
        db.close()


if __name__ == "__main__":
    main()
