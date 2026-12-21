"""Journals list and detail: filters, paging, names."""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.auth.service import create_user
from app.rbac.models import Role
from app.rbac.service import set_user_roles
from tests.helpers_sales import make_ctx
from tests.test_accounting import PW
from tests.test_payments_hooks import (  # noqa: F401
    cancel_inv,
    cust,
    fixed_today,
    issue_ok,
    opened,
    pay,
)
from tests.test_quotations import seeded  # noqa: F401

J = "/api/crm/journals"
D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


@pytest.fixture
def world(client, db, ctx):
    """Receipt with an order advance, an invoice that takes part of it, a
    second unrelated receipt, then the invoice cancelled (reversals + move back)."""
    c = cust(db)
    e = opened(client, db, ctx, c, qty="5")
    p1 = pay(client, ctx, c, "3000", [("order", e.o["id"], "3000")], day="2026-12-01")
    p2 = pay(client, ctx, c, "500", day="2026-12-02", mode="upi")
    inv = issue_ok(client, ctx, e, "2")
    cancel_inv(client, ctx, inv["id"])
    return type("W", (), {"c": c, "p1": p1, "p2": p2, "inv": inv, "ctx": ctx})


def _get(client, ctx, **params):
    r = client.get(J, headers=ctx.hdr, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _kinds(body):
    return sorted(i["source_type"] for i in body["items"])


def test_list_filters(client, db, world):
    ctx = world.ctx
    allb = _get(client, ctx)
    assert allb["total"] == len(allb["items"]) >= 7
    assert (
        _kinds(_get(client, ctx, source_type="customer_payment"))
        == ["customer_payment"] * 2
    )
    assert _kinds(_get(client, ctx, source_id=world.p2["id"])) == ["customer_payment"]
    only = _get(client, ctx, date_from="2026-12-02", date_to="2026-12-02")
    assert [i["source_id"] for i in only["items"]] == [world.p2["id"]]
    ar = _get(client, ctx, account_code="1100")
    assert ar["total"] >= 2
    assert set(_kinds(ar)) <= {"sales_invoice", "payment_move"}
    inv_num = _get(client, ctx, q=world.inv["number"].lower())
    assert inv_num["total"] >= 2
    assert _get(client, ctx, q="no-such-thing")["total"] == 0
    assert _get(client, ctx, q=allb["items"][0]["number"])["total"] == 1


def test_invoice_and_payment_filters(client, db, world):
    ctx = world.ctx
    inv = _get(client, ctx, invoice_id=world.inv["id"])
    kinds = _kinds(inv)
    assert kinds.count("sales_invoice") == 2  # original + reversal
    assert kinds.count("sales_invoice_cost") == 2
    assert kinds.count("payment_move") >= 2  # applied, then returned
    assert "customer_payment" not in kinds
    pm = _get(client, ctx, payment_id=world.p1["id"])
    kinds = _kinds(pm)
    assert kinds.count("customer_payment") == 1
    assert kinds.count("payment_move") >= 2
    assert "sales_invoice" not in kinds
    assert _kinds(_get(client, ctx, payment_id=world.p2["id"])) == ["customer_payment"]
    assert _get(client, ctx, invoice_id=str(uuid.uuid4()))["total"] == 0
    # labels: move entries carry the payment number
    moves = [i for i in pm["items"] if i["source_type"] == "payment_move"]
    assert {m["source_label"] for m in moves} == {world.p1["number"]}


def test_paging_and_order(client, db, world):
    ctx = world.ctx
    allb = _get(client, ctx, limit=200)
    keys = [(i["entry_date"], i["number"]) for i in allb["items"]]
    assert keys == sorted(keys, reverse=True)
    n = allb["total"]
    p1 = _get(client, ctx, limit=3, offset=0)
    p2 = _get(client, ctx, limit=3, offset=3)
    assert p1["total"] == p2["total"] == n
    assert [i["id"] for i in p1["items"] + p2["items"]] == [
        i["id"] for i in allb["items"][:6]
    ]
    assert _get(client, ctx, offset=999)["items"] == []
    for bad in ({"offset": -1}, {"limit": 201}, {"limit": 0}):
        assert client.get(J, headers=ctx.hdr, params=bad).status_code == 422


def test_summary_fields(client, db, world):
    ctx = world.ctx
    (rec,) = _get(client, ctx, source_id=world.p1["id"])["items"]
    assert rec["total"] == "3000.00"
    assert rec["source_label"] == world.p1["number"]
    sale = [
        i
        for i in _get(client, ctx, invoice_id=world.inv["id"])["items"]
        if i["source_type"] == "sales_invoice"
    ]
    assert {s["source_label"] for s in sale} == {world.inv["number"]}
    orig = next(s for s in sale if s["reverses_id"] is None)
    rev = next(s for s in sale if s["reverses_id"])
    assert orig["reversed_by_id"] == rev["id"] and rev["reverses_id"] == orig["id"]
    assert orig["total"] == rev["total"]


def test_detail_has_names(client, db, world):
    ctx = world.ctx
    (rec,) = _get(client, ctx, source_id=world.p1["id"])["items"]
    r = client.get(f"{J}/{rec['id']}", headers=ctx.hdr)
    assert r.status_code == 200
    body = r.json()
    assert body["source_label"] == world.p1["number"]
    assert body["total"] == f"{sum(Decimal(ln['debit']) for ln in body['lines']):.2f}"
    assert Decimal(body["total"]) > 0
    adv = next(ln for ln in body["lines"] if ln["account_code"] == "2300")
    assert adv["party_type"] == "customer"
    assert adv["party_name"] == world.c.company_name
    cash = next(ln for ln in body["lines"] if ln["account_code"] == "1000")
    assert cash["party_name"] is None


def test_requires_journals_view(client, db, world):
    u = create_user(db, "se@x.com", "SE", PW)
    role = db.scalar(select(Role).where(Role.name == "Sales Executive"))
    set_user_roles(db, u, [role.id])
    db.commit()
    tok = client.post(
        "/api/crm/auth/login", json={"email": u.email, "password": PW}
    ).json()["access_token"]
    hdr = {"Authorization": f"Bearer {tok}"}
    assert client.get(J, headers=hdr).status_code == 403
    assert client.get(f"{J}/{uuid.uuid4()}", headers=hdr).status_code == 403
    assert client.get(J).status_code == 401


# --- vendor payments, openings, settlements -------------------------------------


@pytest.fixture
def vworld(pclient, padmin, db, fake):
    from tests.test_backfill_round2 import bill_for
    from tests.test_openings import put_v
    from tests.test_settlements import settle_bill
    from tests.test_vendor_payments_record import body, vendor_of
    from tests.test_vendor_payments_record import pay as vpay

    b1 = bill_for(pclient, padmin, db, fake, "3000", "J-1", name="Vend J")
    vid = vendor_of(db, b1)
    b2 = bill_for(pclient, padmin, db, fake, "2000", "J-2", vid, "Vend J")
    op = put_v(pclient, padmin, vid, "we_owe", "800").json()
    p1 = vpay(pclient, padmin, body(vid, "1500", [("bill", b1["id"], "1000")])).json()
    r2 = vpay(pclient, padmin, body(vid, "300", [("bill", b2["id"], "300")]))
    assert r2.status_code == 201, r2.text
    p2 = r2.json()
    st = settle_bill(pclient, padmin, b1["id"], "50").json()
    return type("V", (), {"b1": b1, "b2": b2, "p1": p1, "p2": p2, "op": op, "st": st})


def _vget(client, hdr, **params):
    r = client.get(J, headers=hdr, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_journal_filters_vendor_payment_and_bill(pclient, padmin, vworld):
    w = vworld
    got = _vget(pclient, padmin, vendor_payment_id=w.p1["id"])
    assert _kinds(got) == ["vendor_payment", "vendor_payment_move"]
    got2 = _vget(pclient, padmin, vendor_payment_id=w.p2["id"])
    assert _kinds(got2) == ["vendor_payment", "vendor_payment_move"]
    bill = _vget(pclient, padmin, bill_id=w.b1["id"])
    assert _kinds(bill) == ["purchase_invoice", "settlement", "vendor_payment_move"]
    other = _vget(pclient, padmin, bill_id=w.b2["id"])
    assert _kinds(other) == ["purchase_invoice", "vendor_payment_move"]
    assert _vget(pclient, padmin, bill_id=str(uuid.uuid4()))["total"] == 0


def test_invoice_filter_includes_settlements(client, db, ctx):
    from tests.test_settlements import settle_inv

    c = cust(db)
    e = opened(client, db, ctx, c, qty="3")
    inv = issue_ok(client, ctx, e, "2")
    pay(client, ctx, c, "1950", [("invoice", inv["id"], "1950")])
    assert settle_inv(client, ctx.hdr, inv["id"], "50").status_code == 201
    kinds = _kinds(_get(client, ctx, invoice_id=inv["id"]))
    assert kinds.count("settlement") == 1
    labels = {
        i["source_label"]
        for i in _get(client, ctx, invoice_id=inv["id"])["items"]
        if i["source_type"] == "settlement"
    }
    assert labels == {f"Settlement {inv['number']}"}


def test_new_source_labels(pclient, padmin, vworld):
    w = vworld
    labels = {
        (i["source_type"], i["source_label"])
        for i in _vget(pclient, padmin, limit=200)["items"]
    }
    assert ("vendor_payment", w.p1["number"]) in labels
    assert ("vendor_payment_move", w.p1["number"]) in labels
    assert ("party_opening", "Opening balance Vend J") in labels
    assert ("settlement", f"Settlement {w.b1['number']}") in labels
    (st,) = _vget(pclient, padmin, source_type="settlement")["items"]
    d = pclient.get(f"{J}/{st['id']}", headers=padmin).json()
    assert d["source_label"] == f"Settlement {w.b1['number']}"
