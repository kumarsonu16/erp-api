"""Migration 0016 backfill: free-text HSN on products and invoice lines becomes
links to `hsn_codes`. One container: build state at 0015, upgrade, assert."""

import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from testcontainers.community.postgres import PostgresContainer

from alembic import command

API_DIR = Path(__file__).resolve().parent.parent


def _product(c, hsn, gst_rate, part_code):
    pid = uuid.uuid4()
    c.execute(
        text(
            "insert into products (id, name, part_code, hsn, unit, gst_rate) "
            "values (:id, :n, :pc, :h, 'nos', :g)"
        ),
        {"id": pid, "n": f"P {part_code}", "pc": part_code, "h": hsn, "g": gst_rate},
    )
    return pid


def _line(c, inv_id, product_id, n, hsn, igst=None, cgst=None, sgst=None):
    lid = uuid.uuid4()
    c.execute(
        text(
            "insert into purchase_invoice_lines (id, purchase_invoice_id, line_no, "
            "product_id, description, hsn, qty, rate, taxable, igst_pct, cgst_pct, "
            "sgst_pct) values (:id, :inv, :n, :p, 'd', :h, 1, 1, 1, :i, :c, :s)"
        ),
        {
            "id": lid, "inv": inv_id, "n": n, "p": product_id, "h": hsn,
            "i": igst, "c": cgst, "s": sgst,
        },
    )  # fmt: skip
    return lid


@pytest.fixture(scope="module")
def migrated():
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0015")
        eng = create_engine(url)
        ids: dict[str, uuid.UUID] = {}
        with eng.begin() as c:
            uid = uuid.uuid4()
            c.execute(
                text(
                    "insert into users (id, email, full_name, password_hash) "
                    "values (:id, 'bf@x.com', 'BF', 'x')"
                ),
                {"id": uid},
            )
            inv = uuid.uuid4()
            c.execute(
                text(
                    "insert into purchase_invoices (id, status, created_by) "
                    "values (:id, 'confirmed', :u)"
                ),
                {"id": inv, "u": uid},
            )
            # agreeing: product 18 + line IGST 18, spaced/dotted spellings
            ids["agree_p"] = _product(c, "8471 30.10", Decimal(18), "A")
            ids["agree_l"] = _line(c, inv, ids["agree_p"], 1, "84713010", igst=18)
            # conflicting: product 12, line CGST 9 + SGST 9
            ids["conf_p"] = _product(c, "9403", Decimal(12), "B")
            ids["conf_l"] = _line(c, inv, ids["conf_p"], 2, "9403", cgst=9, sgst=9)
            # product 0 ignored; line with unknown GST ignored -> line 28 wins
            ids["zero_p"] = _product(c, "8517-62", Decimal(0), "C")
            _line(c, inv, ids["zero_p"], 3, "851762", cgst=14, sgst=14)
            _line(c, inv, ids["zero_p"], 4, "851762")
            # only product 0: code created, no rate
            ids["only0_p"] = _product(c, "8523", Decimal(0), "E")
            # CGST + SGST over 100 is ignored: only the product's 12 counts
            ids["over_p"] = _product(c, "8504", Decimal(12), "F")
            _line(c, inv, ids["over_p"], 6, "8504", cgst=60, sgst=60)
            # invalid strings
            ids["bad_p"] = _product(c, "84713", Decimal(18), "D")
            ids["bad_l"] = _line(c, inv, ids["bad_p"], 5, "ABC123")
            # pre-existing hand-made code (reviewed, rate 5) with a product and
            # a line using a different rate (18): the code must stay untouched
            manual = uuid.uuid4()
            ids["manual_code"] = manual
            c.execute(
                text(
                    "insert into hsn_codes (id, code, kind, status, needs_review, "
                    "source) values (:id, '8509', 'hsn', 'active', false, 'manual')"
                ),
                {"id": manual},
            )
            c.execute(
                text(
                    "insert into hsn_rates (id, hsn_code_id, gst_rate, "
                    "effective_from) values (:id, :c, 5, '2020-01-01')"
                ),
                {"id": uuid.uuid4(), "c": manual},
            )
            ids["manual_p"] = _product(c, "8509", Decimal(18), "G")
            ids["manual_l"] = _line(c, inv, ids["manual_p"], 7, "8509", igst=18)
        command.upgrade(cfg, "head")
        try:
            yield eng, cfg, ids
        finally:
            eng.dispose()


