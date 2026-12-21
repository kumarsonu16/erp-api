"""Optional opening balances for vendors and customers: journals per
direction, paying / receiving an opening due, advance / credit held by an
'opening' payment, refusal once used, replace / delete, warning, permissions."""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.accounting.models import JournalEntry, JournalLine
from app.audit.models import AuditLog
from app.invoices import service as isvc
from app.invoices.models import SalesInvoice
from app.openings import service as open_service
from app.openings.models import PartyOpeningBalance
from app.payments import allocations as palloc
from app.payments import service as psvc
from app.payments.models import CustomerPayment, PaymentAllocation
from app.vendor_payments import allocations as alloc
from app.vendor_payments.models import (
    VendorPayment,
    VendorPaymentAllocation,
    VendorPaymentMove,
)
from app.vendors.models import Vendor
from tests.purchase_fixtures import URL
from tests.test_payments_credit_refund import (
    RFND,
    apply_inv,
    cancel_refund,
    realloc,
    refund,
)
from tests.test_payments_hooks import (
    PAY,
    ctx,  # noqa: F401
    cust,
    issue_ok,
    opened,
)
from tests.test_payments_hooks import pay as cpay
from tests.test_quotations import seeded  # noqa: F401
from tests.test_rbac import _hdr, _make
from tests.test_vendor_payments_flows import confirm, identities
from tests.test_vendor_payments_record import (
    VP,
    _amounts,
    _entries,
    _net,
    body,
    detail,
    make_bill,
    pay,
    vendor_of,
)

