"""Migration 0022 and the open-order status groundwork for sales invoices."""

import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from testcontainers.community.postgres import PostgresContainer

from alembic import command
from app.invoices.models import SalesInvoice
from app.sales.models import (
    INVOICE_STATUSES,
    OPEN_ORDER_STATUSES,
    SalesOrder,
    SalesOrderLine,
)
from tests.helpers_sales import (
    SO,
    assert_reservation_invariant,
    balance,
    make_ctx,
    stock_in,
)
from tests.test_quotations import _body, _customer, _ln, _product
from tests.test_rbac import seeded  # noqa: F401

API_DIR = Path(__file__).resolve().parent.parent
D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def _order_row(db: Session, status="confirmed") -> tuple[SalesOrder, SalesOrderLine]:
    c = _customer(db, name=f"Cust {uuid.uuid4().hex[:6]}")
    p = _product(db)
    o = SalesOrder(
        number=f"SO-{uuid.uuid4().hex[:8]}",
        status=status,
        order_date=date.today(),
        customer_id=c.id,
    )
    db.add(o)
    db.flush()
    ln = SalesOrderLine(
        sales_order_id=o.id,
        line_no=1,
        product_id=p.id,
        description="x",
        qty=D(5),
        unit="nos",
        unit_price=D(10),
    )
    db.add(ln)
    db.flush()
    return o, ln


def _invoice(o: SalesOrder, status="draft", number=None) -> SalesInvoice:
    return SalesInvoice(
        number=number,
        status=status,
        sales_order_id=o.id,
        customer_id=o.customer_id,
        invoice_date=date.today(),
    )


def test_constants():
    assert INVOICE_STATUSES == ("draft", "issued", "cancelled")
    assert OPEN_ORDER_STATUSES == ("confirmed", "partly_invoiced")


def test_one_draft_per_order_and_unique_number(db):
    o, _ = _order_row(db)
    db.add(_invoice(o, "draft"))
    db.flush()
    db.add(_invoice(o, "issued", "INV-1"))  # other statuses are unlimited
    db.add(_invoice(o, "cancelled", "INV-2"))
    db.flush()
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(_invoice(o, "draft"))
        db.flush()
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(_invoice(o, "issued", "INV-1"))
        db.flush()
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(_invoice(o, "bogus"))
        db.flush()


def test_order_line_quantity_constraints(db):
    _, ln = _order_row(db)
    ln.invoiced_qty, ln.reserved_qty = D(3), D(2)
    db.flush()  # 3 invoiced + 2 reserved == qty 5
    with pytest.raises(IntegrityError), db.begin_nested():
        ln.reserved_qty = D(3)  # 3 > 5 - 3
        db.flush()
    with pytest.raises(IntegrityError), db.begin_nested():
        ln.reserved_qty = D(0)
        ln.invoiced_qty = D(6)  # > qty
        db.flush()


def test_new_order_statuses_accepted(db):
    for s in ("partly_invoiced", "invoiced", "closed"):
        _order_row(db, s)


_INVOICE_TABLES = (
    "sales_invoices",
    "sales_invoice_lines",
    "sales_invoice_line_serials",
)


def test_0022_index_names_match_models(engine):
    """The migrated schema (conftest runs alembic) carries the index names the
    models would generate, so autogenerate sees no drift."""
    from app.models_base import Base

    insp = inspect(engine)
    for t in _INVOICE_TABLES:
        model = {i.name for i in Base.metadata.tables[t].indexes}
        db_names = {i["name"] for i in insp.get_indexes(t)}
        assert model <= db_names, (t, model - db_names)
    names = {c["name"] for c in insp.get_check_constraints("sales_invoices")}
    assert {"ck_sales_invoices_status", "ck_sales_invoices_date"} <= names


