"""Quotations: create/edit/preview, GST, snapshots, transitions, permissions."""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.audit.models import AuditLog
from app.common.time import today_ist
from app.company.service import get_profile
from app.customers.models import Customer
from app.inventory.models import Product, StockBalance
from app.inventory.service import main_warehouse, receive_stock
from app.masters.models import HsnCode, HsnRate
from app.numbering.models import DocumentSequence
from app.sales.models import Quotation
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

URL = "/api/crm/quotations"
D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    _make(db, "qadm@x.com", ["Admin"])
    prof = get_profile(db)
    prof.legal_name = "Acme Pvt Ltd"
    prof.state_code = "27"
    prof.quotation_terms = "Payment within 15 days"
    db.commit()
    return SimpleNamespace(hdr=_hdr(client, "qadm@x.com"), prof=prof)


def _customer(db, name="Beta Traders", pos="27", reg=None, billing=None):
    c = Customer(
        client_id=f"C{uuid.uuid4().hex[:8]}",
        customer_type="company",
        company_name=name,
        gst_registration_type="regular",
        gstin="27AAPFU0939F1ZV" if pos == "27" and name == "Beta Traders" else None,
        place_of_supply=pos,
        registered_state_code=reg,
        billing_address=billing,
    )
    db.add(c)
    db.commit()
    return c


def _hsn(db, code="84713010", rate="18", frm=date(2020, 1, 1)):
    h = HsnCode(code=code, kind="hsn")
    db.add(h)
    db.flush()
    db.add(HsnRate(hsn_code_id=h.id, gst_rate=D(rate), effective_from=frm))
    db.commit()
    return h


def _product(db, name="SSD 1TB", hsn=None, price="1000", rate="12", **kw):
    p = Product(
        name=name,
        unit=kw.pop("unit", "nos"),
        gst_rate=D(rate),
        selling_price=D(price),
        hsn_code_id=hsn.id if hsn else None,
        **kw,
    )
    db.add(p)
    db.commit()
    return p


def _ln(p, qty="2", price="1000", disc="0", **kw):
    return {
        "product_id": str(p.id),
        "qty": qty,
        "unit_price": price,
        "discount_pct": disc,
        **kw,
    }


def _body(c, lines, **kw):
    return {"customer_id": str(c.id), "lines": lines, **kw}


def _create(client, ctx, c, lines, **kw):
    r = client.post(URL, headers=ctx.hdr, json=_body(c, lines, **kw))
    assert r.status_code == 201, r.text
    return r.json()


def _put(client, ctx, qid, c, lines, **kw):
    return client.put(f"{URL}/{qid}", headers=ctx.hdr, json=_body(c, lines, **kw))


def _act(client, ctx, qid, action):
    return client.post(f"{URL}/{qid}/{action}", headers=ctx.hdr)


def test_create_numbers_and_snapshots(client, db, ctx):
    c = _customer(db)
    p = _product(db, hsn=_hsn(db))
    q = _create(client, ctx, c, [_ln(p)], quote_date="2026-12-05", notes="hi")
    assert q["number"] == "QT/26-27/00001"
    assert q["status"] == "draft" and q["include_gst"] is True
    assert q["seller_state_code"] == "27" and q["place_of_supply"] == "27"
    snap = q["customer_snapshot"]
    assert snap["name"] == "Beta Traders" and snap["gstin"] == "27AAPFU0939F1ZV"
    assert q["customer_name"] == "Beta Traders"
    assert q["terms"] == "Payment within 15 days" and q["notes"] == "hi"
    ln = q["lines"][0]
    assert ln["line_no"] == 1 and ln["description"] == "SSD 1TB"
    assert ln["hsn_code"] == "84713010" and ln["unit"] == "nos"
    assert D(ln["gst_rate"]) == D("18")
    # intra-state: 2 x 1000 = 2000, cgst/sgst 180 each
    assert D(ln["cgst"]) == D("180") and D(ln["sgst"]) == D("180")
    assert D(ln["igst"]) == 0
    assert D(q["grand_total"]) == D("2360") and D(q["taxable_total"]) == D("2000")
    assert q["sales_order"] is None and q["is_expired"] is False
    assert _create(client, ctx, c, [_ln(p)], quote_date="2026-12-05")["number"] == (
        "QT/26-27/00002"
    )
    # snapshot is frozen: changing the customer later does not alter the quote
    c.company_name = "Renamed"
    db.commit()
    assert (
        client.get(f"{URL}/{q['id']}", headers=ctx.hdr).json()["customer_snapshot"][
            "name"
        ]
        == "Beta Traders"
    )


