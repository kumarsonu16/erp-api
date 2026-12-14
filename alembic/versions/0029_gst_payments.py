"""gst payments: money paid to the government against a month's output GST

Adds the gst_payments table (one row per payment: the month it settles, the
date paid, mode, per-head amounts and total; cancelled rows are kept). Makes
sure the gst.* permissions exist and that the system Admin and Accountant roles
hold them (they usually already do; the inserts are idempotent).

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-14 15:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0029"
down_revision: str | Sequence[str] | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

uid = postgresql.UUID(as_uuid=True)

STATUSES = ("confirmed", "cancelled")
MODES = ("cash", "upi", "bank_transfer", "cheque")
ACTIONS = ("view", "create", "edit", "delete", "approve", "export", "download")
ROLES = ("Admin", "Accountant")


def _in(col: str, values: Sequence[str]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _money(name: str) -> sa.Column:
    return sa.Column(name, sa.Numeric(14, 2), nullable=False, server_default="0")


def upgrade() -> None:
    op.create_table(
        "gst_payments",
        sa.Column("id", uid, primary_key=True),
        sa.Column("number", sa.String(30), nullable=False, unique=True),
        sa.Column("for_month", sa.Date(), nullable=False),
        sa.Column("paid_on", sa.Date(), nullable=False),
        sa.Column("mode", sa.String(20), nullable=False),
        sa.Column("reference", sa.String(100)),
        _money("cgst"),
        _money("sgst"),
        _money("igst"),
        _money("cess"),
        _money("total"),
        sa.Column("status", sa.String(20), nullable=False, server_default="confirmed"),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.Column("cancelled_by", uid, sa.ForeignKey("users.id")),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_reason", sa.Text()),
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
        sa.CheckConstraint(_in("status", STATUSES), name="ck_gst_payments_status"),
        sa.CheckConstraint(_in("mode", MODES), name="ck_gst_payments_mode"),
        sa.CheckConstraint(
            "EXTRACT(DAY FROM for_month) = 1", name="ck_gst_payments_for_month"
        ),
        sa.CheckConstraint(
            "cgst >= 0 AND sgst >= 0 AND igst >= 0 AND cess >= 0",
            name="ck_gst_payments_heads",
        ),
        sa.CheckConstraint(
            "total > 0 AND total = cgst + sgst + igst + cess",
            name="ck_gst_payments_total",
        ),
    )
    op.create_index("ix_gst_payments_for_month", "gst_payments", ["for_month"])
    op.create_index("ix_gst_payments_paid_on", "gst_payments", ["paid_on"])

    conn = op.get_bind()
    for action in ACTIONS:
        conn.execute(
            sa.text(
                "INSERT INTO permissions (id, code) "
                "SELECT gen_random_uuid(), CAST(:c AS varchar) "
                "WHERE NOT EXISTS "
                "(SELECT 1 FROM permissions WHERE code = CAST(:c AS varchar))"
            ),
            {"c": f"gst.{action}"},
        )
    for role in ROLES:
        for action in ACTIONS:
            conn.execute(
                sa.text(
                    "INSERT INTO role_permissions (role_id, permission_id) "
                    "SELECT r.id, p.id FROM roles r, permissions p "
                    "WHERE r.name = :r AND r.is_system AND p.code = :c "
                    "ON CONFLICT DO NOTHING"
                ),
                {"r": role, "c": f"gst.{action}"},
            )


def downgrade() -> None:
    conn = op.get_bind()
    if conn.execute(sa.text("SELECT 1 FROM gst_payments LIMIT 1")).first():
        raise RuntimeError(
            "Cannot downgrade 0029: GST payments exist (their journals would be "
            "left without a document)."
        )
    # the gst.* permissions and grants stay: they predate this revision's table
    op.drop_table("gst_payments")
