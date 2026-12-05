"""Migration 0022 and the open-order status groundwork for sales invoices."""

import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect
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
                s.add(_invoice(o, "draft"))
                s.commit()
            with pytest.raises(Exception, match="Cannot downgrade 0022"):
                command.downgrade(cfg, "0021")
        finally:
            engine.dispose()


def _order_row_standalone(s: Session):
    from app.customers.models import Customer
    from app.inventory.models import Product

    c = Customer(
        client_id="C1",
        customer_type="company",
        company_name="X",
        gst_registration_type="regular",
    )
    p = Product(name="P", unit="nos", gst_rate=D(12))
    s.add_all([c, p])
    s.flush()
    o = SalesOrder(
        number="SO-1", status="confirmed", order_date=date.today(), customer_id=c.id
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