def test_inter_state_uses_igst(client, db, ctx):
    c = _customer(db, "Delhi Co", pos="07")
    p = _product(db, rate="18")
    q = _create(client, ctx, c, [_ln(p)])
    ln = q["lines"][0]
    assert D(ln["igst"]) == D("360") and D(ln["cgst"]) == 0


def test_create_requires_company_profile(client, db, ctx):
    ctx.prof.legal_name = None
    db.commit()
    c, p = _customer(db), _product(db)
    r = client.post(URL, headers=ctx.hdr, json=_body(c, [_ln(p)]))
    assert r.status_code == 422
    assert r.json()["detail"] == (
        "Set up the company profile first (legal name, GSTIN/state)"
    )
    assert (
        db.scalar(
            select(DocumentSequence).where(DocumentSequence.doc_type == "quotation")
        )
        is None
    )


def test_no_place_of_supply_422_and_validation(client, db, ctx):
    c = _customer(db, "Nowhere", pos=None)
    p = _product(db)
    r = client.post(URL, headers=ctx.hdr, json=_body(c, [_ln(p)]))
    assert r.status_code == 422
    assert r.json()["detail"] == "Set the customer's place of supply"
    c2 = _customer(db, "Ok")
    for bad in (
        _body(c2, []),
        _body(c2, [_ln(p, qty="0")]),
        _body(c2, [_ln(p, price="-1")]),
        _body(c2, [_ln(p, disc="101")]),
        _body(c2, [_ln(p)], valid_until="2020-01-01", quote_date="2026-01-01"),
    ):
        assert client.post(URL, headers=ctx.hdr, json=bad).status_code == 422
    unknown = _body(c2, [{**_ln(p), "product_id": str(uuid.uuid4())}])
    assert client.post(URL, headers=ctx.hdr, json=unknown).status_code == 422
    nocust = {**_body(c2, [_ln(p)]), "customer_id": str(uuid.uuid4())}
    assert client.post(URL, headers=ctx.hdr, json=nocust).status_code == 422


def test_valid_until_defaults_from_profile_days(client, db, ctx):
    ctx.prof.quotation_validity_days = 10
    db.commit()
    c, p = _customer(db), _product(db)
    q = _create(client, ctx, c, [_ln(p)], quote_date="2026-12-05")
    assert q["valid_until"] == "2026-12-15"
    q2 = _create(client, ctx, c, [_ln(p)])
    assert q2["quote_date"] == today_ist().isoformat()
    assert q2["valid_until"] == (today_ist() + timedelta(days=10)).isoformat()
    q3 = _create(client, ctx, c, [_ln(p)], valid_until="2027-01-31")
    assert q3["valid_until"] == "2027-01-31"


def test_rate_from_hsn_on_date_and_frozen_on_edit(client, db, ctx):
    c = _customer(db)
    h = _hsn(db, rate="18")
    p1 = _product(db, "P1", hsn=h)
    p2 = _product(db, "P2", hsn=h)
    q = _create(client, ctx, c, [_ln(p1), _ln(p2)], quote_date="2026-12-05")
    assert [D(x["gst_rate"]) for x in q["lines"]] == [D("18"), D("18")]
    # HSN master changes to 28% from 2026-12-01 (newer rate row)
    db.add(
        HsnRate(hsn_code_id=h.id, gst_rate=D("28"), effective_from=date(2026, 12, 1))
    )
    db.execute(
        HsnRate.__table__.update()
        .where(HsnRate.gst_rate == D("18"), HsnRate.hsn_code_id == h.id)
        .values(effective_to=date(2026, 11, 30))
    )
    db.commit()
    # re-save, line 1 untouched, line 2 changed to a new product with same HSN
    p3 = _product(db, "P3", hsn=h)
    r = _put(client, ctx, q["id"], c, [_ln(p1), _ln(p3)], quote_date="2026-12-05")
    assert r.status_code == 200, r.text
    rates = {x["description"]: D(x["gst_rate"]) for x in r.json()["lines"]}
    assert rates == {"P1": D("18"), "P3": D("28")}
    # an older document date resolves the old rate
    q_old = _create(client, ctx, c, [_ln(p3)], quote_date="2026-11-15")
    assert D(q_old["lines"][0]["gst_rate"]) == D("18")


