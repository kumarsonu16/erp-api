"""Draft sales invoices (create / edit / delete / preview / list / detail) and
the order-side rules around them."""

import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.audit.models import AuditLog
from app.invoices.models import SalesInvoice, SalesInvoiceLine
from app.sales.models import SalesOrder, SalesOrderLine
from tests.helpers_sales import (
    SO,
    assert_reservation_invariant,
    make_ctx,
    stock_in,
)
from tests.test_opening_stock import OS
from tests.test_opening_stock import _batch as _os_batch
from tests.test_opening_stock import _draft as _os_draft
from tests.test_opening_stock import _line as _os_line
from tests.test_opening_stock import _product as _os_product
from tests.test_quotations import (  # noqa: F401
    _body,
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


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def _confirmed(client, db, ctx, qty="5", stock="10", cname=None, **kw):
    c = _customer(db, name=cname or f"Cust {uuid.uuid4().hex[:6]}")
    p = _product(db, hsn=kw.pop("hsn", None))
    if stock:
        stock_in(db, p, stock)
    o = _order(client, ctx, c, [_ln(p, qty, price="1000", **kw)])
    r = _act(client, ctx.hdr, o["id"], "confirm")
    assert r.status_code == 200, r.text
    return SimpleNamespace(c=c, p=p, o=r.json(), line=r.json()["lines"][0])


def _draft(client, ctx, e, qty="2", **kw):
    body = {"lines": [{"sales_order_line_id": e.line["id"], "qty": qty}], **kw}
    return client.post(f"{SO}/{e.o['id']}/invoices", headers=ctx.hdr, json=body)


def _get_order(client, ctx, e):
    return client.get(f"{SO}/{e.o['id']}", headers=ctx.hdr).json()


def test_create_draft_copies_order_and_prices(client, db, ctx):
    h = _hsn(db)
    e = _confirmed(client, db, ctx, disc="10", gst_rate="18", hsn=h)
    r = _draft(client, ctx, e, "2", transporter_name="  VRL  ")
    assert r.status_code == 201, r.text
    i = r.json()
    assert i["number"] is None and i["status"] == "draft"
    assert i["transporter_name"] == "VRL"
    assert i["sales_order"]["number"] == e.o["number"]
    ln = i["lines"][0]
    # 2 x 1000 less 10% = 1800 taxable; intra-state 9% + 9%
    assert ln["taxable_value"] == "1800.00"
    assert (ln["cgst"], ln["sgst"], ln["igst"]) == ("162.00", "162.00", "0.00")
    assert i["grand_total"] == "2124.00"
    assert ln["gst_rate"] == "18.00" and ln["gst_rate_manual"] is True
    assert ln["discount_pct"] == "10.00" and ln["unit_price"] == "1000.00"
    assert ln["hsn_code"] == "84713010"
    assert i["place_of_supply"] == e.o["place_of_supply"]
    assert ln["cost"] is not None  # viewers see cost/margin
    assert ln["margin_pct"] is not None


def test_hsn_falls_back_to_product(client, db, ctx):
    h = _hsn(db)
    e = _confirmed(client, db, ctx)
    assert e.line["hsn_code"] is None
    e.p.hsn_code_id = h.id
    db.commit()
    i = _draft(client, ctx, e).json()
    assert i["lines"][0]["hsn_code"] == "84713010"


def test_second_draft_409_and_order_edit_cancel_blocked(client, db, ctx):
    e = _confirmed(client, db, ctx)
    r = _draft(client, ctx, e)
    assert r.status_code == 201
    r2 = _draft(client, ctx, e)
    assert r2.status_code == 409
    assert r2.json()["detail"] == "Finish or delete the draft invoice first"
    o = _get_order(client, ctx, e)
    assert o["open_draft_invoice_id"] == r.json()["id"]
    assert o["invoices"][0]["status"] == "draft" and o["invoices"][0]["number"] is None
    body = _body(e.c, [_ln(e.p, "5", price="1000", id=e.line["id"])])
    put = client.put(f"{SO}/{e.o['id']}", headers=ctx.hdr, json=body)
    assert put.status_code == 409
    assert put.json()["detail"] == "Finish or delete the draft invoice first"
    cx = _act(client, ctx.hdr, e.o["id"], "cancel", {"reason": "x"})
    assert cx.status_code == 409
    assert cx.json()["detail"] == "Finish or delete the draft invoice first"
    # deleting the draft frees the order again
    assert client.delete(f"{INV}/{r.json()['id']}", headers=ctx.hdr).status_code == 204
    assert (
        client.put(f"{SO}/{e.o['id']}", headers=ctx.hdr, json=body).status_code == 200
    )
    assert_reservation_invariant(db)


def test_qty_validation(client, db, ctx):
    e = _confirmed(client, db, ctx, qty="5")
    r = _draft(client, ctx, e, "6")
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "lines", 0, "qty"]
    assert _draft(client, ctx, e, "0").status_code == 422
    assert _draft(client, ctx, e, "1.0005").status_code == 422
    # exactly the remainder is fine, with a fractional qty on a quantity product
    assert _draft(client, ctx, e, "5").status_code == 201


