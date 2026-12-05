"""Sales orders: create/edit/preview, convert from quotation, cancel rules,
list filters and permissions. Reservation mechanics: test_reservations.py."""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.audit.models import AuditLog
from app.common.time import today_ist
from app.numbering.models import DocumentSequence
from app.rbac.models import Permission, Role
from app.sales.models import Quotation, SalesOrder
from tests.helpers_sales import (
    SO,
    assert_reservation_invariant,
    balance,
    make_ctx,
    stock_in,
)
from tests.test_quotations import URL as QT
from tests.test_quotations import (  # noqa: F401
    _body,
    _bump_hsn_rate,
    _customer,
    _hsn,
    _ln,
    _product,
    seeded,
)
from tests.test_rbac import _hdr, _make

D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def _order(client, ctx, c, lines, hdr=None, **kw):
    r = client.post(SO, headers=hdr or ctx.hdr, json=_body(c, lines, **kw))
    assert r.status_code == 201, r.text
    return r.json()


def _act(client, hdr, oid, action, json=None):
    return client.post(f"{SO}/{oid}/{action}", headers=hdr, json=json)


def _role_with(db, name, *codes):
    perms = list(db.scalars(select(Permission).where(Permission.code.in_(codes))))
    db.add(Role(name=name, permissions=perms))
    db.commit()


def _quote(client, ctx, c, lines, **kw):
    r = client.post(QT, headers=ctx.hdr, json=_body(c, lines, **kw))
    assert r.status_code == 201, r.text
    return r.json()


def _accepted_quote(client, ctx, c, lines, **kw):
    q = _quote(client, ctx, c, lines, **kw)
    for a in ("send", "accept"):
        assert client.post(f"{QT}/{q['id']}/{a}", headers=ctx.hdr).status_code == 200
    return q


def test_direct_order_numbers_SO(client, db, ctx):
    c = _customer(db)
    p = _product(db, hsn=_hsn(db))
    o = _order(
        client,
        ctx,
        c,
        [_ln(p)],
        order_date="2026-12-05",
        customer_po_number=" PO-77 ",
        expected_dispatch_date="2026-12-10",
        notes="rush",
    )
    assert o["number"] == "SO/26-27/00001"
    assert o["status"] == "draft" and o["quotation"] is None
    assert o["order_date"] == "2026-12-05"
    assert o["customer_po_number"] == "PO-77"
    assert o["expected_dispatch_date"] == "2026-12-10" and o["notes"] == "rush"
    assert o["customer_name"] == "Beta Traders" and o["place_of_supply"] == "27"
    assert o["seller_state_code"] == "27"
    ln = o["lines"][0]
    assert D(ln["gst_rate"]) == 18 and ln["hsn_code"] == "84713010"
    assert D(ln["reserved_qty"]) == 0 and D(ln["short_qty"]) == 0
    assert D(ln["available_now"]) == 0
    assert o["has_shortfall"] is False
    # orders always include GST: 2000 + 360
    assert D(o["grand_total"]) == D("2360") and D(o["cgst_total"]) == D("180")
    o2 = _order(client, ctx, c, [_ln(p)], order_date="2026-12-05")
    assert o2["number"] == "SO/26-27/00002"
    assert (
        client.get(f"{SO}/{o['id']}", headers=ctx.hdr).json()["number"] == (o["number"])
    )
    a = db.scalars(
        select(AuditLog).where(
            AuditLog.action == "sales_order.created",
            AuditLog.entity_id == uuid.UUID(o["id"]),
        )
    ).one()
    assert a.after["number"] == "SO/26-27/00001"


def test_create_requires_profile_and_customer(client, db, ctx):
    c, p = _customer(db), _product(db)
    r = client.post(
        SO, headers=ctx.hdr, json=_body(c, [_ln(p)], customer_id=str(uuid.uuid4()))
    )
    assert r.status_code == 422
    ctx.prof.legal_name = None
    db.commit()
    r = client.post(SO, headers=ctx.hdr, json=_body(c, [_ln(p)]))
    assert r.status_code == 422
    assert r.json()["detail"] == (
        "Set up the company profile first (legal name, GSTIN/state)"
    )