def test_rate_falls_back_to_product_rate_and_no_hsn_warning(client, db, ctx):
    c = _customer(db)
    p = _product(db, "Loose cable", rate="12")
    q = _create(client, ctx, c, [_ln(p)])
    assert D(q["lines"][0]["gst_rate"]) == D("12") and q["lines"][0]["hsn_code"] is None
    assert q["warnings"] == [
        {"code": "no_hsn", "line_no": 1, "message": "No HSN on Loose cable"}
    ]
    got = client.get(f"{URL}/{q['id']}", headers=ctx.hdr).json()
    assert got["warnings"] == q["warnings"]


def test_no_hsn_warning(client, db, ctx):
    c = _customer(db)
    with_hsn = _product(db, "Has", hsn=_hsn(db))
    without = _product(db, "Hasnt")
    q = _create(client, ctx, c, [_ln(with_hsn), _ln(without)])
    assert [w["line_no"] for w in q["warnings"]] == [2]
    assert q["warnings"][0]["message"] == "No HSN on Hasnt"


def test_include_gst_false_keeps_tax_but_not_in_grand(client, db, ctx):
    c, p = _customer(db), _product(db, rate="18")
    q = _create(client, ctx, c, [_ln(p, qty="1", price="1000.40")], include_gst=False)
    assert q["include_gst"] is False
    assert D(q["cgst_total"]) == D("90.04")
    assert D(q["grand_total"]) == D("1000") and D(q["round_off"]) == D("-0.40")
    r = _put(client, ctx, q["id"], c, [_ln(p, qty="1", price="1000.40")])
    assert r.json()["include_gst"] is True
    assert D(r.json()["grand_total"]) == D("1180")


def test_transitions_and_readonly_409(client, db, ctx):
    c, p = _customer(db), _product(db)
    q = _create(client, ctx, c, [_ln(p)])
    qid = q["id"]
    assert _act(client, ctx, qid, "accept").status_code == 409  # draft not accepted
    r = _act(client, ctx, qid, "send")
    assert r.status_code == 200 and r.json()["status"] == "sent"
    assert _act(client, ctx, qid, "send").status_code == 409
    # editing a sent quote keeps it sent
    r = _put(client, ctx, qid, c, [_ln(p, qty="3")])
    assert r.status_code == 200 and r.json()["status"] == "sent"
    assert _act(client, ctx, qid, "accept").json()["status"] == "accepted"
    r = _put(client, ctx, qid, c, [_ln(p)])
    assert r.status_code == 409
    assert r.json()["detail"] == "Quotation is accepted and can't be edited"
    assert _act(client, ctx, qid, "reject").status_code == 409
    assert _act(client, ctx, qid, "cancel").json()["status"] == "cancelled"
    assert _act(client, ctx, qid, "cancel").status_code == 409
    assert _put(client, ctx, qid, c, [_ln(p)]).status_code == 409
    # reject only from sent; draft -> cancel allowed
    q2 = _create(client, ctx, c, [_ln(p)])
    assert _act(client, ctx, q2["id"], "reject").status_code == 409
    _act(client, ctx, q2["id"], "send")
    assert _act(client, ctx, q2["id"], "reject").json()["status"] == "rejected"
    # converted is read-only
    row = db.get(Quotation, uuid.UUID(q2["id"]))
    row.status = "converted"
    db.commit()
    assert _act(client, ctx, q2["id"], "cancel").status_code == 409
    assert client.get(f"{URL}/{uuid.uuid4()}", headers=ctx.hdr).status_code == 404
    assert _act(client, ctx, str(uuid.uuid4()), "send").status_code == 404


