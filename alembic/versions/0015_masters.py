"""masters: brands, categories, hsn codes and rates, with seed data

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-04 12:00:00
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0015"
down_revision: str | Sequence[str] | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NIL = "00000000-0000-0000-0000-000000000000"

# requirement.md §3.3
SEED_CATEGORIES: dict[str, list[str]] = {
    "Computer Components": [
        "Processor", "Motherboard", "RAM", "SSD", "HDD", "Graphics Card",
        "Cabinet", "CPU Cooler", "Fan", "PSU",
    ],
    "Peripherals": ["Keyboard", "Mouse", "Monitor", "Webcam", "Speakers"],
    "Computers": ["Laptop", "Desktop", "Custom PC", "Workstation"],
    "Networking": ["Router", "Switch", "Access Point", "Network Accessories"],
    "Furniture": ["Gaming Chair", "Office Chair", "Computer Table"],
}  # fmt: skip
# requirement.md §3.5
SEED_BRANDS = [
    "HP", "Dell", "Lenovo", "ASUS", "MSI", "Intel", "AMD", "Corsair", "Logitech",
    "Cooler Master",
]  # fmt: skip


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
    uuid_pk = sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True)
    op.create_table(
        "brands",
        uuid_pk,
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        *_ts(),
        sa.CheckConstraint("status IN ('active','inactive')", name="ck_brands_status"),
    )
    op.create_index(
        "uq_brands_name_lower", "brands", [sa.text("lower(name)")], unique=True
    )

    op.create_table(
        "categories",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column(
            "parent_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("categories.id", ondelete="RESTRICT"),
        ),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        *_ts(),
        sa.CheckConstraint(
            "status IN ('active','inactive')", name="ck_categories_status"
        ),
    )
    op.create_index("ix_categories_parent_id", "categories", ["parent_id"])
    op.create_index(
        "uq_categories_parent_name_lower",
        "categories",
        [sa.text(f"coalesce(parent_id, '{NIL}'::uuid)"), sa.text("lower(name)")],
        unique=True,
    )

    op.create_table(
        "hsn_codes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("code", sa.String(8), nullable=False, unique=True),
        sa.Column("kind", sa.String(3), nullable=False),
        sa.Column("description", sa.String(500)),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column(
            "needs_review", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("source", sa.String(20), nullable=False, server_default="manual"),
        *_ts(),
        sa.CheckConstraint("kind IN ('hsn','sac')", name="ck_hsn_codes_kind"),
        sa.CheckConstraint(
            "status IN ('active','inactive')", name="ck_hsn_codes_status"
        ),
        sa.CheckConstraint(
            "source IN ('manual','invoice','backfill')", name="ck_hsn_codes_source"
        ),
    )

    op.create_table(
        "hsn_rates",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "hsn_code_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("hsn_codes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("gst_rate", sa.Numeric(5, 2), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="ck_hsn_rates_period",
        ),
        sa.CheckConstraint(
            "gst_rate >= 0 AND gst_rate <= 100", name="ck_hsn_rates_rate"
        ),
    )
    op.create_index("ix_hsn_rates_hsn_code_id", "hsn_rates", ["hsn_code_id"])

    _seed()


def _seed() -> None:
    """Idempotent: skip names that already exist (case-insensitive)."""
    conn = op.get_bind()
    for name in SEED_BRANDS:
        conn.execute(
            sa.text(
                "INSERT INTO brands (id, name) SELECT :id, CAST(:name AS text) WHERE NOT EXISTS "
                "(SELECT 1 FROM brands WHERE lower(name) = lower(:name))"
            ),
            {"id": uuid.uuid4(), "name": name},
        )
    for parent, kids in SEED_CATEGORIES.items():
        conn.execute(
            sa.text(
                "INSERT INTO categories (id, name) SELECT :id, CAST(:name AS text) WHERE NOT EXISTS "
                "(SELECT 1 FROM categories WHERE parent_id IS NULL "
                "AND lower(name) = lower(:name))"
            ),
            {"id": uuid.uuid4(), "name": parent},
        )
        pid = conn.scalar(
            sa.text(
                "SELECT id FROM categories WHERE parent_id IS NULL "
                "AND lower(name) = lower(:name)"
            ),
            {"name": parent},
        )
        for kid in kids:
            conn.execute(
                sa.text(
                    "INSERT INTO categories (id, name, parent_id) "
                    "SELECT :id, CAST(:name AS text), :pid WHERE NOT EXISTS "
                    "(SELECT 1 FROM categories WHERE parent_id = :pid "
                    "AND lower(name) = lower(:name))"
                ),
                {"id": uuid.uuid4(), "name": kid, "pid": pid},
            )


def downgrade() -> None:
    op.drop_index("ix_hsn_rates_hsn_code_id", table_name="hsn_rates")
    op.drop_table("hsn_rates")
    op.drop_table("hsn_codes")
    op.drop_index("uq_categories_parent_name_lower", table_name="categories")
    op.drop_index("ix_categories_parent_id", table_name="categories")
    op.drop_table("categories")
    op.drop_index("uq_brands_name_lower", table_name="brands")
    op.drop_table("brands")