def test_preview_no_number_consumed(client, db, ctx):
    c, p = _customer(db, "Delhi Co", pos="07"), _product(db, rate="18")
    r = client.post(f"{SO}/preview", headers=ctx.hdr, json=_body(c, [_ln(p)]))
    assert r.status_code == 200, r.text
    v = r.json()
    assert D(v["igst_total"]) == D("360") and D(v["grand_total"]) == D("2360")
    assert D(v["lines"][0]["reserved_qty"]) == 0
    assert db.scalar(select(DocumentSequence)) is None
    o = _order(client, ctx, c, [_ln(p)])
    seq_before = [
        (x.doc_type, x.next_value) for x in db.scalars(select(DocumentSequence))
    ]
    stored = client.get(f"{SO}/{o['id']}", headers=ctx.hdr).json()
    r = client.post(
        f"{SO}/preview",
        headers=ctx.hdr,
        json={**_body(c, [_ln(p, qty="3")]), "sales_order_id": o["id"]},
    )
    assert r.status_code == 200 and D(r.json()["taxable_total"]) == D("3000")
    db.expire_all()
    assert [
        (x.doc_type, x.next_value) for x in db.scalars(select(DocumentSequence))
    ] == seq_before
    assert client.get(f"{SO}/{o['id']}", headers=ctx.hdr).json() == stored
    # a cancelled order can't be previewed as an edit
    _act(client, ctx.hdr, o["id"], "cancel")
    r = client.post(
        f"{SO}/preview",
        headers=ctx.hdr,
        json={**_body(c, [_ln(p)]), "sales_order_id": o["id"]},
    )
    assert r.status_code == 409
    assert r.json()["detail"] == "Order is cancelled and can't be edited"


def test_draft_edit_anything_and_line_ids_kept(client, db, ctx):
    c, c2 = _customer(db), _customer(db, "Gamma", pos="07")
    p, p2 = _product(db), _product(db, "RAM 16GB")
    o = _order(client, ctx, c, [_ln(p), _ln(p2)])
    lid = o["lines"][0]["id"]
    r = client.put(
        f"{SO}/{o['id']}",
        headers=ctx.hdr,
        json=_body(c2, [_ln(p2, qty="1"), _ln(p, qty="4")], notes="n"),
    )
    assert r.status_code == 200, r.text
    v = r.json()
    assert v["customer_name"] == "Gamma" and v["place_of_supply"] == "07"
    assert [ln["line_no"] for ln in v["lines"]] == [1, 2]
    assert v["lines"][1]["id"] == lid and D(v["lines"][1]["qty"]) == 4
    assert D(v["igst_total"]) > 0


def test_customer_change_after_confirm_409(client, db, ctx):
    c, c2 = _customer(db), _customer(db, "Gamma", pos="07")
    p = _product(db)
    o = _order(client, ctx, c, [_ln(p)])
    assert _act(client, ctx.hdr, o["id"], "confirm").status_code == 200
    r = client.put(f"{SO}/{o['id']}", headers=ctx.hdr, json=_body(c2, [_ln(p)]))
    assert r.status_code == 409
    assert r.json()["detail"] == "Customer can't change after the order is confirmed"
    # place-of-supply snapshot is kept even if the customer's changes
    c.place_of_supply = "07"
    db.commit()
    r = client.put(
        f"{SO}/{o['id']}", headers=ctx.hdr, json=_body(c, [_ln(p, price="900")])
    )
    assert r.status_code == 200, r.text
    assert r.json()["place_of_supply"] == "27" and D(r.json()["igst_total"]) == 0
    assert_reservation_invariant(db)


def test_confirm_twice_and_reserve_draft_409(client, db, ctx):
    c, p = _customer(db), _product(db)
    o = _order(client, ctx, c, [_ln(p)])
    r = _act(client, ctx.hdr, o["id"], "reserve")
    assert r.status_code == 409
    assert r.json()["detail"] == "Order is draft; confirm it first"
    assert _act(client, ctx.hdr, o["id"], "confirm").status_code == 200
    r = _act(client, ctx.hdr, o["id"], "confirm")
    assert r.status_code == 409
    assert r.json()["detail"] == "Order is confirmed and can't be confirmed"
    assert client.post(f"{SO}/{uuid.uuid4()}/confirm", headers=ctx.hdr).status_code == (
        404
    )
    assert_reservation_invariant(db)


def test_inactive_product_confirm_422(client, db, ctx):
    c, p = _customer(db), _product(db)
    stock_in(db, p, 5)
    o = _order(client, ctx, c, [_ln(p)])
    p.status = "inactive"
    db.commit()
    r = _act(client, ctx.hdr, o["id"], "confirm")
    assert r.status_code == 422
    assert r.json()["detail"] == "SSD 1TB is inactive"
    assert db.get(SalesOrder, uuid.UUID(o["id"])).status == "draft"
    assert_reservation_invariant(db)