def _expire(db, qid):
    row = db.get(Quotation, uuid.UUID(qid))
    row.valid_until = today_ist() - timedelta(days=1)
    row.quote_date = today_ist() - timedelta(days=20)
    db.commit()
    return row


def test_expired_computed_blocks_send_accept(client, db, ctx):
    c, p = _customer(db), _product(db)
    q = _create(client, ctx, c, [_ln(p)])
    row = _expire(db, q["id"])
    exp = row.valid_until.strftime("%d-%m-%Y")
    got = client.get(f"{URL}/{q['id']}", headers=ctx.hdr).json()
    assert got["is_expired"] is True and got["status"] == "draft"
    r = _act(client, ctx, q["id"], "send")
    assert r.status_code == 422
    assert r.json()["detail"] == (
        f"Quotation expired on {exp}; extend Valid until first"
    )
    row.status = "sent"
    db.commit()
    assert _act(client, ctx, q["id"], "accept").status_code == 422
    # reject and cancel are still allowed when expired
    assert _act(client, ctx, q["id"], "reject").json()["status"] == "rejected"
    # accepted quotes do not expire
    q2 = _create(client, ctx, c, [_ln(p)])
    r2 = _expire(db, q2["id"])
    r2.status = "accepted"
    db.commit()
    assert (
        client.get(f"{URL}/{q2['id']}", headers=ctx.hdr).json()["is_expired"] is False
    )


def test_extend_valid_until_unexpires(client, db, ctx):
    c, p = _customer(db), _product(db)
    q = _create(client, ctx, c, [_ln(p)])
    row = _expire(db, q["id"])
    new_valid = (today_ist() + timedelta(days=5)).isoformat()
    r = _put(
        client,
        ctx,
        q["id"],
        c,
        [_ln(p)],
        quote_date=row.quote_date.isoformat(),
        valid_until=new_valid,
    )
    assert r.status_code == 200, r.text
    assert r.json()["is_expired"] is False and r.json()["valid_until"] == new_valid
    assert _act(client, ctx, q["id"], "send").json()["status"] == "sent"


def test_duplicate_copies_as_is_new_number_draft(client, db, ctx):
    c = _customer(db)
    h = _hsn(db, rate="18")
    p = _product(db, hsn=h, price="1000")
    q = _create(
        client,
        ctx,
        c,
        [_ln(p, price="777", disc="5", description="Custom")],
        quote_date="2026-12-01",
        include_gst=False,
        notes="n",
        terms="T",
    )
    _act(client, ctx, q["id"], "send")
    # master price and HSN rate change; duplicate must not refresh
    p.selling_price = D("5000")
    db.execute(HsnRate.__table__.update().values(gst_rate=D("28")))
    db.commit()
    r = client.post(f"{URL}/{q['id']}/duplicate", headers=ctx.hdr)
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["id"] != q["id"] and d["number"] == "QT/26-27/00002"
    assert d["status"] == "draft" and d["quote_date"] == today_ist().isoformat()
    assert d["include_gst"] is False and d["notes"] == "n" and d["terms"] == "T"
    ln, src = d["lines"][0], q["lines"][0]
    assert ln["description"] == "Custom"
    assert D(ln["unit_price"]) == D("777") and D(ln["discount_pct"]) == D("5")
    # rates are re-resolved on the new document date; prices stay as-is
    assert D(ln["gst_rate"]) == D("28") and D(ln["taxable_value"]) == D(
        src["taxable_value"]
    )
    assert ln["id"] != src["id"]
    assert client.get(f"{URL}/{q['id']}", headers=ctx.hdr).json()["status"] == "sent"


def test_preview_no_number_consumed(client, db, ctx):
    c, p = _customer(db), _product(db, rate="18")
    r = client.post(f"{URL}/preview", headers=ctx.hdr, json=_body(c, [_ln(p)]))
    assert r.status_code == 200, r.text
    d = r.json()
    assert D(d["grand_total"]) == D("2360") and d["lines"][0]["line_no"] == 1
    assert "number" not in d and "id" not in d
    assert D(d["lines"][0]["cost"] or 0) == 0
    assert db.scalar(select(Quotation).limit(1)) is None
    assert (
        db.scalar(
            select(DocumentSequence).where(DocumentSequence.doc_type == "quotation")
        )
        is None
    )
    q = _create(client, ctx, c, [_ln(p)])
    assert q["number"].endswith("/00001")
    bad = client.post(f"{URL}/preview", headers=ctx.hdr, json=_body(c, []))
    assert bad.status_code == 422


