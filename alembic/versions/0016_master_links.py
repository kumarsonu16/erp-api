"""link products and purchase invoice lines to the masters; backfill HSN codes

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-04 15:00:00

Backfill (spec "Backfill"): distinct valid codes from products.hsn and
purchase_invoice_lines.hsn become hsn_codes (needs_review, source 'backfill').
A code gets one open rate from 2017-07-01 when its known line rates and its
products' non-zero gst_rate values agree on exactly one value. Products and
lines are linked, line text is normalised, then products.hsn is dropped.
Normalisation is inlined on purpose: migrations must not import app code.
"""

import re
import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0016"
down_revision: str | Sequence[str] | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GST_START = date(2017, 7, 1)
_STRIP = re.compile(r"[\s.\-]")

PRODUCT_LINKS = {
    "brand_id": "brands",
    "category_id": "categories",
    "subcategory_id": "categories",
    "hsn_code_id": "hsn_codes",
}


def _normalise(raw: str | None) -> str | None:
    """Normalised valid code, or None (blank or invalid)."""
    if raw is None:
        return None
    s = _STRIP.sub("", raw)
    if s.isascii() and s.isdigit() and len(s) in (4, 6, 8):
        return s
    return None


def _line_rate(igst, cgst, sgst) -> Decimal | None:
    """IGST if set, else CGST + SGST; None when all three are null."""
    if igst is not None:
        return Decimal(igst)
    if cgst is None and sgst is None:
        return None
    return Decimal(cgst or 0) + Decimal(sgst or 0)


def upgrade() -> None:
    uid = postgresql.UUID(as_uuid=True)
    for col, table in PRODUCT_LINKS.items():
        op.add_column(
            "products",
            sa.Column(
                col, uid, sa.ForeignKey(f"{table}.id", name=f"fk_products_{col}")
            ),
        )
        op.create_index(f"ix_products_{col}", "products", [col])
    op.add_column(
        "purchase_invoice_lines",
        sa.Column(
            "hsn_code_id",
            uid,
            sa.ForeignKey("hsn_codes.id", name="fk_purchase_invoice_lines_hsn_code_id"),
        ),
    )
    op.create_index(
        "ix_purchase_invoice_lines_hsn_code_id",
        "purchase_invoice_lines",
        ["hsn_code_id"],
    )
    _backfill()
    op.drop_column("products", "hsn")


def _backfill() -> None:
    conn = op.get_bind()
    products = conn.execute(
        sa.text("SELECT id, hsn, gst_rate FROM products WHERE hsn IS NOT NULL")
    ).all()
    lines = conn.execute(
        sa.text(
            "SELECT id, hsn, igst_pct, cgst_pct, sgst_pct "
            "FROM purchase_invoice_lines WHERE hsn IS NOT NULL"
        )
    ).all()

    rates: dict[str, set[Decimal]] = {}
    product_codes: list[tuple[uuid.UUID, str]] = []
    line_codes: list[tuple[uuid.UUID, str]] = []
    invalid = 0
    for pid, raw, gst_rate in products:
        code = _normalise(raw)
        if code is None:
            invalid += bool((raw or "").strip())
            continue
        found = rates.setdefault(code, set())  # a code even without a rate
        if gst_rate is not None and 0 < Decimal(gst_rate) <= 100:
            found.add(Decimal(gst_rate).quantize(Decimal("0.01")))
        product_codes.append((pid, code))
    for lid, raw, igst, cgst, sgst in lines:
        code = _normalise(raw)
        if code is None:
            invalid += bool((raw or "").strip())
            continue
        found = rates.setdefault(code, set())
        r = _line_rate(igst, cgst, sgst)
        if r is not None and 0 <= r <= 100:  # CGST + SGST can exceed 100
            found.add(r.quantize(Decimal("0.01")))
        line_codes.append((lid, code))

    ids: dict[str, uuid.UUID] = {}
    created = with_rate = 0
    for code in sorted(rates):
        new_id = conn.execute(
            sa.text(
                "INSERT INTO hsn_codes (id, code, kind, status, needs_review, source) "
                "VALUES (:id, :code, :kind, 'active', true, 'backfill') "
                "ON CONFLICT (code) DO NOTHING RETURNING id"
            ),
            {
                "id": uuid.uuid4(),
                "code": code,
                "kind": "sac" if code.startswith("99") else "hsn",
            },
        ).scalar()
        if new_id is None:  # created by hand since 0015: link only, never modify
            ids[code] = conn.execute(
                sa.text("SELECT id FROM hsn_codes WHERE code = :c"), {"c": code}
            ).scalar_one()
            continue
        ids[code] = new_id
        created += 1
        if len(rates[code]) == 1:
            conn.execute(
                sa.text(
                    "INSERT INTO hsn_rates (id, hsn_code_id, gst_rate, effective_from) "
                    "VALUES (:id, :cid, :rate, :frm)"
                ),
                {
                    "id": uuid.uuid4(),
                    "cid": new_id,
                    "rate": next(iter(rates[code])),
                    "frm": GST_START,
                },
            )
            with_rate += 1

    if product_codes:
        conn.execute(
            sa.text("UPDATE products SET hsn_code_id = :cid WHERE id = :id"),
            [{"cid": ids[c], "id": pid} for pid, c in product_codes],
        )
    if line_codes:
        conn.execute(
            sa.text(
                "UPDATE purchase_invoice_lines SET hsn_code_id = :cid, hsn = :code "
                "WHERE id = :id"
            ),
            [{"cid": ids[c], "code": c, "id": lid} for lid, c in line_codes],
        )
    print(
        f"0016 HSN backfill: {created} codes created ({with_rate} with a rate), "
        f"{len(product_codes)} products and {len(line_codes)} lines linked, "
        f"{invalid} invalid values skipped"
    )


def downgrade() -> None:
    op.add_column("products", sa.Column("hsn", sa.String(20)))
    op.execute(
        "UPDATE products p SET hsn = c.code FROM hsn_codes c WHERE c.id = p.hsn_code_id"
    )
    op.drop_index(
        "ix_purchase_invoice_lines_hsn_code_id", table_name="purchase_invoice_lines"
    )
    op.drop_column("purchase_invoice_lines", "hsn_code_id")
    for col in PRODUCT_LINKS:
        op.drop_index(f"ix_products_{col}", table_name="products")
        op.drop_column("products", col)