def test_cancel_draft_optional_reason_and_readonly(client, db, ctx):
    c, p = _customer(db), _product(db)
    o = _order(client, ctx, c, [_ln(p)])
    r = _act(client, ctx.hdr, o["id"], "cancel")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    r = client.put(f"{SO}/{o['id']}", headers=ctx.hdr, json=_body(c, [_ln(p)]))
    assert r.status_code == 409
    assert r.json()["detail"] == "Order is cancelled and can't be edited"
    for a in ("confirm", "reserve", "cancel"):
        assert _act(client, ctx.hdr, o["id"], a).status_code == 409


def test_cancel_confirmed_requires_sales_approve(client, db, ctx):
    c, p = _customer(db), _product(db)
    _role_with(db, "SO Editor", "sales.view", "sales.create", "sales.edit")
    _make(db, "soe@x.com", ["SO Editor"])
    _make(db, "sm@x.com", ["Sales Manager"])
    soe, sm = _hdr(client, "soe@x.com"), _hdr(client, "sm@x.com")
    d = _order(client, ctx, c, [_ln(p)], hdr=soe)
    assert _act(client, soe, d["id"], "cancel").status_code == 200
    o = _order(client, ctx, c, [_ln(p)], hdr=soe)
    assert _act(client, soe, o["id"], "confirm").status_code == 200
    r = _act(client, soe, o["id"], "cancel", {"reason": "x"})
    assert r.status_code == 403
    r = _act(client, sm, o["id"], "cancel", {"reason": "Customer withdrew"})
    assert r.status_code == 200, r.text
    assert r.json()["cancel_reason"] == "Customer withdrew"
    # approve alone doesn't cancel drafts
    _role_with(db, "Approver", "sales.view", "sales.approve")
    _make(db, "apr@x.com", ["Approver"])
    d2 = _order(client, ctx, c, [_ln(p)], hdr=soe)
    assert _act(client, _hdr(client, "apr@x.com"), d2["id"], "cancel").status_code == (
        403
    )


def test_convert_only_accepted_once(client, db, ctx):
    c = _customer(db)
    h = _hsn(db)
    p = _product(db, hsn=h)
    q = _quote(client, ctx, c, [_ln(p, qty="3", price="1500", disc="10")], notes="qn")
    r = client.post(f"{QT}/{q['id']}/convert", headers=ctx.hdr)
    assert r.status_code == 409
    assert r.json()["detail"] == "Quotation is draft and can't be converted"
    for a in ("send", "accept"):
        client.post(f"{QT}/{q['id']}/{a}", headers=ctx.hdr)
    r = client.post(f"{QT}/{q['id']}/convert", headers=ctx.hdr)
    assert r.status_code == 201, r.text
    o = r.json()
    assert o["status"] == "draft" and o["quotation"] == {
        "id": q["id"],
        "number": q["number"],
    }
    assert o["number"].startswith("SO/")
    ql, ol = q["lines"][0], o["lines"][0]
    for k in ("qty", "unit_price", "discount_pct", "gst_rate", "taxable_value"):
        assert D(ol[k]) == D(ql[k]), k
    assert ol["description"] == ql["description"] and o["notes"] == "qn"
    assert D(o["grand_total"]) == D(q["grand_total"])
    qv = client.get(f"{QT}/{q['id']}", headers=ctx.hdr).json()
    assert qv["status"] == "converted"
    assert qv["sales_order"] == {"id": o["id"], "number": o["number"]}
    r = client.post(f"{QT}/{q['id']}/convert", headers=ctx.hdr)
    assert r.status_code == 409
    assert r.json()["detail"] == f"Quotation already converted to {o['number']}"
    acts = set(
        db.scalars(
            select(AuditLog.action).where(
                AuditLog.entity_id.in_([uuid.UUID(q["id"]), uuid.UUID(o["id"])])
            )
        )
    )
    assert {"quotation.converted", "sales_order.created"} <= acts


def test_convert_keeps_frozen_rate(client, db, ctx):
    c, h = _customer(db), _hsn(db)
    p = _product(db, hsn=h)
    q = _accepted_quote(client, ctx, c, [_ln(p)])
    _bump_hsn_rate(db, h)
    o = client.post(f"{QT}/{q['id']}/convert", headers=ctx.hdr).json()
    assert D(o["lines"][0]["gst_rate"]) == 18


