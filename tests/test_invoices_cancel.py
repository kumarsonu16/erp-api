"""Cancelling issued sales invoices, and editing references after issue."""

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.audit.models import AuditLog
from app.inventory.models import StockMovement
from app.sales.models import SalesOrder, SalesOrderLine, StockReservation
from app.serials.models import SerialUnit
from tests.helpers_sales import (
    SO,
    assert_reservation_invariant,
    balance,
    make_ctx,
    stock_in,
)
from tests.test_invoices_issue import (  # noqa: F401
    INV,
    confirmed,
    draft,
    fixed_today,
    get_order,
    issue,
    serial_units,
    serialized_product,
)
from tests.test_quotations import _hsn, _product, seeded  # noqa: F401
from tests.test_rbac import _hdr, _make
from tests.test_sales_orders import _act

D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def cancel(client, ctx, iid, reason="Wrong customer", hdr=None):
    body = {"reason": reason} if reason is not None else None
    return client.post(f"{INV}/{iid}/cancel", headers=hdr or ctx.hdr, json=body)


def issued(client, db, ctx, e, qty="2"):
    d = draft(client, ctx, e, qty)
    r = issue(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    return r.json()


def test_cancel_restores_stock_at_line_cost(client, db, ctx):
    p = _product(db, hsn=_hsn(db, code="84710001"))
    e = confirmed(client, db, ctx, qty="5", stock="5", p=p, cost="500")
    inv = issued(client, db, ctx, e, "3")
    stock_in(db, p, "2", "800")  # avg moves: (2*500 + 2*800)/4 = 650
    assert balance(db, p.id).avg_cost == D("650")
    r = cancel(client, ctx, inv["id"], "  Wrong rate  ")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "cancelled" and j["number"] == inv["number"]
    assert j["cancel_reason"] == "Wrong rate" and j["cancelled_at"] is not None
    mv = db.scalars(
        select(StockMovement).where(
            StockMovement.sales_invoice_id == inv["id"],
            StockMovement.type == "sales_cancel",
        )
    ).one()
    assert mv.qty == 3 and mv.unit_cost == D("500")
    bal = balance(db, p.id)
    # 4 on hand at 650 + 3 back at 500 -> 7 at 585.7143
    assert bal.on_hand == 7 and bal.avg_cost == D("585.7143")
    sol = db.get(SalesOrderLine, e.line["id"])
    db.refresh(sol)
    assert sol.invoiced_qty == 0
    assert sol.reserved_qty == 5  # 2 still held + 3 re-reserved
    o = get_order(client, ctx, e.o["id"])
    assert o["status"] == "confirmed"
    log = db.scalars(
        select(StockReservation).where(StockReservation.reason == "invoice_cancel")
    ).one()
    assert log.qty_delta == 3
    acts = [a.action for a in db.scalars(select(AuditLog))]
    assert "sales_invoice.cancelled" in acts
    assert_reservation_invariant(db)


def test_cancel_partial_keeps_partly_invoiced(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    issued(client, db, ctx, e, "2")
    inv2 = issued(client, db, ctx, e, "3")
    assert get_order(client, ctx, e.o["id"])["status"] == "invoiced"
    assert cancel(client, ctx, inv2["id"]).status_code == 200
    o = get_order(client, ctx, e.o["id"])
    assert o["status"] == "partly_invoiced"
    assert o["lines"][0]["invoiced_qty"] == "2.000"
    assert o["lines"][0]["reserved_qty"] == "3.000"
    assert_reservation_invariant(db)


def test_cancel_reopens_closed_order(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5", stock="10")
    inv = issued(client, db, ctx, e, "2")
    r = _act(client, ctx.hdr, e.o["id"], "close", {"reason": "Customer cancelled"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "closed"
    assert cancel(client, ctx, inv["id"]).status_code == 200
    o = get_order(client, ctx, e.o["id"])
    assert o["status"] == "confirmed"
    assert o["lines"][0]["reserved_qty"] == "2.000"  # the cancelled qty
    assert o["closed_at"] is None and o["closed_by"] is None
    assert o["close_reason"] is None
    assert_reservation_invariant(db)


def test_cancel_reopens_closed_order_partly(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5", stock="10")
    issued(client, db, ctx, e, "1")
    inv = issued(client, db, ctx, e, "2")
    _act(client, ctx.hdr, e.o["id"], "close", {"reason": "done"})
    assert cancel(client, ctx, inv["id"]).status_code == 200
    o = get_order(client, ctx, e.o["id"])
    assert o["status"] == "partly_invoiced"
    assert o["lines"][0]["reserved_qty"] == "2.000"
    assert_reservation_invariant(db)


def test_cancel_serials_back_in_stock(client, db, ctx):
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["S1", "S2"])
    e = confirmed(client, db, ctx, qty="2", stock=None, p=p)
    d = draft(client, ctx, e, "2", serials=[units["S1"].id, units["S2"].id])
    assert issue(client, ctx, d["id"]).status_code == 200
    assert cancel(client, ctx, d["id"]).status_code == 200
    db.expire_all()
    for s in ("S1", "S2"):
        u = db.get(SerialUnit, units[s].id)
        assert u.status == "in_stock" and u.customer_id is None and u.sold_at is None
    # still linked to the cancelled invoice: a clean 409, not a 500
    r = client.delete(f"/api/crm/serials/{units['S1'].id}", headers=ctx.hdr)
    assert r.status_code == 409
    assert r.json()["detail"] == (
        "Serial S1 is on invoice INV/26-27/00001 and can't be deleted"
    )
    # the same units can go out again on a new invoice
    d2 = draft(client, ctx, e, "2", serials=[units["S1"].id, units["S2"].id])
    r = issue(client, ctx, d2["id"])
    assert r.status_code == 200, r.text
    assert r.json()["number"] == "INV/26-27/00002"
    assert_reservation_invariant(db)


def test_cancel_refused_when_serial_no_longer_sold(client, db, ctx):
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["S1", "S2"])
    e = confirmed(client, db, ctx, qty="2", stock=None, p=p)
    d = draft(client, ctx, e, "2", serials=[units["S1"].id, units["S2"].id])
    assert issue(client, ctx, d["id"]).status_code == 200
    on_hand = balance(db, p.id).on_hand
    units["S2"].status = "returned"
    db.commit()
    r = cancel(client, ctx, d["id"])
    assert r.status_code == 409
    assert r.json()["detail"] == "Serial S2 is no longer sold on this invoice"
    db.expire_all()
    assert db.get(SerialUnit, units["S1"].id).status == "sold"
    assert balance(db, p.id).on_hand == on_hand
    assert client.get(f"{INV}/{d['id']}", headers=ctx.hdr).json()["status"] == (
        "issued"
    )
    # sold to someone else also counts as no longer sold on this invoice
    u = db.get(SerialUnit, units["S2"].id)
    u.status, u.customer_id = "sold", None
    db.commit()
    assert cancel(client, ctx, d["id"]).status_code == 409


def test_cancel_rules(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    d = draft(client, ctx, e, "1")
    r = cancel(client, ctx, d["id"])
    assert r.status_code == 409
    assert r.json()["detail"] == "Invoice is draft; delete it instead"
    assert issue(client, ctx, d["id"]).status_code == 200
    assert cancel(client, ctx, d["id"], "   ").status_code == 422
    assert cancel(client, ctx, d["id"], None).status_code == 422
    _make(db, "sm2@x.com", ["Sales Executive"])
    assert cancel(client, ctx, d["id"], hdr=_hdr(client, "sm2@x.com")).status_code == (
        403
    )
    assert cancel(client, ctx, d["id"]).status_code == 200
    r = cancel(client, ctx, d["id"])
    assert r.status_code == 409
    assert db.get(SalesOrder, e.o["id"]).status == "confirmed"


# --- references after issue ---------------------------------------------------


def test_references_editable_after_issue(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    inv = issued(client, db, ctx, e, "2")
    body = {
        "irn": "a" * 64,
        "irn_ack_no": "112010036563310",
        "irn_ack_date": "2026-12-05",
        "eway_bill_number": "331000123456",
        "eway_bill_date": "2026-12-05",
        "transporter_name": " VRL Logistics ",
        "vehicle_number": "MH12AB1234",
        "notes": "Deliver to gate 2",
    }
    r = client.put(f"{INV}/{inv['id']}/references", headers=ctx.hdr, json=body)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["irn"] == "a" * 64 and j["irn_ack_no"] == "112010036563310"
    assert j["eway_bill_number"] == "331000123456"
    assert j["transporter_name"] == "VRL Logistics"
    assert j["notes"] == "Deliver to gate 2"
    assert j["grand_total"] == inv["grand_total"] and j["number"] == inv["number"]
    # an empty body changes nothing and writes no audit row
    n = len(db.scalars(select(AuditLog)).all())
    r = client.put(f"{INV}/{inv['id']}/references", headers=ctx.hdr, json={})
    assert r.status_code == 200 and r.json()["irn"] == "a" * 64
    assert len(db.scalars(select(AuditLog)).all()) == n
    # a partial body keeps the rest
    r = client.put(
        f"{INV}/{inv['id']}/references", headers=ctx.hdr, json={"notes": None}
    )
    assert r.status_code == 200
    assert r.json()["notes"] is None and r.json()["irn"] == "a" * 64
    acts = [a.action for a in db.scalars(select(AuditLog))]
    assert acts.count("sales_invoice.references_updated") == 2


def test_references_reject_lines_and_need_edit(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    inv = issued(client, db, ctx, e, "2")
    lines = {"lines": [{"sales_order_line_id": e.line["id"], "qty": "1"}]}
    r = client.put(f"{INV}/{inv['id']}/references", headers=ctx.hdr, json=lines)
    assert r.status_code == 422
    r = client.put(
        f"{INV}/{inv['id']}/references",
        headers=ctx.hdr,
        json={"notes": "x", "qty": "1"},
    )
    assert r.status_code == 422
    # a role with invoices.create but not invoices.edit
    from app.rbac.models import Permission, Role

    perms = list(
        db.scalars(
            select(Permission).where(
                Permission.code.in_(["invoices.create", "invoices.view"])
            )
        )
    )
    db.add(Role(name="Biller", permissions=perms))
    db.commit()
    _make(db, "biller@x.com", ["Biller"])
    bh = _hdr(client, "biller@x.com")
    r = client.put(f"{INV}/{inv['id']}/references", headers=bh, json={"notes": "x"})
    assert r.status_code == 403
    # ...who can still edit a draft
    d = draft(client, ctx, e, "1")
    r = client.put(f"{INV}/{d['id']}", headers=bh, json=lines)
    assert r.status_code == 200, r.text
    # a references-only body on a draft needs lines
    r = client.put(f"{INV}/{d['id']}", headers=ctx.hdr, json={"irn": "x"})
    assert r.status_code == 422
    # cancelled invoices are frozen
    assert cancel(client, ctx, inv["id"]).status_code == 200
    r = client.put(
        f"{INV}/{inv['id']}/references", headers=ctx.hdr, json={"notes": "x"}
    )
    assert r.status_code == 409
    assert SO  # imported for symmetry with other modules


def test_product_movements_carry_sales_invoice_ref(client, db, ctx):
    p = _product(db, hsn=_hsn(db, code="84710077"))
    e = confirmed(client, db, ctx, qty="5", stock="5", p=p)
    inv = issued(client, db, ctx, e, "2")
    assert cancel(client, ctx, inv["id"]).status_code == 200
    r = client.get(f"/api/crm/products/{p.id}", headers=ctx.hdr)
    assert r.status_code == 200, r.text
    mv = {m["type"]: m for m in r.json()["movements"]}
    for t in ("sales_dispatch", "sales_cancel"):
        assert mv[t]["sales_invoice_id"] == inv["id"]
        assert mv[t]["sales_invoice_number"] == inv["number"]
        assert mv[t]["invoice_id"] is None
