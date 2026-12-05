"""serial units, opening stock, product tracking check and warranty months

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-05 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0017"
down_revision: str | Sequence[str] | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_TYPES = (
    "purchase_receipt",
    "sales_dispatch",
    "purchase_return",
    "sales_return",
    "manual_adjustment",
    "warehouse_transfer",
    "pc_assembly",
    "pc_disassembly",
)
NEW_TYPES = (*OLD_TYPES, "opening_stock")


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


def _type_check(types: Sequence[str]) -> str:
    return "type IN (" + ", ".join(f"'{t}'" for t in types) + ")"


def upgrade() -> None:
    uid = postgresql.UUID(as_uuid=True)

    op.add_column("products", sa.Column("warranty_months", sa.Integer()))
    op.create_check_constraint(
        "ck_products_tracking_type",
        "products",
        "tracking_type IN ('quantity','serialized')",
    )
    op.create_check_constraint(
        "ck_products_warranty_months",
        "products",
        "warranty_months IS NULL OR (warranty_months BETWEEN 0 AND 120)",
    )

    op.create_table(
        "opening_stock_entries",
        sa.Column("id", uid, primary_key=True),
        sa.Column("number", sa.String(30), unique=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("entry_date", sa.Date(), nullable=False),
        sa.Column("notes", sa.Text()),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.Column("confirmed_by", uid, sa.ForeignKey("users.id")),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("cancelled_by", uid, sa.ForeignKey("users.id")),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_reason", sa.Text()),
        *_ts(),
        sa.CheckConstraint(
            "status IN ('draft','confirmed','cancelled')",
            name="ck_opening_stock_entries_status",
        ),
    )
    op.create_table(
        "opening_stock_lines",
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            "entry_id",
            uid,
            sa.ForeignKey("opening_stock_entries.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("product_id", uid, sa.ForeignKey("products.id"), nullable=False),
        sa.Column("qty", sa.Numeric(14, 3), nullable=False),
        sa.Column("unit_cost", sa.Numeric(14, 4), nullable=False),
        sa.Column("vendor_id", uid, sa.ForeignKey("vendors.id")),
        sa.Column("notes", sa.Text()),
        sa.UniqueConstraint("entry_id", "line_no", name="uq_opening_stock_lines_no"),
        sa.CheckConstraint("qty > 0", name="ck_opening_stock_lines_qty"),
        sa.CheckConstraint("unit_cost >= 0", name="ck_opening_stock_lines_cost"),
    )
    op.create_index(
        "ix_opening_stock_lines_entry_id", "opening_stock_lines", ["entry_id"]
    )
    op.create_index(
        "ix_opening_stock_lines_product_id", "opening_stock_lines", ["product_id"]
    )

    op.create_table(
        "serial_units",
        sa.Column("id", uid, primary_key=True),
        sa.Column("product_id", uid, sa.ForeignKey("products.id"), nullable=False),
        sa.Column("serial", sa.String(100), nullable=False),
        sa.Column("imei", sa.String(15)),
        sa.Column("status", sa.String(20), nullable=False, server_default="in_stock"),
        sa.Column(
            "purchase_invoice_line_id",
            uid,
            sa.ForeignKey("purchase_invoice_lines.id", ondelete="RESTRICT"),
        ),
        sa.Column(
            "opening_stock_line_id", uid, sa.ForeignKey("opening_stock_lines.id")
        ),
        sa.Column("vendor_id", uid, sa.ForeignKey("vendors.id")),
        sa.Column("purchase_date", sa.Date()),
        sa.Column("vendor_warranty_until", sa.Date()),
        sa.Column("customer_id", uid, sa.ForeignKey("customers.id")),
        sa.Column("sold_at", sa.DateTime(timezone=True)),
        sa.Column("notes", sa.Text()),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        *_ts(),
        sa.UniqueConstraint(
            "product_id", "serial", name="uq_serial_units_product_serial"
        ),
        sa.CheckConstraint(
            "status IN ('in_stock','sold','returned','defective')",
            name="ck_serial_units_status",
        ),
        sa.CheckConstraint(
            "(purchase_invoice_line_id IS NOT NULL)"
            " <> (opening_stock_line_id IS NOT NULL)",
            name="ck_serial_units_one_source",
        ),
        sa.CheckConstraint(
            "imei IS NULL OR imei ~ '^[0-9]{15}$'", name="ck_serial_units_imei"
        ),
    )
    op.create_index("ix_serial_units_product_id", "serial_units", ["product_id"])
    op.create_index(
        "ix_serial_units_purchase_invoice_line_id",
        "serial_units",
        ["purchase_invoice_line_id"],
    )
    op.create_index(
        "ix_serial_units_opening_stock_line_id",
        "serial_units",
        ["opening_stock_line_id"],
    )
    op.create_index(
        "uq_serial_units_product_imei",
        "serial_units",
        ["product_id", "imei"],
        unique=True,
        postgresql_where=sa.text("imei IS NOT NULL"),
    )

    op.add_column(
        "stock_movements",
        sa.Column(
            "opening_stock_entry_id",
            uid,
            sa.ForeignKey(
                "opening_stock_entries.id", name="fk_stock_movements_opening_entry"
            ),
        ),
    )
    op.drop_constraint("ck_stock_movements_type", "stock_movements", type_="check")
    op.create_check_constraint(
        "ck_stock_movements_type", "stock_movements", _type_check(NEW_TYPES)
    )


def downgrade() -> None:
    # Deleting opening_stock movements would leave the stock_balances they
    # produced behind (balances out of sync with the ledger), and dropping
    # serial_units loses data: refuse instead, on a populated database.
    conn = op.get_bind()
    if (
        conn.execute(
            sa.text(
                "SELECT 1 FROM stock_movements WHERE type = 'opening_stock' LIMIT 1"
            )
        ).first()
        or conn.execute(sa.text("SELECT 1 FROM serial_units LIMIT 1")).first()
    ):
        raise RuntimeError(
            "Cannot downgrade 0017: opening stock has been posted or serial "
            "units exist (stock movements are append-only, so cancelling does "
            "not help); restore a backup taken before 0017 instead"
        )
    op.drop_constraint("ck_stock_movements_type", "stock_movements", type_="check")
    op.create_check_constraint(
        "ck_stock_movements_type", "stock_movements", _type_check(OLD_TYPES)
    )
    op.drop_constraint(
        "fk_stock_movements_opening_entry", "stock_movements", type_="foreignkey"
    )
    op.drop_column("stock_movements", "opening_stock_entry_id")
    op.drop_table("serial_units")
    op.drop_table("opening_stock_lines")
    op.drop_table("opening_stock_entries")
    op.drop_constraint("ck_products_warranty_months", "products", type_="check")
    op.drop_constraint("ck_products_tracking_type", "products", type_="check")
    op.drop_column("products", "warranty_months")
