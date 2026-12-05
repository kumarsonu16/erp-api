"""Per-line GST % override on quotes and orders."""

from datetime import date
from decimal import Decimal

import pytest

from app.masters.models import HsnRate
from tests.helpers_sales import SO, assert_reservation_invariant, make_ctx, stock_in
from tests.test_quotations import URL as QT
from tests.test_quotations import (  # noqa: F401
    _body,
    _create,
    _customer,
    _hsn,
    _ln,
    _product,
    _put,
    seeded,
)

D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def _preview(client, ctx, c, lines, **kw):
    r = client.post(f"{QT}/preview", headers=ctx.hdr, json=_body(c, lines, **kw))
    assert r.status_code == 200, r.text
    return r.json()


def test_manual_rate_used_in_totals_intra_and_inter(client, db, ctx):
    p = _product(db, hsn=_hsn(db))
    intra = _create(client, ctx, _customer(db), [_ln(p, qty="1", gst_rate="12")])
    assert D(intra["cgst_total"]) == D("60.00") and D(intra["sgst_total"]) == D("60.00")
    ln = intra["lines"][0]
    assert ln["gst_rate"] == "12.00" and ln["gst_rate_manual"] is True
    inter = _create(
        client,
        ctx,
        _customer(db, "Far Away", pos="29"),
        [_ln(p, qty="1", gst_rate="12")],
    )
    assert D(inter["igst_total"]) == D("120.00")


def test_omitted_rate_uses_hsn_and_is_not_manual(client, db, ctx):
    p = _product(db, hsn=_hsn(db))
    q = _create(client, ctx, _customer(db), [_ln(p)])
    assert D(q["lines"][0]["gst_rate"]) == 18
    assert q["lines"][0]["gst_rate_manual"] is False


def test_null_on_manual_line_resets_to_hsn_rate_on_document_date(client, db, ctx):
    c = _customer(db)
    h = _hsn(db, rate="18")
    p = _product(db, hsn=h)
    db.add(
        HsnRate(hsn_code_id=h.id, gst_rate=D("28"), effective_from=date(2026, 12, 1))
    )
    db.execute(
        HsnRate.__table__.update()
        .where(HsnRate.gst_rate == D("18"), HsnRate.hsn_code_id == h.id)
        .values(effective_to=date(2026, 11, 30))
    )
    db.commit()
    q = _create(client, ctx, c, [_ln(p, gst_rate="12")], quote_date="2026-11-15")
    assert q["lines"][0]["gst_rate_manual"] is True
    lid = q["lines"][0]["id"]
    r = _put(
        client,
        ctx,
        q["id"],
        c,
        [_ln(p, id=lid, gst_rate=None)],
        quote_date="2026-11-15",
    )
    assert r.status_code == 200, r.text
    ln = r.json()["lines"][0]
    assert D(ln["gst_rate"]) == 18 and ln["gst_rate_manual"] is False


def test_manual_rate_kept_on_put_and_through_convert_even_without_gst(client, db, ctx):
    c = _customer(db)
    p = _product(db, hsn=_hsn(db))
    q = _create(client, ctx, c, [_ln(p, gst_rate="5")], include_gst=False)
    lid = q["lines"][0]["id"]
    r = _put(
        client,
        ctx,
        q["id"],
        c,
        [_ln(p, id=lid, qty="3", gst_rate="5")],
        include_gst=False,
    )
    assert D(r.json()["lines"][0]["gst_rate"]) == 5
    assert r.json()["lines"][0]["gst_rate_manual"] is True
    for a in ("send", "accept"):
        assert client.post(f"{QT}/{q['id']}/{a}", headers=ctx.hdr).status_code == 200
    r = client.post(f"{QT}/{q['id']}/convert", headers=ctx.hdr)
    assert r.status_code in (200, 201), r.text
    o = client.get(f"{SO}/{r.json()['id']}", headers=ctx.hdr).json()
    ln = o["lines"][0]
    assert D(ln["gst_rate"]) == 5 and ln["gst_rate_manual"] is True
    assert D(o["cgst_total"]) > 0


def test_duplicate_keeps_manual_rate(client, db, ctx):
    p = _product(db, hsn=_hsn(db))
    q = _create(client, ctx, _customer(db), [_ln(p, gst_rate="12"), _ln(p)])
    d = client.post(f"{QT}/{q['id']}/duplicate", headers=ctx.hdr)
    assert d.status_code == 201, d.text
    lines = d.json()["lines"]
    assert [(D(x["gst_rate"]), x["gst_rate_manual"]) for x in lines] == [
        (D(12), True),
        (D(18), False),
    ]