def test_cost_margin_on_detail(client, db, ctx):
    c, p = _customer(db), _product(db, rate="18")
    p0 = _product(db, "Free")
    receive_stock(
        db,
        actor=None,
        product=p,
        warehouse=main_warehouse(db),
        qty=D("10"),
        unit_cost=D("600"),
        vendor_id=None,
        purchase_invoice_id=None,
    )
    db.commit()
    q = _create(
        client,
        ctx,
        c,
        [
            _ln(p, qty="1", price="1000", disc="20"),
            _ln(p0, price="0"),
            _ln(p0, price="50"),
        ],
    )
    got = client.get(f"{URL}/{q['id']}", headers=ctx.hdr).json()
    a, free, nocost = got["lines"]
    assert D(a["cost"]) == D("600")
    # net 800, cost 600 -> 25.00 %
    assert D(a["margin_pct"]) == D("25.00")
    assert free["margin_pct"] is None
    assert D(nocost["cost"] or 0) == 0
    bal = db.scalar(select(StockBalance).where(StockBalance.product_id == p.id))
    assert bal.avg_cost == D("600")


def test_serialized_whole_qty_422(client, db, ctx):
    c = _customer(db)
    p = _product(db, "Laptop", tracking_type="serialized")
    r = client.post(URL, headers=ctx.hdr, json=_body(c, [_ln(p, qty="1.5")]))
    assert r.status_code == 422
    assert "Quantity of Laptop must be a whole number" in r.text
    assert (
        client.post(URL, headers=ctx.hdr, json=_body(c, [_ln(p, qty="2")])).status_code
        == 201
    )
    q = _create(client, ctx, c, [_ln(p, qty="2")])
    assert _put(client, ctx, q["id"], c, [_ln(p, qty="2.5")]).status_code == 422
    r = client.post(
        f"{URL}/preview", headers=ctx.hdr, json=_body(c, [_ln(p, qty="0.5")])
    )
    assert r.status_code == 422


def test_permissions_matrix(client, db, ctx):
    c, p = _customer(db), _product(db)
    q = _create(client, ctx, c, [_ln(p)])
    _make(db, "emp@x.com", ["Employee"])
    _make(db, "se@x.com", ["Sales Executive"])
    emp, se = _hdr(client, "emp@x.com"), _hdr(client, "se@x.com")
    assert client.get(URL, headers=emp).status_code == 403
    assert client.get(f"{URL}/{q['id']}", headers=emp).status_code == 403
    assert client.post(URL, headers=emp, json=_body(c, [_ln(p)])).status_code == 403
    assert (
        client.post(f"{URL}/preview", headers=emp, json=_body(c, [_ln(p)])).status_code
        == 403
    )
    assert (
        client.put(f"{URL}/{q['id']}", headers=emp, json=_body(c, [_ln(p)])).status_code
        == 403
    )
    for a in ("send", "accept", "reject", "cancel", "duplicate"):
        assert client.post(f"{URL}/{q['id']}/{a}", headers=emp).status_code == 403
    assert client.get(URL, headers=se).status_code == 200
    r = client.post(URL, headers=se, json=_body(c, [_ln(p)]))
    assert r.status_code == 201
    sid = r.json()["id"]
    assert (
        client.put(
            f"{URL}/{sid}", headers=se, json=_body(c, [_ln(p, qty="5")])
        ).status_code
        == 200
    )
    assert client.post(f"{URL}/{sid}/send", headers=se).status_code == 200
    assert client.post(f"{URL}/{sid}/duplicate", headers=se).status_code == 201
    assert (
        client.post(f"{URL}/preview", headers=se, json=_body(c, [_ln(p)])).status_code
        == 200
    )
    assert client.get(URL).status_code == 401