def test_line_from_other_order_and_duplicates_422(client, db, ctx):
    e1, e2 = _confirmed(client, db, ctx), _confirmed(client, db, ctx)
    body = {"lines": [{"sales_order_line_id": e2.line["id"], "qty": "1"}]}
    r = client.post(f"{SO}/{e1.o['id']}/invoices", headers=ctx.hdr, json=body)
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == [
        "body",
        "lines",
        0,
        "sales_order_line_id",
    ]
    same = {"sales_order_line_id": e1.line["id"], "qty": "1"}
    r = client.post(
        f"{SO}/{e1.o['id']}/invoices", headers=ctx.hdr, json={"lines": [same, same]}
    )
    assert r.status_code == 422


def test_order_must_be_open(client, db, ctx):
    c, p = _customer(db), _product(db)
    o = _order(client, ctx, c, [_ln(p)])
    line = {"sales_order_line_id": o["lines"][0]["id"], "qty": "1"}
    for status in ("draft", "cancelled", "invoiced", "closed"):
        row = db.get(SalesOrder, o["id"])
        row.status = status
        db.commit()
        r = client.post(
            f"{SO}/{o['id']}/invoices", headers=ctx.hdr, json={"lines": [line]}
        )
        assert r.status_code == 409, status
        assert r.json()["detail"] == f"Order is {status} and can't be invoiced"


def test_terms_default_and_override(client, db, ctx):
    ctx.prof.invoice_terms = "Goods once sold are not returnable."
    db.commit()
    e = _confirmed(client, db, ctx)
    i = _draft(client, ctx, e).json()
    assert i["terms"] == "Goods once sold are not returnable."
    r = client.put(
        f"{INV}/{i['id']}",
        headers=ctx.hdr,
        json={
            "lines": [{"sales_order_line_id": e.line["id"], "qty": "1"}],
            "terms": "Net 7",
        },
    )
    assert r.status_code == 200 and r.json()["terms"] == "Net 7"
    # an omitted header field keeps its stored value on PUT
    r = client.put(
        f"{INV}/{i['id']}",
        headers=ctx.hdr,
        json={"lines": [{"sales_order_line_id": e.line["id"], "qty": "1"}]},
    )
    assert r.json()["terms"] == "Net 7"


def test_put_replaces_lines_and_delete_removes(client, db, ctx):
    e = _confirmed(client, db, ctx)
    i = _draft(client, ctx, e, "2").json()
    r = client.put(
        f"{INV}/{i['id']}",
        headers=ctx.hdr,
        json={
            "lines": [{"sales_order_line_id": e.line["id"], "qty": "3"}],
            "invoice_date": "2026-12-01",
            "notes": "n",
        },
    )
    assert r.status_code == 200, r.text
    j = r.json()
    assert len(j["lines"]) == 1 and j["lines"][0]["qty"] == "3.000"
    assert j["invoice_date"] == "2026-12-01" and j["notes"] == "n"
    assert j["grand_total"] == "3360.00"
    assert len(db.scalars(select(SalesInvoiceLine)).all()) == 1
    assert client.delete(f"{INV}/{i['id']}", headers=ctx.hdr).status_code == 204
    assert client.get(f"{INV}/{i['id']}", headers=ctx.hdr).status_code == 404
    assert db.scalars(select(SalesInvoice)).all() == []
    assert db.scalars(select(SalesInvoiceLine)).all() == []
    acts = [
        a.action for a in db.scalars(select(AuditLog)) if "sales_invoice" in a.action
    ]
    assert acts == [
        "sales_invoice.created",
        "sales_invoice.updated",
        "sales_invoice.deleted",
    ]


