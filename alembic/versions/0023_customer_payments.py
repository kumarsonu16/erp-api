"""customer payments, allocations, allocation moves, refund sources

Also grants Sales Executive payments.view/create and revokes payments.view
from the system Purchase Manager role.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-06 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0023"
down_revision: str | Sequence[str] | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

uid = postgresql.UUID(as_uuid=True)

MODES = ("cash", "upi", "bank_transfer", "cheque")
KINDS = ("receipt", "refund")
STATUSES = ("active", "cancelled")
TARGETS = ("order", "invoice", "credit")
SOURCES = (
    "manual",
    "auto_issue",
    "invoice_cancel",
    "order_close",
    "order_cancel",
    "apply_credit",
    "reallocate",
    "order_edit",
    "refund",
    "refund_cancel",
    "payment_cancel",
)
ROLE = "Sales Executive"
CODES = ("payments.view", "payments.create")
# customer receipts aren't purchasing's; vendor payments get their own codes
REVOKE_ROLE = "Purchase Manager"
REVOKE_CODES = ("payments.view",)


def _in(col: str, values: Sequence[str]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _target_check(target: str, order: str, invoice: str) -> str:
    return (
        f"({target} = 'order' AND {order} IS NOT NULL AND {invoice} IS NULL) OR "
        f"({target} = 'invoice' AND {invoice} IS NOT NULL AND {order} IS NULL) OR "
        f"({target} = 'credit' AND {order} IS NULL AND {invoice} IS NULL)"
    )


def _end_check(end: str) -> str:
    return (
        f"({end}_target IS NULL AND {end}_order_id IS NULL"
        f" AND {end}_invoice_id IS NULL)"
        f" OR ({end}_target IS NOT NULL AND ("
        + _target_check(f"{end}_target", f"{end}_order_id", f"{end}_invoice_id")
        + "))"
    )


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        server_default=sa.func.now(),
        nullable=False,
    )


def upgrade() -> None:
    op.create_table(
        "customer_payments",
        sa.Column("id", uid, primary_key=True),
        sa.Column("number", sa.String(30), nullable=False, unique=True),
        sa.Column("kind", sa.String(10), nullable=False, server_default="receipt"),
        sa.Column("customer_id", uid, sa.ForeignKey("customers.id"), nullable=False),
        sa.Column("payment_date", sa.Date(), nullable=False),
        sa.Column("mode", sa.String(20), nullable=False),
        sa.Column("reference", sa.String(100)),
        sa.Column("cheque_date", sa.Date()),
        sa.Column("bank_name", sa.String(200)),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("notes", sa.Text()),
        sa.Column("proof_file_id", uid, sa.ForeignKey("stored_files.id")),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("cancel_reason", sa.Text()),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        sa.Column("cancelled_by", uid, sa.ForeignKey("users.id")),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        _created_at(),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(_in("kind", KINDS), name="ck_customer_payments_kind"),
        sa.CheckConstraint(_in("mode", MODES), name="ck_customer_payments_mode"),
        sa.CheckConstraint(_in("status", STATUSES), name="ck_customer_payments_status"),
        sa.CheckConstraint("amount > 0", name="ck_customer_payments_amount"),
    )
    op.create_index(
        "ix_customer_payments_customer_date",
        "customer_payments",
        ["customer_id", "payment_date"],
    )

    op.create_table(
        "payment_allocations",
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            "payment_id",
            uid,
            sa.ForeignKey("customer_payments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("target", sa.String(10), nullable=False),
        sa.Column("sales_order_id", uid, sa.ForeignKey("sales_orders.id")),
        sa.Column("sales_invoice_id", uid, sa.ForeignKey("sales_invoices.id")),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        _created_at(),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.CheckConstraint(
            _in("target", TARGETS), name="ck_payment_allocations_target"
        ),
        sa.CheckConstraint(
            _in("source", SOURCES), name="ck_payment_allocations_source"
        ),
        sa.CheckConstraint("amount > 0", name="ck_payment_allocations_amount"),
        sa.CheckConstraint(
            _target_check("target", "sales_order_id", "sales_invoice_id"),
            name="ck_payment_allocations_target_fks",
        ),
    )
    op.create_index(
        "ix_payment_allocations_payment_id", "payment_allocations", ["payment_id"]
    )
    op.create_index(
        "ix_payment_allocations_sales_order_id",
        "payment_allocations",
        ["sales_order_id"],
    )
    op.create_index(
        "ix_payment_allocations_sales_invoice_id",
        "payment_allocations",
        ["sales_invoice_id"],
    )
    op.create_index(
        "ix_payment_allocations_credit",
        "payment_allocations",
        ["payment_id"],
        postgresql_where=sa.text("target = 'credit'"),
    )

    op.create_table(
        "payment_allocation_moves",
        sa.Column("id", uid, primary_key=True),
        # insertion order: history is listed by it
        sa.Column("seq", sa.BigInteger, sa.Identity(), nullable=False),
        sa.Column(
            "payment_id",
            uid,
            sa.ForeignKey("customer_payments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("from_target", sa.String(10)),  # NULL = new money
        sa.Column("from_order_id", uid, sa.ForeignKey("sales_orders.id")),
        sa.Column("from_invoice_id", uid, sa.ForeignKey("sales_invoices.id")),
        sa.Column("to_target", sa.String(10)),  # NULL = money leaving
        sa.Column("to_order_id", uid, sa.ForeignKey("sales_orders.id")),
        sa.Column("to_invoice_id", uid, sa.ForeignKey("sales_invoices.id")),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        _created_at(),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.CheckConstraint(
            _in("from_target", TARGETS), name="ck_payment_moves_from_target"
        ),
        sa.CheckConstraint(
            _in("to_target", TARGETS), name="ck_payment_moves_to_target"
        ),
        sa.CheckConstraint(_in("source", SOURCES), name="ck_payment_moves_source"),
        sa.CheckConstraint("amount > 0", name="ck_payment_moves_amount"),
        sa.CheckConstraint(_end_check("from"), name="ck_payment_moves_from_fks"),
        sa.CheckConstraint(_end_check("to"), name="ck_payment_moves_to_fks"),
    )
    op.create_index(
        "ix_payment_allocation_moves_payment_id",
        "payment_allocation_moves",
        ["payment_id"],
    )

    op.create_table(
        "refund_sources",
        sa.Column(
            "refund_id",
            uid,
            sa.ForeignKey("customer_payments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "payment_id",
            uid,
            sa.ForeignKey("customer_payments.id"),
            primary_key=True,
        ),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.CheckConstraint("amount > 0", name="ck_refund_sources_amount"),
    )
    op.create_index("ix_refund_sources_payment_id", "refund_sources", ["payment_id"])

    conn = op.get_bind()
    # system Purchase Manager loses payments.view (custom roles untouched)
    conn.execute(
        sa.text(
            "DELETE FROM role_permissions WHERE role_id IN "
            "(SELECT id FROM roles WHERE name = :n AND is_system) AND permission_id IN "
            "(SELECT id FROM permissions WHERE code IN :codes)"
        ).bindparams(sa.bindparam("codes", expanding=True)),
        {"n": REVOKE_ROLE, "codes": list(REVOKE_CODES)},
    )
    # existing Sales Executive role gets view/create (idempotent)
    role_id = conn.execute(
        sa.text("SELECT id FROM roles WHERE name = :n AND is_system"), {"n": ROLE}
    ).scalar()
    if role_id is None:
        return
    for code in CODES:
        conn.execute(
            sa.text(
                "INSERT INTO permissions (id, code) "
                "SELECT gen_random_uuid(), CAST(:c AS varchar) "
                "WHERE NOT EXISTS "
                "(SELECT 1 FROM permissions WHERE code = CAST(:c AS varchar))"
            ),
            {"c": code},
        )
        conn.execute(
            sa.text(
                "INSERT INTO role_permissions (role_id, permission_id) "
                "SELECT :r, id FROM permissions WHERE code = :c "
                "ON CONFLICT DO NOTHING"
            ),
            {"r": role_id, "c": code},
        )


def downgrade() -> None:
    conn = op.get_bind()
    # give the system Purchase Manager its payments.view back
    pm_id = conn.execute(
        sa.text("SELECT id FROM roles WHERE name = :n AND is_system"),
        {"n": REVOKE_ROLE},
    ).scalar()
    if pm_id is not None:
        for code in REVOKE_CODES:
            conn.execute(
                sa.text(
                    "INSERT INTO permissions (id, code) "
                    "SELECT gen_random_uuid(), CAST(:c AS varchar) "
                    "WHERE NOT EXISTS "
                    "(SELECT 1 FROM permissions WHERE code = CAST(:c AS varchar))"
                ),
                {"c": code},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO role_permissions (role_id, permission_id) "
                    "SELECT :r, id FROM permissions WHERE code = :c "
                    "ON CONFLICT DO NOTHING"
                ),
                {"r": pm_id, "c": code},
            )
    conn.execute(
        sa.text(
            "DELETE FROM role_permissions WHERE role_id = "
            "(SELECT id FROM roles WHERE name = :n AND is_system) AND permission_id IN "
            "(SELECT id FROM permissions WHERE code IN :codes)"
        ).bindparams(sa.bindparam("codes", expanding=True)),
        {"n": ROLE, "codes": list(CODES)},
    )
    op.drop_table("refund_sources")
    op.drop_table("payment_allocation_moves")
    op.drop_table("payment_allocations")
    op.drop_table("customer_payments")
