"""Stock adjustments: draft CRUD, confirm/cancel rules, serials, journals,
backfill, permissions."""

import threading
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.accounting import posting
from app.accounting.models import JournalEntry
from app.auth.service import create_user
from app.common.time import today_ist
from app.inventory.models import Product, StockBalance, StockMovement
from app.inventory.service import main_warehouse
from app.numbering.models import DocumentSequence
from app.serials.models import SerialUnit
from app.stock_adjustments import service as svc
from app.stock_adjustments.models import StockAdjustment, StockAdjustmentLine
from tests.test_opening_stock import (
    _bal,
    _batch,
    _product,
    _receipt,
    _user_with,
)
from tests.test_opening_stock import (
    _draft as _os_draft,
)
from tests.test_opening_stock import (
    _line as _os_line,
)
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

SA = "/api/crm/stock-adjustments"
J = "/api/crm/journals"
D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    user = _make(db, "saadm@x.com", ["Admin"])
    return SimpleNamespace(user=user, hdr=_hdr(client, "saadm@x.com"))


def _ln(p, direction="out", qty="1", cost=None, **kw):
    body = {"product_id": str(p.id), "direction": direction, "qty": qty, **kw}
    if cost is not None:
        body["unit_cost"] = cost
    return body


def _draft(client, ctx, lines, reason="count_correction", **kw):
    r = client.post(SA, headers=ctx.hdr, json={"reason": reason, "lines": lines, **kw})
    assert r.status_code == 201, r.text
    return r.json()


def _confirm(client, ctx, aid, serials=None):
    body = {"serials": serials} if serials is not None else None
    return client.post(f"{SA}/{aid}/confirm", headers=ctx.hdr, json=body)


def _cancel(client, ctx, aid, reason="entered by mistake"):
    return client.post(f"{SA}/{aid}/cancel", headers=ctx.hdr, json={"reason": reason})


def _entries(db, aid):
    return db.scalars(
        select(JournalEntry)
        .where(
            JournalEntry.source_type == "stock_adjustment",
            JournalEntry.source_id == uuid.UUID(str(aid)),
        )
        .order_by(JournalEntry.reverses_id.is_not(None), JournalEntry.posted_at)
        .execution_options(populate_existing=True)
    ).all()


def _amounts(entry):
    return {
        (ln.account.code, "Dr" if ln.debit else "Cr"): (ln.debit or ln.credit)
        for ln in entry.lines
    }


def _movements(db, aid):
    return db.scalars(
        select(StockMovement)
        .where(StockMovement.stock_adjustment_id == uuid.UUID(str(aid)))
        .order_by(StockMovement.created_at, StockMovement.id)
        .execution_options(populate_existing=True)
    ).all()


def _set_reserved(db, p, reserved):
    b = _bal(db, p.id)
    b.reserved = D(reserved)
    db.commit()


def _serial_stock(client, ctx, db, serials, name="Phone"):
    """A serialized product with units in stock, via a confirmed opening entry."""
    p = _product(db, name, "serialized")
    d = _os_draft(
        client, ctx, [_os_line(p, str(len(serials)), "500")], entry_date="2026-10-01"
    )
    c = client.post(f"/api/crm/opening-stock/{d['id']}/confirm", headers=ctx.hdr).json()
    assert _batch(client, ctx, c["lines"][0]["id"], serials).status_code == 201
    units = db.scalars(
        select(SerialUnit)
        .where(SerialUnit.product_id == p.id)
        .order_by(SerialUnit.serial)
    ).all()
    return p, units


# --- draft CRUD ---------------------------------------------------------------------