def test_edit_delete_only_drafts(client, db, ctx):
    e = _confirmed(client, db, ctx)
    i = _draft(client, ctx, e).json()
    row = db.get(SalesInvoice, i["id"])
    row.status = "issued"
    row.invoice_date = row.invoice_date or date(2026, 12, 1)  # issued: dated
    row.number = "INV/26-27/00001"
    db.commit()
    body = {"lines": [{"sales_order_line_id": e.line["id"], "qty": "1"}]}
    # PUT edits drafts only (references have their own endpoint)
    assert client.put(f"{INV}/{i['id']}", headers=ctx.hdr, json=body).status_code == 409
    assert client.delete(f"{INV}/{i['id']}", headers=ctx.hdr).status_code == 409


def test_preview_matches_saved(client, db, ctx):
    e = _confirmed(client, db, ctx, disc="5")
    body = {"lines": [{"sales_order_line_id": e.line["id"], "qty": "3"}]}
    p = client.post(
        f"{INV}/preview", headers=ctx.hdr, json={**body, "sales_order_id": e.o["id"]}
    )
    assert p.status_code == 200, p.text
    assert db.scalars(select(SalesInvoice)).all() == []
    s = client.post(f"{SO}/{e.o['id']}/invoices", headers=ctx.hdr, json=body).json()
    for k in (
        "taxable_total",
        "cgst_total",
        "sgst_total",
        "igst_total",
        "round_off",
        "grand_total",
    ):
        assert p.json()[k] == s[k], k
    assert p.json()["lines"][0]["line_total"] == s["lines"][0]["line_total"]
    # preview still works while the draft exists (editor re-pricing)
    again = client.post(
        f"{INV}/preview", headers=ctx.hdr, json={**body, "sales_order_id": e.o["id"]}
    )
    assert again.status_code == 200


def test_serial_rules(client, db, ctx):
    p = _os_product(db, "Phone", "serialized")
    d = _os_draft(client, ctx, [_os_line(p, "3", "500")], entry_date="2026-10-01")
    cf = client.post(f"{OS}/{d['id']}/confirm", headers=ctx.hdr).json()
    r = _os_batch(client, ctx, cf["lines"][0]["id"], ["S1", "S2", "S3"])
    assert r.status_code in (200, 201), r.text
    from app.serials.models import SerialUnit

    units = {u.serial: u for u in db.scalars(select(SerialUnit))}
    other = _os_product(db, "Tablet", "serialized")
    d2 = _os_draft(client, ctx, [_os_line(other, "1", "500")], entry_date="2026-10-01")
    cf2 = client.post(f"{OS}/{d2['id']}/confirm", headers=ctx.hdr).json()
    _os_batch(client, ctx, cf2["lines"][0]["id"], ["T1"])
    t1 = db.scalars(select(SerialUnit).where(SerialUnit.serial == "T1")).one()
    c = _customer(db)
    o = _order(client, ctx, c, [_ln(p, "3", price="500")])
    assert _act(client, ctx.hdr, o["id"], "confirm").status_code == 200
    lid = o["lines"][0]["id"]

    def post(qty, ids):
        return client.post(
            f"{SO}/{o['id']}/invoices",
            headers=ctx.hdr,
            json={
                "lines": [
                    {
                        "sales_order_line_id": lid,
                        "qty": qty,
                        "serial_unit_ids": [str(i) for i in ids],
                    }
                ]
            },
        )

    r = post("1.5", [])
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "lines", 0, "qty"]
    r = post("1", [t1.id])  # another product's serial
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "lines", 0, "serial_unit_ids"]
    assert post("1", [units["S1"].id, units["S1"].id]).status_code == 422
    assert post("1", [units["S1"].id, units["S2"].id]).status_code == 422  # > qty
    r = post("2", [units["S2"].id, units["S1"].id])
    assert r.status_code == 201, r.text
    got = r.json()["lines"][0]["serials"]
    assert [s["serial"] for s in got] == ["S1", "S2"]
    # detail shows them too
    d = client.get(f"{INV}/{r.json()['id']}", headers=ctx.hdr).json()
    assert [s["serial"] for s in d["lines"][0]["serials"]] == ["S1", "S2"]


