"""Vendor payment flows around bills: auto-pay at confirm, bill cancel (and
cancel & correct) returning money to advance, apply advance, re-allocate,
cancel payment, voucher PDF, identities after every step."""

import io
import uuid
from datetime import date
from decimal import Decimal

import pytest
from pypdf import PdfReader
from sqlalchemy import func, select

from app.accounting.models import JournalLine
from app.payments import service as psvc
from app.vendor_payments import allocations as alloc
from app.vendor_payments.models import (
    VendorPayment,
    VendorPaymentAllocation,
    VendorPaymentMove,
)
from app.vendors.models import Vendor
from tests.purchase_fixtures import URL, upload
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401
from tests.test_sales_orders import _role_with
from tests.test_vendor_payments_record import (
    VP,
    _amounts,
    _entries,
    _extracted,
    _net,
    body,
    detail,
    make_bill,
    pay,
    vendor_of,
)

D = Decimal
TODAY = date(2026, 12, 5)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(psvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(alloc, "today_ist", lambda: TODAY)


def confirm(pclient, padmin, fake, number, total, invoice_date=None, **kw):
    fake.result = _extracted(number, total, **kw)
    if invoice_date:
        fake.result = fake.result.model_copy(update={"invoice_date": invoice_date})
    b = upload(pclient, padmin).json()
    r = pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin)
    assert r.status_code == 200, r.text
    return r.json()


def identities(db, vid):
    """Σ Dr = Σ Cr; payable (2000) = Σ bill dues; 1400 = advance."""
    dr, cr = db.execute(
        select(func.sum(JournalLine.debit), func.sum(JournalLine.credit))
    ).one()
    assert D(dr or 0) == D(cr or 0)
    db.expire_all()
    assert _net(db, "2000", vid, "cr") == alloc.vendor_due(db, vid)
    assert _net(db, "1400", vid, "dr") == alloc.vendor_advance(db, vid)
    # every active payment holds exactly its amount
    for p in db.scalars(select(VendorPayment).where(VendorPayment.vendor_id == vid)):
        held = db.scalar(
            select(func.coalesce(func.sum(VendorPaymentAllocation.amount), 0)).where(
                VendorPaymentAllocation.payment_id == p.id
            )
        )
        assert D(held) == (p.amount if p.status == "active" else 0)


def test_advance_auto_pays_confirmed_bill(pclient, padmin, db, fake):
    first = make_bill(pclient, padmin, fake, total="100", number="B/0")
    vid = vendor_of(db, first)
    adv = pay(pclient, padmin, body(vid, "2000")).json()
    bill = confirm(pclient, padmin, fake, "B/1", "1500")
    d = detail(pclient, padmin, bill["id"])
    assert d["payment_status"] == "paid" and d["due"] == "0.00"
    assert d["paid"] == "1500.00" and d["vendor_advance"] == "500.00"
    got = pclient.get(f"{VP}/{adv['id']}", headers=padmin).json()
    assert {(a["target"], a["amount"]) for a in got["allocations"]} == {
        ("bill", "1500.00"),
        ("advance", "500.00"),
    }
    assert any(m["source"] == "auto_confirm" for m in got["moves"])
    identities(db, vid)


def test_advance_smaller_than_bill_leaves_partly_paid(pclient, padmin, db, fake):
    first = make_bill(pclient, padmin, fake, total="100", number="B/0")
    vid = vendor_of(db, first)
    pay(pclient, padmin, body(vid, "400", payment_date="2026-11-20"))
    pay(pclient, padmin, body(vid, "300"))
    bill = confirm(pclient, padmin, fake, "B/1", "1000")
    d = detail(pclient, padmin, bill["id"])
    assert d["payment_status"] == "partly_paid" and d["due"] == "300.00"
    assert [p["amount"] for p in d["payments"]] == ["400.00", "300.00"]  # oldest 1st
    identities(db, vid)


