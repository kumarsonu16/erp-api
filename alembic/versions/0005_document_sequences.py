"""document_sequences: gapless per-fiscal-year numbering

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-29 23:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "document_sequences",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("doc_type", sa.String(50), nullable=False),
        sa.Column("fiscal_year", sa.String(7), nullable=False),
        sa.Column("prefix", sa.String(20), nullable=False),
        sa.Column("next_value", sa.Integer, nullable=False),
        sa.Column("padding", sa.Integer, nullable=False),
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
        sa.UniqueConstraint(
            "doc_type", "fiscal_year", name="uq_document_sequences_type_fy"
        ),
    )


def downgrade() -> None:
    op.drop_table("document_sequences")
