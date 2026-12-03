"""storage links, nullable invoice file, corrects_id

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-03 20:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0013"
down_revision: str | Sequence[str] | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("stored_files", sa.Column("external_id", sa.String(200)))
    op.add_column("stored_files", sa.Column("web_url", sa.String(500)))
    op.add_column(
        "stored_files",
        sa.Column(
            "relocate_pending",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.alter_column("purchase_invoices", "file_id", nullable=True)
    op.add_column(
        "purchase_invoices",
        sa.Column(
            "corrects_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("purchase_invoices.id", name="fk_purchase_invoices_corrects"),
        ),
    )
    op.create_index(
        "ix_purchase_invoices_corrects_id", "purchase_invoices", ["corrects_id"]
    )


def downgrade() -> None:
    # Fails if invoices without a file exist (file_id is NOT NULL again).
    op.drop_index("ix_purchase_invoices_corrects_id", "purchase_invoices")
    op.drop_column("purchase_invoices", "corrects_id")
    op.alter_column("purchase_invoices", "file_id", nullable=False)
    op.drop_column("stored_files", "relocate_pending")
    op.drop_column("stored_files", "web_url")
    op.drop_column("stored_files", "external_id")