def test_auto_pay_move_dated_bill_date_previous_fy(pclient, padmin, db, fake):
    first = make_bill(pclient, padmin, fake, total="100", number="B/0")
    vid = vendor_of(db, first)
    pay(pclient, padmin, body(vid, "2000"))
    bill = confirm(pclient, padmin, fake, "B/OLD", "1500", invoice_date="2026-03-15")
    d = detail(pclient, padmin, bill["id"])
    assert d["payment_status"] == "paid"
    mv = [
        e
        for m in db.scalars(select(VendorPaymentMove))
        for e in _entries(db, "vendor_payment_move", m.id)
        if m.source == "auto_confirm"
    ]
    (e,) = mv
    assert e.entry_date == date(2026, 3, 15)
    assert e.number.startswith("JV/25-26/")
    assert _amounts(e) == {("2000", "Dr"): D(1500), ("1400", "Cr"): D(1500)}
    identities(db, vid)


def test_bill_cancel_returns_money_to_advance(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake, total="3500")
    vid = vendor_of(db, bill)
    p = pay(pclient, padmin, body(vid, "3000", [("bill", bill["id"], "3000")])).json()
    r = pclient.post(f"{URL}/{bill['id']}/cancel", headers=padmin, json={})
    assert r.status_code == 200, r.text
    got = pclient.get(f"{VP}/{p['id']}", headers=padmin).json()
    assert [(a["target"], a["amount"]) for a in got["allocations"]] == [
        ("advance", "3000.00")
    ]
    assert got["moves"][-1]["source"] == "bill_cancel"
    assert alloc.vendor_advance(db, vid) == D(3000)
    identities(db, vid)


def test_cancel_and_correct_partly_paid_bill(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake, total="3500")
    vid = vendor_of(db, bill)
    pay(pclient, padmin, body(vid, "4000", [("bill", bill["id"], "3000")]))  # 1000 adv
    identities(db, vid)
    r = pclient.post(f"{URL}/{bill['id']}/cancel-and-correct", headers=padmin, json={})
    assert r.status_code == 200, r.text
    assert alloc.vendor_advance(db, vid) == D(4000)
    identities(db, vid)
    draft = r.json()["draft"]
    c = pclient.post(f"{URL}/{draft['id']}/confirm", headers=padmin)
    assert c.status_code == 200, c.text
    d = detail(pclient, padmin, draft["id"])
    assert d["payment_status"] == "paid" and d["paid"] == "3500.00"
    assert d["vendor_advance"] == "500.00"  # the leftover stays advance
    identities(db, vid)


def test_apply_advance(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake, total="3500")
    vid = vendor_of(db, bill)
    u = f"/api/crm/purchase-invoices/{bill['id']}/apply-advance"
    r = pclient.post(u, headers=padmin)
    assert r.status_code == 422 and "no advance" in r.json()["detail"]
    pay(pclient, padmin, body(vid, "1000"))
    r = pclient.post(u, headers=padmin)
    assert r.status_code == 200, r.text
    assert r.json() == {"applied": "1000.00", "advance_left": "0.00", "due": "2500.00"}
    pay(pclient, padmin, body(vid, "5000"))
    r = pclient.post(u, headers=padmin).json()
    assert r == {"applied": "2500.00", "advance_left": "2500.00", "due": "0.00"}
    assert detail(pclient, padmin, bill["id"])["payment_status"] == "paid"
    r = pclient.post(u, headers=padmin)
    assert r.status_code == 422 and r.json()["detail"] == "Bill is already paid"
    r = pclient.post(
        f"/api/crm/purchase-invoices/{uuid.uuid4()}/apply-advance", headers=padmin
    )
    assert r.status_code == 404
    identities(db, vid)
    _role_with(db, "Viewer VP", "vendor_payments.view")
    _make(db, "vv@x.com", ["Viewer VP"])
    assert pclient.post(u, headers=_hdr(pclient, "vv@x.com")).status_code == 403


