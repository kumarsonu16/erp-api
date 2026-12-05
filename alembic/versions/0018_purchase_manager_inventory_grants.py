"""grant Purchase Manager inventory.create and inventory.edit

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-05 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0018"
down_revision: str | Sequence[str] | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLE = "Purchase Manager"
CODES = ("inventory.create", "inventory.edit")


def upgrade() -> None:
    conn = op.get_bind()
    role_id = conn.execute(
        sa.text("SELECT id FROM roles WHERE name = :n"), {"n": ROLE}
    ).scalar()
    if role_id is None:
        return
    for code in CODES:
        conn.execute(
            sa.text(
                "INSERT INTO permissions (id, code) "
                "SELECT gen_random_uuid(), CAST(:c AS varchar) "
                "WHERE NOT EXISTS "
                "(SELECT 1 FROM permissions WHERE code = CAST(:c AS varchar))"
            ),
            {"c": code},
        )
        conn.execute(
            sa.text(
                "INSERT INTO role_permissions (role_id, permission_id) "
                "SELECT :r, id FROM permissions WHERE code = :c "
                "ON CONFLICT DO NOTHING"
            ),
            {"r": role_id, "c": code},
        )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "DELETE FROM role_permissions WHERE role_id = "
            "(SELECT id FROM roles WHERE name = :n) AND permission_id IN "
            "(SELECT id FROM permissions WHERE code IN :codes)"
        ).bindparams(sa.bindparam("codes", expanding=True)),
        {"n": ROLE, "codes": list(CODES)},
    )
