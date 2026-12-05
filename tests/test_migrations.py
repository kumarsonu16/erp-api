from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, inspect
from testcontainers.community.postgres import PostgresContainer

from alembic import command

API_DIR = Path(__file__).resolve().parent.parent


def test_migrations_up_down_up() -> None:
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url

        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")

        engine = create_engine(url)
        try:
            tables = set(inspect(engine).get_table_names())
            assert tables <= {"alembic_version"}, tables
        finally:
            engine.dispose()

        command.upgrade(cfg, "head")


def test_0017_downgrade_refuses_with_opening_stock_and_constraints() -> None:
    import uuid

    import pytest
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError, ProgrammingError  # noqa: F401

    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "head")
        engine = create_engine(url)
        pid, eid, lid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        try:
            with engine.begin() as c:
                c.execute(
                    text(
                        "INSERT INTO products (id, name, unit, gst_rate) "
                        "VALUES (:p, 'P', 'nos', 0)"
                    ),
                    {"p": pid},
                )
                c.execute(
                    text(
                        "INSERT INTO opening_stock_entries (id, entry_date) "
                        "VALUES (:e, '2026-04-01')"
                    ),
                    {"e": eid},
                )
                c.execute(
                    text(
                        "INSERT INTO opening_stock_lines "
                        "(id, entry_id, line_no, product_id, qty, unit_cost) "
                        "VALUES (:l, :e, 1, :p, 5, 1)"
                    ),
                    {"l": lid, "e": eid, "p": pid},
                )

            def unit(serial, imei=None, src="l"):
                with engine.begin() as c:
                    c.execute(
                        text(
                            "INSERT INTO serial_units (id, product_id, serial, imei, "
                            "opening_stock_line_id, purchase_invoice_line_id) VALUES "
                            "(:i, :p, :s, :imei, "
                            + (":l" if src == "l" else "NULL")
                            + ", NULL)"
                        ),
                        {
                            "i": uuid.uuid4(),
                            "p": pid,
                            "s": serial,
                            "imei": imei,
                            "l": lid,
                        },
                    )

            unit("A1", "123456789012345")
            with pytest.raises(IntegrityError):  # no source
                unit("A2", src="none")
            with pytest.raises(IntegrityError):  # bad IMEI
                unit("A3", "12345")
            with pytest.raises(IntegrityError):  # duplicate IMEI per product
                unit("A4", "123456789012345")
            with engine.begin() as c:
                c.execute(text("DELETE FROM serial_units"))
                c.execute(
                    text(
                        "INSERT INTO stock_movements (id, product_id, warehouse_id, "
                        "type, qty, unit_cost, opening_stock_entry_id) "
                        "SELECT :i, :p, id, 'opening_stock', 5, 1, :e "
                        "FROM warehouses LIMIT 1"
                    ),
                    {"i": uuid.uuid4(), "p": pid, "e": eid},
                )
            with pytest.raises(RuntimeError, match="Cannot downgrade 0017"):
                command.downgrade(cfg, "0016")
        finally:
            engine.dispose()


def test_0018_grants_purchase_manager_inventory_write_idempotently() -> None:
    import uuid

    from sqlalchemy import text

    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0017")
        engine = create_engine(url)
        rid, vid = uuid.uuid4(), uuid.uuid4()

        def codes() -> set[str]:
            with engine.begin() as c:
                return {
                    r[0]
                    for r in c.execute(
                        text(
                            "SELECT p.code FROM role_permissions rp "
                            "JOIN permissions p ON p.id = rp.permission_id "
                            "WHERE rp.role_id = :r"
                        ),
                        {"r": rid},
                    )
                }

        try:
            with engine.begin() as c:
                c.execute(
                    text(
                        "INSERT INTO roles (id, name, is_system) VALUES (:i, :n, true)"
                    ),
                    {"i": rid, "n": "Purchase Manager"},
                )
                c.execute(
                    text(
                        "INSERT INTO permissions (id, code) VALUES (:i, 'inventory.view')"
                    ),
                    {"i": vid},
                )
                c.execute(
                    text("INSERT INTO role_permissions VALUES (:r, :p)"),
                    {"r": rid, "p": vid},
                )
            command.upgrade(cfg, "0018")
            assert codes() == {"inventory.view", "inventory.create", "inventory.edit"}
            command.downgrade(cfg, "0017")
            assert codes() == {"inventory.view"}
            command.upgrade(cfg, "0018")  # idempotent re-run
            assert codes() == {"inventory.view", "inventory.create", "inventory.edit"}
        finally:
            engine.dispose()