def test_reallocate_rules(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake, total="3500")
    vid = vendor_of(db, bill)
    other = make_bill(
        pclient,
        padmin,
        fake,
        total="50",
        number="B/X",
        vendor="Shri Infotech",
        gstin=None,
    )
    p = pay(pclient, padmin, body(vid, "5000", [("bill", bill["id"], "1000")])).json()
    adv = next(a for a in p["allocations"] if a["target"] == "advance")
    on_bill = next(a for a in p["allocations"] if a["target"] == "bill")
    u = f"{VP}/{p['id']}/reallocate"

    def go(frm, amount, target, id_=None):
        return pclient.post(
            u,
            headers=padmin,
            json={
                "from_allocation_id": frm["id"],
                "amount": amount,
                "target": target,
                "id": id_,
            },
        )

    # bill -> advance refused
    r = go(on_bill, "100", "advance")
    assert r.status_code == 422 and "can't be moved" in r.json()["detail"][0]["msg"]
    # advance -> advance, other vendor's bill, over the due, opening: refused
    assert go(adv, "100", "advance").status_code == 422
    assert go(adv, "100", "bill", other["id"]).status_code == 422
    assert go(adv, "2501", "bill", bill["id"]).status_code == 422
    assert go(adv, "4001", "bill", bill["id"]).status_code == 422
    assert go(adv, "100", "opening").status_code == 422
    assert go(adv, "100", "bill").status_code == 422  # bill needs an id
    # advance -> bill ok
    r = go(adv, "1500", "bill", bill["id"])
    assert r.status_code == 200, r.text
    got = {(a["target"], a["amount"]) for a in r.json()["allocations"]}
    assert got == {("bill", "2500.00"), ("advance", "2500.00")}
    assert r.json()["moves"][-1]["source"] == "reallocate"
    d = detail(pclient, padmin, bill["id"])
    assert d["paid"] == "2500.00" and d["due"] == "1000.00"
    identities(db, vid)
    # a cancelled payment can't be re-allocated
    pclient.post(f"{VP}/{p['id']}/cancel", headers=padmin, json={"reason": "x"})
    assert go(adv, "100", "bill", bill["id"]).status_code == 409