def test_convert_expired_422(client, db, ctx):
    c, p = _customer(db), _product(db)
    q = _quote(client, ctx, c, [_ln(p)])
    client.post(f"{QT}/{q['id']}/send", headers=ctx.hdr)
    row = db.get(Quotation, uuid.UUID(q["id"]))
    row.quote_date = today_ist() - timedelta(days=30)
    row.valid_until = today_ist() - timedelta(days=1)
    db.commit()
    r = client.post(f"{QT}/{q['id']}/convert", headers=ctx.hdr)
    assert r.status_code == 422
    assert r.json()["detail"].startswith("Quotation expired on ")


def test_convert_no_gst_quote_adds_gst_on_order(client, db, ctx):
    c, p = _customer(db), _product(db, rate="18")
    q = _accepted_quote(client, ctx, c, [_ln(p)], include_gst=False)
    assert D(q["grand_total"]) == D("2000")
    o = client.post(f"{QT}/{q['id']}/convert", headers=ctx.hdr).json()
    assert D(o["taxable_total"]) == D("2000")
    assert D(o["grand_total"]) == D("2360")
    assert D(o["lines"][0]["unit_price"]) == D("1000")
    qv = client.get(f"{QT}/{q['id']}", headers=ctx.hdr).json()
    assert qv["include_gst"] is False
    assert D(qv["grand_total"]) == D("2000") and D(qv["taxable_total"]) == D("2000")


def test_list_filters(client, db, ctx):
    c, c2 = _customer(db), _customer(db, "Gamma Corp", pos="07")
    p = _product(db)
    stock_in(db, p, 2)
    short = _order(client, ctx, c, [_ln(p, qty="5")], order_date="2026-12-01")
    full = _order(client, ctx, c2, [_ln(p, qty="1")], order_date="2026-12-03")
    draft = _order(client, ctx, c2, [_ln(p, qty="9")], order_date="2026-12-04")
    _act(client, ctx.hdr, full["id"], "confirm")
    _act(client, ctx.hdr, short["id"], "confirm")

    def ids(**params):
        r = client.get(SO, headers=ctx.hdr, params=params)
        assert r.status_code == 200, r.text
        return [x["id"] for x in r.json()["items"]], r.json()

    got, page = ids()
    assert got == [draft["id"], full["id"], short["id"]] and page["total"] == 3
    rows = {x["id"]: x for x in page["items"]}
    assert rows[short["id"]]["has_shortfall"] is True
    assert rows[full["id"]]["has_shortfall"] is False
    assert rows[draft["id"]]["has_shortfall"] is False
    assert ids(shortfall="true")[0] == [short["id"]]
    assert ids(status="draft")[0] == [draft["id"]]
    assert ids(customer_id=str(c.id))[0] == [short["id"]]
    assert ids(q="gamma")[0] == [draft["id"], full["id"]]
    assert ids(q=short["number"])[0] == [short["id"]]
    assert ids(date_from="2026-12-02", date_to="2026-12-03")[0] == [full["id"]]
    assert client.get(SO, headers=ctx.hdr, params={"status": "x"}).status_code == 422
    assert_reservation_invariant(db)


def test_permissions_matrix(client, db, ctx):
    c, p = _customer(db), _product(db)
    o = _order(client, ctx, c, [_ln(p)])
    q = _accepted_quote(client, ctx, c, [_ln(p)])
    _make(db, "emp@x.com", ["Employee"])
    _make(db, "se@x.com", ["Sales Executive"])
    _role_with(db, "Quoter", "quotations.view", "quotations.edit")
    _make(db, "qo@x.com", ["Quoter"])
    emp, se = _hdr(client, "emp@x.com"), _hdr(client, "se@x.com")
    body = _body(c, [_ln(p)])
    assert client.get(SO, headers=emp).status_code == 403
    assert client.get(f"{SO}/{o['id']}", headers=emp).status_code == 403
    assert client.post(SO, headers=emp, json=body).status_code == 403
    assert client.post(f"{SO}/preview", headers=emp, json=body).status_code == 403
    assert client.put(f"{SO}/{o['id']}", headers=emp, json=body).status_code == 403
    for a in ("confirm", "reserve", "cancel"):
        assert _act(client, emp, o["id"], a).status_code == 403
    # Sales Executive: view + create (draft orders), convert; no edit/confirm
    assert client.get(SO, headers=se).status_code == 200
    assert client.get(f"{SO}/{o['id']}", headers=se).status_code == 200
    assert client.post(SO, headers=se, json=body).status_code == 201
    assert client.post(f"{SO}/preview", headers=se, json=body).status_code == 200
    assert client.put(f"{SO}/{o['id']}", headers=se, json=body).status_code == 403
    for a in ("confirm", "reserve", "cancel"):
        assert _act(client, se, o["id"], a).status_code == 403
    # convert needs quotations.edit AND sales.create
    qo = _hdr(client, "qo@x.com")
    assert client.post(f"{QT}/{q['id']}/convert", headers=qo).status_code == 403
    assert client.post(f"{QT}/{q['id']}/convert", headers=emp).status_code == 403
    assert client.post(f"{QT}/{q['id']}/convert", headers=se).status_code == 201
    assert client.get(SO).status_code == 401


