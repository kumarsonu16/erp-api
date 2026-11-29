"""journal integrity: balanced-entry constraint trigger, one reversal per entry

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-30 10:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FUNC = """
CREATE OR REPLACE FUNCTION journal_entry_check_balanced() RETURNS trigger AS $$
DECLARE
    total_debit numeric;
    total_credit numeric;
    line_count integer;
BEGIN
    SELECT COALESCE(SUM(debit), 0), COALESCE(SUM(credit), 0), COUNT(*)
      INTO total_debit, total_credit, line_count
      FROM journal_lines WHERE entry_id = NEW.entry_id;
    IF line_count < 2 THEN
        RAISE EXCEPTION 'journal entry % has fewer than 2 lines', NEW.entry_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF total_debit <> total_credit THEN
        RAISE EXCEPTION 'journal entry % is unbalanced: debit % <> credit %',
            NEW.entry_id, total_debit, total_credit
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    op.execute(FUNC)
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_journal_lines_balanced
        AFTER INSERT ON journal_lines
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION journal_entry_check_balanced()
        """
    )
    op.create_index(
        "uq_journal_entries_reverses_id",
        "journal_entries",
        ["reverses_id"],
        unique=True,
        postgresql_where="reverses_id IS NOT NULL",
    )


def downgrade() -> None:
    op.drop_index("uq_journal_entries_reverses_id", table_name="journal_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_journal_lines_balanced ON journal_lines")
    op.execute("DROP FUNCTION IF EXISTS journal_entry_check_balanced()")
