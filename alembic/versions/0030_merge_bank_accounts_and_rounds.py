"""merge heads: company bank accounts (0026) and the accounting rounds (0027-0029)

The two lines of work branched from 0025 at the same time. This revision only
joins them; it changes nothing in the database.

Revision ID: 0030
Revises: 0026, 0029
Create Date: 2026-12-14 20:00:00
"""

from collections.abc import Sequence

revision: str = "0030"
down_revision: str | Sequence[str] | None = ("0026", "0029")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
