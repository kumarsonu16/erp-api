"""company bank accounts (many, savings/current, one default, many UPI IDs)

Moves the single bank account + UPI ID off company_profile into
company_bank_accounts / company_bank_upis (the copied account becomes the
default, type "current" since the type was never recorded), and adds
sales_invoices.bank_account_id. Downgrade copies the default account back
onto the profile.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-14 12:00:00
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0026"
down_revision: str | Sequence[str] | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

uid = postgresql.UUID(as_uuid=True)


def _ts() -> tuple[sa.Column, sa.Column]:
    return (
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


_PROFILE_BANK = (
    ("bank_account_name", 200),
    ("bank_name", 200),
    ("bank_account_number", 40),
    ("bank_ifsc", 11),
    ("bank_branch", 200),
    ("upi_id", 100),
)


def upgrade() -> None:
    op.create_table(
        "company_bank_accounts",
        sa.Column("id", uid, primary_key=True),
        sa.Column("nickname", sa.String(100)),
        sa.Column("account_name", sa.String(200)),
        sa.Column("bank_name", sa.String(200)),
        sa.Column("account_number", sa.String(40)),
        sa.Column("ifsc", sa.String(11)),
        sa.Column("branch", sa.String(200)),
        sa.Column("account_type", sa.String(10), nullable=False),
        sa.Column("is_default", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default="true"),
        *_ts(),
        sa.CheckConstraint(
            "account_type IN ('savings', 'current')",
            name="ck_company_bank_accounts_type",
        ),
        sa.CheckConstraint(
            "ifsc IS NULL OR ifsc ~ '^[A-Z]{4}0[A-Z0-9]{6}$'",
            name="ck_company_bank_accounts_ifsc",
        ),
        sa.CheckConstraint(
            "NOT is_default OR is_active", name="ck_company_bank_accounts_default"
        ),
    )
    op.create_index(
        "uq_company_bank_accounts_one_default",
        "company_bank_accounts",
        ["is_default"],
        unique=True,
        postgresql_where=sa.text("is_default"),
    )
    op.create_table(
        "company_bank_upis",
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            "bank_account_id",
            uid,
            sa.ForeignKey("company_bank_accounts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("upi_id", sa.String(100), nullable=False),
        sa.Column("is_primary", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("position", sa.Integer, nullable=False, server_default="0"),
        *_ts(),
        sa.UniqueConstraint("upi_id", name="uq_company_bank_upis_upi_id"),
    )
    op.create_index(
        "ix_company_bank_upis_bank_account_id",
        "company_bank_upis",
        ["bank_account_id"],
    )
    op.create_index(
        "uq_company_bank_upis_one_primary",
        "company_bank_upis",
        ["bank_account_id"],
        unique=True,
        postgresql_where=sa.text("is_primary"),
    )
    op.add_column(
        "sales_invoices",
        sa.Column("bank_account_id", uid, sa.ForeignKey("company_bank_accounts.id")),
    )
    op.create_index(
        "ix_sales_invoices_bank_account_id", "sales_invoices", ["bank_account_id"]
    )

    # copy the profile's bank details (if any) into the first account
    conn = op.get_bind()
    row = conn.execute(
        sa.text(
            "SELECT bank_account_name, bank_name, bank_account_number, "
            "bank_ifsc, bank_branch, upi_id FROM company_profile "
            "ORDER BY created_at LIMIT 1"
        )
    ).first()
    if row is not None and any(row):
        acc_id = uuid.uuid4()
        conn.execute(
            sa.text(
                "INSERT INTO company_bank_accounts (id, account_name, bank_name, "
                "account_number, ifsc, branch, account_type, is_default, is_active) "
                "VALUES (:id, :n, :b, :a, :i, :br, 'current', true, true)"
            ),
            {
                "id": acc_id,
                "n": row[0],
                "b": row[1],
                "a": "".join(row[2].split()).upper() if row[2] else None,
                "i": row[3],
                "br": row[4],
            },
        )
        conn.execute(
            sa.text(
                "UPDATE sales_invoices SET bank_account_id = :acc "
                "WHERE status <> 'draft' AND seller_snapshot IS NOT NULL "
                "AND seller_snapshot->>'bank_account_number' IS NOT DISTINCT FROM :a "
                "AND seller_snapshot->>'bank_ifsc' IS NOT DISTINCT FROM :i "
                "AND seller_snapshot->>'bank_name' IS NOT DISTINCT FROM :b"
            ),
            {"acc": acc_id, "a": row[2], "i": row[3], "b": row[1]},
        )
        if row[5]:
            conn.execute(
                sa.text(
                    "INSERT INTO company_bank_upis (id, bank_account_id, upi_id, "
                    "is_primary, position) VALUES (:id, :acc, :u, true, 0)"
                ),
                {"id": uuid.uuid4(), "acc": acc_id, "u": row[5]},
            )

    op.drop_constraint("ck_company_profile_ifsc", "company_profile", type_="check")
    for name, _ in _PROFILE_BANK:
        op.drop_column("company_profile", name)


def downgrade() -> None:
    for name, size in _PROFILE_BANK:
        op.add_column("company_profile", sa.Column(name, sa.String(size)))
    op.create_check_constraint(
        "ck_company_profile_ifsc",
        "company_profile",
        "bank_ifsc IS NULL OR bank_ifsc ~ '^[A-Z]{4}0[A-Z0-9]{6}$'",
    )
    op.execute(
        "UPDATE company_profile SET "
        "bank_account_name = a.account_name, bank_name = a.bank_name, "
        "bank_account_number = a.account_number, bank_ifsc = a.ifsc, "
        "bank_branch = a.branch, "
        "upi_id = (SELECT u.upi_id FROM company_bank_upis u "
        "  WHERE u.bank_account_id = a.id AND u.is_primary LIMIT 1) "
        "FROM company_bank_accounts a WHERE a.is_default"
    )
    op.drop_index("ix_sales_invoices_bank_account_id", "sales_invoices")
    op.drop_column("sales_invoices", "bank_account_id")
    op.drop_table("company_bank_upis")
    op.drop_table("company_bank_accounts")
