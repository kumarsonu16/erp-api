"""index stock_reservations.order_line_id

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-05 18:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0020"
down_revision: str | Sequence[str] | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_stock_reservations_order_line_id",
        "stock_reservations",
        ["order_line_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_stock_reservations_order_line_id", table_name="stock_reservations"
    )