def test_list_filters_incl_expired(client, db, ctx):
    c1 = _customer(db, "Alpha Corp")
    c2 = _customer(db, "Gamma Ltd")
    p = _product(db)
    a = _create(client, ctx, c1, [_ln(p)], quote_date="2026-12-01")
    b = _create(client, ctx, c2, [_ln(p)], quote_date="2026-12-10")
    e = _create(client, ctx, c1, [_ln(p)], quote_date="2026-12-05")
    _expire(db, e["id"])
    _act(client, ctx, b["id"], "send")

    def ids(**params):
        r = client.get(URL, headers=ctx.hdr, params=params)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["total"] == len(d["items"]) or params.get("limit")
        return {i["id"] for i in d["items"]}

    assert ids() == {a["id"], b["id"], e["id"]}
    assert ids(status="expired") == {e["id"]}
    assert ids(status="sent") == {b["id"]}
    assert ids(status="draft") == {a["id"], e["id"]}
    assert ids(customer_id=str(c2.id)) == {b["id"]}
    assert ids(q="alpha") == {a["id"], e["id"]}
    assert ids(q=a["number"][-5:]) == {a["id"]}
    assert ids(q="%") == set()
    assert ids(date_from="2026-12-05") == {b["id"]}
    r = client.get(URL, headers=ctx.hdr, params={"limit": 1, "offset": 0}).json()
    assert r["total"] == 3 and len(r["items"]) == 1
    row = next(
        i
        for i in client.get(URL, headers=ctx.hdr).json()["items"]
        if i["id"] == b["id"]
    )
    assert set(row) >= {
        "number",
        "quote_date",
        "valid_until",
        "customer_name",
        "status",
        "is_expired",
        "grand_total",
    }
    assert row["customer_name"] == "Gamma Ltd" and D(row["grand_total"]) > 0
    assert (
        client.get(URL, headers=ctx.hdr, params={"status": "bogus"}).status_code == 422
    )


def test_audit_rows(client, db, ctx):
    c, p = _customer(db), _product(db)
    q = _create(client, ctx, c, [_ln(p)])
    _put(client, ctx, q["id"], c, [_ln(p, qty="4")])
    for a in ("send", "accept"):
        _act(client, ctx, q["id"], a)
    d = client.post(f"{URL}/{q['id']}/duplicate", headers=ctx.hdr).json()
    _act(client, ctx, d["id"], "cancel")
    q3 = _create(client, ctx, c, [_ln(p)])
    _act(client, ctx, q3["id"], "send")
    _act(client, ctx, q3["id"], "reject")
    actions = [
        (r.action, str(r.entity_id))
        for r in db.scalars(
            select(AuditLog)
            .where(AuditLog.entity_type == "quotation")
            .order_by(AuditLog.created_at)
        )
    ]
    names = [a for a, _ in actions]
    for expected in (
        "quotation.created",
        "quotation.updated",
        "quotation.sent",
        "quotation.accepted",
        "quotation.duplicated",
        "quotation.cancelled",
        "quotation.rejected",
    ):
        assert expected in names, names
    upd = db.scalar(select(AuditLog).where(AuditLog.action == "quotation.updated"))
    assert upd.before is not None and upd.after is not None
    assert upd.before["grand_total"] != upd.after["grand_total"]
    dup = db.scalar(select(AuditLog).where(AuditLog.action == "quotation.duplicated"))
    assert str(dup.entity_id) == d["id"] and dup.after["source_id"] == q["id"]


def _bump_hsn_rate(db, h, new="28"):
    db.execute(
        HsnRate.__table__.update()
        .where(HsnRate.hsn_code_id == h.id)
        .values(gst_rate=D(new))
    )
    db.commit()


