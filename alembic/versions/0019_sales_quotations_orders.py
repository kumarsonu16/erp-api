"""company profile, product selling price, quotations, sales orders, reservations

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-05 14:00:00
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0019"
down_revision: str | Sequence[str] | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

QUOTE_STATUSES = "'draft','sent','accepted','rejected','converted','cancelled'"
ORDER_STATUSES = "'draft','confirmed','cancelled'"
REASONS = "'confirm','top_up','edit','release'"
uid = postgresql.UUID(as_uuid=True)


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


def _money(name: str) -> sa.Column:
    return sa.Column(name, sa.Numeric(14, 2), nullable=False, server_default="0")


def _totals() -> list[sa.Column]:
    return [
        _money(n)
        for n in (
            "taxable_total",
            "cgst_total",
            "sgst_total",
            "igst_total",
            "round_off",
            "grand_total",
        )
    ]


def _line_cols() -> list[sa.Column]:
    return [
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("product_id", uid, sa.ForeignKey("products.id"), nullable=False),
        sa.Column("description", sa.String(500), nullable=False),
        sa.Column("hsn_code", sa.String(20)),
        sa.Column("qty", sa.Numeric(14, 3), nullable=False),
        sa.Column("unit", sa.String(20), nullable=False),
        sa.Column("unit_price", sa.Numeric(14, 2), nullable=False),
        sa.Column("discount_pct", sa.Numeric(5, 2), nullable=False, server_default="0"),
        _money("taxable_value"),
        sa.Column("gst_rate", sa.Numeric(5, 2), nullable=False, server_default="0"),
        _money("cgst"),
        _money("sgst"),
        _money("igst"),
        _money("line_total"),
    ]


def _line_checks(prefix: str) -> list[sa.CheckConstraint]:
    return [
        sa.CheckConstraint("qty > 0", name=f"ck_{prefix}_qty"),
        sa.CheckConstraint("unit_price >= 0", name=f"ck_{prefix}_price"),
        sa.CheckConstraint(
            "discount_pct BETWEEN 0 AND 100", name=f"ck_{prefix}_discount"
        ),
    ]


def _header_cols() -> list[sa.Column]:
    return [
        sa.Column("customer_id", uid, sa.ForeignKey("customers.id"), nullable=False),
        sa.Column("customer_snapshot", postgresql.JSONB()),
        sa.Column("place_of_supply", sa.String(2)),
        sa.Column("seller_state_code", sa.String(2)),
        sa.Column("notes", sa.Text()),
        *_totals(),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
    ]


def upgrade() -> None:
    op.add_column("products", sa.Column("selling_price", sa.Numeric(14, 2)))
    op.create_check_constraint(
        "ck_products_selling_price",
        "products",
        "selling_price IS NULL OR selling_price >= 0",
    )

    op.create_table(
        "company_profile",
        sa.Column("id", uid, primary_key=True),
        sa.Column("legal_name", sa.String(300)),
        sa.Column("trade_name", sa.String(300)),
        sa.Column("gstin", sa.String(15)),
        sa.Column("state_code", sa.String(2)),
        sa.Column("address_line1", sa.String(200)),
        sa.Column("address_line2", sa.String(200)),
        sa.Column("city", sa.String(100)),
        sa.Column("pin", sa.String(10)),
        sa.Column("state", sa.String(100)),
        sa.Column("phone", sa.String(30)),
        sa.Column("email", sa.String(200)),
        sa.Column("logo_file_id", uid, sa.ForeignKey("stored_files.id")),
        sa.Column("quotation_terms", sa.Text()),
        sa.Column(
            "quotation_validity_days",
            sa.Integer(),
            nullable=False,
            server_default="15",
        ),
        *_ts(),
    )
    op.execute(
        sa.text("INSERT INTO company_profile (id) VALUES (:i)").bindparams(
            i=uuid.uuid4()
        )
    )

    op.create_table(
        "quotations",
        sa.Column("id", uid, primary_key=True),
        sa.Column("number", sa.String(30), nullable=False, unique=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("quote_date", sa.Date(), nullable=False),
        sa.Column("valid_until", sa.Date(), nullable=False),
        sa.Column(
            "include_gst", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        *_header_cols(),
        sa.Column("terms", sa.Text()),
        sa.Column("sales_order_id", uid),
        *_ts(),
        sa.CheckConstraint(
            f"status IN ({QUOTE_STATUSES})", name="ck_quotations_status"
        ),
    )
    op.create_index("ix_quotations_customer_id", "quotations", ["customer_id"])
    op.create_table(
        "quotation_lines",
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            "quotation_id",
            uid,
            sa.ForeignKey("quotations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        *_line_cols(),
        sa.UniqueConstraint("quotation_id", "line_no", name="uq_quotation_lines_no"),
        *_line_checks("quotation_lines"),
    )
    op.create_index(
        "ix_quotation_lines_quotation_id", "quotation_lines", ["quotation_id"]
    )
    op.create_index("ix_quotation_lines_product_id", "quotation_lines", ["product_id"])

    op.create_table(
        "sales_orders",
        sa.Column("id", uid, primary_key=True),
        sa.Column("number", sa.String(30), nullable=False, unique=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("order_date", sa.Date(), nullable=False),
        sa.Column("quotation_id", uid, sa.ForeignKey("quotations.id")),
        sa.Column("customer_po_number", sa.String(100)),
        sa.Column("expected_dispatch_date", sa.Date()),
        *_header_cols(),
        sa.Column("confirmed_by", uid, sa.ForeignKey("users.id")),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("cancelled_by", uid, sa.ForeignKey("users.id")),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_reason", sa.Text()),
        *_ts(),
        sa.CheckConstraint(
            f"status IN ({ORDER_STATUSES})", name="ck_sales_orders_status"
        ),
    )
    op.create_index("ix_sales_orders_customer_id", "sales_orders", ["customer_id"])
    op.create_index(
        "uq_sales_orders_quotation_id",
        "sales_orders",
        ["quotation_id"],
        unique=True,
        postgresql_where=sa.text("quotation_id IS NOT NULL"),
    )
    op.create_foreign_key(
        "fk_quotations_sales_order",
        "quotations",
        "sales_orders",
        ["sales_order_id"],
        ["id"],
    )
    op.create_table(
        "sales_order_lines",
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            "sales_order_id",
            uid,
            sa.ForeignKey("sales_orders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        *_line_cols(),
        sa.Column(
            "reserved_qty", sa.Numeric(14, 3), nullable=False, server_default="0"
        ),
        sa.UniqueConstraint(
            "sales_order_id", "line_no", name="uq_sales_order_lines_no"
        ),
        *_line_checks("sales_order_lines"),
        sa.CheckConstraint(
            "reserved_qty >= 0 AND reserved_qty <= qty",
            name="ck_sales_order_lines_reserved",
        ),
    )
    op.create_index(
        "ix_sales_order_lines_sales_order_id", "sales_order_lines", ["sales_order_id"]
    )
    op.create_index(
        "ix_sales_order_lines_product_id", "sales_order_lines", ["product_id"]
    )

    op.create_table(
        "stock_reservations",
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            "sales_order_id", uid, sa.ForeignKey("sales_orders.id"), nullable=False
        ),
        sa.Column(
            "order_line_id",
            uid,
            sa.ForeignKey("sales_order_lines.id", ondelete="SET NULL"),
        ),
        sa.Column("product_id", uid, sa.ForeignKey("products.id"), nullable=False),
        sa.Column("qty_delta", sa.Numeric(14, 3), nullable=False),
        sa.Column("reason", sa.String(20), nullable=False),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("qty_delta <> 0", name="ck_stock_reservations_delta"),
        sa.CheckConstraint(
            f"reason IN ({REASONS})", name="ck_stock_reservations_reason"
        ),
    )
    op.create_index(
        "ix_stock_reservations_sales_order_id", "stock_reservations", ["sales_order_id"]
    )
    op.create_index(
        "ix_stock_reservations_product_id", "stock_reservations", ["product_id"]
    )


def downgrade() -> None:
    conn = op.get_bind()
    if (
        conn.execute(sa.text("SELECT 1 FROM quotations LIMIT 1")).first()
        or conn.execute(sa.text("SELECT 1 FROM sales_orders LIMIT 1")).first()
    ):
        raise RuntimeError(
            "Cannot downgrade 0019: quotations or sales orders exist; "
            "restore a backup instead"
        )
    op.drop_table("stock_reservations")
    op.drop_table("sales_order_lines")
    op.drop_constraint("fk_quotations_sales_order", "quotations", type_="foreignkey")
    op.drop_table("sales_orders")
    op.drop_table("quotation_lines")
    op.drop_table("quotations")
    op.drop_table("company_profile")
    op.drop_constraint("ck_products_selling_price", "products", type_="check")
    op.drop_column("products", "selling_price")
