"""customers

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-04 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

REG_TYPES = "'regular','composition','sez','unregistered','consumer','overseas','uin'"


def upgrade() -> None:
    op.execute("CREATE SEQUENCE customer_client_seq START WITH 1")
    op.create_table(
        "customers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("client_id", sa.String(20), nullable=False, unique=True),
        sa.Column("customer_type", sa.String(20), nullable=False),
        sa.Column("contact_name", sa.String(200)),
        sa.Column("company_name", sa.String(200)),
        sa.Column("legal_name", sa.String(200)),
        sa.Column("trade_name", sa.String(200)),
        sa.Column("gstin", sa.String(15), unique=True),
        sa.Column("pan", sa.String(10)),
        sa.Column("gst_registration_type", sa.String(20), nullable=False),
        sa.Column(
            "registration_type_manual",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("gst_status", sa.String(50)),
        sa.Column("registered_state_code", sa.String(2)),
        sa.Column(
            "contact_numbers",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "company_numbers",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("contact_email", sa.String(255)),
        sa.Column("company_email", sa.String(255)),
        sa.Column("billing_address", postgresql.JSONB()),
        sa.Column("shipping_address", postgresql.JSONB()),
        sa.Column(
            "shipping_same_as_billing",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("place_of_supply", sa.String(2)),
        sa.Column(
            "place_of_supply_manual",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("other_details", sa.Text()),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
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
            "customer_type IN ('individual','company')", name="ck_customers_type"
        ),
        sa.CheckConstraint(
            "customer_type <> 'company' OR company_name IS NOT NULL",
            name="ck_customers_company_name",
        ),
        sa.CheckConstraint(
            "customer_type <> 'individual' OR (contact_name IS NOT NULL "
            "AND jsonb_array_length(contact_numbers) >= 1)",
            name="ck_customers_individual_contact",
        ),
        sa.CheckConstraint(
            f"gst_registration_type IN ({REG_TYPES})", name="ck_customers_reg_type"
        ),
        sa.CheckConstraint(
            "status IN ('active','inactive')", name="ck_customers_status"
        ),
    )
    op.create_index("ix_customers_pan", "customers", ["pan"])


def downgrade() -> None:
    op.drop_index("ix_customers_pan", table_name="customers")
    op.drop_table("customers")
    op.execute("DROP SEQUENCE customer_client_seq")