def test_preview_with_quotation_id_matches_put(client, db, ctx):
    c = _customer(db)
    h = _hsn(db, rate="18")
    p = _product(db, hsn=h)
    q = _create(client, ctx, c, [_ln(p)])
    _bump_hsn_rate(db, h)
    body = _body(c, [_ln(p, qty="3")])
    fresh = client.post(f"{URL}/preview", headers=ctx.hdr, json=body).json()
    assert D(fresh["lines"][0]["gst_rate"]) == D("28")
    prev = client.post(
        f"{URL}/preview", headers=ctx.hdr, json={**body, "quotation_id": q["id"]}
    )
    assert prev.status_code == 200, prev.text
    saved = client.put(f"{URL}/{q['id']}", headers=ctx.hdr, json=body).json()
    assert D(prev.json()["grand_total"]) == D(saved["grand_total"])
    assert D(prev.json()["lines"][0]["gst_rate"]) == D("18")
    missing = {**body, "quotation_id": str(uuid.uuid4())}
    assert (
        client.post(f"{URL}/preview", headers=ctx.hdr, json=missing).status_code == 404
    )


def test_no_hsn_warning_uses_stored_line(client, db, ctx):
    c = _customer(db)
    p = _product(db, "Later", rate="12")
    q = _create(client, ctx, c, [_ln(p)])
    assert len(q["warnings"]) == 1
    p.hsn_code_id = _hsn(db).id  # product gains an HSN after the line was stored
    db.commit()
    got = client.get(f"{URL}/{q['id']}", headers=ctx.hdr).json()
    assert len(got["warnings"]) == 1  # stored line still has no HSN


def test_put_keeps_line_ids_for_matched_lines(client, db, ctx):
    c = _customer(db)
    a, b, n = _product(db, "A"), _product(db, "B"), _product(db, "N")
    q = _create(client, ctx, c, [_ln(a), _ln(b)])
    ida, idb = (x["id"] for x in q["lines"])
    r = _put(client, ctx, q["id"], c, [_ln(b, qty="5", price="900"), _ln(a, qty="7")])
    assert r.status_code == 200, r.text
    lines = r.json()["lines"]
    assert [x["id"] for x in lines] == [idb, ida]
    assert [x["line_no"] for x in lines] == [1, 2]
    assert D(lines[0]["qty"]) == 5 and D(lines[0]["unit_price"]) == 900
    r = _put(client, ctx, q["id"], c, [_ln(a), _ln(n)])
    lines = r.json()["lines"]
    assert lines[0]["id"] == ida and lines[1]["id"] not in (ida, idb)
    assert len(lines) == 2


def test_put_omitted_notes_keeps_value(client, db, ctx):
    c, p = _customer(db), _product(db)
    q = _create(client, ctx, c, [_ln(p)], notes="keep me")
    assert _put(client, ctx, q["id"], c, [_ln(p)]).json()["notes"] == "keep me"
    assert _put(client, ctx, q["id"], c, [_ln(p)], notes="").json()["notes"] is None


def test_create_terms_omitted_default_null_or_blank_clears(client, db, ctx):
    c, p = _customer(db), _product(db)
    assert _create(client, ctx, c, [_ln(p)])["terms"] == "Payment within 15 days"
    assert _create(client, ctx, c, [_ln(p)], terms=None)["terms"] is None
    assert _create(client, ctx, c, [_ln(p)], terms="  ")["terms"] is None
    prev = client.post(
        f"{URL}/preview", headers=ctx.hdr, json=_body(c, [_ln(p)], terms=None)
    )
    assert prev.json()["terms"] is None


def test_put_null_clears_notes_and_terms(client, db, ctx):
    c, p = _customer(db), _product(db)
    q = _create(client, ctx, c, [_ln(p)], notes="keep me")
    r = _put(client, ctx, q["id"], c, [_ln(p)], notes=None, terms=None).json()
    assert r["notes"] is None and r["terms"] is None
    got = client.get(f"{URL}/{q['id']}", headers=ctx.hdr).json()
    assert got["notes"] is None and got["terms"] is None
    r = _put(client, ctx, q["id"], c, [_ln(p)], notes="n", terms="t").json()
    r = _put(client, ctx, q["id"], c, [_ln(p)]).json()  # omitted keeps
    assert r["notes"] == "n" and r["terms"] == "t"
    prev = client.post(
        f"{URL}/preview",
        headers=ctx.hdr,
        json={**_body(c, [_ln(p)], notes=None), "quotation_id": q["id"]},
    ).json()
    assert prev["notes"] is None and prev["terms"] == "t"


