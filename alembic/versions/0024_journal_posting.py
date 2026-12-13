"""journal posting: accounts 1303/5210 and source index

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-13 10:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0024"
down_revision: str | Sequence[str] | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO accounts (id, code, name, type, is_system, is_active)
        SELECT gen_random_uuid(), v.code, v.name, v.type, true, true
        FROM (VALUES ('1303', 'Input Cess', 'asset'),
                     ('5210', 'Purchase Charges', 'expense')) AS v(code, name, type)
        WHERE NOT EXISTS (SELECT 1 FROM accounts a WHERE a.code = v.code)
        """
    )
    op.create_index(
        "ix_journal_entries_source",
        "journal_entries",
        ["source_type", "source_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_journal_entries_source", table_name="journal_entries")
    op.execute("DELETE FROM accounts WHERE code IN ('1303', '5210')")