def test_cancel_payment(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake, total="3500")
    vid = vendor_of(db, bill)
    p = pay(pclient, padmin, body(vid, "5000", [("bill", bill["id"], "1400")])).json()
    u = f"{VP}/{p['id']}/cancel"
    assert pclient.post(u, headers=padmin, json={}).status_code == 422
    assert pclient.post(u, headers=padmin, json={"reason": " "}).status_code == 422
    r = pclient.post(u, headers=padmin, json={"reason": "bounced"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "cancelled" and j["cancel_reason"] == "bounced"
    assert j["allocations"] == []
    assert j["moves"][-1]["source"] == "payment_cancel"
    d = detail(pclient, padmin, bill["id"])
    assert d["payment_status"] == "unpaid" and d["due"] == "3500.00"
    assert d["paid"] == "0.00" and d["vendor_advance"] == "0.00"
    # move out: Dr 1400 / Cr 2000 1,400, then the payment entry's reversal
    out = [
        e
        for m in db.scalars(
            select(VendorPaymentMove).where(
                VendorPaymentMove.payment_id == uuid.UUID(p["id"]),
                VendorPaymentMove.source == "payment_cancel",
            )
        )
        for e in _entries(db, "vendor_payment_move", m.id)
    ]
    (e,) = out
    assert _amounts(e) == {("1400", "Dr"): D(1400), ("2000", "Cr"): D(1400)}
    both = _entries(db, "vendor_payment", p["id"])  # the entry + its reversal
    orig = next(e for e in both if e.reverses_id is None)
    rev = next(e for e in both if e.reverses_id is not None)
    assert orig.reversed_by_id == rev.id and rev.reverses_id == orig.id
    assert rev.entry_date >= TODAY  # dated IST today (the journal clock isn't patched)
    identities(db, vid)
    # again -> 409; the number stays used
    assert pclient.post(u, headers=padmin, json={"reason": "x"}).status_code == 409
    n = pay(pclient, padmin, body(vid, "10")).json()["number"]
    assert n.endswith("00002")
    assert (
        pclient.post(
            f"{VP}/{uuid.uuid4()}/cancel", headers=padmin, json={"reason": "x"}
        ).status_code
        == 404
    )
    _role_with(db, "Viewer VP2", "vendor_payments.view", "vendor_payments.create")
    _make(db, "vv2@x.com", ["Viewer VP2"])
    r = pclient.post(
        f"{VP}/{n and p['id']}/cancel",
        headers=_hdr(pclient, "vv2@x.com"),
        json={"reason": "x"},
    )
    assert r.status_code == 403


def _text(r) -> str:
    assert r.status_code == 200, r.text
    reader = PdfReader(io.BytesIO(r.content))
    return " ".join(" ".join(pg.extract_text() for pg in reader.pages).split())


def test_voucher_pdf_renders(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake, total="3500", number="VB/77")
    vid = vendor_of(db, bill)
    v = db.get(Vendor, vid)
    v.bank_name, v.bank_account_number, v.bank_ifsc = "HDFC Bank", "5010099", "HDFC0001"
    db.commit()
    p = pay(
        pclient,
        padmin,
        body(
            vid,
            "2500",
            [("bill", bill["id"], "1000")],
            mode="cheque",
            reference="CH-9",
            notes="Thanks",
        ),
    ).json()
    r = pclient.get(f"{VP}/{p['id']}/pdf", headers=padmin)
    assert r.headers["content-type"] == "application/pdf"
    assert "VPAY-26-27-00001.pdf" in r.headers["content-disposition"]
    t = _text(r)
    for s in (
        "Payment Voucher",
        p["number"],
        "Digit Computers",
        "07AADCD9156G1ZJ",
        "Rupees Two Thousand Five Hundred Only",
        "Cheque",
        "CH-9",
        bill["number"],
        "vendor bill VB/77",
        "Advance",
        "Thanks",
        "HDFC Bank",
        "5010099",
        "HDFC0001",
        "Authorised Signatory",
    ):
        assert s in t, s
    assert "CANCELLED" not in t
    pclient.post(f"{VP}/{p['id']}/cancel", headers=padmin, json={"reason": "bounced"})
    t = _text(pclient.get(f"{VP}/{p['id']}/pdf", headers=padmin))
    assert "CANCELLED" in t and "applied before cancel" in t.lower()
    assert bill["number"] in t and "bounced" in t
    assert pclient.get(f"{VP}/{uuid.uuid4()}/pdf", headers=padmin).status_code == 404
    _role_with(db, "Viewer VP3", "vendor_payments.view")
    _make(db, "vv3@x.com", ["Viewer VP3"])
    h = _hdr(pclient, "vv3@x.com")
    assert pclient.get(f"{VP}/{p['id']}/pdf", headers=h).status_code == 403
    assert pclient.get(f"{VP}/{p['id']}", headers=h).status_code == 200


def test_flow_identities_every_step(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake, total="3500", number="F/1")
    vid = vendor_of(db, bill)
    identities(db, vid)
    adv = pay(pclient, padmin, body(vid, "1000")).json()  # advance
    identities(db, vid)
    b2 = confirm(pclient, padmin, fake, "F/2", "600")  # auto-paid from advance
    assert detail(pclient, padmin, b2["id"])["payment_status"] == "paid"
    identities(db, vid)
    pay(pclient, padmin, body(vid, "1000", [("bill", bill["id"], "1000")]))
    identities(db, vid)
    r = pclient.post(f"{URL}/{bill['id']}/cancel-and-correct", headers=padmin, json={})
    assert r.status_code == 200, r.text
    identities(db, vid)
    draft = r.json()["draft"]
    assert (
        pclient.post(f"{URL}/{draft['id']}/confirm", headers=padmin).status_code == 200
    )
    identities(db, vid)
    u = f"/api/crm/purchase-invoices/{draft['id']}/apply-advance"
    pclient.post(u, headers=padmin)
    identities(db, vid)
    assert (
        pclient.post(
            f"{VP}/{adv['id']}/cancel", headers=padmin, json={"reason": "r"}
        ).status_code
        == 200
    )
    identities(db, vid)
    assert db.scalar(select(func.count()).select_from(VendorPayment)) == 2


def test_due_date_before_bill_date_refused(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)  # invoice date 2026-11-02
    u = f"{URL}/{bill['id']}/due-date"
    r = pclient.patch(u, headers=padmin, json={"due_date": "2026-11-01"})
    assert r.status_code == 422
    assert r.json()["detail"] == "Due date can't be before the bill date"
    assert (
        pclient.patch(u, headers=padmin, json={"due_date": "2026-11-02"}).status_code
        == 200
    )
    assert (
        pclient.get(f"{URL}/{bill['id']}", headers=padmin).json()["due_date"]
        == "2026-11-02"
    )
