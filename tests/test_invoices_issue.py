"""Issuing sales invoices: gapless number, stock out, reservation, serials,
HSN / date rules, order status, concurrency."""

import threading
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.audit.models import AuditLog
from app.customers.models import Customer
from app.inventory.models import Product, StockBalance, StockMovement
from app.inventory.service import main_warehouse
from app.invoices import service as svc
from app.invoices.models import SalesInvoice, SalesInvoiceLine, SalesInvoiceLineSerial
from app.numbering.models import DocumentSequence
from app.opening_stock.models import OpeningStockEntry, OpeningStockLine
from app.sales import orders as osvc
from app.sales.models import SalesOrder, SalesOrderLine, StockReservation
from app.serials.models import SerialUnit
from tests.helpers_sales import (
    SO,
    assert_reservation_invariant,
    balance,
    make_ctx,
    stock_in,
)
from tests.test_opening_stock import OS
from tests.test_opening_stock import _batch as _os_batch
from tests.test_opening_stock import _draft as _os_draft
from tests.test_opening_stock import _line as _os_line
from tests.test_opening_stock import _product as _os_product
from tests.test_quotations import (  # noqa: F401
    _customer,
    _hsn,
    _ln,
    _product,
    seeded,
)
from tests.test_rbac import _hdr, _make
from tests.test_sales_orders import _act, _order

D = Decimal
INV = "/api/crm/sales-invoices"
TODAY = date(2026, 12, 5)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(svc, "today_ist", lambda: TODAY)


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def _hsn_code(db):
    return _hsn(db, code=f"8471{uuid.uuid4().int % 10**4:04d}")


def confirmed(client, db, ctx, qty="5", stock="10", p=None, cost="500", **kw):
    """Confirmed order of one line (product with an HSN unless given)."""
    c = _customer(db, name=f"Cust {uuid.uuid4().hex[:6]}")
    p = p or _product(db, hsn=_hsn_code(db))
    if stock:
        stock_in(db, p, stock, cost)
    o = _order(client, ctx, c, [_ln(p, qty, price="1000", **kw)])
    r = _act(client, ctx.hdr, o["id"], "confirm")
    assert r.status_code == 200, r.text
    return SimpleNamespace(c=c, p=p, o=r.json(), line=r.json()["lines"][0])