def test_0022_check_constraints_reject_bad_rows(db):
    """Raw SQL against the migrated schema: each 0022 check refuses a bad row."""
    from sqlalchemy import text

    from app.company.service import get_profile

    get_profile(db)  # make sure the singleton row exists
    db.flush()
    o, ol = _order_row(db)
    iid = uuid.uuid4()
    ins = (
        "INSERT INTO sales_invoices (id, status, sales_order_id, customer_id, "
        "invoice_date) VALUES (:i, :s, :o, :c, :d)"
    )
    args = {"o": o.id, "c": o.customer_id}

    def bad(sql: str, params: dict) -> None:
        with pytest.raises(IntegrityError), db.begin_nested():
            db.execute(text(sql), params)

    bad(ins, {**args, "i": uuid.uuid4(), "s": "bogus", "d": date.today()})
    bad(ins, {**args, "i": uuid.uuid4(), "s": "issued", "d": None})
    bad(ins, {**args, "i": uuid.uuid4(), "s": "cancelled", "d": None})
    db.execute(text(ins), {**args, "i": iid, "s": "draft", "d": None})  # ok
    line = (
        "INSERT INTO sales_invoice_lines (id, invoice_id, sales_order_line_id, "
        "line_no, product_id, description, qty, unit, unit_price, discount_pct) "
        "VALUES (:id, :inv, :ol, 1, :p, 'x', :q, 'nos', :price, :disc)"
    )
    largs = {"inv": iid, "ol": ol.id, "p": ol.product_id}
    bad(line, {**largs, "id": uuid.uuid4(), "q": 0, "price": 1, "disc": 0})
    bad(line, {**largs, "id": uuid.uuid4(), "q": 1, "price": -1, "disc": 0})
    bad(line, {**largs, "id": uuid.uuid4(), "q": 1, "price": 1, "disc": 101})
    bad(
        "INSERT INTO company_bank_accounts (id, account_type, ifsc) "
        "VALUES (gen_random_uuid(), 'current', 'ABCD1234567')",
        {},
    )
    bad(
        "INSERT INTO company_bank_accounts (id, account_type) "
        "VALUES (gen_random_uuid(), 'fixed')",
        {},
    )
    bad("UPDATE sales_orders SET status = 'bogus' WHERE id = :o", {"o": o.id})
    bad(
        "UPDATE sales_order_lines SET invoiced_qty = qty + 1 WHERE id = :l",
        {"l": ol.id},
    )
    bad(
        "UPDATE sales_order_lines SET invoiced_qty = 3, reserved_qty = 3 WHERE id = :l",
        {"l": ol.id},
    )


def test_migration_0022_up_down_up_and_refusal():
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0022")
        engine = create_engine(url)
        try:
            insp = inspect(engine)
            assert {
                "sales_invoices",
                "sales_invoice_lines",
                "sales_invoice_line_serials",
            } <= set(insp.get_table_names())
            idx = {i["name"]: i for i in insp.get_indexes("sales_invoices")}
            assert idx["uq_sales_invoices_one_draft"]["unique"]
            command.downgrade(cfg, "0021")
            assert "sales_invoices" not in inspect(engine).get_table_names()
            command.upgrade(cfg, "0022")
            with Session(engine) as s:
                o, _ = _order_row_standalone(s)
                # raw insert: revision 0022 predates sales_invoices.due_date
                s.execute(
                    text(
                        "INSERT INTO sales_invoices (id, status, sales_order_id, "
                        "customer_id, invoice_date) VALUES (gen_random_uuid(), "
                        "'draft', :o, :c, :d)"
                    ),
                    {"o": o.id, "c": o.customer_id, "d": date.today()},
                )
                s.commit()
            with pytest.raises(Exception, match="Cannot downgrade 0022"):
                command.downgrade(cfg, "0021")
        finally:
            engine.dispose()


def _order_row_standalone(s: Session):
    from app.inventory.models import Product

    # raw insert: this runs at revision 0022, before later customer columns
    cid = s.execute(
        text(
            "INSERT INTO customers (id, client_id, customer_type, company_name, "
            "gst_registration_type) VALUES (gen_random_uuid(), 'C1', 'company', "
            "'X', 'regular') RETURNING id"
        )
    ).scalar_one()
    p = Product(name="P", unit="nos", gst_rate=D(12))
    s.add(p)
    s.flush()
    o = SalesOrder(
        number="SO-1", status="confirmed", order_date=date.today(), customer_id=cid
    )
    s.add(o)
    s.flush()
    return o, None


def test_partly_invoiced_is_open(client, db, ctx):
    c = _customer(db)
    p = _product(db)
    stock_in(db, p, 10)
    r = client.post(SO, headers=ctx.hdr, json=_body(c, [_ln(p, qty="4")]))
    oid = r.json()["id"]
    assert client.post(f"{SO}/{oid}/confirm", headers=ctx.hdr).status_code == 200
    o = db.get(SalesOrder, uuid.UUID(oid))
    # as if 1 unit had been invoiced and its reservation consumed
    line = db.query(SalesOrderLine).filter_by(sales_order_id=o.id).one()
    o.status = "partly_invoiced"
    line.invoiced_qty = D(1)
    line.reserved_qty = D(3)
    bal = balance(db, p.id)
    bal.reserved, bal.on_hand = D(3), D(9)
    db.flush()
    from app.sales.models import StockReservation

    db.add(
        StockReservation(
            sales_order_id=o.id,
            order_line_id=line.id,
            product_id=p.id,
            qty_delta=D(-1),
            reason="invoice",
        )
    )
    db.commit()
    assert_reservation_invariant(db)
    # shown under the product's open orders
    d = client.get(f"/api/crm/products/{p.id}", headers=ctx.hdr).json()
    assert [x["number"] for x in d["open_orders"]] == [o.number]
    # Reserve available works on a partly invoiced order
    line.reserved_qty = D(1)
    bal.reserved = D(1)
    db.commit()
    r = client.post(f"{SO}/{oid}/reserve", headers=ctx.hdr)
    assert r.status_code == 200, r.text
    db.expire_all()
    assert db.get(SalesOrderLine, line.id).reserved_qty == D(3)