def test_rate_mismatch_warning(client, db, ctx):
    c = _customer(db)
    p = _product(db, hsn=_hsn(db))
    prev = _preview(client, ctx, c, [_ln(p, gst_rate="12")])
    assert [w for w in prev["warnings"] if w["code"] == "rate_mismatch"] == [
        {
            "code": "rate_mismatch",
            "line_no": 1,
            "message": "GST 12% differs from HSN 84713010 rate 18%",
        }
    ]
    saved = _create(client, ctx, c, [_ln(p, gst_rate="12.5")])
    assert saved["warnings"][0]["message"] == (
        "GST 12.5% differs from HSN 84713010 rate 18%"
    )
    loose = _product(db, "Loose", rate="18")
    prev = _preview(client, ctx, c, [_ln(loose, gst_rate="12")])
    msgs = [w["message"] for w in prev["warnings"] if w["code"] == "rate_mismatch"]
    assert msgs == ["GST 12% differs from product rate 18%"]
    prev = _preview(client, ctx, c, [_ln(p, gst_rate="18.00")])
    assert not [w for w in prev["warnings"] if w["code"] == "rate_mismatch"]


@pytest.mark.parametrize(
    ("rate", "ok"),
    [("-1", False), ("100.01", False), ("12.345", False), ("0", True), ("100", True)],
)
def test_gst_rate_bounds(client, db, ctx, rate, ok):
    p = _product(db, hsn=_hsn(db))
    r = client.post(
        f"{QT}/preview",
        headers=ctx.hdr,
        json=_body(_customer(db), [_ln(p, gst_rate=rate)]),
    )
    assert r.status_code == (200 if ok else 422), r.text


def test_manual_rate_edit_keeps_reservation(client, db, ctx):
    c = _customer(db)
    p = _product(db, hsn=_hsn(db))
    stock_in(db, p, "10")
    r = client.post(SO, headers=ctx.hdr, json=_body(c, [_ln(p, qty="1")]))
    assert r.status_code == 201, r.text
    o = r.json()
    assert client.post(f"{SO}/{o['id']}/confirm", headers=ctx.hdr).status_code == 200
    lid = client.get(f"{SO}/{o['id']}", headers=ctx.hdr).json()["lines"][0]["id"]
    r = client.put(
        f"{SO}/{o['id']}",
        headers=ctx.hdr,
        json=_body(c, [_ln(p, qty="1", id=lid, gst_rate="5")]),
    )
    assert r.status_code == 200, r.text
    ln = r.json()["lines"][0]
    assert D(ln["gst_rate"]) == 5 and ln["gst_rate_manual"] is True
    assert D(ln["reserved_qty"]) == 1
    assert_reservation_invariant(db)


def test_reset_takes_current_hsn_code_and_rate(client, db, ctx):
    c = _customer(db)
    old = _hsn(db, code="11111111", rate="18")
    new = _hsn(db, code="22222222", rate="28")
    p = _product(db, hsn=old)
    q = _create(client, ctx, c, [_ln(p, gst_rate="12")])
    lid = q["lines"][0]["id"]
    assert q["lines"][0]["hsn_code"] == "11111111"
    p.hsn_code_id = new.id
    db.commit()
    got = client.get(f"{QT}/{q['id']}", headers=ctx.hdr).json()
    assert [w["message"] for w in got["warnings"] if w["code"] == "rate_mismatch"] == [
        "GST 12% differs from HSN 22222222 rate 28%"
    ]
    r = _put(client, ctx, q["id"], c, [_ln(p, id=lid, gst_rate=None)])
    assert r.status_code == 200, r.text
    ln = r.json()["lines"][0]
    assert ln["hsn_code"] == "22222222" and D(ln["gst_rate"]) == 28
    assert ln["gst_rate_manual"] is False


def test_order_view_rate_mismatch_warning(client, db, ctx):
    p = _product(db, hsn=_hsn(db))
    r = client.post(
        SO, headers=ctx.hdr, json=_body(_customer(db), [_ln(p, gst_rate="12")])
    )
    assert r.status_code == 201, r.text
    o = client.get(f"{SO}/{r.json()['id']}", headers=ctx.hdr).json()
    assert [w["message"] for w in o["warnings"] if w["code"] == "rate_mismatch"] == [
        "GST 12% differs from HSN 84713010 rate 18%"
    ]