def test_list_filters_and_detail(client, db, ctx):
    e1 = _confirmed(client, db, ctx, cname="Beta One")
    e2 = _confirmed(client, db, ctx, cname="Beta Two")
    i1 = _draft(client, ctx, e1, invoice_date="2026-11-01").json()
    i2 = _draft(client, ctx, e2, invoice_date="2026-12-01").json()
    row = db.get(SalesInvoice, i1["id"])
    row.status, row.number = "issued", "INV/26-27/00007"
    db.commit()
    lst = client.get(INV, headers=ctx.hdr).json()
    assert lst["total"] == 2
    assert [x["id"] for x in lst["items"]] == [i2["id"], i1["id"]]
    assert lst["items"][0]["order_number"] == e2.o["number"]

    def ids(**q):
        r = client.get(INV, headers=ctx.hdr, params=q)
        assert r.status_code == 200, r.text
        return [x["id"] for x in r.json()["items"]]

    assert ids(status="draft") == [i2["id"]]
    assert ids(customer_id=str(e1.c.id)) == [i1["id"]]
    assert ids(date_from="2026-11-15") == [i2["id"]]
    assert ids(date_to="2026-11-15") == [i1["id"]]
    assert ids(q="00007") == [i1["id"]]
    assert ids(q=e2.o["number"]) == [i2["id"]]
    assert ids(q="Beta") == [i2["id"], i1["id"]]
    assert ids(limit=1, offset=1) == [i1["id"]]
    assert client.get(f"{INV}?status=bogus", headers=ctx.hdr).status_code == 422


def test_order_view_invoice_fields(client, db, ctx):
    e = _confirmed(client, db, ctx, qty="5", stock="3")
    ln = e.line
    assert ln["invoiced_qty"] == "0.000" and ln["remaining_qty"] == "5.000"
    assert ln["can_invoice_now"] == "3.000"  # reserved 3, nothing free
    o = _get_order(client, ctx, e)
    assert o["invoices"] == [] and o["invoiced_total"] == "0.00"
    assert o["open_draft_invoice_id"] is None
    stock_in(db, e.p, "10")
    r = _act(client, ctx.hdr, e.o["id"], "reserve")  # Reserve available still works
    assert r.status_code == 200
    assert r.json()["lines"][0]["can_invoice_now"] == "5.000"
    # simulate one issued invoice for 2 units
    sol = db.get(SalesOrderLine, ln["id"])
    sol.invoiced_qty, sol.reserved_qty = D(2), D(3)
    db.commit()
    db.expire_all()
    ln = _get_order(client, ctx, e)["lines"][0]
    assert ln["remaining_qty"] == "3.000" and ln["can_invoice_now"] == "3.000"
    db.get(SalesOrder, e.o["id"]).status = "closed"
    db.commit()
    assert _get_order(client, ctx, e)["lines"][0]["can_invoice_now"] == "0.000"


def test_permissions(client, db, ctx):
    e = _confirmed(client, db, ctx)
    _make(db, "se@x.com", ["Sales Executive"])
    _make(db, "acc@x.com", ["Accountant"])
    _make(db, "sm@x.com", ["Sales Manager"])
    se, acc, sm = (_hdr(client, f"{n}@x.com") for n in ("se", "acc", "sm"))
    body = {"lines": [{"sales_order_line_id": e.line["id"], "qty": "1"}]}
    url = f"{SO}/{e.o['id']}/invoices"
    assert client.post(url, headers=se, json=body).status_code == 403
    assert client.post(url, headers=acc, json=body).status_code == 403
    pv = {**body, "sales_order_id": e.o["id"]}
    assert client.post(f"{INV}/preview", headers=acc, json=pv).status_code == 403
    r = client.post(url, headers=sm, json=body)
    assert r.status_code == 201
    iid = r.json()["id"]
    assert client.get(f"{INV}/{iid}", headers=acc).status_code == 200
    assert client.get(INV, headers=acc).status_code == 200
    assert client.get(INV, headers=se).status_code == 403
    assert client.put(f"{INV}/{iid}", headers=acc, json=body).status_code == 403
    assert client.delete(f"{INV}/{iid}", headers=acc).status_code == 403
    assert client.get(INV).status_code == 401