D = Decimal
TODAY = date(2026, 12, 5)
AS_OF = "2026-04-01"


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(psvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(isvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(alloc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(open_service, "today_ist", lambda: TODAY)


def vendor(db):
    v = Vendor(name=f"Opening Vendor {uuid.uuid4().hex[:6]}")
    db.add(v)
    db.commit()
    return v.id


def ob(direction, amount="5000", as_of=AS_OF):
    return {"as_of": as_of, "amount": amount, "direction": direction}


def put_v(c, hdr, vid, direction="we_owe", amount="5000", as_of=AS_OF):
    return c.put(
        f"/api/crm/vendors/{vid}/opening-balance",
        headers=hdr,
        json=ob(direction, amount, as_of),
    )


def put_c(c, hdr, cid, direction="they_owe", amount="5000", as_of=AS_OF):
    return c.put(
        f"/api/crm/customers/{cid}/opening-balance",
        headers=hdr,
        json=ob(direction, amount, as_of),
    )


def del_v(c, hdr, vid):
    return c.delete(f"/api/crm/vendors/{vid}/opening-balance", headers=hdr)


def del_c(c, hdr, cid):
    return c.delete(f"/api/crm/customers/{cid}/opening-balance", headers=hdr)


def live_entry(db, opening_id):
    db.expire_all()
    return db.scalars(
        select(JournalEntry).where(
            JournalEntry.source_type == "party_opening",
            JournalEntry.source_id == uuid.UUID(str(opening_id)),
            JournalEntry.reverses_id.is_(None),
            JournalEntry.reversed_by_id.is_(None),
        )
    ).one()


def party_of(entry, code):
    (ln,) = [x for x in entry.lines if x.account.code == code]
    return ln.party_type, ln.party_id


def opening_row(db, party_id):
    db.expire_all()
    return db.scalar(
        select(PartyOpeningBalance).where(PartyOpeningBalance.party_id == party_id)
    )


def vpay_rows(db, pid):
    db.expire_all()
    return {
        (a.target, a.purchase_invoice_id): a.amount
        for a in db.scalars(
            select(VendorPaymentAllocation).where(
                VendorPaymentAllocation.payment_id == pid
            )
        )
    }


def cpay_rows(db, pid):
    db.expire_all()
    return {
        a.target: a.amount
        for a in db.scalars(
            select(PaymentAllocation).where(PaymentAllocation.payment_id == pid)
        )
    }


# --- journals per direction -----------------------------------------------------


def test_vendor_we_owe(pclient, padmin, db):
    vid = vendor(db)
    r = put_v(pclient, padmin, vid)
    assert r.status_code == 200, r.text
    j = r.json()
    assert (j["direction"], j["amount"], j["as_of"]) == ("we_owe", "5000.00", AS_OF)
    assert (j["due"], j["used"], j["editable"]) == ("5000.00", "0.00", True)
    assert j["holder_payment_id"] is None and j["warning"] is False
    e = live_entry(db, j["id"])
    assert _amounts(e) == {("3200", "Dr"): D(5000), ("2000", "Cr"): D(5000)}
    assert party_of(e, "2000") == ("vendor", vid)
    assert e.entry_date == date(2026, 4, 1)
    assert alloc.vendor_due(db, vid) == D(5000) == _net(db, "2000", vid, "cr")
    assert alloc.vendor_advance(db, vid) == D(0)
    # the vendor's detail shows it
    d = pclient.get(f"/api/crm/vendors/{vid}", headers=padmin).json()
    assert d["opening_balance"]["id"] == j["id"]
    assert d["opening_balance"]["due"] == "5000.00" and d["opening_warning"] is False
    identities(db, vid)


def test_vendor_advance(pclient, padmin, db):
    vid = vendor(db)
    r = put_v(pclient, padmin, vid, "advance", "2000")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["due"] == "0.00" and j["holder_payment_id"] is not None
    e = live_entry(db, j["id"])
    assert _amounts(e) == {("1400", "Dr"): D(2000), ("3200", "Cr"): D(2000)}
    assert party_of(e, "1400") == ("vendor", vid)
    h = db.get(VendorPayment, uuid.UUID(j["holder_payment_id"]))
    assert (h.kind, h.mode, h.amount, h.status) == ("opening", None, D(2000), "active")
    assert h.number == "OB/26-27/00001" and h.payment_date == date(2026, 4, 1)
    assert vpay_rows(db, h.id) == {("advance", None): D(2000)}
    # no cash entry: its only journal is the party_opening one
    assert _entries(db, "vendor_payment", h.id) == []
    assert alloc.vendor_advance(db, vid) == D(2000) == _net(db, "1400", vid, "dr")
    assert alloc.vendor_due(db, vid) == D(0)
    identities(db, vid)


def test_customer_they_owe(client, db, ctx):  # noqa: F811
    c = cust(db)
    r = put_c(client, ctx.hdr, c.id)
    assert r.status_code == 200, r.text
    j = r.json()
    e = live_entry(db, j["id"])
    assert _amounts(e) == {("1100", "Dr"): D(5000), ("3200", "Cr"): D(5000)}
    assert party_of(e, "1100") == ("customer", c.id)
    assert palloc.customer_outstanding(db, c.id) == D(5000)
    assert palloc.customer_credit(db, c.id) == D(0)
    got = client.get(f"/api/crm/customers/{c.id}", headers=ctx.hdr).json()
    assert got["opening_balance"]["direction"] == "they_owe"
    assert got["opening_warning"] is False
    s = client.get(f"/api/crm/customers/{c.id}/payment-summary", headers=ctx.hdr).json()
    assert s["outstanding"] == "5000.00"


def test_customer_credit(client, db, ctx):  # noqa: F811
    c = cust(db)
    r = put_c(client, ctx.hdr, c.id, "credit", "3000")
    assert r.status_code == 200, r.text
    j = r.json()
    e = live_entry(db, j["id"])
    assert _amounts(e) == {("3200", "Dr"): D(3000), ("2300", "Cr"): D(3000)}
    assert party_of(e, "2300") == ("customer", c.id)
    h = db.get(CustomerPayment, uuid.UUID(j["holder_payment_id"]))
    assert (h.kind, h.mode, h.amount) == ("opening", None, D(3000))
    assert h.number == "OB/26-27/00001"
    assert cpay_rows(db, h.id) == {"credit": D(3000)}
    assert palloc.customer_credit(db, c.id) == D(3000)
    assert palloc.customer_outstanding(db, c.id) == D(0)
    # the holder shows in the payments list and its detail without errors
    lst = client.get(PAY, headers=ctx.hdr, params={"kind": "opening"}).json()
    assert [x["number"] for x in lst["items"]] == [h.number]
    assert client.get(f"{PAY}/{h.id}", headers=ctx.hdr).status_code == 200


def test_bad_input(pclient, padmin, db):
    vid = vendor(db)
    assert put_v(pclient, padmin, vid, "they_owe").status_code == 422
    assert put_v(pclient, padmin, vid, "we_owe", "0").status_code == 422
    assert put_v(pclient, padmin, vid, "nonsense").status_code == 422
    assert put_v(pclient, padmin, uuid.uuid4()).status_code == 404
    assert del_v(pclient, padmin, vid).status_code == 404  # none set
    assert (
        pclient.put(
            f"/api/crm/customers/{uuid.uuid4()}/opening-balance",
            headers=padmin,
            json=ob("they_owe"),
        ).status_code
        == 404
    )


def test_future_as_of_refused(pclient, padmin, client, db, ctx):  # noqa: F811
    vid = vendor(db)
    r = put_v(pclient, padmin, vid, as_of="2026-12-06")
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["msg"] == "Opening balance date can't be in the future"
    assert put_v(pclient, padmin, vid, as_of="2026-12-05").status_code == 200
    c = cust(db)
    r = put_c(client, ctx.hdr, c.id, as_of="2026-12-06")
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["msg"] == "Opening balance date can't be in the future"
    assert opening_row(db, c.id) is None


# --- paying / receiving the due -------------------------------------------------


def test_pay_vendor_opening_due(pclient, padmin, db):
    vid = vendor(db)
    put_v(pclient, padmin, vid)
    over = pay(pclient, padmin, body(vid, "6000", [("opening", None, "5000.01")]))
    assert over.status_code == 422, over.text
    r = pay(pclient, padmin, body(vid, "2000", [("opening", None, "2000")]))
    assert r.status_code == 201, r.text
    assert alloc.vendor_due(db, vid) == D(3000)
    j = pclient.get(f"/api/crm/vendors/{vid}", headers=padmin).json()
    assert (j["opening_balance"]["due"], j["opening_balance"]["used"]) == (
        "3000.00",
        "2000.00",
    )
    assert j["opening_balance"]["editable"] is False
    mv = db.scalars(
        select(VendorPaymentMove).where(VendorPaymentMove.to_target == "opening")
    ).one()
    (e,) = _entries(db, "vendor_payment_move", mv.id)
    assert _amounts(e) == {("2000", "Dr"): D(2000), ("1400", "Cr"): D(2000)}
    identities(db, vid)
    r = pay(pclient, padmin, body(vid, "3000", [("opening", None, "3000")]))
    assert r.status_code == 201, r.text
    assert alloc.vendor_due(db, vid) == D(0)
    again = pay(pclient, padmin, body(vid, "1", [("opening", None, "1")]))
    assert again.status_code == 422
    identities(db, vid)


def test_reallocate_vendor_advance_onto_opening(pclient, padmin, db):
    vid = vendor(db)
    put_v(pclient, padmin, vid)
    p = pay(pclient, padmin, body(vid, "1000")).json()
    adv = p["allocations"][0]["id"]
    r = pclient.post(
        f"{VP}/{p['id']}/reallocate",
        headers=padmin,
        json={"from_allocation_id": adv, "amount": "400", "target": "opening"},
    )
    assert r.status_code == 200, r.text
    assert alloc.vendor_due(db, vid) == D(4600)
    assert alloc.vendor_advance(db, vid) == D(600)
    identities(db, vid)


def test_receive_customer_opening_due(client, db, ctx):  # noqa: F811
    c = cust(db)
    put_c(client, ctx.hdr, c.id)
    r = client.post(
        PAY,
        headers=ctx.hdr,
        json={
            "customer_id": str(c.id),
            "payment_date": "2026-12-01",
            "mode": "cash",
            "amount": "2000",
            "allocations": [{"target": "opening", "amount": "2000"}],
        },
    )
    assert r.status_code == 201, r.text
    j = r.json()
    assert [(a["target"], a["amount"]) for a in j["allocations"]] == [
        ("opening", "2000.00")
    ]
    assert palloc.customer_outstanding(db, c.id) == D(3000)
    from app.payments.models import PaymentAllocationMove

    mv = db.scalars(
        select(PaymentAllocationMove).where(
            PaymentAllocationMove.to_target == "opening"
        )
    ).one()
    (e,) = _entries(db, "payment_move", mv.id)
    assert _amounts(e) == {("2300", "Dr"): D(2000), ("1100", "Cr"): D(2000)}
    assert party_of(e, "1100") == ("customer", c.id)
    over = client.post(
        PAY,
        headers=ctx.hdr,
        json={
            "customer_id": str(c.id),
            "payment_date": "2026-12-01",
            "mode": "cash",
            "amount": "4000",
            "allocations": [{"target": "opening", "amount": "3000.01"}],
        },
    )
    assert over.status_code == 422, over.text
    # credit moved onto the opening balance
    extra = cpay(client, ctx, c, "500")
    a = extra["allocations"][0]["id"]
    r = realloc(client, ctx, extra["id"], a, "500", "opening")
    assert r.status_code == 200, r.text
    assert palloc.customer_outstanding(db, c.id) == D(2500)
    assert palloc.customer_credit(db, c.id) == D(0)
    # money on the opening balance can't be moved off it
    on = cpay_alloc(db, j["id"], "opening")
    assert realloc(client, ctx, j["id"], on, "100", "credit").status_code == 422


def cpay_alloc(db, pid, target):
    db.expire_all()
    return db.scalars(
        select(PaymentAllocation.id).where(
            PaymentAllocation.payment_id == uuid.UUID(pid),
            PaymentAllocation.target == target,
        )
    ).one()


# --- advance / credit behave like any money -------------------------------------


def test_vendor_opening_advance_auto_pays_bill(pclient, padmin, db, fake):
    first = make_bill(pclient, padmin, fake, total="100", number="B/0")
    vid = vendor_of(db, first)
    j = put_v(pclient, padmin, vid, "advance", "2000").json()
    hid = uuid.UUID(j["holder_payment_id"])
    bill = confirm(pclient, padmin, fake, "B/1", "1500")
    d = detail(pclient, padmin, bill["id"])
    assert d["payment_status"] == "paid" and d["paid"] == "1500.00"
    assert d["vendor_advance"] == "500.00"
    assert {t: a for (t, _), a in vpay_rows(db, hid).items()} == {
        "bill": D(1500),
        "advance": D(500),
    }
    got = pclient.get(f"{VP}/{hid}", headers=padmin).json()
    assert got["kind"] == "opening" and got["mode"] is None
    assert any(m["source"] == "auto_confirm" for m in got["moves"])
    identities(db, vid)
    # used: the opening can no longer change
    assert put_v(pclient, padmin, vid, "advance", "900").status_code == 409
    assert del_v(pclient, padmin, vid).status_code == 409
    # cancelling the bill hands the money back to the holder's advance
    c = pclient.post(
        f"{URL}/{bill['id']}/cancel", headers=padmin, json={"reason": "wrong"}
    )
    assert c.status_code == 200, c.text
    assert vpay_rows(db, hid) == {("advance", None): D(2000)}
    assert put_v(pclient, padmin, vid, "advance", "900").status_code == 200
    identities(db, vid)


def test_customer_opening_credit_apply_and_refund(client, db, ctx):  # noqa: F811
    c = cust(db)
    j = put_c(client, ctx.hdr, c.id, "credit", "3000").json()
    hid = uuid.UUID(j["holder_payment_id"])
    e = opened(client, db, ctx, c)
    inv = issue_ok(client, ctx, e, "2")  # 2,000
    r = apply_inv(client, ctx, inv["id"])
    assert r.status_code == 200, r.text
    assert (r.json()["applied"], r.json()["credit_left"]) == ("2000.00", "1000.00")
    assert cpay_rows(db, hid) == {"invoice": D(2000), "credit": D(1000)}
    assert put_c(client, ctx.hdr, c.id, "credit", "900").status_code == 409
    rf = refund(client, ctx, c, "1000")
    assert rf.status_code == 201, rf.text
    assert palloc.customer_credit(db, c.id) == D(0)
    assert cpay_rows(db, hid) == {"invoice": D(2000)}
    # cancelling the refund gives the credit back to the holder
    assert cancel_refund(client, ctx, rf.json()["id"]).status_code == 200
    assert cpay_rows(db, hid) == {"invoice": D(2000), "credit": D(1000)}
    assert palloc.customer_credit(db, c.id) == D(1000)
    # the money is journalled like any receipt's: 2300 still equals the credit
    n = db.scalar(
        select(func.coalesce(func.sum(JournalLine.credit - JournalLine.debit), 0))
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(JournalLine.party_id == c.id, JournalLine.account.has(code="2300"))
    )
    assert D(n) == palloc.customer_credit(db, c.id)


# --- change refused once used / replace / delete --------------------------------


def test_change_refused_once_used(pclient, padmin, db):
    vid = vendor(db)
    j = put_v(pclient, padmin, vid).json()
    p = pay(pclient, padmin, body(vid, "100", [("opening", None, "100")])).json()
    r = put_v(pclient, padmin, vid, "we_owe", "9000")
    assert r.status_code == 409, r.text
    assert del_v(pclient, padmin, vid).status_code == 409
    assert opening_row(db, vid).amount == D(5000)
    assert live_entry(db, j["id"]) is not None  # untouched
    # cancelling the payment frees it again
    c = pclient.post(f"{VP}/{p['id']}/cancel", headers=padmin, json={"reason": "x"})
    assert c.status_code == 200, c.text
    assert put_v(pclient, padmin, vid, "we_owe", "9000").status_code == 200
    assert alloc.vendor_due(db, vid) == D(9000)
    identities(db, vid)


def test_customer_change_refused_once_used(client, db, ctx):  # noqa: F811
    c = cust(db)
    put_c(client, ctx.hdr, c.id)
    cpay(client, ctx, c, "100", [])  # plain credit receipt: not on the opening
    assert put_c(client, ctx.hdr, c.id, "they_owe", "6000").status_code == 200
    r = client.post(
        PAY,
        headers=ctx.hdr,
        json={
            "customer_id": str(c.id),
            "payment_date": "2026-12-01",
            "mode": "cash",
            "amount": "100",
            "allocations": [{"target": "opening", "amount": "100"}],
        },
    )
    assert r.status_code == 201
    assert put_c(client, ctx.hdr, c.id, "credit", "50").status_code == 409
    assert del_c(client, ctx.hdr, c.id).status_code == 409


def test_replace_reverses_old_entry(pclient, padmin, db):
    vid = vendor(db)
    j = put_v(pclient, padmin, vid, "we_owe", "5000").json()
    first = live_entry(db, j["id"])
    first_id = first.id
    # we_owe -> advance
    r = put_v(pclient, padmin, vid, "advance", "7000", "2026-05-01")
    assert r.status_code == 200, r.text
    j2 = r.json()
    assert j2["id"] == j["id"]  # same row, updated
    db.expire_all()
    old = db.get(JournalEntry, first_id)
    assert old.reversed_by_id is not None
    rev = db.get(JournalEntry, old.reversed_by_id)
    assert _amounts(rev) == {("2000", "Dr"): D(5000), ("3200", "Cr"): D(5000)}
    new = live_entry(db, j["id"])
    assert _amounts(new) == {("1400", "Dr"): D(7000), ("3200", "Cr"): D(7000)}
    assert new.entry_date == date(2026, 5, 1)
    assert alloc.vendor_due(db, vid) == D(0) == _net(db, "2000", vid, "cr")
    assert alloc.vendor_advance(db, vid) == D(7000) == _net(db, "1400", vid, "dr")
    hid = uuid.UUID(j2["holder_payment_id"])
    # advance -> advance keeps the holder and its number
    num = db.get(VendorPayment, hid).number
    r = put_v(pclient, padmin, vid, "advance", "4000", "2026-06-01")
    assert r.status_code == 200 and r.json()["holder_payment_id"] == str(hid)
    h = db.get(VendorPayment, hid)
    assert (h.number, h.amount, h.payment_date, h.status) == (
        num,
        D(4000),
        date(2026, 6, 1),
        "active",
    )
    assert vpay_rows(db, hid) == {("advance", None): D(4000)}
    assert alloc.vendor_advance(db, vid) == D(4000) == _net(db, "1400", vid, "dr")
    # advance -> we_owe cancels the holder
    r = put_v(pclient, padmin, vid, "we_owe", "3000")
    assert r.status_code == 200 and r.json()["holder_payment_id"] is None
    h = db.get(VendorPayment, hid)
    db.refresh(h)
    assert h.status == "cancelled" and vpay_rows(db, hid) == {}
    assert alloc.vendor_advance(db, vid) == D(0) == _net(db, "1400", vid, "dr")
    assert alloc.vendor_due(db, vid) == D(3000) == _net(db, "2000", vid, "cr")
    identities(db, vid)
    # delete reverses the live entry and removes the row
    assert del_v(pclient, padmin, vid).status_code == 204
    assert opening_row(db, vid) is None
    assert alloc.vendor_due(db, vid) == D(0) == _net(db, "2000", vid, "cr")
    identities(db, vid)
    d = pclient.get(f"/api/crm/vendors/{vid}", headers=padmin).json()
    assert d["opening_balance"] is None and d["opening_warning"] is False
    acts = db.scalars(
        select(AuditLog.action).where(AuditLog.action.like("party_opening.%"))
    ).all()
    assert sorted(acts) == sorted(
        ["party_opening.set"] + ["party_opening.replace"] * 3 + ["party_opening.delete"]
    )
    # it can be set again afterwards
    assert put_v(pclient, padmin, vid, "advance", "100").status_code == 200
    identities(db, vid)


def test_customer_replace_and_delete(client, db, ctx):  # noqa: F811
    c = cust(db)
    j = put_c(client, ctx.hdr, c.id, "credit", "800").json()
    hid = uuid.UUID(j["holder_payment_id"])
    r = put_c(client, ctx.hdr, c.id, "they_owe", "1200")
    assert r.status_code == 200, r.text
    h = db.get(CustomerPayment, hid)
    db.refresh(h)
    assert h.status == "cancelled" and cpay_rows(db, hid) == {}
    assert palloc.customer_credit(db, c.id) == D(0)
    assert palloc.customer_outstanding(db, c.id) == D(1200)
    e = live_entry(db, j["id"])
    assert _amounts(e) == {("1100", "Dr"): D(1200), ("3200", "Cr"): D(1200)}
    assert del_c(client, ctx.hdr, c.id).status_code == 204
    assert palloc.customer_outstanding(db, c.id) == D(0)
    n = db.scalar(
        select(
            func.coalesce(func.sum(JournalLine.debit - JournalLine.credit), 0)
        ).where(JournalLine.party_id == c.id)
    )
    assert D(n) == D(0)


# --- the holder is not an ordinary payment --------------------------------------


def test_holder_cancel_refused_and_no_pdf(pclient, padmin, client, db, ctx):  # noqa: F811
    vid = vendor(db)
    vh = put_v(pclient, padmin, vid, "advance", "100").json()["holder_payment_id"]
    r = pclient.post(f"{VP}/{vh}/cancel", headers=padmin, json={"reason": "x"})
    assert r.status_code == 409 and "opening balance screen" in r.json()["detail"]
    assert pclient.get(f"{VP}/{vh}/pdf", headers=padmin).status_code == 404
    c = cust(db)
    ch = put_c(client, ctx.hdr, c.id, "credit", "100").json()["holder_payment_id"]
    r = client.post(f"{PAY}/{ch}/cancel", headers=ctx.hdr, json={"reason": "x"})
    assert r.status_code == 409 and "opening balance screen" in r.json()["detail"]
    assert client.get(f"{PAY}/{ch}/pdf", headers=ctx.hdr).status_code == 404
    assert client.get(f"{RFND}/{ch}/pdf", headers=ctx.hdr).status_code == 404
    # still active, opening intact
    assert db.get(VendorPayment, uuid.UUID(vh)).status == "active"
    assert alloc.vendor_advance(db, vid) == D(100)


# --- warning --------------------------------------------------------------------


def test_opening_warning_flag(pclient, padmin, db, fake):
    first = make_bill(pclient, padmin, fake, total="100", number="B/0")
    vid = vendor_of(db, first)
    confirm(pclient, padmin, fake, "B/OLD", "200", invoice_date="2026-03-15")
    r = put_v(pclient, padmin, vid, "we_owe", "500", "2026-04-01")
    assert r.json()["warning"] is True
    d = pclient.get(f"/api/crm/vendors/{vid}", headers=padmin).json()
    assert d["opening_warning"] is True
    r = put_v(pclient, padmin, vid, "we_owe", "500", "2026-03-01")
    assert r.json()["warning"] is False
    d = pclient.get(f"/api/crm/vendors/{vid}", headers=padmin).json()
    assert d["opening_warning"] is False


def test_customer_opening_warning_flag(client, db, ctx):  # noqa: F811
    c = cust(db)
    e = opened(client, db, ctx, c)
    inv = issue_ok(client, ctx, e, "1")
    db.get(SalesInvoice, uuid.UUID(inv["id"])).invoice_date = date(2026, 11, 1)
    db.commit()
    day = "2026-11-01"
    assert put_c(client, ctx.hdr, c.id, as_of="2026-12-05").json()["warning"] is True
    assert put_c(client, ctx.hdr, c.id, as_of=day).json()["warning"] is False
    d = client.get(f"/api/crm/customers/{c.id}", headers=ctx.hdr).json()
    assert d["opening_warning"] is False


# --- permissions ----------------------------------------------------------------


def test_opening_permissions(pclient, padmin, client, db, ctx):  # noqa: F811
    vid = vendor(db)
    c = cust(db)
    for email, role in (
        ("emp@x.com", "Employee"),
        ("pm@x.com", "Purchase Manager"),
        ("sm@x.com", "Sales Manager"),
        ("acc@x.com", "Accountant"),
    ):
        _make(db, email, [role])
    emp, pm, sm, acc = (_hdr(pclient, f"{n}@x.com") for n in ("emp", "pm", "sm", "acc"))
    assert put_v(pclient, emp, vid).status_code == 403
    assert put_c(pclient, emp, c.id).status_code == 403
    assert del_v(pclient, emp, vid).status_code == 403
    assert del_c(pclient, emp, c.id).status_code == 403
    assert put_v(pclient, sm, vid).status_code == 403
    assert put_c(pclient, pm, c.id).status_code == 403
    assert put_v(pclient, pm, vid).status_code == 200
    assert put_c(pclient, sm, c.id).status_code == 200
    assert del_v(pclient, sm, vid).status_code == 403
    assert del_v(pclient, acc, vid).status_code == 204
    assert del_c(pclient, acc, c.id).status_code == 204
    assert put_v(pclient, acc, vid, "advance").status_code == 200
    assert put_c(pclient, acc, c.id, "credit").status_code == 200
