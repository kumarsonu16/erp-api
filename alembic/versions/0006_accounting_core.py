"""accounting_core: chart of accounts and append-only journals

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-29 23:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def _ts() -> list[sa.Column]:
    return [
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
    ]


def upgrade() -> None:
    op.create_table(
        "accounts",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("code", sa.String(20), nullable=False, unique=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("parent_id", UUID, sa.ForeignKey("accounts.id")),
        sa.Column("is_system", sa.Boolean, nullable=False),
        sa.Column("is_active", sa.Boolean, nullable=False),
        *_ts(),
        sa.CheckConstraint(
            "type IN ('asset','liability','equity','income','expense')",
            name="ck_accounts_type",
        ),
    )
    op.create_table(
        "journal_entries",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("number", sa.String(30), nullable=False, unique=True),
        sa.Column("entry_date", sa.Date, nullable=False),
        sa.Column("narration", sa.Text, nullable=False),
        sa.Column("source_type", sa.String(50)),
        sa.Column("source_id", UUID),
        sa.Column("reverses_id", UUID, sa.ForeignKey("journal_entries.id")),
        sa.Column("reversed_by_id", UUID, sa.ForeignKey("journal_entries.id")),
        sa.Column("posted_by_id", UUID, sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "posted_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_journal_entries_entry_date", "journal_entries", ["entry_date"])
    op.create_table(
        "journal_lines",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "entry_id", UUID, sa.ForeignKey("journal_entries.id"), nullable=False
        ),
        sa.Column("line_no", sa.Integer, nullable=False),
        sa.Column("account_id", UUID, sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("debit", sa.Numeric(18, 2), nullable=False, server_default="0"),
        sa.Column("credit", sa.Numeric(18, 2), nullable=False, server_default="0"),
        sa.Column("party_type", sa.String(20)),
        sa.Column("party_id", UUID),
        sa.CheckConstraint(
            "debit >= 0 AND credit >= 0 AND (debit = 0) <> (credit = 0)",
            name="ck_journal_lines_one_side",
        ),
        sa.CheckConstraint(
            "party_type IS NULL OR party_type IN ('customer','vendor')",
            name="ck_journal_lines_party_type",
        ),
    )
    op.create_index("ix_journal_lines_entry", "journal_lines", ["entry_id"])
    op.create_index("ix_journal_lines_account", "journal_lines", ["account_id"])

    op.execute(
        """
        CREATE FUNCTION journal_immutable() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only (% not allowed)', TG_TABLE_NAME, TG_OP;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE FUNCTION journal_entries_guard() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'UPDATE'
               AND OLD.reversed_by_id IS NULL
               AND NEW.reversed_by_id IS NOT NULL
               AND (to_jsonb(NEW) - 'reversed_by_id')
                   = (to_jsonb(OLD) - 'reversed_by_id') THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION '% is append-only (% not allowed)', TG_TABLE_NAME, TG_OP;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "CREATE TRIGGER journal_entries_no_change BEFORE UPDATE OR DELETE "
        "ON journal_entries FOR EACH ROW EXECUTE FUNCTION journal_entries_guard()"
    )
    op.execute(
        "CREATE TRIGGER journal_lines_no_change BEFORE UPDATE OR DELETE "
        "ON journal_lines FOR EACH ROW EXECUTE FUNCTION journal_immutable()"
    )
    for t in ("journal_entries", "journal_lines"):
        op.execute(
            f"CREATE TRIGGER {t}_no_truncate BEFORE TRUNCATE ON {t} "
            "FOR EACH STATEMENT EXECUTE FUNCTION journal_immutable()"
        )


def downgrade() -> None:
    for t in ("journal_entries", "journal_lines"):
        op.execute(f"DROP TRIGGER {t}_no_truncate ON {t}")
    op.execute("DROP TRIGGER journal_lines_no_change ON journal_lines")
    op.execute("DROP TRIGGER journal_entries_no_change ON journal_entries")
    op.execute("DROP FUNCTION journal_entries_guard()")
    op.execute("DROP FUNCTION journal_immutable()")
    op.drop_table("journal_lines")
    op.drop_table("journal_entries")
    op.drop_table("accounts")