def draft(client, ctx, e, qty="2", serials=(), **kw):
    body = {
        "lines": [
            {
                "sales_order_line_id": e.line["id"],
                "qty": qty,
                "serial_unit_ids": [str(s) for s in serials],
            }
        ],
        **kw,
    }
    r = client.post(f"{SO}/{e.o['id']}/invoices", headers=ctx.hdr, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def issue(client, ctx, iid, invoice_date=None, hdr=None):
    body = {"invoice_date": invoice_date} if invoice_date else None
    return client.post(f"{INV}/{iid}/issue", headers=hdr or ctx.hdr, json=body)


def get_order(client, ctx, oid):
    return client.get(f"{SO}/{oid}", headers=ctx.hdr).json()


def serial_units(client, db, ctx, p, serials, cost="500"):
    """Opening stock of a serialized product with the given serials."""
    d = _os_draft(
        client, ctx, [_os_line(p, str(len(serials)), cost)], entry_date="2026-10-01"
    )
    cf = client.post(f"{OS}/{d['id']}/confirm", headers=ctx.hdr).json()
    r = _os_batch(client, ctx, cf["lines"][0]["id"], serials)
    assert r.status_code in (200, 201), r.text
    return {
        u.serial: u
        for u in db.scalars(select(SerialUnit).where(SerialUnit.product_id == p.id))
    }


def serialized_product(db, name="Phone"):
    p = _os_product(db, f"{name} {uuid.uuid4().hex[:4]}", "serialized")
    p.hsn_code_id = _hsn_code(db).id
    db.commit()
    return p


# --- numbering ----------------------------------------------------------------


def test_issue_takes_gapless_numbers_only_on_issue(client, db, ctx):
    e1 = confirmed(client, db, ctx)
    e2 = confirmed(client, db, ctx)
    d1 = draft(client, ctx, e1)
    d2 = draft(client, ctx, e2)
    assert d1["number"] is None and d2["number"] is None
    r = issue(client, ctx, d2["id"])
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["number"] == "INV/26-27/00001" and j["status"] == "issued"
    assert j["invoice_date"] == "2026-12-05"
    assert j["issued_at"] is not None and j["issued_by"] is not None
    r = issue(client, ctx, d1["id"])
    assert r.json()["number"] == "INV/26-27/00002"
    acts = [
        a.action
        for a in db.scalars(select(AuditLog).order_by(AuditLog.created_at))
        if a.action == "sales_invoice.issued"
    ]
    assert len(acts) == 2


def test_rolled_back_issue_keeps_the_number(client, db, ctx, monkeypatch):
    e1 = confirmed(client, db, ctx)
    d1 = draft(client, ctx, e1)
    real = svc.next_number

    def take_then_fail(*a, **kw):
        real(*a, **kw)
        raise svc.InvoiceError("forced", 422)

    monkeypatch.setattr(svc, "next_number", take_then_fail)
    r = issue(client, ctx, d1["id"])
    assert r.status_code == 422 and r.json()["detail"] == "forced"
    monkeypatch.setattr(svc, "next_number", real)
    db.expire_all()
    assert db.get(SalesInvoice, d1["id"]).status == "draft"
    assert balance(db, e1.p.id).on_hand == 10  # nothing moved
    # a bad-serial failure doesn't consume one either
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["S1"])
    units["S1"].status = "defective"
    db.commit()
    e2 = confirmed(client, db, ctx, qty="1", stock=None, p=p)
    d2 = draft(client, ctx, e2, "1", serials=[units["S1"].id])
    assert issue(client, ctx, d2["id"]).status_code == 422
    assert issue(client, ctx, d1["id"]).json()["number"] == "INV/26-27/00001"


def test_issue_twice_or_cancelled_409(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e)
    assert issue(client, ctx, d["id"]).status_code == 200
    r = issue(client, ctx, d["id"])
    assert r.status_code == 409
    assert r.json()["detail"] == "Invoice is issued; only a draft can be issued"
    db.get(SalesInvoice, d["id"]).status = "cancelled"
    db.commit()
    assert issue(client, ctx, d["id"]).status_code == 409
    assert client.post(f"{INV}/{uuid.uuid4()}/issue", headers=ctx.hdr).status_code == (
        404
    )


def test_profile_not_ready_422(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e)
    ctx.prof.legal_name = None
    db.commit()
    r = issue(client, ctx, d["id"])
    assert r.status_code == 422
    assert db.get(SalesInvoice, d["id"]).number is None


# --- stock, reservation, cost -------------------------------------------------


