"""Stock adjustments foundation: migration 0027, tables, checks, permissions,
numbering, serial statuses."""

import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from testcontainers.community.postgres import PostgresContainer

from alembic import command
from app.accounting.posting import SOURCE_TYPES
from app.inventory.models import MOVEMENT_TYPES, Product, StockMovement
from app.inventory.service import main_warehouse
from app.numbering.service import next_number
from app.rbac.models import Role
from app.rbac.permissions import IN_USE_MODULES, MODULES
from app.serials.models import SERIAL_STATUSES, SerialUnit
from app.stock_adjustments.models import (
    DIRECTIONS,
    REASONS,
    StockAdjustment,
    StockAdjustmentLine,
)
from tests.test_rbac import seeded  # noqa: F401

API_DIR = Path(__file__).resolve().parent.parent
D = Decimal


def _product(db, tracking="quantity") -> Product:
    p = Product(
        name=f"P {uuid.uuid4().hex[:6]}",
        unit="nos",
        gst_rate=D(18),
        tracking_type=tracking,
    )
    db.add(p)
    db.flush()
    return p


def _adj(db, **kw) -> StockAdjustment:
    kw.setdefault("adj_date", date(2026, 12, 14))
    kw.setdefault("reason", "count_correction")
    a = StockAdjustment(**kw)
    db.add(a)
    db.flush()
    return a


def _line(db, adj, product, **kw) -> StockAdjustmentLine:
    kw.setdefault("direction", "out")
    kw.setdefault("qty", D(1))
    kw.setdefault("position", 1)
    ln = StockAdjustmentLine(adjustment_id=adj.id, product_id=product.id, **kw)
    db.add(ln)
    db.flush()
    return ln


def test_constants():
    assert REASONS == ("count_correction", "damaged", "lost", "found", "other")
    assert DIRECTIONS == ("in", "out")
    assert "written_off" in SERIAL_STATUSES
    assert "stock_adjustment" in SOURCE_TYPES
    assert "manual_adjustment" in MOVEMENT_TYPES
    assert "stock_adjustments" in MODULES
    assert "stock_adjustments" in IN_USE_MODULES


def test_adjustment_and_line_roundtrip(db):
    a = _adj(db, notes="recount")
    assert a.status == "draft" and a.number is None
    p = _product(db)
    ln = _line(db, a, p, direction="in", qty=D("2.5"), unit_cost=D("10.1234"))
    assert ln.value is None and ln.note is None


@pytest.mark.parametrize("qty", [D(0), D(-1)])
def test_line_qty_must_be_positive(db, qty):
    a = _adj(db)
    p = _product(db)
    with pytest.raises(IntegrityError):
        _line(db, a, p, qty=qty)


def test_bad_direction_rejected(db):
    a = _adj(db)
    p = _product(db)
    with pytest.raises(IntegrityError):
        _line(db, a, p, direction="sideways")


def test_bad_reason_and_status_rejected(db):
    with pytest.raises(IntegrityError):
        _adj(db, reason="whim")


def test_bad_status_rejected(db):
    with pytest.raises(IntegrityError):
        _adj(db, status="posted")


def test_movement_can_link_adjustment(db):
    a = _adj(db)
    p = _product(db)
    m = StockMovement(
        product_id=p.id,
        warehouse_id=main_warehouse(db).id,
        type="manual_adjustment",
        qty=D(-1),
        unit_cost=D(5),
        stock_adjustment_id=a.id,
    )
    db.add(m)
    db.flush()
    assert m.stock_adjustment_id == a.id


def test_serial_written_off_and_sources(db):
    a = _adj(db)
    p = _product(db, "serialized")
    ln = _line(db, a, p, direction="in")
    u = SerialUnit(
        product_id=p.id,
        serial="S1",
        status="written_off",
        stock_adjustment_line_id=ln.id,
    )
    db.add(u)
    db.flush()
    # removal link is not a source: a unit with only that link has no source
    bad = SerialUnit(product_id=p.id, serial="S2", removed_by_adjustment_line_id=ln.id)
    db.add(bad)
    with pytest.raises(IntegrityError):
        db.flush()


