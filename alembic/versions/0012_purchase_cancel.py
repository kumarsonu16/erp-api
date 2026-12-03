"""purchase invoices: cancelled status and cancel columns

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-03 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0012"
down_revision: str | Sequence[str] | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CK = "ck_purchase_invoices_status"


def upgrade() -> None:
    op.drop_constraint(CK, "purchase_invoices", type_="check")
    op.create_check_constraint(
        CK, "purchase_invoices", "status IN ('draft','confirmed','cancelled')"
    )
    op.add_column(
        "purchase_invoices",
        sa.Column(
            "cancelled_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_purchase_invoices_cancelled_by"),
        ),
    )
    op.add_column(
        "purchase_invoices",
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
    )
    op.add_column("purchase_invoices", sa.Column("cancel_reason", sa.Text()))


def downgrade() -> None:
    # Fails if cancelled invoices exist (the old CHECK rejects them).
    op.drop_column("purchase_invoices", "cancel_reason")
    op.drop_column("purchase_invoices", "cancelled_at")
    op.drop_column("purchase_invoices", "cancelled_by")
    op.drop_constraint(CK, "purchase_invoices", type_="check")
    op.create_check_constraint(
        CK, "purchase_invoices", "status IN ('draft','confirmed')"
    )
