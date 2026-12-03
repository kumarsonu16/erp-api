"""vendors

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-03 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "vendors",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("gstin", sa.String(15), nullable=True, unique=True),
        sa.Column("pan", sa.String(10), nullable=True),
        sa.Column("state", sa.String(100)),
        sa.Column("state_code", sa.String(2)),
        sa.Column("address", sa.Text),
        sa.Column("city", sa.String(100)),
        sa.Column("pin", sa.String(10)),
        sa.Column("phone", sa.String(30)),
        sa.Column("email", sa.String(255)),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("notes", sa.Text),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_vendors_pan", "vendors", ["pan"])


def downgrade() -> None:
    op.drop_index("ix_vendors_pan", table_name="vendors")
    op.drop_table("vendors")