def test_issue_moves_stock_at_avg_cost_and_uses_reservation(client, db, ctx):
    p = _product(db, hsn=_hsn_code(db))
    stock_in(db, p, "4", "400")
    stock_in(db, p, "6", "600")  # avg 520
    e = confirmed(client, db, ctx, qty="5", stock=None, p=p)
    assert e.line["reserved_qty"] == "5.000"
    d = draft(client, ctx, e, "3")
    r = issue(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    assert r.json()["lines"][0]["cost"] == "520.0000"
    bal = balance(db, p.id)
    assert bal.on_hand == 7 and bal.reserved == 2 and bal.avg_cost == D("520")
    mv = db.scalars(
        select(StockMovement).where(StockMovement.sales_invoice_id == d["id"])
    ).one()
    assert mv.type == "sales_dispatch" and mv.qty == -3
    assert mv.unit_cost == D("520") and mv.product_id == p.id
    ln = db.scalars(
        select(SalesInvoiceLine).where(SalesInvoiceLine.invoice_id == d["id"])
    ).one()
    assert ln.unit_cost == D("520")
    sol = db.get(SalesOrderLine, e.line["id"])
    db.refresh(sol)
    assert sol.invoiced_qty == 3 and sol.reserved_qty == 2
    log = db.scalars(
        select(StockReservation).where(
            StockReservation.order_line_id == sol.id,
            StockReservation.reason == "invoice",
        )
    ).one()
    assert log.qty_delta == -3
    assert_reservation_invariant(db)


def test_reservation_first_then_free_stock(client, db, ctx):
    p = _product(db, hsn=_hsn_code(db))
    stock_in(db, p, "2")
    e = confirmed(client, db, ctx, qty="5", stock=None, p=p)  # reserves 2
    stock_in(db, p, "3")  # 3 free, not reserved
    d = draft(client, ctx, e, "4")
    r = issue(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    bal = balance(db, p.id)
    assert bal.on_hand == 1 and bal.reserved == 0
    sol = db.get(SalesOrderLine, e.line["id"])
    db.refresh(sol)
    assert sol.invoiced_qty == 4 and sol.reserved_qty == 0
    assert_reservation_invariant(db)


def test_stock_reserved_by_another_order_not_taken(client, db, ctx):
    p = _product(db, hsn=_hsn_code(db))
    stock_in(db, p, "4")
    confirmed(client, db, ctx, qty="3", stock=None, p=p)  # holds 3
    e2 = confirmed(client, db, ctx, qty="5", stock=None, p=p)  # holds 1
    assert e2.line["reserved_qty"] == "1.000"
    d = draft(client, ctx, e2, "3")
    r = issue(client, ctx, d["id"])
    assert r.status_code == 422
    assert r.json()["detail"] == "Line 1: only 1 can be invoiced now"
    assert balance(db, p.id).on_hand == 4
    assert_reservation_invariant(db)


def test_two_lines_same_product_share_free_stock(client, db, ctx):
    p = _product(db, hsn=_hsn_code(db))
    c = _customer(db, name="Two Lines")
    o = _order(client, ctx, c, [_ln(p, "2"), _ln(p, "2")])
    o = _act(client, ctx.hdr, o["id"], "confirm").json()  # nothing reserved
    stock_in(db, p, "3")
    body = {
        "lines": [{"sales_order_line_id": ln["id"], "qty": "2"} for ln in o["lines"]]
    }
    d = client.post(f"{SO}/{o['id']}/invoices", headers=ctx.hdr, json=body).json()
    r = issue(client, ctx, d["id"])
    assert r.status_code == 422
    assert r.json()["detail"] == "Line 2: only 1 can be invoiced now"


# --- order line values --------------------------------------------------------


def test_issue_refreshes_from_order_line(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5", gst_rate="18")
    d = draft(client, ctx, e, "2")
    assert d["grand_total"] == "2360.00"
    sol = db.get(SalesOrderLine, e.line["id"])
    sol.unit_price = D("1500")
    sol.description = "SSD 1TB NVMe"
    db.commit()
    r = issue(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    j = r.json()
    ln = j["lines"][0]
    assert ln["unit_price"] == "1500.00" and ln["description"] == "SSD 1TB NVMe"
    assert ln["taxable_value"] == "3000.00"
    assert j["taxable_total"] == "3000.00" and j["grand_total"] == "3540.00"


def test_hsn_required_and_product_fallback(client, db, ctx):
    p = _product(db)  # no HSN
    e = confirmed(client, db, ctx, p=p)
    d = draft(client, ctx, e)
    r = issue(client, ctx, d["id"])
    assert r.status_code == 422
    assert (
        r.json()["detail"]
        == f"Line 1: {p.name} has no HSN code — add it on the product"
    )
    p.hsn_code_id = _hsn(db, code="85171300").id
    db.commit()
    r = issue(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    assert r.json()["lines"][0]["hsn_code"] == "85171300"


# --- dates --------------------------------------------------------------------


def test_date_rules(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    d1 = draft(client, ctx, e, "1")
    r = issue(client, ctx, d1["id"], "2026-12-06")
    assert r.status_code == 422
    assert r.json()["detail"] == "Invoice date can't be in the future"
    assert issue(client, ctx, d1["id"], "2026-12-03").status_code == 200
    d2 = draft(client, ctx, e, "1")
    r = issue(client, ctx, d2["id"], "2026-12-02")
    assert r.status_code == 422
    assert (
        r.json()["detail"]
        == "Invoice date can't be before 03-12-2026 (last issued invoice)"
    )
    # same day is fine
    r = issue(client, ctx, d2["id"], "2026-12-03")
    assert r.status_code == 200 and r.json()["number"] == "INV/26-27/00002"
    # year-end back-dating goes into the earlier year's series
    d3 = draft(client, ctx, e, "1")
    r = issue(client, ctx, d3["id"], "2026-03-31")
    assert r.status_code == 200, r.text
    assert r.json()["number"] == "INV/25-26/00001"
    assert r.json()["invoice_date"] == "2026-03-31"


def test_date_defaults_to_the_draft_date(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e, invoice_date="2026-11-20")
    r = issue(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    assert r.json()["invoice_date"] == "2026-11-20"
    # a body date wins over the stored one
    d2 = draft(client, ctx, e, invoice_date="2026-11-21")
    r = issue(client, ctx, d2["id"], "2026-12-04")
    assert r.json()["invoice_date"] == "2026-12-04"


def test_back_dated_draft_date_numbered_in_that_year(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e, invoice_date="2026-03-31")
    r = issue(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    assert r.json()["invoice_date"] == "2026-03-31"
    assert r.json()["number"] == "INV/25-26/00001"


def test_stored_draft_date_still_checked(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    assert issue(client, ctx, draft(client, ctx, e, "1")["id"]).status_code == 200
    d = draft(client, ctx, e, "1", invoice_date="2026-12-01")
    r = issue(client, ctx, d["id"])
    assert r.status_code == 422
    assert (
        r.json()["detail"]
        == "Invoice date can't be before 05-12-2026 (last issued invoice)"
    )
    db.get(SalesInvoice, d["id"]).invoice_date = date(2026, 12, 9)
    db.commit()
    r = issue(client, ctx, d["id"])
    assert r.json()["detail"] == "Invoice date can't be in the future"


# --- serials ------------------------------------------------------------------


def test_serials_sold_and_checked(client, db, ctx):
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["S1", "S2", "S3"])
    e = confirmed(client, db, ctx, qty="3", stock=None, p=p)
    # one serial picked for qty 2 -> count rule at issue
    d = draft(client, ctx, e, "2", serials=[units["S1"].id])
    r = issue(client, ctx, d["id"])
    assert r.status_code == 422
    assert r.json()["detail"] == f"Line 1: pick 2 serial number(s) for {p.name}"
    put = client.put(
        f"{INV}/{d['id']}",
        headers=ctx.hdr,
        json={
            "lines": [
                {
                    "sales_order_line_id": e.line["id"],
                    "qty": "2",
                    "serial_unit_ids": [str(units["S1"].id), str(units["S2"].id)],
                }
            ]
        },
    )
    assert put.status_code == 200, put.text
    units["S2"].status = "defective"
    db.commit()
    r = issue(client, ctx, d["id"])
    assert r.status_code == 422
    assert r.json()["detail"] == "Serial S2 is not in stock"
    units["S2"].status = "in_stock"
    db.commit()
    r = issue(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    db.expire_all()
    for s in ("S1", "S2"):
        u = db.get(SerialUnit, units[s].id)
        assert u.status == "sold" and u.customer_id == e.c.id
        assert u.sold_at is not None
    assert db.get(SerialUnit, units["S3"].id).status == "in_stock"
    # a sold unit can't go out again
    d2 = draft(client, ctx, e, "1", serials=[units["S1"].id])
    r = issue(client, ctx, d2["id"])
    assert r.status_code == 422 and r.json()["detail"] == "Serial S1 is not in stock"
    assert_reservation_invariant(db)


def test_picked_serial_cannot_be_deleted(client, db, ctx):
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["S1"])
    e = confirmed(client, db, ctx, qty="1", stock=None, p=p)
    draft(client, ctx, e, "1", serials=[units["S1"].id])
    msg = (
        f"Serial S1 is picked on a draft invoice for {e.o['number']}; "
        "remove it there first"
    )
    r = client.delete(f"/api/crm/serials/{units['S1'].id}", headers=ctx.hdr)
    assert r.status_code == 409 and r.json()["detail"] == msg
    entry = db.scalars(select(OpeningStockEntry)).all()
    entry = [x for x in entry if x.status == "confirmed"][-1]
    r = client.post(f"{OS}/{entry.id}/cancel", headers=ctx.hdr, json={"reason": "x"})
    assert r.status_code == 409 and r.json()["detail"] == msg
    assert db.get(SerialUnit, units["S1"].id) is not None


# --- order status -------------------------------------------------------------


def test_order_status_partly_then_invoiced(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    issue(client, ctx, draft(client, ctx, e, "2")["id"])
    o = get_order(client, ctx, e.o["id"])
    assert o["status"] == "partly_invoiced"
    assert o["lines"][0]["invoiced_qty"] == "2.000"
    assert o["invoices"][0]["number"] == "INV/26-27/00001"
    assert o["invoiced_total"] != "0.00"
    r = issue(client, ctx, draft(client, ctx, e, "3")["id"])
    assert r.status_code == 200, r.text
    o = get_order(client, ctx, e.o["id"])
    assert o["status"] == "invoiced"
    assert o["lines"][0]["reserved_qty"] == "0.000"
    assert_reservation_invariant(db)


def test_issue_on_order_no_longer_open_409(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e)
    db.get(SalesOrder, e.o["id"]).status = "closed"
    db.commit()
    r = issue(client, ctx, d["id"])
    assert r.status_code == 409


def test_issue_permission(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e)
    _make(db, "acc3@x.com", ["Accountant"])
    assert issue(client, ctx, d["id"], hdr=_hdr(client, "acc3@x.com")).status_code == (
        403
    )


# --- concurrency (real commits on separate connections) ----------------------


def test_two_issues_same_serial_only_one_wins(engine, monkeypatch):
    monkeypatch.setattr(svc, "require_profile_ready", lambda db: None)
    # its own long-past fiscal series, outside the back-dating bound
    monkeypatch.setattr(svc, "_check_fy_bound", lambda d, loc=None: None)
    # a committed-DB race on serials; the journals aren't seeded there
    monkeypatch.setattr(svc, "post_sales_invoice", lambda *a, **kw: None)
    tag = uuid.uuid4().hex[:8]
    when = date(2020, 4, 1)  # own fiscal series, removed afterwards
    with Session(engine) as s:
        p = Product(
            name=f"Race phone {tag}",
            unit="nos",
            gst_rate=D(18),
            tracking_type="serialized",
        )
        cust = Customer(
            client_id=f"C{tag}",
            customer_type="company",
            company_name="Race Co",
            gst_registration_type="regular",
            place_of_supply="27",
        )
        s.add_all([p, cust])
        s.flush()
        s.add(
            StockBalance(
                product_id=p.id,
                warehouse_id=main_warehouse(s).id,
                on_hand=D(2),
                reserved=D(0),
                damaged=D(0),
                avg_cost=D(100),
            )
        )
        entry = OpeningStockEntry(status="confirmed", entry_date=when)
        s.add(entry)
        s.flush()
        osl = OpeningStockLine(
            entry_id=entry.id, line_no=1, product_id=p.id, qty=D(2), unit_cost=D(100)
        )
        s.add(osl)
        s.flush()
        unit = SerialUnit(
            product_id=p.id, serial=f"R{tag}", opening_stock_line_id=osl.id
        )
        s.add(unit)
        s.flush()
        oids, iids = [], []
        for i in range(2):
            o = SalesOrder(
                number=f"SO/TEST-{tag}/{i}",
                order_date=when,
                customer_id=cust.id,
                status="confirmed",
                place_of_supply="27",
                seller_state_code="27",
            )
            s.add(o)
            s.flush()
            ol = SalesOrderLine(
                sales_order_id=o.id,
                product_id=p.id,
                line_no=1,
                description=p.name,
                hsn_code="8517",
                qty=D(1),
                unit="nos",
                unit_price=D(100),
            )
            s.add(ol)
            s.flush()
            inv = SalesInvoice(
                status="draft",
                sales_order_id=o.id,
                customer_id=cust.id,
                invoice_date=when,
            )
            s.add(inv)
            s.flush()
            il = SalesInvoiceLine(
                invoice_id=inv.id,
                sales_order_line_id=ol.id,
                line_no=1,
                product_id=p.id,
                description=p.name,
                qty=D(1),
                unit="nos",
                unit_price=D(100),
            )
            s.add(il)
            s.flush()
            s.add(SalesInvoiceLineSerial(line_id=il.id, serial_unit_id=unit.id))
            oids.append(o.id)
            iids.append(inv.id)
        s.commit()
        pid, cid, uid, eid = p.id, cust.id, unit.id, entry.id

    start = threading.Barrier(2)
    results: dict[str, object] = {}

    def worker(iid, name):
        try:
            with Session(engine) as s:
                start.wait(10)
                inv = svc.get_invoice(s, iid)
                osvc.get_order(s, inv.sales_order_id, lock=True)
                inv = svc.get_invoice(s, iid, lock=True)
                svc.issue(s, None, inv, when)
                s.commit()
                results[name] = "ok"
        except BaseException as e:  # noqa: BLE001 - surfaced below
            results[name] = e

    threads = [
        threading.Thread(target=worker, args=(iid, n))
        for iid, n in zip(iids, ("A", "B"), strict=True)
    ]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        got = sorted(results.values(), key=lambda v: v != "ok")
        assert got[0] == "ok", results
        assert isinstance(got[1], svc.InvoiceError), results
        assert str(got[1]) == f"Serial R{tag} is not in stock"
        with Session(engine) as s:
            sts = sorted(
                s.scalars(
                    select(SalesInvoice.status).where(SalesInvoice.id.in_(iids))
                ).all()
            )
            assert sts == ["draft", "issued"]
            assert s.get(SerialUnit, uid).status == "sold"
            assert (
                s.get(
                    StockBalance,
                    s.scalars(
                        select(StockBalance.id).where(StockBalance.product_id == pid)
                    ).one(),
                ).on_hand
                == 1
            )
    finally:
        # stock_movements and audit_logs are append-only: only these deletes
        # bypass triggers, alone in their own transaction (movements first,
        # they reference the invoices and product).
        with Session(engine) as s:
            s.execute(text("SET LOCAL session_replication_role = replica"))
            s.execute(delete(StockMovement).where(StockMovement.product_id == pid))
            s.execute(delete(AuditLog).where(AuditLog.entity_id.in_(iids)))
            s.commit()
        with Session(engine) as s:
            s.execute(
                delete(StockReservation).where(StockReservation.product_id == pid)
            )
            s.execute(
                delete(SalesInvoiceLine).where(SalesInvoiceLine.invoice_id.in_(iids))
            )
            s.execute(delete(SalesInvoice).where(SalesInvoice.id.in_(iids)))
            s.execute(
                delete(SalesOrderLine).where(SalesOrderLine.sales_order_id.in_(oids))
            )
            s.execute(delete(SalesOrder).where(SalesOrder.id.in_(oids)))
            s.execute(delete(SerialUnit).where(SerialUnit.id == uid))
            s.execute(delete(OpeningStockLine).where(OpeningStockLine.entry_id == eid))
            s.execute(delete(OpeningStockEntry).where(OpeningStockEntry.id == eid))
            s.execute(delete(StockBalance).where(StockBalance.product_id == pid))
            s.execute(delete(Product).where(Product.id == pid))
            s.execute(delete(Customer).where(Customer.id == cid))
            s.execute(
                delete(DocumentSequence).where(
                    DocumentSequence.doc_type == "tax_invoice",
                    DocumentSequence.fiscal_year == "2020-21",
                )
            )
            s.commit()
