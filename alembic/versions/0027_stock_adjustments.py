"""stock adjustments: documents, lines, movement and serial links, permissions

Adds the stock_adjustments / stock_adjustment_lines tables, links stock
movements and serial units to them, allows the serial status 'written_off',
widens the serial one-source check to three sources, and grants the new
stock_adjustments permissions to the system Inventory Manager, Purchase
Manager, Accountant and Admin roles.

Revision ID: 0027
Revises: 0025
Create Date: 2026-12-14 09:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0027"
down_revision: str | Sequence[str] | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

uid = postgresql.UUID(as_uuid=True)

STATUSES = ("draft", "confirmed", "cancelled")
REASONS = ("count_correction", "damaged", "lost", "found", "other")
DIRECTIONS = ("in", "out")
SERIAL_OLD = ("in_stock", "sold", "returned", "defective")
SERIAL_NEW = (*SERIAL_OLD, "written_off")

MODULE = "stock_adjustments"
ACTIONS = ("view", "create", "edit", "delete", "approve", "export", "download")
GRANTS = {
    "Admin": ACTIONS,
    "Inventory Manager": ("view", "create", "edit"),
    "Purchase Manager": ("view", "create", "edit"),
    "Accountant": ("view",),
}


def _in(col: str, values: Sequence[str]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.create_table(
        "stock_adjustments",
        sa.Column("id", uid, primary_key=True),
        sa.Column("number", sa.String(30), unique=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("adj_date", sa.Date(), nullable=False),
        sa.Column("reason", sa.String(30), nullable=False),
        sa.Column("notes", sa.Text()),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.Column("confirmed_by", uid, sa.ForeignKey("users.id")),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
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
        sa.CheckConstraint(_in("status", STATUSES), name="ck_stock_adjustments_status"),
        sa.CheckConstraint(_in("reason", REASONS), name="ck_stock_adjustments_reason"),
    )
    op.create_index("ix_stock_adjustments_adj_date", "stock_adjustments", ["adj_date"])

    op.create_table(
        "stock_adjustment_lines",
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            "adjustment_id",
            uid,
            sa.ForeignKey("stock_adjustments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("product_id", uid, sa.ForeignKey("products.id"), nullable=False),
        sa.Column("direction", sa.String(10), nullable=False),
        sa.Column("qty", sa.Numeric(14, 3), nullable=False),
        sa.Column("unit_cost", sa.Numeric(14, 4)),
        sa.Column("value", sa.Numeric(14, 2)),
        sa.Column("note", sa.Text()),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.UniqueConstraint(
            "adjustment_id", "position", name="uq_stock_adjustment_lines_position"
        ),
        sa.CheckConstraint("qty > 0", name="ck_stock_adjustment_lines_qty"),
        sa.CheckConstraint(
            _in("direction", DIRECTIONS), name="ck_stock_adjustment_lines_direction"
        ),
        sa.CheckConstraint(
            "unit_cost IS NULL OR unit_cost >= 0",
            name="ck_stock_adjustment_lines_cost",
        ),
    )
    op.create_index(
        "ix_stock_adjustment_lines_adjustment_id",
        "stock_adjustment_lines",
        ["adjustment_id"],
    )
    op.create_index(
        "ix_stock_adjustment_lines_product_id", "stock_adjustment_lines", ["product_id"]
    )

    # --- stock movements ------------------------------------------------------
    op.add_column("stock_movements", sa.Column("stock_adjustment_id", uid))
    op.create_foreign_key(
        "fk_stock_movements_stock_adjustment_id",
        "stock_movements",
        "stock_adjustments",
        ["stock_adjustment_id"],
        ["id"],
    )
    op.create_index(
        "ix_stock_movements_stock_adjustment_id",
        "stock_movements",
        ["stock_adjustment_id"],
    )

    # --- serial units -----------------------------------------------------------
    for col in ("stock_adjustment_line_id", "removed_by_adjustment_line_id"):
        op.add_column("serial_units", sa.Column(col, uid))
        op.create_foreign_key(
            f"fk_serial_units_{col}",
            "serial_units",
            "stock_adjustment_lines",
            [col],
            ["id"],
        )
        op.create_index(f"ix_serial_units_{col}", "serial_units", [col])
    op.drop_constraint("ck_serial_units_status", "serial_units", type_="check")
    op.create_check_constraint(
        "ck_serial_units_status", "serial_units", _in("status", SERIAL_NEW)
    )
    op.drop_constraint("ck_serial_units_one_source", "serial_units", type_="check")
    op.create_check_constraint(
        "ck_serial_units_one_source",
        "serial_units",
        "num_nonnulls(purchase_invoice_line_id, opening_stock_line_id,"
        " stock_adjustment_line_id) = 1",
    )

    # --- permissions --------------------------------------------------------------
    conn = op.get_bind()
    for action in ACTIONS:
        conn.execute(
            sa.text(
                "INSERT INTO permissions (id, code) "
                "SELECT gen_random_uuid(), CAST(:c AS varchar) "
                "WHERE NOT EXISTS "
                "(SELECT 1 FROM permissions WHERE code = CAST(:c AS varchar))"
            ),
            {"c": f"{MODULE}.{action}"},
        )
    for role, actions in GRANTS.items():
        for action in actions:
            conn.execute(
                sa.text(
                    "INSERT INTO role_permissions (role_id, permission_id) "
                    "SELECT r.id, p.id FROM roles r, permissions p "
                    "WHERE r.name = :r AND r.is_system AND p.code = :c "
                    "ON CONFLICT DO NOTHING"
                ),
                {"r": role, "c": f"{MODULE}.{action}"},
            )


def downgrade() -> None:
    conn = op.get_bind()
    if conn.execute(sa.text("SELECT 1 FROM stock_adjustments LIMIT 1")).first():
        raise RuntimeError(
            "Cannot downgrade 0027: stock adjustments exist (their stock movements "
            "and serial units would be left inconsistent)."
        )
    conn.execute(
        sa.text(
            "DELETE FROM role_permissions WHERE permission_id IN "
            "(SELECT id FROM permissions WHERE code LIKE 'stock\\_adjustments.%')"
        )
    )
    conn.execute(
        sa.text("DELETE FROM permissions WHERE code LIKE 'stock\\_adjustments.%'")
    )

    op.drop_constraint("ck_serial_units_one_source", "serial_units", type_="check")
    op.drop_constraint("ck_serial_units_status", "serial_units", type_="check")
    for col in ("removed_by_adjustment_line_id", "stock_adjustment_line_id"):
        op.drop_index(f"ix_serial_units_{col}", table_name="serial_units")
        op.drop_constraint(f"fk_serial_units_{col}", "serial_units", type_="foreignkey")
        op.drop_column("serial_units", col)
    # a unit written off by an adjustment can only be 'defective' in the old model
    conn.execute(
        sa.text(
            "UPDATE serial_units SET status = 'defective' WHERE status = 'written_off'"
        )
    )
    op.create_check_constraint(
        "ck_serial_units_status", "serial_units", _in("status", SERIAL_OLD)
    )
    op.create_check_constraint(
        "ck_serial_units_one_source",
        "serial_units",
        "(purchase_invoice_line_id IS NOT NULL) <> (opening_stock_line_id IS NOT NULL)",
    )

    op.drop_index(
        "ix_stock_movements_stock_adjustment_id", table_name="stock_movements"
    )
    op.drop_constraint(
        "fk_stock_movements_stock_adjustment_id", "stock_movements", type_="foreignkey"
    )
    op.drop_column("stock_movements", "stock_adjustment_id")

    op.drop_table("stock_adjustment_lines")
    op.drop_table("stock_adjustments")
