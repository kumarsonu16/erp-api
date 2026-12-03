"""purchase invoices and lines; FK stock_movements.purchase_invoice_id

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-03 14:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0011"
down_revision: str | Sequence[str] | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _money(name: str) -> sa.Column:
    return sa.Column(name, sa.Numeric(14, 2))


def upgrade() -> None:
    uid = postgresql.UUID(as_uuid=True)
    op.create_table(
        "purchase_invoices",
        sa.Column("id", uid, primary_key=True),
        sa.Column("number", sa.String(30), unique=True),
        sa.Column("file_id", uid, sa.ForeignKey("stored_files.id"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("vendor_id", uid, sa.ForeignKey("vendors.id")),
        sa.Column("vendor_invoice_no", sa.String(100)),
        sa.Column("vendor_invoice_no_norm", sa.String(100)),
        sa.Column("invoice_date", sa.Date()),
        sa.Column("place_of_supply", sa.String(100)),
        sa.Column("irn", sa.String(100)),
        _money("taxable"),
        _money("cgst"),
        _money("sgst"),
        _money("igst"),
        _money("other_charges"),
        _money("round_off"),
        _money("grand_total"),
        sa.Column("extracted", postgresql.JSONB()),
        sa.Column("corrected", postgresql.JSONB()),
        sa.Column("extraction_error", sa.Text()),
        sa.Column("created_by", uid, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("confirmed_by", uid, sa.ForeignKey("users.id")),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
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
            "status IN ('draft','confirmed')", name="ck_purchase_invoices_status"
        ),
    )
    op.create_index(
        "ix_purchase_invoices_vendor_id", "purchase_invoices", ["vendor_id"]
    )
    op.create_index(
        "uq_purchase_invoices_vendor_invoice_no",
        "purchase_invoices",
        ["vendor_id", "vendor_invoice_no_norm"],
        unique=True,
        postgresql_where=sa.text("status = 'confirmed'"),
    )
    op.create_table(
        "purchase_invoice_lines",
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            "purchase_invoice_id",
            uid,
            sa.ForeignKey("purchase_invoices.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("product_id", uid, sa.ForeignKey("products.id"), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("hsn", sa.String(20)),
        sa.Column("qty", sa.Numeric(14, 3), nullable=False),
        sa.Column("unit", sa.String(20)),
        sa.Column("rate", sa.Numeric(14, 4), nullable=False),
        _money("discount"),
        sa.Column("taxable", sa.Numeric(14, 2), nullable=False),
        sa.Column("cgst_pct", sa.Numeric(5, 2)),
        _money("cgst_amount"),
        sa.Column("sgst_pct", sa.Numeric(5, 2)),
        _money("sgst_amount"),
        sa.Column("igst_pct", sa.Numeric(5, 2)),
        _money("igst_amount"),
        _money("cess"),
        _money("total"),
        sa.UniqueConstraint(
            "purchase_invoice_id", "line_no", name="uq_purchase_invoice_line_no"
        ),
    )
    op.create_index(
        "ix_purchase_invoice_lines_product_id",
        "purchase_invoice_lines",
        ["product_id"],
    )
    op.create_foreign_key(
        "fk_stock_movements_purchase_invoice_id",
        "stock_movements",
        "purchase_invoices",
        ["purchase_invoice_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_stock_movements_purchase_invoice_id", "stock_movements", type_="foreignkey"
    )
    op.drop_index(
        "ix_purchase_invoice_lines_product_id", table_name="purchase_invoice_lines"
    )
    op.drop_table("purchase_invoice_lines")
    op.drop_index(
        "uq_purchase_invoices_vendor_invoice_no", table_name="purchase_invoices"
    )
    op.drop_index("ix_purchase_invoices_vendor_id", table_name="purchase_invoices")
    op.drop_table("purchase_invoices")
