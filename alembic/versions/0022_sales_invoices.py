"""sales invoices, order invoiced qty/close fields, company bank details

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-05 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0022"
down_revision: str | Sequence[str] | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

uid = postgresql.UUID(as_uuid=True)

OLD_ORDER = ("draft", "confirmed", "cancelled")
NEW_ORDER = (*OLD_ORDER, "partly_invoiced", "invoiced", "closed")
OLD_REASONS = ("confirm", "top_up", "edit", "release")
NEW_REASONS = (*OLD_REASONS, "invoice", "invoice_cancel")
OLD_MOVES = (
    "purchase_receipt",
    "sales_dispatch",
    "purchase_return",
    "sales_return",
    "manual_adjustment",
    "warehouse_transfer",
    "pc_assembly",
    "pc_disassembly",
    "opening_stock",
)
NEW_MOVES = (*OLD_MOVES, "sales_cancel")
BANK_COLS = (
    ("bank_account_name", 200),
    ("bank_name", 200),
    ("bank_account_number", 40),
    ("bank_ifsc", 11),
    ("bank_branch", 200),
    ("upi_id", 100),
)


def _in(col: str, values: Sequence[str]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _swap_check(table: str, name: str, expr: str) -> None:
    op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(name, table, expr)


def _money(name: str) -> sa.Column:
    return sa.Column(name, sa.Numeric(14, 2), nullable=False, server_default="0")


def upgrade() -> None:
    # company bank details
    for col, size in BANK_COLS:
        op.add_column("company_profile", sa.Column(col, sa.String(size)))
    op.add_column("company_profile", sa.Column("invoice_terms", sa.Text()))
    op.create_check_constraint(
        "ck_company_profile_ifsc",
        "company_profile",
        "bank_ifsc IS NULL OR bank_ifsc ~ '^[A-Z]{4}0[A-Z0-9]{6}$'",
    )

    # statuses / reasons / movement types
    _swap_check("sales_orders", "ck_sales_orders_status", _in("status", NEW_ORDER))
    _swap_check(
        "stock_reservations", "ck_stock_reservations_reason", _in("reason", NEW_REASONS)
    )
    _swap_check("stock_movements", "ck_stock_movements_type", _in("type", NEW_MOVES))
    op.add_column("sales_orders", sa.Column("closed_at", sa.DateTime(timezone=True)))
    op.add_column(
        "sales_orders", sa.Column("closed_by", uid, sa.ForeignKey("users.id"))
    )
    op.add_column("sales_orders", sa.Column("close_reason", sa.Text()))

    # order lines: invoiced qty
    op.add_column(
        "sales_order_lines",
        sa.Column(
            "invoiced_qty", sa.Numeric(14, 3), nullable=False, server_default="0"
        ),
    )
    op.drop_constraint(
        "ck_sales_order_lines_reserved", "sales_order_lines", type_="check"
    )
    op.create_check_constraint(
        "ck_sales_order_lines_invoiced",
        "sales_order_lines",
        "invoiced_qty >= 0 AND invoiced_qty <= qty",
    )
    op.create_check_constraint(
        "ck_sales_order_lines_reserved",
        "sales_order_lines",
        "reserved_qty >= 0 AND reserved_qty <= qty - invoiced_qty",
    )

    op.create_table(
        "sales_invoices",
        sa.Column("id", uid, primary_key=True),
        sa.Column("number", sa.String(30), unique=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column(
            "sales_order_id", uid, sa.ForeignKey("sales_orders.id"), nullable=False
        ),
        sa.Column("customer_id", uid, sa.ForeignKey("customers.id"), nullable=False),
        sa.Column("customer_snapshot", postgresql.JSONB()),
        sa.Column("ship_to", postgresql.JSONB()),
        sa.Column("place_of_supply", sa.String(2)),
        sa.Column("seller_state_code", sa.String(2)),
        sa.Column("seller_snapshot", postgresql.JSONB()),
        sa.Column("invoice_date", sa.Date()),
        _money("taxable_total"),
        _money("cgst_total"),
        _money("sgst_total"),
        _money("igst_total"),
        _money("round_off"),
        _money("grand_total"),
        sa.Column("customer_po_number", sa.String(100)),
        sa.Column("irn", sa.String(64)),
        sa.Column("irn_ack_no", sa.String(30)),
        sa.Column("irn_ack_date", sa.Date()),
        sa.Column("eway_bill_number", sa.String(20)),
        sa.Column("eway_bill_date", sa.Date()),
        sa.Column("transporter_name", sa.String(200)),
        sa.Column("vehicle_number", sa.String(30)),
        sa.Column("notes", sa.Text()),
        sa.Column("terms", sa.Text()),
        sa.Column("issued_at", sa.DateTime(timezone=True)),
        sa.Column("issued_by", uid, sa.ForeignKey("users.id")),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        sa.Column("cancelled_by", uid, sa.ForeignKey("users.id")),
        sa.Column("cancel_reason", sa.Text()),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.Column("updated_by", uid, sa.ForeignKey("users.id")),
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
        sa.CheckConstraint(
            "status IN ('draft','issued','cancelled')", name="ck_sales_invoices_status"
        ),
        sa.CheckConstraint(
            "status = 'draft' OR invoice_date IS NOT NULL",
            name="ck_sales_invoices_date",
        ),
    )
    op.create_index(
        "ix_sales_invoices_sales_order_id", "sales_invoices", ["sales_order_id"]
    )
    op.create_index("ix_sales_invoices_customer_id", "sales_invoices", ["customer_id"])
    op.create_index(
        "uq_sales_invoices_one_draft",
        "sales_invoices",
        ["sales_order_id"],
        unique=True,
        postgresql_where=sa.text("status = 'draft'"),
    )

    op.create_table(
        "sales_invoice_lines",
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            "invoice_id",
            uid,
            sa.ForeignKey("sales_invoices.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "sales_order_line_id",
            uid,
            sa.ForeignKey("sales_order_lines.id"),
            nullable=False,
        ),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("product_id", uid, sa.ForeignKey("products.id"), nullable=False),
        sa.Column("description", sa.String(500), nullable=False),
        sa.Column("hsn_code", sa.String(20)),
        sa.Column("qty", sa.Numeric(14, 3), nullable=False),
        sa.Column("unit", sa.String(20), nullable=False),
        sa.Column("unit_price", sa.Numeric(14, 2), nullable=False),
        sa.Column("discount_pct", sa.Numeric(5, 2), nullable=False, server_default="0"),
        sa.Column("gst_rate", sa.Numeric(5, 2), nullable=False, server_default="0"),
        sa.Column(
            "gst_rate_manual", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        _money("taxable_value"),
        _money("cgst"),
        _money("sgst"),
        _money("igst"),
        _money("line_total"),
        sa.Column("unit_cost", sa.Numeric(14, 4)),
        sa.UniqueConstraint("invoice_id", "line_no", name="uq_sales_invoice_lines_no"),
        sa.CheckConstraint("qty > 0", name="ck_sales_invoice_lines_qty"),
        sa.CheckConstraint("unit_price >= 0", name="ck_sales_invoice_lines_price"),
        sa.CheckConstraint(
            "discount_pct BETWEEN 0 AND 100", name="ck_sales_invoice_lines_discount"
        ),
    )
    op.create_index(
        "ix_sales_invoice_lines_invoice_id", "sales_invoice_lines", ["invoice_id"]
    )
    op.create_index(
        "ix_sales_invoice_lines_sales_order_line_id",
        "sales_invoice_lines",
        ["sales_order_line_id"],
    )
    op.create_index(
        "ix_sales_invoice_lines_product_id", "sales_invoice_lines", ["product_id"]
    )

    op.create_table(
        "sales_invoice_line_serials",
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            "line_id",
            uid,
            sa.ForeignKey("sales_invoice_lines.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "serial_unit_id", uid, sa.ForeignKey("serial_units.id"), nullable=False
        ),
        sa.UniqueConstraint(
            "line_id", "serial_unit_id", name="uq_sales_invoice_line_serial"
        ),
    )
    op.create_index(
        "ix_sales_invoice_line_serials_line_id",
        "sales_invoice_line_serials",
        ["line_id"],
    )
    op.create_index(
        "ix_sales_invoice_line_serials_serial_unit_id",
        "sales_invoice_line_serials",
        ["serial_unit_id"],
    )

    op.add_column("stock_movements", sa.Column("sales_invoice_id", uid))
    op.create_foreign_key(
        "fk_stock_movements_sales_invoice_id",
        "stock_movements",
        "sales_invoices",
        ["sales_invoice_id"],
        ["id"],
    )


def downgrade() -> None:
    conn = op.get_bind()
    if (
        conn.execute(sa.text("SELECT 1 FROM sales_invoices LIMIT 1")).first()
        or conn.execute(
            sa.text(
                "SELECT 1 FROM sales_orders WHERE status IN "
                "('partly_invoiced','invoiced','closed') LIMIT 1"
            )
        ).first()
    ):
        raise RuntimeError(
            "Cannot downgrade 0022: sales invoices exist or orders are "
            "invoiced/closed (stock movements are append-only); restore a "
            "backup taken before 0022 instead"
        )
    op.drop_constraint(
        "fk_stock_movements_sales_invoice_id", "stock_movements", type_="foreignkey"
    )
    op.drop_column("stock_movements", "sales_invoice_id")
    op.drop_table("sales_invoice_line_serials")
    op.drop_table("sales_invoice_lines")
    op.drop_table("sales_invoices")
    op.drop_constraint(
        "ck_sales_order_lines_reserved", "sales_order_lines", type_="check"
    )
    op.drop_constraint(
        "ck_sales_order_lines_invoiced", "sales_order_lines", type_="check"
    )
    op.drop_column("sales_order_lines", "invoiced_qty")
    op.create_check_constraint(
        "ck_sales_order_lines_reserved",
        "sales_order_lines",
        "reserved_qty >= 0 AND reserved_qty <= qty",
    )
    op.drop_column("sales_orders", "close_reason")
    op.drop_column("sales_orders", "closed_by")
    op.drop_column("sales_orders", "closed_at")
    _swap_check("stock_movements", "ck_stock_movements_type", _in("type", OLD_MOVES))
    _swap_check(
        "stock_reservations", "ck_stock_reservations_reason", _in("reason", OLD_REASONS)
    )
    _swap_check("sales_orders", "ck_sales_orders_status", _in("status", OLD_ORDER))
    op.drop_constraint("ck_company_profile_ifsc", "company_profile", type_="check")
    op.drop_column("company_profile", "invoice_terms")
    for col, _size in reversed(BANK_COLS):
        op.drop_column("company_profile", col)
