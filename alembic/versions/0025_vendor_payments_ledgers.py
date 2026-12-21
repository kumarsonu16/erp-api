"""vendor payments, settlements, opening balances, terms, bank, due dates

Also widens the customer payment kind / allocation targets with 'opening'
(and lets an opening customer payment have no mode), adds accounts 4200 and
5300, and grants the new vendor_payments permissions to the system Purchase
Manager and Accountant roles.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-13 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0025"
down_revision: str | Sequence[str] | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

uid = postgresql.UUID(as_uuid=True)

MODES = ("cash", "upi", "bank_transfer", "cheque")
STATUSES = ("active", "cancelled")
V_KINDS = ("payment", "opening")
V_TARGETS = ("bill", "opening", "advance")
V_SOURCES = (
    "manual",
    "auto_confirm",
    "bill_cancel",
    "apply_advance",
    "reallocate",
    "payment_cancel",
)
C_KINDS_OLD = ("receipt", "refund")
C_KINDS_NEW = ("receipt", "refund", "opening")
C_TARGETS_OLD = ("order", "invoice", "credit")
C_TARGETS_NEW = ("order", "invoice", "credit", "opening")

MODULE = "vendor_payments"
ACTIONS = ("view", "create", "edit", "delete", "approve", "export", "download")
GRANTED = ("view", "create", "delete", "download")
ROLES = ("Purchase Manager", "Accountant")
# the seed gives Admin every code, so an existing Admin role matches it
ADMIN_ROLE = "Admin"
ACCOUNTS = (
    ("4200", "Discount Received", "income"),
    ("5300", "Discount Allowed", "expense"),
)


def _in(col: str, values: Sequence[str]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _c_target_check(target: str, order: str, invoice: str, targets_open) -> str:
    return (
        f"({target} = 'order' AND {order} IS NOT NULL AND {invoice} IS NULL) OR "
        f"({target} = 'invoice' AND {invoice} IS NOT NULL AND {order} IS NULL) OR "
        f"({target} {targets_open} AND {order} IS NULL AND {invoice} IS NULL)"
    )


def _c_end_check(end: str, targets_open: str) -> str:
    return (
        f"({end}_target IS NULL AND {end}_order_id IS NULL"
        f" AND {end}_invoice_id IS NULL)"
        f" OR ({end}_target IS NOT NULL AND ("
        + _c_target_check(
            f"{end}_target", f"{end}_order_id", f"{end}_invoice_id", targets_open
        )
        + "))"
    )


def _v_target_check(target: str, bill: str) -> str:
    return (
        f"({target} = 'bill' AND {bill} IS NOT NULL) OR "
        f"({target} IN ('opening', 'advance') AND {bill} IS NULL)"
    )


def _v_end_check(end: str) -> str:
    return (
        f"({end}_target IS NULL AND {end}_bill_id IS NULL)"
        f" OR ({end}_target IS NOT NULL AND ("
        + _v_target_check(f"{end}_target", f"{end}_bill_id")
        + "))"
    )


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        server_default=sa.func.now(),
        nullable=False,
    )


def _replace_customer_checks(*, new: bool) -> None:
    """Swap the customer payment checks between the 0023 and 0025 shapes."""
    kinds = C_KINDS_NEW if new else C_KINDS_OLD
    targets = C_TARGETS_NEW if new else C_TARGETS_OLD
    open_ = "IN ('credit', 'opening')" if new else "= 'credit'"
    drop = op.drop_constraint
    drop("ck_customer_payments_kind", "customer_payments", type_="check")
    drop("ck_customer_payments_mode", "customer_payments", type_="check")
    drop("ck_payment_allocations_target", "payment_allocations", type_="check")
    drop("ck_payment_allocations_target_fks", "payment_allocations", type_="check")
    drop("ck_payment_moves_from_target", "payment_allocation_moves", type_="check")
    drop("ck_payment_moves_to_target", "payment_allocation_moves", type_="check")
    drop("ck_payment_moves_from_fks", "payment_allocation_moves", type_="check")
    drop("ck_payment_moves_to_fks", "payment_allocation_moves", type_="check")
    mode_check = (
        f"(mode IS NOT NULL AND {_in('mode', MODES)}) OR "
        "(kind = 'opening' AND mode IS NULL)"
        if new
        else _in("mode", MODES)
    )
    op.create_check_constraint(
        "ck_customer_payments_kind", "customer_payments", _in("kind", kinds)
    )
    op.create_check_constraint(
        "ck_customer_payments_mode", "customer_payments", mode_check
    )
    op.create_check_constraint(
        "ck_payment_allocations_target", "payment_allocations", _in("target", targets)
    )
    op.create_check_constraint(
        "ck_payment_allocations_target_fks",
        "payment_allocations",
        _c_target_check("target", "sales_order_id", "sales_invoice_id", open_),
    )
    op.create_check_constraint(
        "ck_payment_moves_from_target",
        "payment_allocation_moves",
        _in("from_target", targets),
    )
    op.create_check_constraint(
        "ck_payment_moves_to_target",
        "payment_allocation_moves",
        _in("to_target", targets),
    )
    op.create_check_constraint(
        "ck_payment_moves_from_fks",
        "payment_allocation_moves",
        _c_end_check("from", open_),
    )
    op.create_check_constraint(
        "ck_payment_moves_to_fks",
        "payment_allocation_moves",
        _c_end_check("to", open_),
    )


def upgrade() -> None:
    # --- terms, bank details, due dates -------------------------------------
    op.add_column("vendors", sa.Column("payment_terms_days", sa.Integer()))
    op.add_column("vendors", sa.Column("bank_account_name", sa.String(200)))
    op.add_column("vendors", sa.Column("bank_account_number", sa.String(50)))
    op.add_column("vendors", sa.Column("bank_ifsc", sa.String(11)))
    op.add_column("vendors", sa.Column("bank_name", sa.String(200)))
    op.add_column("vendors", sa.Column("bank_upi", sa.String(100)))
    op.create_check_constraint(
        "ck_vendors_payment_terms",
        "vendors",
        "payment_terms_days IS NULL OR payment_terms_days >= 0",
    )
    op.add_column("customers", sa.Column("payment_terms_days", sa.Integer()))
    op.create_check_constraint(
        "ck_customers_payment_terms",
        "customers",
        "payment_terms_days IS NULL OR payment_terms_days >= 0",
    )
    op.add_column("purchase_invoices", sa.Column("due_date", sa.Date()))
    op.add_column("sales_invoices", sa.Column("due_date", sa.Date()))

    # --- customer payments learn 'opening' -----------------------------------
    op.alter_column("customer_payments", "mode", nullable=True)
    _replace_customer_checks(new=True)

    # --- vendor payments ------------------------------------------------------
    op.create_table(
        "vendor_payments",
        sa.Column("id", uid, primary_key=True),
        sa.Column("number", sa.String(30), nullable=False, unique=True),
        sa.Column("kind", sa.String(10), nullable=False, server_default="payment"),
        sa.Column("vendor_id", uid, sa.ForeignKey("vendors.id"), nullable=False),
        sa.Column("payment_date", sa.Date(), nullable=False),
        sa.Column("mode", sa.String(20)),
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
        sa.CheckConstraint(_in("kind", V_KINDS), name="ck_vendor_payments_kind"),
        sa.CheckConstraint(
            f"(mode IS NOT NULL AND {_in('mode', MODES)}) OR "
            "(kind = 'opening' AND mode IS NULL)",
            name="ck_vendor_payments_mode",
        ),
        sa.CheckConstraint(_in("status", STATUSES), name="ck_vendor_payments_status"),
        sa.CheckConstraint("amount > 0", name="ck_vendor_payments_amount"),
    )
    op.create_index(
        "ix_vendor_payments_vendor_date",
        "vendor_payments",
        ["vendor_id", "payment_date"],
    )

    op.create_table(
        "vendor_payment_allocations",
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            "payment_id",
            uid,
            sa.ForeignKey("vendor_payments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("target", sa.String(10), nullable=False),
        sa.Column("purchase_invoice_id", uid, sa.ForeignKey("purchase_invoices.id")),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        _created_at(),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.CheckConstraint(
            _in("target", V_TARGETS), name="ck_vendor_payment_allocations_target"
        ),
        sa.CheckConstraint(
            _in("source", V_SOURCES), name="ck_vendor_payment_allocations_source"
        ),
        sa.CheckConstraint("amount > 0", name="ck_vendor_payment_allocations_amount"),
        sa.CheckConstraint(
            _v_target_check("target", "purchase_invoice_id"),
            name="ck_vendor_payment_allocations_target_fks",
        ),
    )
    op.create_index(
        "ix_vendor_payment_allocations_payment_id",
        "vendor_payment_allocations",
        ["payment_id"],
    )
    op.create_index(
        "ix_vendor_payment_allocations_purchase_invoice_id",
        "vendor_payment_allocations",
        ["purchase_invoice_id"],
    )
    op.create_index(
        "ix_vendor_payment_allocations_advance",
        "vendor_payment_allocations",
        ["payment_id"],
        postgresql_where=sa.text("target = 'advance'"),
    )

    op.create_table(
        "vendor_payment_moves",
        sa.Column("id", uid, primary_key=True),
        sa.Column("seq", sa.BigInteger, sa.Identity(), nullable=False),
        sa.Column(
            "payment_id",
            uid,
            sa.ForeignKey("vendor_payments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("from_target", sa.String(10)),
        sa.Column("from_bill_id", uid, sa.ForeignKey("purchase_invoices.id")),
        sa.Column("to_target", sa.String(10)),
        sa.Column("to_bill_id", uid, sa.ForeignKey("purchase_invoices.id")),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        _created_at(),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.CheckConstraint(
            _in("from_target", V_TARGETS), name="ck_vendor_payment_moves_from"
        ),
        sa.CheckConstraint(
            _in("to_target", V_TARGETS), name="ck_vendor_payment_moves_to"
        ),
        sa.CheckConstraint(
            _in("source", V_SOURCES), name="ck_vendor_payment_moves_source"
        ),
        sa.CheckConstraint("amount > 0", name="ck_vendor_payment_moves_amount"),
        sa.CheckConstraint(
            _v_end_check("from"), name="ck_vendor_payment_moves_from_fks"
        ),
        sa.CheckConstraint(_v_end_check("to"), name="ck_vendor_payment_moves_to_fks"),
    )
    op.create_index(
        "ix_vendor_payment_moves_payment_id", "vendor_payment_moves", ["payment_id"]
    )

    # --- opening balances and settlements ------------------------------------
    op.create_table(
        "party_opening_balances",
        sa.Column("id", uid, primary_key=True),
        sa.Column("party_type", sa.String(10), nullable=False),
        sa.Column("party_id", uid, nullable=False),
        sa.Column("as_of", sa.Date(), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("direction", sa.String(10), nullable=False),
        sa.Column("holder_payment_id", uid),
        _created_at(),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.UniqueConstraint("party_type", "party_id", name="uq_party_opening_party"),
        sa.CheckConstraint(
            _in("party_type", ("vendor", "customer")),
            name="ck_party_opening_party_type",
        ),
        sa.CheckConstraint(
            _in("direction", ("we_owe", "advance", "they_owe", "credit")),
            name="ck_party_opening_direction",
        ),
        sa.CheckConstraint(
            "(party_type = 'vendor' AND direction IN ('we_owe', 'advance')) OR "
            "(party_type = 'customer' AND direction IN ('they_owe', 'credit'))",
            name="ck_party_opening_direction_party",
        ),
        sa.CheckConstraint("amount > 0", name="ck_party_opening_amount"),
    )
    op.create_table(
        "document_settlements",
        sa.Column("id", uid, primary_key=True),
        sa.Column("doc_type", sa.String(20), nullable=False),
        sa.Column("doc_id", uid, nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("reason", sa.Text()),
        sa.Column("status", sa.String(10), nullable=False, server_default="active"),
        _created_at(),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.Column("reversed_at", sa.DateTime(timezone=True)),
        sa.Column("reversed_by", uid, sa.ForeignKey("users.id")),
        sa.CheckConstraint(
            _in("doc_type", ("purchase_invoice", "sales_invoice")),
            name="ck_document_settlements_type",
        ),
        sa.CheckConstraint(
            _in("status", ("active", "reversed")), name="ck_document_settlements_status"
        ),
        sa.CheckConstraint("amount > 0", name="ck_document_settlements_amount"),
    )
    op.create_index(
        "ix_document_settlements_doc", "document_settlements", ["doc_type", "doc_id"]
    )

    # --- accounts, permissions -------------------------------------------------
    conn = op.get_bind()
    for code, name, type_ in ACCOUNTS:
        conn.execute(
            sa.text(
                "INSERT INTO accounts (id, code, name, type, is_system, is_active) "
                "SELECT gen_random_uuid(), CAST(:c AS varchar), :n, :t, true, true "
                "WHERE NOT EXISTS "
                "(SELECT 1 FROM accounts WHERE code = CAST(:c AS varchar))"
            ),
            {"c": code, "n": name, "t": type_},
        )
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
    grants = [(role, a) for role in ROLES for a in GRANTED]
    grants += [(ADMIN_ROLE, a) for a in ACTIONS]
    for role, action in grants:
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
    conn.execute(
        sa.text(
            "DELETE FROM role_permissions WHERE permission_id IN "
            "(SELECT id FROM permissions WHERE code LIKE 'vendor\\_payments.%')"
        )
    )
    conn.execute(
        sa.text("DELETE FROM permissions WHERE code LIKE 'vendor\\_payments.%'")
    )
    conn.execute(sa.text("DELETE FROM accounts WHERE code IN ('4200', '5300')"))

    op.drop_table("document_settlements")
    op.drop_table("party_opening_balances")
    op.drop_table("vendor_payment_moves")
    op.drop_table("vendor_payment_allocations")
    op.drop_table("vendor_payments")

    # customer payments: drop 'opening' rows' reach, then the old checks
    conn.execute(
        sa.text(
            "DELETE FROM payment_allocation_moves WHERE "
            "from_target = 'opening' OR to_target = 'opening'"
        )
    )
    conn.execute(sa.text("DELETE FROM payment_allocations WHERE target = 'opening'"))
    conn.execute(sa.text("DELETE FROM customer_payments WHERE kind = 'opening'"))
    _replace_customer_checks(new=False)
    op.alter_column("customer_payments", "mode", nullable=False)

    op.drop_column("sales_invoices", "due_date")
    op.drop_column("purchase_invoices", "due_date")
    op.drop_constraint("ck_customers_payment_terms", "customers", type_="check")
    op.drop_column("customers", "payment_terms_days")
    op.drop_constraint("ck_vendors_payment_terms", "vendors", type_="check")
    for col in (
        "bank_upi",
        "bank_name",
        "bank_ifsc",
        "bank_account_number",
        "bank_account_name",
        "payment_terms_days",
    ):
        op.drop_column("vendors", col)