def test_serial_two_sources_rejected(db):
    from app.opening_stock.models import OpeningStockEntry, OpeningStockLine

    a = _adj(db)
    p = _product(db, "serialized")
    ln = _line(db, a, p, direction="in")
    e = OpeningStockEntry(entry_date=date(2026, 4, 1))
    db.add(e)
    db.flush()
    ol = OpeningStockLine(
        entry_id=e.id, line_no=1, product_id=p.id, qty=D(1), unit_cost=D(1)
    )
    db.add(ol)
    db.flush()
    db.add(
        SerialUnit(
            product_id=p.id,
            serial="S3",
            stock_adjustment_line_id=ln.id,
            opening_stock_line_id=ol.id,
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()


def test_serial_removed_by_link(db):
    from app.opening_stock.models import OpeningStockEntry, OpeningStockLine

    a = _adj(db)
    p = _product(db, "serialized")
    e = OpeningStockEntry(entry_date=date(2026, 4, 1))
    db.add(e)
    db.flush()
    ol = OpeningStockLine(
        entry_id=e.id, line_no=1, product_id=p.id, qty=D(1), unit_cost=D(1)
    )
    db.add(ol)
    db.flush()
    out = _line(db, a, p, direction="out")
    u = SerialUnit(
        product_id=p.id,
        serial="S4",
        status="defective",
        opening_stock_line_id=ol.id,
        removed_by_adjustment_line_id=out.id,
    )
    db.add(u)
    db.flush()


def test_number_prefix(db):
    assert next_number(db, "stock_adjustment", date(2026, 12, 14)) == "SA/26-27/00001"


def test_default_roles_get_stock_adjustment_perms(db, seeded):  # noqa: F811
    def codes(name):
        role = db.scalar(select(Role).where(Role.name == name))
        return {
            p.code for p in role.permissions if p.code.startswith("stock_adjustments.")
        }

    vce = {f"stock_adjustments.{a}" for a in ("view", "create", "edit")}
    assert codes("Inventory Manager") == vce
    assert codes("Purchase Manager") == vce
    assert codes("Accountant") == {"stock_adjustments.view"}
    assert len(codes("Admin")) == 7


def test_migration_0027_up_down_up():
    tables = {"stock_adjustments", "stock_adjustment_lines"}
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0025")
        engine = create_engine(url)

        def one(sql, **p):
            with engine.begin() as c:
                res = c.execute(text(sql), p)
                return res.all() if res.returns_rows else []

        def role_codes(role):
            return {
                r[0]
                for r in one(
                    "SELECT p.code FROM role_permissions rp "
                    "JOIN permissions p ON p.id = rp.permission_id "
                    "JOIN roles r ON r.id = rp.role_id WHERE r.name = :n",
                    n=role,
                )
            }

        names = ("Inventory Manager", "Purchase Manager", "Accountant", "Admin")
        for n in names:
            one(
                "INSERT INTO roles (id, name, is_system) VALUES (:i, :n, true)",
                i=uuid.uuid4(),
                n=n,
            )
        one(
            "INSERT INTO roles (id, name, is_system) VALUES (:i, 'Custom IM', false)",
            i=uuid.uuid4(),
        )
        vce = {f"stock_adjustments.{a}" for a in ("view", "create", "edit")}
        try:
            command.upgrade(cfg, "0027")
            assert tables <= set(inspect(engine).get_table_names())
            assert role_codes("Inventory Manager") == vce
            assert role_codes("Purchase Manager") == vce
            assert role_codes("Accountant") == {"stock_adjustments.view"}
            assert len(role_codes("Admin")) == 7
            assert role_codes("Custom IM") == set()
            cols = {c["name"] for c in inspect(engine).get_columns("serial_units")}
            assert {"stock_adjustment_line_id", "removed_by_adjustment_line_id"} <= cols
            assert "stock_adjustment_id" in {
                c["name"] for c in inspect(engine).get_columns("stock_movements")
            }
            assert one(
                "SELECT 1 FROM information_schema.table_constraints "
                "WHERE constraint_name = 'ck_serial_units_one_source'"
            )

            command.downgrade(cfg, "0025")
            assert not tables & set(inspect(engine).get_table_names())
            assert role_codes("Inventory Manager") == set()
            assert role_codes("Admin") == set()
            assert not one(
                "SELECT 1 FROM permissions WHERE code LIKE 'stock\\_adjustments.%'"
            )
            cols = {c["name"] for c in inspect(engine).get_columns("serial_units")}
            assert "stock_adjustment_line_id" not in cols

            command.upgrade(cfg, "0027")
            assert tables <= set(inspect(engine).get_table_names())
            assert role_codes("Accountant") == {"stock_adjustments.view"}
            assert len(role_codes("Admin")) == 7
        finally:
            engine.dispose()
