"""quotation/order lines: gst_rate_manual flag

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-05 19:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0021"
down_revision: str | Sequence[str] | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("quotation_lines", "sales_order_lines")


def upgrade() -> None:
    for t in TABLES:
        op.add_column(
            t,
            sa.Column(
                "gst_rate_manual",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )


def downgrade() -> None:
    for t in TABLES:
        op.drop_column(t, "gst_rate_manual")