def test_product_in_quote_or_order_is_in_use(client, db, ctx):
    from app.inventory.service import product_in_use

    c = _customer(db)
    pq, po, free = _product(db, "Q"), _product(db, "O"), _product(db, "F")
    _quote(client, ctx, c, [_ln(pq)])
    _order(client, ctx, c, [_ln(po)])
    assert product_in_use(db, pq.id) and product_in_use(db, po.id)
    assert not product_in_use(db, free.id)


# --- invoiced-line locks, read-only statuses, cancel rules ------------------


def _invoiced_order(client, db, ctx, invoiced="2"):
    """Confirmed order, 5 x 1000, with `invoiced` units marked invoiced (as an
    issued invoice would leave it)."""
    from app.sales.models import SalesOrderLine, StockReservation

    c, p = _customer(db), _product(db)
    stock_in(db, p, "10")
    o = _order(client, ctx, c, [_ln(p, "5")])
    o = _act(client, ctx.hdr, o["id"], "confirm").json()
    line = db.get(SalesOrderLine, o["lines"][0]["id"])
    line.invoiced_qty, line.reserved_qty = D(invoiced), D(5) - D(invoiced)
    bal = balance(db, p.id)
    bal.reserved = line.reserved_qty
    bal.on_hand = bal.on_hand - D(invoiced)
    db.get(SalesOrder, o["id"]).status = "partly_invoiced"
    db.add(
        StockReservation(
            sales_order_id=line.sales_order_id,
            order_line_id=line.id,
            product_id=p.id,
            qty_delta=-D(invoiced),
            reason="invoice",
        )
    )
    db.commit()
    return c, p, o


def test_invoiced_line_locks(client, db, ctx):
    c, p, o = _invoiced_order(client, db, ctx)
    lid = o["lines"][0]["id"]

    def put(lines):
        return client.put(f"{SO}/{o['id']}", headers=ctx.hdr, json=_body(c, lines))

    r = put([_ln(p, "1", id=lid)])
    assert r.status_code == 422
    d = r.json()["detail"][0]
    assert d["loc"] == ["body", "lines", 0, "qty"]
    assert d["msg"] == "Quantity can't be below the 2 already invoiced"
    r = put([_ln(p, "5", price="1100", id=lid)])
    assert r.status_code == 422
    assert r.json()["detail"] == (
        "Line 1 has been invoiced; its price, discount and GST % are fixed"
    )
    assert put([_ln(p, "5", disc="5", id=lid)]).status_code == 422
    assert put([_ln(p, "5", gst_rate="5", id=lid)]).status_code == 422
    r = put([_ln(_product(db, "Other"), "1")])  # removes the invoiced line
    assert r.status_code == 422
    assert r.json()["detail"] == "Line 1 has been invoiced and can't be removed"
    # at the invoiced qty exactly (reserved drops to 0), and adding a line, are fine
    r = put([_ln(p, "2", id=lid), _ln(_product(db, "Other"), "1")])
    assert r.status_code == 200, r.text
    assert r.json()["lines"][0]["reserved_qty"] == "0.000"
    assert_reservation_invariant(db)


def test_read_only_statuses_409(client, db, ctx):
    c, p = _customer(db), _product(db)
    o = _order(client, ctx, c, [_ln(p)])
    for status in ("invoiced", "closed"):
        db.get(SalesOrder, o["id"]).status = status
        db.commit()
        r = client.put(f"{SO}/{o['id']}", headers=ctx.hdr, json=_body(c, [_ln(p)]))
        assert r.status_code == 409
        assert r.json()["detail"] == f"Order is {status} and can't be edited"
        r = client.post(
            f"{SO}/preview",
            headers=ctx.hdr,
            json={**_body(c, [_ln(p)]), "sales_order_id": o["id"]},
        )
        assert r.status_code == 409


def test_cancel_with_invoices_409(client, db, ctx):
    _, _, o = _invoiced_order(client, db, ctx)
    r = _act(client, ctx.hdr, o["id"], "cancel", {"reason": "x"})
    assert r.status_code == 409
    assert r.json()["detail"] == "Order has invoices; use Close remaining"