def test_draft_crud_and_validation(client, ctx, db):
    a, b = _product(db, "A"), _product(db, "B")
    d = _draft(
        client,
        ctx,
        [_ln(a, "in", "2", "10.5", note=" x "), _ln(b, "out", "3")],
        reason="found",
        adj_date="2026-11-03",
        notes="shelf",
    )
    assert d["status"] == "draft" and d["number"] is None and d["reason"] == "found"
    assert d["adj_date"] == "2026-11-03" and d["notes"] == "shelf"
    assert [ln["line_no"] for ln in d["lines"]] == [1, 2]
    assert d["lines"][0]["note"] == "x" and d["lines"][0]["unit_cost"] == "10.5000"
    assert d["lines"][1]["unit_cost"] is None and d["lines"][1]["value"] is None
    assert d["lines"][0]["serials"] == [] and d["lines"][0]["serials_pending"] is None

    r = client.put(
        f"{SA}/{d['id']}",
        headers=ctx.hdr,
        json={"reason": "other", "lines": [_ln(b, "in", "1", "9")]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["reason"] == "other" and len(r.json()["lines"]) == 1

    bad = [
        ({"reason": "nope", "lines": []}, 422),
        ({"reason": "other", "lines": [_ln(a, "sideways")]}, 422),
        ({"reason": "other", "lines": [_ln(a, "in", "1")]}, 422),  # in needs cost
        ({"reason": "other", "lines": [_ln(a, "out", "1", "5")]}, 422),  # out no cost
        ({"reason": "other", "lines": [_ln(a, "in", "0", "5")]}, 422),
    ]
    for body, code in bad:
        assert client.post(SA, headers=ctx.hdr, json=body).status_code == code, body
    ser = _product(db, "Ser", "serialized")
    r = client.post(
        SA,
        headers=ctx.hdr,
        json={"reason": "other", "lines": [_ln(ser, "in", "1.5", "5")]},
    )
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "qty"
    ina = _product(db, "Gone", status="inactive")
    r = client.post(
        SA,
        headers=ctx.hdr,
        json={"reason": "other", "lines": [_ln(ina, "in", "1", "1")]},
    )
    assert r.status_code == 422

    assert _confirm(client, ctx, d["id"]).status_code == 200
    assert client.delete(f"{SA}/{d['id']}", headers=ctx.hdr).status_code == 409
    assert (
        client.put(
            f"{SA}/{d['id']}", headers=ctx.hdr, json={"reason": "other", "lines": []}
        ).status_code
        == 409
    )
    e = _draft(client, ctx, [_ln(a, "in", "1", "1")])
    assert client.delete(f"{SA}/{e['id']}", headers=ctx.hdr).status_code == 204
    assert client.get(f"{SA}/{e['id']}", headers=ctx.hdr).status_code == 404
    assert _confirm(client, ctx, _draft(client, ctx, [])["id"]).status_code == 422


def test_draft_warning_for_short_stock(client, ctx, db):
    p = _product(db)
    _receipt(db, p, 5, 10)
    d = _draft(client, ctx, [_ln(p, "out", "8")])
    assert [w["code"] for w in d["warnings"]] == ["insufficient_stock"]
    assert d["warnings"][0]["line_no"] == 1
    assert _draft(client, ctx, [_ln(p, "out", "2")])["warnings"] == []


def test_list_filters(client, ctx, db):
    p = _product(db)
    _receipt(db, p, 50, 10)
    a = _draft(
        client, ctx, [_ln(p, "out", "1")], reason="damaged", adj_date="2026-11-01"
    )
    b = _draft(
        client, ctx, [_ln(p, "in", "1", "1")], reason="found", adj_date="2026-11-10"
    )
    num = _confirm(client, ctx, a["id"]).json()["number"]
    assert _confirm(client, ctx, b["id"]).status_code == 200

    def ids(**q):
        r = client.get(SA, headers=ctx.hdr, params=q)
        assert r.status_code == 200, r.text
        return [i["id"] for i in r.json()["items"]], r.json()["total"]

    assert ids()[1] == 2
    assert ids(status="confirmed")[1] == 2 and ids(status="draft")[1] == 0
    assert ids(reason="found") == ([b["id"]], 1)
    assert ids(date_from="2026-11-05") == ([b["id"]], 1)
    assert ids(date_to="2026-11-05") == ([a["id"]], 1)
    assert ids(q=num.lower()) == ([a["id"]], 1)
    assert ids(limit=1, offset=1)[1] == 2
    row = client.get(SA, headers=ctx.hdr, params={"reason": "damaged"}).json()["items"][
        0
    ]
    assert row["value_out"] == "10.00" and row["value_in"] == "0.00"
    assert row["line_count"] == 1


# --- confirm ------------------------------------------------------------------------


def test_confirm_out_and_in(client, ctx, db):
    a, b = _product(db, "A"), _product(db, "B")
    _receipt(db, a, 10, 100)
    d = _draft(
        client,
        ctx,
        [_ln(a, "out", "3"), _ln(b, "in", "4", "50")],
        adj_date="2026-11-03",
    )
    r = _confirm(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["status"] == "confirmed" and c["number"].startswith("SA/26-27/")
    assert (
        c["lines"][0]["unit_cost"] == "100.0000" and c["lines"][0]["value"] == "300.00"
    )
    assert c["lines"][1]["value"] == "200.00"
    assert (c["value_in"], c["value_out"]) == ("200.00", "300.00")
    ba, bb = _bal(db, a.id), _bal(db, b.id)
    assert (ba.on_hand, ba.avg_cost) == (D(7), D(100))
    assert (bb.on_hand, bb.avg_cost) == (D(4), D(50))
    mv = _movements(db, d["id"])
    assert sorted((m.type, m.qty, m.unit_cost) for m in mv) == [
        ("manual_adjustment", D(-3), D(100)),
        ("manual_adjustment", D(4), D(50)),
    ]
    (e,) = _entries(db, d["id"])
    assert e.entry_date == date(2026, 11, 3)
    assert _amounts(e) == {("5200", "Dr"): D(100), ("1200", "Cr"): D(100)}
    # confirming again
    assert _confirm(client, ctx, d["id"]).status_code == 409
    # net in -> Dr inventory
    d2 = _draft(client, ctx, [_ln(b, "in", "2", "10"), _ln(a, "out", "1")])
    assert _confirm(client, ctx, d2["id"]).status_code == 200
    (e2,) = _entries(db, d2["id"])
    assert _amounts(e2) == {("5200", "Dr"): D(80), ("1200", "Cr"): D(80)}


def test_out_costs_at_current_average(client, ctx, db):
    a = _product(db, "Avg")
    _receipt(db, a, 10, 100)
    _receipt(db, a, 10, 200)  # avg 150
    d = _draft(client, ctx, [_ln(a, "out", "4")])
    c = _confirm(client, ctx, d["id"]).json()
    assert (
        c["lines"][0]["unit_cost"] == "150.0000" and c["lines"][0]["value"] == "600.00"
    )
    assert _bal(db, a.id).avg_cost == D(150)


def test_reserved_stock_refused(client, ctx, db):
    p = _product(db, "Res")
    _receipt(db, p, 10, 100)
    _set_reserved(db, p, 8)
    d = _draft(client, ctx, [_ln(p, "out", "3")])
    r = _confirm(client, ctx, d["id"])
    assert r.status_code == 409
    assert "Res" in r.json()["detail"] and "2" in r.json()["detail"]
    assert "reserved" in r.json()["detail"]
    g = client.get(f"{SA}/{d['id']}", headers=ctx.hdr).json()
    assert g["status"] == "draft" and g["number"] is None
    assert _bal(db, p.id).on_hand == D(10) and not _movements(db, d["id"])
    ok = _draft(client, ctx, [_ln(p, "out", "2")])
    assert _confirm(client, ctx, ok["id"]).status_code == 200
    # more than on hand at all
    q = _product(db, "Few")
    _receipt(db, q, 1, 5)
    big = _draft(client, ctx, [_ln(q, "out", "2")])
    r = _confirm(client, ctx, big["id"])
    assert r.status_code == 409 and "Few" in r.json()["detail"]
    nobal = _draft(client, ctx, [_ln(_product(db, "None"), "out", "1")])
    assert _confirm(client, ctx, nobal["id"]).status_code == 409


# --- cancel -------------------------------------------------------------------------


def test_cancel_rules(client, ctx, db):
    a = _product(db, "A")
    _receipt(db, a, 10, 100)
    # out line: restores qty at the cost it left at
    out = _draft(client, ctx, [_ln(a, "out", "4")])
    assert _confirm(client, ctx, out["id"]).status_code == 200
    _receipt(db, a, 10, 160)  # avg moves to 137.5 on 16
    r = _cancel(client, ctx, out["id"], "typo")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled" and r.json()["cancel_reason"] == "typo"
    ba = _bal(db, a.id)
    assert ba.on_hand == D(20) and ba.avg_cost == D(130)
    back = [m for m in _movements(db, out["id"]) if m.qty > 0]
    assert [(m.qty, m.unit_cost, m.type) for m in back] == [
        (D(4), D(100), "manual_adjustment")
    ]
    orig, rev = _entries(db, out["id"])
    assert orig.reversed_by_id == rev.id and rev.entry_date == today_ist()
    assert _amounts(rev) == {("1200", "Dr"): D(400), ("5200", "Cr"): D(400)}
    # cancel twice / a draft
    assert _cancel(client, ctx, out["id"]).status_code == 409
    dr = _draft(client, ctx, [_ln(a, "out", "1")])
    assert _cancel(client, ctx, dr["id"]).status_code == 409
    assert _cancel(client, ctx, str(uuid.uuid4())).status_code == 404

    # in line, then the stock leaves: refused, nothing changes
    b = _product(db, "B")
    inn = _draft(client, ctx, [_ln(b, "in", "5", "20")])
    assert _confirm(client, ctx, inn["id"]).status_code == 200
    sell = _draft(client, ctx, [_ln(b, "out", "3")])
    assert _confirm(client, ctx, sell["id"]).status_code == 200
    r = _cancel(client, ctx, inn["id"])
    assert r.status_code == 409 and "B" in r.json()["detail"]
    assert (
        client.get(f"{SA}/{inn['id']}", headers=ctx.hdr).json()["status"] == "confirmed"
    )
    assert _bal(db, b.id).on_hand == D(2)
    assert len(_entries(db, inn["id"])) == 1
    # ... or when what is left is reserved
    assert _cancel(client, ctx, sell["id"]).status_code == 200
    _set_reserved(db, b, 3)
    assert _cancel(client, ctx, inn["id"]).status_code == 409
    _set_reserved(db, b, 0)
    assert _cancel(client, ctx, inn["id"]).status_code == 200
    bb = _bal(db, b.id)
    assert (bb.on_hand, bb.avg_cost) == (D(0), D(0))


def test_cancel_reason_required(client, ctx, db):
    p = _product(db, "Why")
    _receipt(db, p, 5, 10)
    d = _draft(client, ctx, [_ln(p, "out", "1")])
    assert _confirm(client, ctx, d["id"]).status_code == 200
    url = f"{SA}/{d['id']}/cancel"
    assert client.post(url, headers=ctx.hdr).status_code == 422
    assert client.post(url, headers=ctx.hdr, json={}).status_code == 422
    assert client.post(url, headers=ctx.hdr, json={"reason": None}).status_code == 422
    assert client.post(url, headers=ctx.hdr, json={"reason": "  "}).status_code == 422
    assert db.get(StockAdjustment, uuid.UUID(d["id"])).status == "confirmed"
    r = client.post(url, headers=ctx.hdr, json={"reason": " typo "})
    assert r.status_code == 200 and r.json()["cancel_reason"] == "typo"


def test_written_off_serials_are_not_held(client, ctx, db):
    from app.serials.service import serials_pending_by_product

    p, units = _serial_stock(client, ctx, db, ["W1", "W2", "W3"])
    _receipt(db, p, 1, 500)  # one more unit of stock, no serial yet
    assert serials_pending_by_product(db, [p.id])[p.id] == 1
    d = _draft(client, ctx, [_ln(p, "out", "1")], reason="damaged")
    lid = d["lines"][0]["id"]
    assert _confirm(client, ctx, d["id"], {lid: [str(units[0].id)]}).status_code == 200
    # on hand 3, three units still on the shelf's books -> 1 pending, and the
    # defective unit that left is not counted as held
    assert serials_pending_by_product(db, [p.id])[p.id] == 1

    uid = units[0].id
    r = client.patch(
        f"/api/crm/serials/{uid}", headers=ctx.hdr, json={"status": "in_stock"}
    )
    assert r.status_code == 409 and "stock adjustment" in r.json()["detail"]
    r = client.patch(f"/api/crm/serials/{uid}", headers=ctx.hdr, json={"notes": "x"})
    assert r.status_code == 409
    r = client.delete(f"/api/crm/serials/{uid}", headers=ctx.hdr)
    assert r.status_code == 409 and "stock adjustment" in r.json()["detail"]
    db.expire_all()
    assert db.get(SerialUnit, uid).status == "defective"


def test_cancel_refused_when_serial_status_changed(client, ctx, db):
    p, units = _serial_stock(client, ctx, db, ["C1", "C2"])
    d = _draft(client, ctx, [_ln(p, "out", "2")], reason="damaged")
    lid = d["lines"][0]["id"]
    ids = [str(u.id) for u in units]
    assert _confirm(client, ctx, d["id"], {lid: ids}).status_code == 200
    # something flips one unit behind the adjustment's back
    units[1].status = "sold"
    db.commit()
    r = _cancel(client, ctx, d["id"])
    assert r.status_code == 409 and "C2" in r.json()["detail"]
    db.expire_all()
    assert db.get(StockAdjustment, uuid.UUID(d["id"])).status == "confirmed"
    assert _bal(db, p.id).on_hand == D(0)
    assert db.get(SerialUnit, units[0].id).status == "defective"
    units[1].status = "in_stock"  # not the status the adjustment set either
    db.commit()
    assert _cancel(client, ctx, d["id"]).status_code == 409
    units[1].status = "defective"
    db.commit()
    assert _cancel(client, ctx, d["id"]).status_code == 200
    db.expire_all()
    assert all(db.get(SerialUnit, u.id).status == "in_stock" for u in units)


# --- serials ------------------------------------------------------------------------


def test_serial_out_rules(client, ctx, db):
    p, units = _serial_stock(client, ctx, db, ["S1", "S2", "S3"])
    _other, ounits = _serial_stock(client, ctx, db, ["O1"], name="Other")
    d = _draft(client, ctx, [_ln(p, "out", "2")], reason="count_correction")
    lid = d["lines"][0]["id"]
    ids = [str(u.id) for u in units]

    assert _confirm(client, ctx, d["id"]).status_code == 422
    assert _confirm(client, ctx, d["id"], {lid: ids[:1]}).status_code == 422
    assert _confirm(client, ctx, d["id"], {lid: [ids[0], ids[0]]}).status_code == 422
    r = _confirm(client, ctx, d["id"], {lid: [ids[0], str(ounits[0].id)]})
    assert r.status_code == 422  # another product's unit
    r = _confirm(client, ctx, d["id"], {lid: [ids[0], str(uuid.uuid4())]})
    assert r.status_code == 422
    r = _confirm(client, ctx, d["id"], {str(uuid.uuid4()): ids[:2]})
    assert r.status_code == 422
    units[1].status = "sold"
    db.commit()
    r = _confirm(client, ctx, d["id"], {lid: ids[:2]})  # a sold unit
    assert r.status_code == 422
    assert db.get(StockAdjustment, uuid.UUID(d["id"])).status == "draft"
    assert _bal(db, p.id).on_hand == D(3)
    units[1].status = "in_stock"
    db.commit()

    r = _confirm(client, ctx, d["id"], {lid: ids[:2]})
    assert r.status_code == 200, r.text
    got = {s["serial"]: s["status"] for s in r.json()["lines"][0]["serials"]}
    assert got == {"S1": "written_off", "S2": "written_off"}
    db.expire_all()
    assert [
        u.status
        for u in db.scalars(
            select(SerialUnit)
            .where(SerialUnit.product_id == p.id)
            .order_by(SerialUnit.serial)
        )
    ] == ["written_off", "written_off", "in_stock"]
    assert units[0].removed_by_adjustment_line_id == uuid.UUID(lid)

    # cancel puts them back
    assert _cancel(client, ctx, d["id"]).status_code == 200
    db.expire_all()
    assert all(
        u.status == "in_stock" and u.removed_by_adjustment_line_id is None
        for u in db.scalars(select(SerialUnit).where(SerialUnit.product_id == p.id))
    )
    assert _bal(db, p.id).on_hand == D(3)

    # damaged -> defective
    dm = _draft(client, ctx, [_ln(p, "out", "1")], reason="damaged")
    r = _confirm(client, ctx, dm["id"], {dm["lines"][0]["id"]: ids[2:]})
    assert r.status_code == 200, r.text
    assert r.json()["lines"][0]["serials"][0]["status"] == "defective"
    # serials on a quantity product / an in line are refused
    q = _product(db, "Qty")
    _receipt(db, q, 3, 1)
    dq = _draft(client, ctx, [_ln(q, "out", "1")])
    assert (
        _confirm(client, ctx, dq["id"], {dq["lines"][0]["id"]: ids[:1]}).status_code
        == 422
    )


def test_serial_in_after_confirm(client, ctx, db):
    p = _product(db, "Ser", "serialized")
    d = _draft(client, ctx, [_ln(p, "in", "2", "30")])
    lid = d["lines"][0]["id"]
    url = f"{SA}/{d['id']}/lines/{lid}/serials"
    body = {"units": [{"serial": "ab 1"}]}
    assert client.post(url, headers=ctx.hdr, json=body).status_code == 422  # draft
    c = _confirm(client, ctx, d["id"]).json()
    assert (c["lines"][0]["serials_entered"], c["lines"][0]["serials_pending"]) == (
        0,
        2,
    )
    r = client.post(url, headers=ctx.hdr, json=body)
    assert r.status_code == 201, r.text
    u = r.json()[0]
    assert u["serial"] == "AB1" and u["status"] == "in_stock"
    assert (
        u["source"]["type"] == "stock_adjustment"
        and u["source"]["number"] == c["number"]
    )
    g = client.get(f"{SA}/{d['id']}", headers=ctx.hdr).json()
    assert (g["lines"][0]["serials_entered"], g["lines"][0]["serials_pending"]) == (
        1,
        1,
    )
    assert [s["serial"] for s in g["lines"][0]["serials"]] == ["AB1"]
    assert (
        client.post(
            url, headers=ctx.hdr, json={"units": [{"serial": "ab1"}]}
        ).status_code
        == 409
    )
    over = {"units": [{"serial": "X1"}, {"serial": "X2"}]}
    assert client.post(url, headers=ctx.hdr, json=over).status_code == 422
    assert (
        client.post(
            f"{SA}/{d['id']}/lines/{uuid.uuid4()}/serials", headers=ctx.hdr, json=body
        ).status_code
        == 404
    )
    # the serials list sees the unit
    r = client.get(
        "/api/crm/serials", headers=ctx.hdr, params={"source_type": "stock_adjustment"}
    )
    assert r.json()["total"] == 1

    # an out line refuses serial entry
    out = _draft(client, ctx, [_ln(p, "out", "1")])
    unit = db.scalar(select(SerialUnit).where(SerialUnit.serial == "AB1"))
    assert (
        _confirm(
            client, ctx, out["id"], {out["lines"][0]["id"]: [str(unit.id)]}
        ).status_code
        == 200
    )
    ou = f"{SA}/{out['id']}/lines/{out['lines'][0]['id']}/serials"
    assert (
        client.post(ou, headers=ctx.hdr, json={"units": [{"serial": "Z"}]}).status_code
        == 422
    )
    # its unit is no longer in stock -> the in line cannot be cancelled
    r = _cancel(client, ctx, d["id"])
    assert r.status_code == 409 and "AB1" in r.json()["detail"]
    assert _cancel(client, ctx, out["id"]).status_code == 200
    # back in stock: cancel removes the entered serials
    assert _cancel(client, ctx, d["id"]).status_code == 200
    assert (
        db.scalar(
            select(func.count())
            .select_from(SerialUnit)
            .where(SerialUnit.product_id == p.id)
        )
        == 0
    )


# --- journals -----------------------------------------------------------------------


def test_zero_value_no_journal(client, ctx, db):
    p = _product(db, "Free")
    d = _draft(client, ctx, [_ln(p, "in", "3", "0")], reason="found")
    assert _confirm(client, ctx, d["id"]).status_code == 200
    assert _entries(db, d["id"]) == []
    assert _cancel(client, ctx, d["id"]).status_code == 200
    assert _entries(db, d["id"]) == []
    # in and out of equal value net to nothing
    q = _product(db, "Same")
    _receipt(db, q, 5, 10)
    n = _draft(client, ctx, [_ln(q, "in", "1", "10"), _ln(q, "out", "1")])
    assert _confirm(client, ctx, n["id"]).status_code == 200
    assert _entries(db, n["id"]) == []


def test_journals_label_and_filter(client, ctx, db):
    p = _product(db, "J")
    _receipt(db, p, 5, 10)
    d = _draft(client, ctx, [_ln(p, "out", "2")])
    num = _confirm(client, ctx, d["id"]).json()["number"]
    other = _draft(client, ctx, [_ln(p, "out", "1")])
    assert _confirm(client, ctx, other["id"]).status_code == 200
    assert _cancel(client, ctx, d["id"]).status_code == 200
    r = client.get(J, headers=ctx.hdr, params={"stock_adjustment_id": d["id"]})
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert len(items) == 2 and {i["source_type"] for i in items} == {"stock_adjustment"}
    assert {i["source_label"] for i in items} == {num} and num.startswith("SA/")
    assert {i["source_id"] for i in items} == {d["id"]}
    allr = client.get(J, headers=ctx.hdr, params={"source_type": "stock_adjustment"})
    assert allr.json()["total"] == 3


# --- backfill -----------------------------------------------------------------------


def test_backfill_stock_adjustment(client, ctx, db, monkeypatch):
    create_user(db, "root@x.com", "Root", "correct horse battery", is_superadmin=True)
    p = _product(db, "Bf")
    _receipt(db, p, 20, 10)
    with monkeypatch.context() as m:
        nothing = lambda *a, **k: None
        m.setattr(svc, "post_stock_adjustment", nothing)
        m.setattr(svc, "reverse_source", nothing)
        a = _draft(client, ctx, [_ln(p, "out", "2")], adj_date="2026-11-02")
        b = _draft(client, ctx, [_ln(p, "in", "3", "10")], adj_date="2026-11-03")
        z = _draft(client, ctx, [_ln(p, "in", "1", "0")], adj_date="2026-11-04")
        for x in (a, b, z):
            assert _confirm(client, ctx, x["id"]).status_code == 200
        assert _cancel(client, ctx, a["id"]).status_code == 200
        assert _draft(client, ctx, [_ln(p, "in", "1", "1")])  # a draft: ignored
    count = lambda: db.scalar(
        select(func.count())
        .select_from(JournalEntry)
        .where(JournalEntry.source_type == "stock_adjustment")
    )
    assert count() == 0
    dry = posting.backfill(db, None, dry_run=True)
    assert dry.posted == {"stock_adjustment": 2} and dry.reversed == {
        "stock_adjustment": 1
    }
    assert count() == 0
    report = posting.backfill(db, None)
    assert report.posted.get("stock_adjustment") == 2  # a, b; z is zero-valued
    assert report.reversed.get("stock_adjustment") == 1
    assert count() == 3
    assert _amounts(_entries(db, a["id"])[0]) == {
        ("5200", "Dr"): D(20),
        ("1200", "Cr"): D(20),
    }
    assert _amounts(_entries(db, b["id"])[0]) == {
        ("1200", "Dr"): D(30),
        ("5200", "Cr"): D(30),
    }
    assert _entries(db, a["id"])[1].entry_date == today_ist()
    again = posting.backfill(db, None)
    assert again.posted.get("stock_adjustment") is None and count() == 3


# --- permissions --------------------------------------------------------------------


def test_permissions(client, ctx, db):
    p = _product(db)
    _receipt(db, p, 5, 1)
    view = _user_with(db, client, "v@x.com", "stock_adjustments.view")
    create = _user_with(
        db, client, "c@x.com", "stock_adjustments.view", "stock_adjustments.create"
    )
    delete_ = _user_with(db, client, "d@x.com", "stock_adjustments.delete")
    body = {"reason": "other", "lines": [_ln(p, "out", "1")]}

    assert client.get(SA, headers=view).status_code == 200
    assert client.post(SA, headers=view, json=body).status_code == 403
    assert client.get(SA, headers=delete_).status_code == 403
    d = client.post(SA, headers=create, json=body).json()
    assert client.get(f"{SA}/{d['id']}", headers=view).status_code == 200
    assert client.put(f"{SA}/{d['id']}", headers=view, json=body).status_code == 403
    assert client.put(f"{SA}/{d['id']}", headers=create, json=body).status_code == 200
    assert client.post(f"{SA}/{d['id']}/confirm", headers=view).status_code == 403
    assert client.post(f"{SA}/{d['id']}/confirm", headers=create).status_code == 200
    assert (
        client.post(
            f"{SA}/{d['id']}/cancel", headers=create, json={"reason": "x"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"{SA}/{d['id']}/cancel", headers=delete_, json={"reason": "x"}
        ).status_code
        == 200
    )
    e = client.post(SA, headers=create, json=body).json()
    assert client.delete(f"{SA}/{e['id']}", headers=view).status_code == 403
    assert client.delete(f"{SA}/{e['id']}", headers=create).status_code == 204
    s = _product(db, "S", "serialized")
    f = client.post(
        SA, headers=create, json={"reason": "found", "lines": [_ln(s, "in", "1", "1")]}
    ).json()
    client.post(f"{SA}/{f['id']}/confirm", headers=create)
    url = f"{SA}/{f['id']}/lines/{f['lines'][0]['id']}/serials"
    sb = {"units": [{"serial": "P1"}]}
    assert client.post(url, headers=view, json=sb).status_code == 403
    assert client.post(url, headers=create, json=sb).status_code == 201
    # no token
    assert client.get(SA).status_code == 401


# --- concurrency (real commits on separate connections) -----------------------------


def test_concurrent_confirms(engine, monkeypatch):
    monkeypatch.setattr(svc, "post_stock_adjustment", lambda *a, **k: None)
    tag = uuid.uuid4().hex[:8]
    t = today_ist()
    fy0 = (t.year if t.month >= 4 else t.year - 1) - 1
    when = date(fy0, 4, 1)  # previous FY: its own series, removed afterwards
    fy_label = f"{fy0}-{(fy0 + 1) % 100:02d}"
    with Session(engine) as s:
        p = Product(name=f"Race {tag}", unit="nos", gst_rate=D(18))
        s.add(p)
        s.flush()
        s.add(
            StockBalance(
                product_id=p.id,
                warehouse_id=main_warehouse(s).id,
                on_hand=D(10),
                reserved=D(0),
                damaged=D(0),
                avg_cost=D(100),
            )
        )
        aids = []
        for _ in range(2):
            a = StockAdjustment(adj_date=when, reason="lost")
            s.add(a)
            s.flush()
            s.add(
                StockAdjustmentLine(
                    adjustment_id=a.id,
                    product_id=p.id,
                    direction="out",
                    qty=D(6),
                    position=1,
                )
            )
            aids.append(a.id)
        s.commit()
        pid = p.id

    actor = SimpleNamespace(id=None)
    start = threading.Barrier(2)
    results: dict[int, object] = {}

    def worker(i):
        try:
            with Session(engine) as s:
                start.wait(10)
                svc.confirm_adjustment(s, actor, aids[i], {})
                results[i] = "ok"
        except svc.AdjustmentError as e:
            results[i] = e.status_code
        except Exception as e:  # noqa: BLE001
            results[i] = repr(e)

    try:
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        assert sorted(results.values(), key=str) == [409, "ok"], results
        with Session(engine) as s:
            bal = s.scalar(select(StockBalance).where(StockBalance.product_id == pid))
            assert bal.on_hand == D(4)
    finally:
        with Session(engine) as s:
            # movements are append-only; lift the guard just for this cleanup
            s.execute(text("ALTER TABLE stock_movements DISABLE TRIGGER USER"))
            s.execute(delete(StockMovement).where(StockMovement.product_id == pid))
            s.execute(text("ALTER TABLE stock_movements ENABLE TRIGGER USER"))
            s.execute(delete(StockAdjustment).where(StockAdjustment.id.in_(aids)))
            s.execute(delete(StockBalance).where(StockBalance.product_id == pid))
            s.execute(delete(Product).where(Product.id == pid))
            s.execute(
                delete(DocumentSequence).where(
                    DocumentSequence.doc_type == "stock_adjustment",
                    DocumentSequence.fiscal_year == fy_label,
                )
            )
            s.commit()


def test_adjustment_date_rule(client, ctx, db):
    from datetime import timedelta

    p = _product(db, "Dated")
    _receipt(db, p, 5, 100)
    today = today_ist()
    fy = today.year if today.month >= 4 else today.year - 1
    too_old = date(fy - 1, 3, 31)
    ok_old = date(fy - 1, 4, 1)
    tomorrow = today + timedelta(days=1)

    def post(d):
        return client.post(
            SA,
            headers=ctx.hdr,
            json={"reason": "count_correction", "adj_date": str(d), "lines": [_ln(p)]},
        )

    r = post(tomorrow)
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"][-1] == "adj_date"
    assert "future" in r.json()["detail"][0]["msg"]
    r = post(too_old)
    assert r.status_code == 422
    assert "previous financial year" in r.json()["detail"][0]["msg"]
    assert post(ok_old).status_code == 201

    # update path is checked too
    d = _draft(client, ctx, [_ln(p)])
    r = client.put(
        f"{SA}/{d['id']}",
        headers=ctx.hdr,
        json={
            "reason": "count_correction",
            "adj_date": str(tomorrow),
            "lines": [_ln(p)],
        },
    )
    assert r.status_code == 422

    # a draft whose date has gone out of range is refused at confirm
    d2 = _draft(client, ctx, [_ln(p)])
    db.execute(
        text("update stock_adjustments set adj_date = :d where id = :i"),
        {"d": tomorrow, "i": d2["id"]},
    )
    db.commit()
    r = _confirm(client, ctx, d2["id"])
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"][-1] == "adj_date"


def test_serial_out_flags_written_off_by_adjustment(client, ctx, db):
    p, units = _serial_stock(client, ctx, db, ["F1", "F2"])
    d = _draft(client, ctx, [_ln(p, "out", "1")], reason="damaged")
    lid = d["lines"][0]["id"]
    assert _confirm(client, ctx, d["id"], {lid: [str(units[0].id)]}).status_code == 200
    got = {
        s["serial"]: s["written_off_by_adjustment"]
        for s in client.get(
            "/api/crm/serials", headers=ctx.hdr, params={"product_id": str(p.id)}
        ).json()["items"]
    }
    assert got == {"F1": True, "F2": False}
    one = client.get(f"/api/crm/serials/{units[0].id}", headers=ctx.hdr).json()
    assert one["written_off_by_adjustment"] is True
