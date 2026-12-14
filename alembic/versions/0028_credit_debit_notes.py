"""credit and debit notes: documents, lines, links, payment kinds, permissions

Adds credit_notes / credit_note_lines and debit_notes / debit_note_lines, links
stock movements to them, adds credit_note_line_serials / debit_note_line_serials
(serial units picked on or returned by a note line), adds the payment kinds 'credit_note'
(customer, kind column widened to 20) and 'debit_note' (vendor) with their note
ids, and grants the new credit_notes / debit_notes permissions to the system
Admin, Sales Manager, Purchase Manager and Accountant roles.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-14 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0028"
down_revision: str | Sequence[str] | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

uid = postgresql.UUID(as_uuid=True)

STATUSES = ("draft", "confirmed", "cancelled")
CREDIT_REASONS = ("returned", "damaged", "wrong_item", "other")
DEBIT_REASONS = ("returned", "damaged", "excess", "other")
MODES = ("cash", "upi", "bank_transfer", "cheque")
C_KINDS_OLD = ("receipt", "refund", "opening")
C_KINDS_NEW = (*C_KINDS_OLD, "credit_note")
V_KINDS_OLD = ("payment", "opening")
V_KINDS_NEW = (*V_KINDS_OLD, "debit_note")

ALL_ACTIONS = ("view", "create", "edit", "delete", "approve", "export", "download")
GRANTS = {
    "Admin": {"credit_notes": ALL_ACTIONS, "debit_notes": ALL_ACTIONS},
    "Sales Manager": {"credit_notes": ALL_ACTIONS},
    "Purchase Manager": {"debit_notes": ALL_ACTIONS},
    "Accountant": {
        "credit_notes": ("view", "create"),
        "debit_notes": ("view", "create"),
    },
}
MODULES = ("credit_notes", "debit_notes")


def _in(col: str, values: Sequence[str]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _money(name: str) -> sa.Column:
    return sa.Column(name, sa.Numeric(14, 2), nullable=False, server_default="0")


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


def _note_table(
    table: str,
    reasons: Sequence[str],
    src_col: str,
    src_table: str,
    party_col: str,
    party_table: str,
) -> None:
    op.create_table(
        table,
        sa.Column("id", uid, primary_key=True),
        sa.Column("number", sa.String(30), unique=True),
        sa.Column(src_col, uid, sa.ForeignKey(f"{src_table}.id"), nullable=False),
        sa.Column(party_col, uid, sa.ForeignKey(f"{party_table}.id"), nullable=False),
        sa.Column("note_date", sa.Date(), nullable=False),
        sa.Column("reason", sa.String(30), nullable=False),
        sa.Column("notes", sa.Text()),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        _money("taxable_total"),
        _money("cgst"),
        _money("sgst"),
        _money("igst"),
        _money("cess"),
        _money("round_off"),
        _money("total"),
        sa.Column("created_by", uid, sa.ForeignKey("users.id")),
        sa.Column("confirmed_by", uid, sa.ForeignKey("users.id")),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("cancelled_by", uid, sa.ForeignKey("users.id")),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_reason", sa.Text()),
        *_ts(),
        sa.CheckConstraint(_in("status", STATUSES), name=f"ck_{table}_status"),
        sa.CheckConstraint(_in("reason", reasons), name=f"ck_{table}_reason"),
        sa.CheckConstraint("total >= 0", name=f"ck_{table}_total"),
    )
    op.create_index(f"ix_{table}_{src_col}", table, [src_col])
    op.create_index(f"ix_{table}_{party_col}", table, [party_col])
    op.create_index(f"ix_{table}_note_date", table, ["note_date"])


def _line_table(
    table: str,
    note_table: str,
    fk_col: str,
    src_line_col: str,
    src_line_table: str,
    *,
    back_in_stock: bool,
) -> None:
    cols: list[sa.Column] = [
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            fk_col,
            uid,
            sa.ForeignKey(f"{note_table}.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            src_line_col, uid, sa.ForeignKey(f"{src_line_table}.id"), nullable=False
        ),
        sa.Column("product_id", uid, sa.ForeignKey("products.id"), nullable=False),
        sa.Column("qty", sa.Numeric(14, 3), nullable=False),
    ]
    if back_in_stock:
        cols.append(
            sa.Column(
                "back_in_stock",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
    cols += [
        sa.Column("unit_taxable", sa.Numeric(14, 4), nullable=False),
        sa.Column("gst_rate", sa.Numeric(5, 2), nullable=False, server_default="0"),
        _money("taxable"),
        _money("cgst"),
        _money("sgst"),
        _money("igst"),
        _money("cess"),
        _money("total"),
        sa.Column("stock_value", sa.Numeric(14, 2)),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.UniqueConstraint(fk_col, "position", name=f"uq_{table}_position"),
        sa.CheckConstraint("qty > 0", name=f"ck_{table}_qty"),
        sa.CheckConstraint("unit_taxable >= 0", name=f"ck_{table}_unit"),
    ]
    op.create_table(table, *cols)
    for col in (fk_col, src_line_col, "product_id"):
        op.create_index(f"ix_{table}_{col}", table, [col])


def _link(table: str, col: str, target: str, name: str | None = None) -> None:
    op.add_column(table, sa.Column(col, uid))
    op.create_foreign_key(name or f"fk_{table}_{col}", table, target, [col], ["id"])
    op.create_index(f"ix_{table}_{col}", table, [col])


def _line_serials(table: str, line_col: str, line_table: str) -> None:
    op.create_table(
        table,
        sa.Column("id", uid, primary_key=True),
        sa.Column(
            line_col,
            uid,
            sa.ForeignKey(f"{line_table}.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "serial_unit_id", uid, sa.ForeignKey("serial_units.id"), nullable=False
        ),
        sa.UniqueConstraint(line_col, "serial_unit_id", name=f"uq_{table}"),
    )
    op.create_index(f"ix_{table}_{line_col}", table, [line_col])
    op.create_index(f"ix_{table}_serial_unit_id", table, ["serial_unit_id"])


def _unlink(table: str, col: str, name: str | None = None) -> None:
    op.drop_index(f"ix_{table}_{col}", table_name=table)
    op.drop_constraint(name or f"fk_{table}_{col}", table, type_="foreignkey")
    op.drop_column(table, col)


def upgrade() -> None:
    _note_table(
        "credit_notes",
        CREDIT_REASONS,
        "invoice_id",
        "sales_invoices",
        "customer_id",
        "customers",
    )
    _line_table(
        "credit_note_lines",
        "credit_notes",
        "credit_note_id",
        "invoice_line_id",
        "sales_invoice_lines",
        back_in_stock=True,
    )
    _note_table(
        "debit_notes",
        DEBIT_REASONS,
        "bill_id",
        "purchase_invoices",
        "vendor_id",
        "vendors",
    )
    _line_table(
        "debit_note_lines",
        "debit_notes",
        "debit_note_id",
        "bill_line_id",
        "purchase_invoice_lines",
        back_in_stock=False,
    )

    # --- stock movements and serial units -------------------------------------
    _link("stock_movements", "credit_note_id", "credit_notes")
    _link("stock_movements", "debit_note_id", "debit_notes")
    # serial units picked on (draft) or taken back by (confirmed) a note line
    _line_serials(
        "credit_note_line_serials", "credit_note_line_id", "credit_note_lines"
    )
    _line_serials("debit_note_line_serials", "debit_note_line_id", "debit_note_lines")

    # --- payment kinds ------------------------------------------------------------
    op.alter_column(
        "customer_payments",
        "kind",
        type_=sa.String(20),
        existing_type=sa.String(10),
        existing_nullable=False,
        existing_server_default="receipt",
    )
    _link("customer_payments", "credit_note_id", "credit_notes")
    _link("vendor_payments", "debit_note_id", "debit_notes")
    _swap_payment_checks(C_KINDS_NEW, V_KINDS_NEW, new=True)

    # --- permissions ------------------------------------------------------------------
    conn = op.get_bind()
    for module in MODULES:
        for action in ALL_ACTIONS:
            conn.execute(
                sa.text(
                    "INSERT INTO permissions (id, code) "
                    "SELECT gen_random_uuid(), CAST(:c AS varchar) "
                    "WHERE NOT EXISTS "
                    "(SELECT 1 FROM permissions WHERE code = CAST(:c AS varchar))"
                ),
                {"c": f"{module}.{action}"},
            )
    for role, modules in GRANTS.items():
        for module, actions in modules.items():
            for action in actions:
                conn.execute(
                    sa.text(
                        "INSERT INTO role_permissions (role_id, permission_id) "
                        "SELECT r.id, p.id FROM roles r, permissions p "
                        "WHERE r.name = :r AND r.is_system AND p.code = :c "
                        "ON CONFLICT DO NOTHING"
                    ),
                    {"r": role, "c": f"{module}.{action}"},
                )


def _swap_payment_checks(
    c_kinds: Sequence[str], v_kinds: Sequence[str], *, new: bool
) -> None:
    drop = op.drop_constraint
    drop("ck_customer_payments_kind", "customer_payments", type_="check")
    drop("ck_customer_payments_mode", "customer_payments", type_="check")
    drop("ck_vendor_payments_kind", "vendor_payments", type_="check")
    drop("ck_vendor_payments_mode", "vendor_payments", type_="check")
    c_null = "kind IN ('opening', 'credit_note')" if new else "kind = 'opening'"
    v_null = "kind IN ('opening', 'debit_note')" if new else "kind = 'opening'"
    op.create_check_constraint(
        "ck_customer_payments_kind", "customer_payments", _in("kind", c_kinds)
    )
    op.create_check_constraint(
        "ck_customer_payments_mode",
        "customer_payments",
        f"(mode IS NOT NULL AND {_in('mode', MODES)}) OR ({c_null} AND mode IS NULL)",
    )
    op.create_check_constraint(
        "ck_vendor_payments_kind", "vendor_payments", _in("kind", v_kinds)
    )
    op.create_check_constraint(
        "ck_vendor_payments_mode",
        "vendor_payments",
        f"(mode IS NOT NULL AND {_in('mode', MODES)}) OR ({v_null} AND mode IS NULL)",
    )
    if new:
        op.create_check_constraint(
            "ck_customer_payments_credit_note",
            "customer_payments",
            "(kind = 'credit_note') = (credit_note_id IS NOT NULL)",
        )
        op.create_check_constraint(
            "ck_vendor_payments_debit_note",
            "vendor_payments",
            "(kind = 'debit_note') = (debit_note_id IS NOT NULL)",
        )
    else:
        drop("ck_customer_payments_credit_note", "customer_payments", type_="check")
        drop("ck_vendor_payments_debit_note", "vendor_payments", type_="check")


def downgrade() -> None:
    conn = op.get_bind()
    if any(
        conn.execute(sa.text(f"SELECT 1 FROM {t} LIMIT 1")).first()
        for t in ("credit_notes", "debit_notes")
    ):
        raise RuntimeError(
            "Cannot downgrade 0028: credit or debit notes exist (their stock "
            "movements, serial units and payment rows would be left inconsistent)."
        )
    conn.execute(
        sa.text(
            "DELETE FROM role_permissions WHERE permission_id IN "
            "(SELECT id FROM permissions WHERE code LIKE 'credit\\_notes.%' "
            "OR code LIKE 'debit\\_notes.%')"
        )
    )
    conn.execute(
        sa.text(
            "DELETE FROM permissions WHERE code LIKE 'credit\\_notes.%' "
            "OR code LIKE 'debit\\_notes.%'"
        )
    )

    # the old kind checks reject the new kinds, and no note exists, so no
    # payment row can hold one
    _swap_payment_checks(C_KINDS_OLD, V_KINDS_OLD, new=False)
    _unlink("vendor_payments", "debit_note_id")
    _unlink("customer_payments", "credit_note_id")
    op.alter_column(
        "customer_payments",
        "kind",
        type_=sa.String(10),
        existing_type=sa.String(20),
        existing_nullable=False,
        existing_server_default="receipt",
    )
    op.drop_table("debit_note_line_serials")
    op.drop_table("credit_note_line_serials")
    _unlink("stock_movements", "debit_note_id")
    _unlink("stock_movements", "credit_note_id")

    op.drop_table("debit_note_lines")
    op.drop_table("debit_notes")
    op.drop_table("credit_note_lines")
    op.drop_table("credit_notes")