def _code(c, code):
    return (
        c.execute(text("select * from hsn_codes where code = :c"), {"c": code})
        .mappings()
        .one_or_none()
    )


def _rates(c, code_id):
    return (
        c.execute(
            text("select * from hsn_rates where hsn_code_id = :i"), {"i": code_id}
        )
        .mappings()
        .all()
    )


def _col(c, table, col, row_id):
    return c.scalar(text(f"select {col} from {table} where id = :i"), {"i": row_id})


def test_backfill_agreeing_rate(migrated):
    eng, _, ids = migrated
    with eng.connect() as c:
        code = _code(c, "84713010")
        assert code["needs_review"] is True and code["source"] == "backfill"
        assert code["kind"] == "hsn" and code["status"] == "active"
        [r] = _rates(c, code["id"])
        assert r["gst_rate"] == Decimal("18.00")
        assert r["effective_from"] == date(2017, 7, 1) and r["effective_to"] is None
        assert _col(c, "products", "hsn_code_id", ids["agree_p"]) == code["id"]
        assert (
            _col(c, "purchase_invoice_lines", "hsn_code_id", ids["agree_l"])
            == code["id"]
        )


def test_backfill_conflicting_rates_no_rate(migrated):
    eng, _, ids = migrated
    with eng.connect() as c:
        code = _code(c, "9403")
        assert code is not None and code["needs_review"] is True
        assert _rates(c, code["id"]) == []
        assert _col(c, "products", "hsn_code_id", ids["conf_p"]) == code["id"]


def test_backfill_ignores_product_zero(migrated):
    eng, _, ids = migrated
    with eng.connect() as c:
        code = _code(c, "851762")
        [r] = _rates(c, code["id"])
        assert r["gst_rate"] == Decimal("28.00")
        assert _col(c, "products", "hsn_code_id", ids["zero_p"]) == code["id"]
        only0 = _code(c, "8523")
        assert only0 is not None and _rates(c, only0["id"]) == []


def test_backfill_ignores_rate_over_100(migrated):
    eng, _, ids = migrated
    with eng.connect() as c:
        code = _code(c, "8504")
        [r] = _rates(c, code["id"])
        assert r["gst_rate"] == Decimal("12.00")
        assert _col(c, "products", "hsn_code_id", ids["over_p"]) == code["id"]


def test_backfill_invalid_string_unlinked(migrated):
    eng, _, ids = migrated
    with eng.connect() as c:
        assert _code(c, "84713") is None
        assert _col(c, "products", "hsn_code_id", ids["bad_p"]) is None
        assert _col(c, "purchase_invoice_lines", "hsn_code_id", ids["bad_l"]) is None
        assert _col(c, "purchase_invoice_lines", "hsn", ids["bad_l"]) == "ABC123"
        cols = (
            c.execute(
                text(
                    "select column_name from information_schema.columns "
                    "where table_name = 'products'"
                )
            )
            .scalars()
            .all()
        )
        assert "hsn" not in cols


def test_backfill_links_existing_manual_code_unchanged(migrated):
    eng, _, ids = migrated
    with eng.connect() as c:
        code = _code(c, "8509")
        assert code["id"] == ids["manual_code"]
        assert code["needs_review"] is False and code["source"] == "manual"
        [r] = _rates(c, code["id"])
        assert r["gst_rate"] == Decimal("5.00")
        assert r["effective_from"] == date(2020, 1, 1) and r["effective_to"] is None
        assert _col(c, "products", "hsn_code_id", ids["manual_p"]) == code["id"]
        assert (
            _col(c, "purchase_invoice_lines", "hsn_code_id", ids["manual_l"])
            == code["id"]
        )


def test_downgrade_restores_products_hsn(migrated):
    eng, cfg, ids = migrated
    command.downgrade(cfg, "0015")
    with eng.connect() as c:
        assert _col(c, "products", "hsn", ids["agree_p"]) == "84713010"
        assert _col(c, "products", "hsn", ids["bad_p"]) is None
        cols = (
            c.execute(
                text(
                    "select column_name from information_schema.columns "
                    "where table_name = 'purchase_invoice_lines'"
                )
            )
            .scalars()
            .all()
        )
        assert "hsn_code_id" not in cols
    command.upgrade(cfg, "head")
