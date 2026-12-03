"""inventory: products, warehouses, stock ledger and balances

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-03 11:00:00
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0010"
down_revision: str | Sequence[str] | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TYPES = (
    "purchase_receipt",
    "sales_dispatch",
    "purchase_return",
    "sales_return",
    "manual_adjustment",
    "warehouse_transfer",
    "pc_assembly",
    "pc_disassembly",
)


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


def upgrade() -> None:
    uid = postgresql.UUID(as_uuid=True)
    op.create_table(
        "products",
        sa.Column("id", uid, primary_key=True),
        sa.Column("name", sa.String(300), nullable=False),
        sa.Column("part_code", sa.String(100), unique=True),
        sa.Column("hsn", sa.String(20)),
        sa.Column("unit", sa.String(20), nullable=False),
        sa.Column("gst_rate", sa.Numeric(5, 2), nullable=False),
        sa.Column(
            "tracking_type", sa.String(20), nullable=False, server_default="quantity"
        ),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        *_ts(),
    )
    op.create_table(
        "warehouses",
        sa.Column("id", uid, primary_key=True),
        sa.Column("code", sa.String(20), nullable=False, unique=True),
        sa.Column("name", sa.String(200), nullable=False),
        *_ts(),
    )
    op.create_table(
        "stock_movements",
        sa.Column("id", uid, primary_key=True),
        sa.Column("product_id", uid, sa.ForeignKey("products.id"), nullable=False),
        sa.Column("warehouse_id", uid, sa.ForeignKey("warehouses.id"), nullable=False),
        sa.Column("type", sa.String(30), nullable=False),
        sa.Column("qty", sa.Numeric(14, 3), nullable=False),
        sa.Column("unit_cost", sa.Numeric(14, 4), nullable=False),
        sa.Column("vendor_id", uid, sa.ForeignKey("vendors.id")),
        sa.Column("purchase_invoice_id", uid),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("qty <> 0", name="ck_stock_movements_qty_nonzero"),
        sa.CheckConstraint(
            "type IN (" + ", ".join(f"'{t}'" for t in TYPES) + ")",
            name="ck_stock_movements_type",
        ),
    )
    op.create_index("ix_stock_movements_product_id", "stock_movements", ["product_id"])
    op.create_table(
        "stock_balances",
        sa.Column("id", uid, primary_key=True),
        sa.Column("product_id", uid, sa.ForeignKey("products.id"), nullable=False),
        sa.Column("warehouse_id", uid, sa.ForeignKey("warehouses.id"), nullable=False),
        sa.Column("on_hand", sa.Numeric(14, 3), nullable=False, server_default="0"),
        sa.Column("reserved", sa.Numeric(14, 3), nullable=False, server_default="0"),
        sa.Column("damaged", sa.Numeric(14, 3), nullable=False, server_default="0"),
        sa.Column("avg_cost", sa.Numeric(14, 4), nullable=False, server_default="0"),
        sa.UniqueConstraint("product_id", "warehouse_id", name="uq_stock_balance"),
    )
    op.execute(
        """
        CREATE FUNCTION stock_movements_immutable() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'stock_movements is append-only (% not allowed)', TG_OP;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "CREATE TRIGGER stock_movements_no_change BEFORE UPDATE OR DELETE "
        "ON stock_movements FOR EACH ROW EXECUTE FUNCTION stock_movements_immutable()"
    )
    op.execute(
        "CREATE TRIGGER stock_movements_no_truncate BEFORE TRUNCATE ON stock_movements "
        "FOR EACH STATEMENT EXECUTE FUNCTION stock_movements_immutable()"
    )
    op.execute(
        sa.text(
            "INSERT INTO warehouses (id, code, name) VALUES (:id, 'MAIN', 'Main Warehouse')"
        ).bindparams(id=uuid.uuid4())
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER stock_movements_no_truncate ON stock_movements")
    op.execute("DROP TRIGGER stock_movements_no_change ON stock_movements")
    op.execute("DROP FUNCTION stock_movements_immutable()")
    op.drop_table("stock_balances")
    op.drop_index("ix_stock_movements_product_id", table_name="stock_movements")
    op.drop_table("stock_movements")
    op.drop_table("warehouses")
    op.drop_table("products")
