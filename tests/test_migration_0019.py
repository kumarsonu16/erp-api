import uuid
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from testcontainers.community.postgres import PostgresContainer

from alembic import command

API_DIR = Path(__file__).resolve().parent.parent
NEW = {
    "company_profile",
    "quotations",
    "quotation_lines",
    "sales_orders",
    "sales_order_lines",
    "stock_reservations",
}


def _cfg(url: str) -> Config:
    cfg = Config(str(API_DIR / "alembic.ini"))
    cfg.attributes["database_url"] = url
    return cfg


def test_migration_0019_up_down_up() -> None:
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = _cfg(url)
        command.upgrade(cfg, "head")
        engine = create_engine(url)
        try:
            insp = inspect(engine)
            assert NEW <= set(insp.get_table_names())
            assert "selling_price" in {c["name"] for c in insp.get_columns("products")}
            with engine.begin() as c:
                assert (
                    c.execute(text("SELECT count(*) FROM company_profile")).scalar()
                    == 1
                )
            command.downgrade(cfg, "0018")
            insp = inspect(engine)
            assert not NEW & set(insp.get_table_names())
            assert "selling_price" not in {
                c["name"] for c in insp.get_columns("products")
            }
            command.upgrade(cfg, "head")
            with engine.begin() as c:
                assert (
                    c.execute(text("SELECT count(*) FROM company_profile")).scalar()
                    == 1
                )
        finally:
            engine.dispose()


def test_downgrade_0019_refuses_with_quotation() -> None:
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = _cfg(url)
        command.upgrade(cfg, "head")
        engine = create_engine(url)
        qid, cid = uuid.uuid4(), uuid.uuid4()

        def quote(number, status="draft"):
            with engine.begin() as c:
                c.execute(
                    text(
                        "INSERT INTO quotations (id, number, status, quote_date, "
                        "valid_until, customer_id) "
                        "VALUES (:i, :n, :s, '2026-12-05', '2026-12-20', :c)"
                    ),
                    {"i": uuid.uuid4(), "n": number, "s": status, "c": cid},
                )

        try:
            with engine.begin() as c:
                c.execute(
                    text(
                        "INSERT INTO customers (id, client_id, customer_type, "
                        "contact_name, contact_numbers, gst_registration_type) "
                        "VALUES (:i, 'C1', 'individual', 'A', '[\"1\"]'::jsonb, "
                        "'unregistered')"
                    ),
                    {"i": cid},
                )
            quote("QT/26-27/00001")
            with pytest.raises(IntegrityError):
                quote("QT/26-27/00001")  # numbers are unique
            with pytest.raises(IntegrityError):
                quote("QT/26-27/00002", "bogus")  # status check
            with pytest.raises(IntegrityError), engine.begin() as c:  # order status
                c.execute(
                    text(
                        "INSERT INTO sales_orders (id, number, status, order_date, "
                        "customer_id) "
                        "VALUES (:i, 'SO/1', 'invoiced', '2026-12-05', :c)"
                    ),
                    {"i": qid, "c": cid},
                )
            with pytest.raises(RuntimeError, match="Cannot downgrade 0019"):
                command.downgrade(cfg, "0018")
        finally:
            engine.dispose()