def test_line_id_reorder_keeps_each_lines_rate(client, db, ctx):
    c = _customer(db)
    h = _hsn(db, rate="18")
    p = _product(db, hsn=h)
    q = _create(client, ctx, c, [_ln(p)])
    first = q["lines"][0]["id"]
    _bump_hsn_rate(db, h)
    r = _put(client, ctx, q["id"], c, [_ln(p, id=first), _ln(p, qty="5")])
    assert r.status_code == 200, r.text
    lines = r.json()["lines"]
    assert [D(x["gst_rate"]) for x in lines] == [D("18"), D("28")]
    second = lines[1]["id"]
    r = _put(client, ctx, q["id"], c, [_ln(p, qty="5", id=second), _ln(p, id=first)])
    lines = r.json()["lines"]
    assert [x["id"] for x in lines] == [second, first]
    assert [D(x["gst_rate"]) for x in lines] == [D("28"), D("18")]


def test_line_id_from_other_document_422(client, db, ctx):
    c, p = _customer(db), _product(db)
    a = _create(client, ctx, c, [_ln(p)])
    b = _create(client, ctx, c, [_ln(p)])
    r = _put(client, ctx, a["id"], c, [_ln(p, id=b["lines"][0]["id"])])
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"] == "Line not found on this document"
    assert r.json()["detail"][0]["loc"] == ["body", "lines", 0, "id"]
    # a new quote can't claim stored lines either
    r = client.post(
        URL, headers=ctx.hdr, json=_body(c, [_ln(p, id=a["lines"][0]["id"])])
    )
    assert r.status_code == 422


def test_preview_with_quotation_id_pins_stored_states(client, db, ctx):
    c, p = _customer(db), _product(db, rate="18")
    q = _create(client, ctx, c, [_ln(p)], include_gst=False)
    for a in ("send", "accept"):
        assert _act(client, ctx, q["id"], a).status_code == 200
    c.place_of_supply = "07"  # customer moved after the quote
    db.commit()
    prev = client.post(
        f"{URL}/preview",
        headers=ctx.hdr,
        json={**_body(c, [_ln(p)], include_gst=True), "quotation_id": q["id"]},
    ).json()
    assert prev["place_of_supply"] == "27" and prev["seller_state_code"] == "27"
    conv = client.post(f"{URL}/{q['id']}/convert", headers=ctx.hdr)
    assert conv.status_code in (200, 201), conv.text
    assert D(prev["grand_total"]) == D(conv.json()["grand_total"])
    assert D(prev["cgst_total"]) == D(conv.json()["cgst_total"])


def test_list_rows_carry_include_gst(client, db, ctx):
    c, p = _customer(db), _product(db, rate="18")
    _create(client, ctx, c, [_ln(p)], include_gst=False)
    _create(client, ctx, c, [_ln(p)])
    rows = client.get(URL, headers=ctx.hdr).json()["items"]
    by = {r["include_gst"]: r for r in rows}
    assert D(by[False]["grand_total"]) == D("2000")  # excl. GST
    assert D(by[True]["grand_total"]) == D("2360")


def test_preview_editable_quote_rereads_customer_like_put(client, db, ctx):
    c, p = _customer(db), _product(db, rate="18")
    q = _create(client, ctx, c, [_ln(p)])
    c.place_of_supply = "07"  # customer moved after the quote
    db.commit()
    body = _body(c, [_ln(p, id=q["lines"][0]["id"])])
    prev = client.post(
        f"{URL}/preview", headers=ctx.hdr, json={**body, "quotation_id": q["id"]}
    ).json()
    saved = _put(client, ctx, q["id"], c, body["lines"]).json()
    assert prev["place_of_supply"] == saved["place_of_supply"] == "07"
    assert D(prev["igst_total"]) == D(saved["igst_total"]) > 0
    assert D(prev["grand_total"]) == D(saved["grand_total"])


def test_margin_none_when_cost_not_positive():
    from app.sales.quotations import margin_pct

    assert margin_pct(D("100"), D("0"), D("0")) is None
    assert margin_pct(D("100"), D("0"), D("-5")) is None
    assert margin_pct(D("100"), D("0"), D("60")) == D("40.00")
