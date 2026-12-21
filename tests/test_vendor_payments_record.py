"""Recording vendor payments: allocations to bills / advance, caps, journals,
proof, list / detail, bill payment fields, due date, concurrency."""

import threading
import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.orm import Session

from app.accounting.models import Account, JournalEntry, JournalLine
from app.accounting.seed import seed_chart_of_accounts
from app.audit.models import AuditLog
from app.auth.models import User
from app.auth.service import create_user
from app.config import Settings
from app.files import service as files_svc
from app.invoice_ai.schema import ExtractedLine
from app.numbering.models import DocumentSequence
from app.payments import service as psvc
from app.purchases.models import PurchaseInvoice
from app.vendor_payments import allocations as alloc
from app.vendor_payments import router as vrouter
from app.vendor_payments import service as vsvc
from app.vendor_payments.models import (
    VendorPayment,
    VendorPaymentAllocation,
    VendorPaymentMove,
)
from app.vendor_payments.schemas import VendorPaymentIn
from app.vendors.models import Vendor
from tests.purchase_fixtures import URL, upload
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

D = Decimal
VP = "/api/crm/vendor-payments"
TODAY = date(2026, 12, 5)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(psvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(alloc, "today_ist", lambda: TODAY)


def _extracted(number, total, vendor="Digit Computers Pvt Ltd", gstin="default"):
    """A one-line bill with no GST: grand total = taxable = `total`."""
    from tests.purchase_fixtures import sample1

    base = sample1()
    upd = {
        "invoice_number": number,
        "total_taxable": str(total),
        "total_cgst": None,
        "total_sgst": None,
        "grand_total": str(total),
        "lines": [
            ExtractedLine(
                description="CORSAIR TC100 RELAXED FAB BLK/GREY CHAIR",
                part_code="CF-9010052-WW",
                hsn="94013900",
                quantity="1",
                unit="Nos",
                rate=str(total),
                taxable_value=str(total),
                total=str(total),
            )
        ],
    }
    if gstin is None:  # an unregistered other vendor
        upd.update(vendor_name=vendor, vendor_gstin=None, vendor_pan=None)
    return base.model_copy(update=upd)


def make_bill(pclient, padmin, fake, total="3500", number="B/1", **kw) -> dict:
    fake.result = _extracted(number, total, **kw)
    b = upload(pclient, padmin).json()
    r = pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin)
    assert r.status_code == 200, r.text
    return r.json()


def body(vendor_id, amount, allocations=(), mode="cash", **kw):
    return {
        "vendor_id": str(vendor_id),
        "payment_date": "2026-12-01",
        "mode": mode,
        "amount": str(amount),
        "allocations": [
            {"target": t, "id": str(i) if i else None, "amount": str(a)}
            for t, i, a in allocations
        ],
        **kw,
    }


def pay(client, hdr, b):
    return client.post(VP, headers=hdr, json=b)


def vendor_of(db, bill):
    return db.get(PurchaseInvoice, uuid.UUID(bill["id"])).vendor_id


def loc(r):
    assert r.status_code == 422, r.text
    return r.json()["detail"][0]["loc"]


def detail(pclient, padmin, bill_id):
    r = pclient.get(f"{URL}/{bill_id}", headers=padmin)
    assert r.status_code == 200, r.text
    return r.json()


def _entries(db, source_type, source_id):
    return db.scalars(
        select(JournalEntry)
        .where(
            JournalEntry.source_type == source_type,
            JournalEntry.source_id == uuid.UUID(str(source_id)),
        )
        .order_by(JournalEntry.posted_at)
        .execution_options(populate_existing=True)
    ).all()


def _amounts(entry):
    return {
        (ln.account.code, "Dr" if ln.debit else "Cr"): (ln.debit or ln.credit)
        for ln in entry.lines
    }


def _net(db, code, vendor_id, side):
    """Σ (credit - debit) for side 'cr', (debit - credit) for 'dr'."""
    expr = (
        JournalLine.credit - JournalLine.debit
        if side == "cr"
        else JournalLine.debit - JournalLine.credit
    )
    return D(
        db.scalar(
            select(func.coalesce(func.sum(expr), 0))
            .join(Account, Account.id == JournalLine.account_id)
            .where(Account.code == code, JournalLine.party_id == vendor_id)
        )
    )


# --- record ---------------------------------------------------------------------


def test_record_payment_full_bill(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    r = pay(pclient, padmin, body(vid, "3500", [("bill", bill["id"], "3500")]))
    assert r.status_code == 201, r.text
    j = r.json()
    assert j["number"] == "VPAY/26-27/00001"
    assert j["kind"] == "payment" and j["status"] == "active"
    assert j["vendor_name"] == "Digit Computers Pvt Ltd"
    assert j["amount"] == "3500.00" and j["proof_missing"] is False
    (a,) = j["allocations"]
    assert a["target"] == "bill" and a["amount"] == "3500.00"
    assert a["bill_number"] == bill["number"] and a["source"] == "manual"
    (m,) = j["moves"]
    assert m["from_target"] is None and m["to_target"] == "bill"

    d = detail(pclient, padmin, bill["id"])
    assert d["paid"] == "3500.00" and d["due"] == "0.00"
    assert d["payment_status"] == "paid" and d["vendor_advance"] == "0.00"

    (pay_e,) = _entries(db, "vendor_payment", j["id"])
    assert pay_e.entry_date == date(2026, 12, 1)
    assert _amounts(pay_e) == {("1400", "Dr"): D(3500), ("1000", "Cr"): D(3500)}
    adv = next(ln for ln in pay_e.lines if ln.account.code == "1400")
    assert adv.party_type == "vendor" and adv.party_id == vid
    mv = db.scalar(select(VendorPaymentMove))
    (mv_e,) = _entries(db, "vendor_payment_move", mv.id)
    assert mv_e.entry_date == date(2026, 12, 1)
    assert _amounts(mv_e) == {("2000", "Dr"): D(3500), ("1400", "Cr"): D(3500)}
    assert all(ln.party_type == "vendor" and ln.party_id == vid for ln in mv_e.lines)


def test_bank_modes_post_to_1010(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    j = pay(pclient, padmin, body(vid, "100", mode="upi", reference="UTR")).json()
    assert j["proof_missing"] is True
    (e,) = _entries(db, "vendor_payment", j["id"])
    assert _amounts(e) == {("1400", "Dr"): D(100), ("1010", "Cr"): D(100)}


def test_cheque_fields_kept_only_for_cheques(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    x = pay(
        pclient,
        padmin,
        body(vid, "10", mode="cheque", cheque_date="2026-12-02", bank_name="HDFC"),
    ).json()
    assert x["cheque_date"] == "2026-12-02" and x["bank_name"] == "HDFC"
    y = pay(
        pclient,
        padmin,
        body(vid, "10", mode="upi", cheque_date="2026-12-02", bank_name="HDFC"),
    ).json()
    assert y["cheque_date"] is None and y["bank_name"] is None


def test_part_payment_and_advance_remainder(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    r = pay(pclient, padmin, body(vid, "5000", [("bill", bill["id"], "3000")]))
    assert r.status_code == 201, r.text
    got = {(a["target"], a["amount"]) for a in r.json()["allocations"]}
    assert got == {("bill", "3000.00"), ("advance", "2000.00")}
    d = detail(pclient, padmin, bill["id"])
    assert d["paid"] == "3000.00" and d["due"] == "500.00"
    assert d["payment_status"] == "partly_paid"
    assert d["vendor_advance"] == "2000.00"
    assert [p["amount"] for p in d["payments"]] == ["3000.00"]
    # the advance is the cash outflow less what sits on the bill: 1400 = 2,000
    assert _net(db, "1400", vid, "dr") == D(2000)


def test_overpay_bill_refused(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    r = pay(pclient, padmin, body(vid, "9000", [("bill", bill["id"], "3501")]))
    assert loc(r) == ["body", "allocations", 0, "amount"]
    pay(pclient, padmin, body(vid, "3000", [("bill", bill["id"], "3000")]))
    r = pay(pclient, padmin, body(vid, "9000", [("bill", bill["id"], "501")]))
    assert loc(r) == ["body", "allocations", 0, "amount"]
    pay(pclient, padmin, body(vid, "500", [("bill", bill["id"], "500")]))
    r = pay(pclient, padmin, body(vid, "1", [("bill", bill["id"], "1")]))
    assert loc(r) == ["body", "allocations", 0, "id"]
    assert r.json()["detail"][0]["msg"] == "Bill is already paid"


def test_allocations_over_amount_and_listed_twice_refused(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    r = pay(pclient, padmin, body(vid, "1000", [("bill", bill["id"], "1001")]))
    assert loc(r) == ["body", "allocations"]
    r = pay(
        pclient,
        padmin,
        body(vid, "1000", [("bill", bill["id"], "10"), ("bill", bill["id"], "10")]),
    )
    assert loc(r) == ["body", "allocations", 1, "id"]


def test_pay_cancelled_or_draft_bill_refused(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake, number="B/CANCEL")
    vid = vendor_of(db, bill)
    fake.result = _extracted("B/DRAFT", "100")
    draft = upload(pclient, padmin).json()
    r = pay(pclient, padmin, body(vid, "10", [("bill", draft["id"], "10")]))
    assert loc(r) == ["body", "allocations", 0, "id"]
    c = pclient.post(f"{URL}/{bill['id']}/cancel", headers=padmin, json={})
    assert c.status_code == 200, c.text
    r = pay(pclient, padmin, body(vid, "10", [("bill", bill["id"], "10")]))
    assert loc(r) == ["body", "allocations", 0, "id"]
    r = pay(pclient, padmin, body(vid, "10", [("bill", str(uuid.uuid4()), "10")]))
    assert loc(r) == ["body", "allocations", 0, "id"]
    assert db.scalar(select(func.count()).select_from(VendorPayment)) == 0


def test_bill_of_other_vendor_refused(pclient, padmin, db, fake):
    mine = make_bill(pclient, padmin, fake, number="B/MINE")
    other = make_bill(
        pclient, padmin, fake, number="B/OTHER", vendor="Shri Infotech", gstin=None
    )
    assert vendor_of(db, mine) != vendor_of(db, other)
    r = pay(
        pclient,
        padmin,
        body(vendor_of(db, mine), "10", [("bill", other["id"], "10")]),
    )
    assert loc(r) == ["body", "allocations", 0, "id"]


def test_opening_allocation_refused_without_opening_due(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    r = pay(pclient, padmin, body(vid, "10", [("opening", None, "10")]))
    assert loc(r) == ["body", "allocations", 0, "amount"]
    assert r.json()["detail"][0]["msg"] == "No opening balance due"


def test_date_and_vendor_rules(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    r = pay(pclient, padmin, body(vid, "10", payment_date="2026-12-06"))
    assert loc(r) == ["body", "payment_date"]
    r = pay(pclient, padmin, body(vid, "10", payment_date="2025-03-31"))
    assert loc(r) == ["body", "payment_date"]
    r = pay(pclient, padmin, body(uuid.uuid4(), "10"))
    assert loc(r) == ["body", "vendor_id"]
    r = pay(pclient, padmin, body(vid, "0"))
    assert r.status_code == 422


def test_identities(pclient, padmin, db, fake):
    b1 = make_bill(pclient, padmin, fake, total="3500", number="B/1")
    b2 = make_bill(pclient, padmin, fake, total="2000", number="B/2")
    vid = vendor_of(db, b1)
    pay(pclient, padmin, body(vid, "5000", [("bill", b1["id"], "3000")]))
    pay(pclient, padmin, body(vid, "700", [("bill", b2["id"], "700")]))
    pay(pclient, padmin, body(vid, "100", mode="upi"))
    d1, d2 = detail(pclient, padmin, b1["id"]), detail(pclient, padmin, b2["id"])
    dues = D(d1["due"]) + D(d2["due"])
    assert dues == D(500) + D(1300)
    assert _net(db, "2000", vid, "cr") == dues
    assert _net(db, "1400", vid, "dr") == D(2000) + D(100)
    assert d1["vendor_advance"] == "2100.00"
    assert alloc.vendor_advance(db, vid) == D(2100)
    assert alloc.vendor_due(db, vid) == dues


def test_figures_and_overdue(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)  # invoice 2026-11-02, no terms
    vid = vendor_of(db, bill)
    inv = db.get(PurchaseInvoice, uuid.UUID(bill["id"]))
    assert alloc.bill_settled(db, inv.id) == D(0)
    assert alloc.vendor_overdue(db, vid, TODAY) == D(0)  # no due date
    inv.due_date = date(2026, 12, 4)
    db.flush()
    assert alloc.vendor_overdue(db, vid, TODAY) == D(3500)
    inv.due_date = TODAY  # due today is not overdue
    db.flush()
    assert alloc.vendor_overdue(db, vid, TODAY) == D(0)
    assert alloc.vendor_opening_due(db, vid) == D(0)
    assert alloc.bill_payment_status(inv, D(0)) == "unpaid"
    assert alloc.bill_payment_status(inv, D(1)) == "partly_paid"
    assert alloc.bill_payment_status(inv, D(3500)) == "paid"


def test_move_and_add_require_locked_payment(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    j = pay(pclient, padmin, body(vid, "100")).json()
    db.expire_all()
    p = db.get(VendorPayment, uuid.UUID(j["id"]))
    # a fresh transaction: the lock taken while recording is gone
    db.commit()
    with pytest.raises(ValueError, match="must be locked"):
        alloc.add(db, None, p, D(10), "advance", source="manual")


def test_posting_failure_rolls_back(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    acct = db.scalar(select(Account).where(Account.code == "1400"))
    acct.is_active = False
    db.commit()
    with pytest.raises(ValueError, match="[Ii]nactive|Unknown"):
        pay(pclient, padmin, body(vid, "100", [("bill", bill["id"], "100")]))
    db.rollback()
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(VendorPayment)) == 0
    assert db.scalar(select(func.count()).select_from(VendorPaymentAllocation)) == 0
    assert (
        db.scalar(
            select(func.count())
            .select_from(JournalEntry)
            .where(JournalEntry.source_type.like("vendor_payment%"))
        )
        == 0
    )
    acct.is_active = True
    db.commit()
    r = pay(pclient, padmin, body(vid, "100", [("bill", bill["id"], "100")]))
    assert r.json()["number"] == "VPAY/26-27/00001"


def test_create_is_audited(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    j = pay(
        pclient, padmin, body(vendor_of(db, bill), "10", [("bill", bill["id"], "10")])
    ).json()
    actions = set(
        db.scalars(
            select(AuditLog.action).where(AuditLog.entity_id == uuid.UUID(j["id"]))
        )
    )
    assert {"vendor_payment.create", "vendor_payment.allocate"} <= actions


# --- proof ----------------------------------------------------------------------


def put_proof(client, hdr, pid, data, name="proof.png"):
    return client.put(
        f"{VP}/{pid}/proof",
        headers=hdr,
        files={"file": (name, data, "application/octet-stream")},
    )


def test_proof_upload_rules(pclient, padmin, db, fake, monkeypatch):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    cash = pay(pclient, padmin, body(vid, "100")).json()
    assert cash["proof_missing"] is False
    upi = pay(pclient, padmin, body(vid, "100", mode="upi")).json()
    assert upi["proof_missing"] is True and upi["proof"] is None
    r = put_proof(pclient, padmin, upi["id"], PNG)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["proof_missing"] is False
    assert j["proof"]["content_type"] == "image/png"
    got = pclient.get(f"{VP}/{upi['id']}/proof", headers=padmin)
    assert got.status_code == 200 and got.content == PNG
    assert (
        db.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(
                AuditLog.entity_id == uuid.UUID(upi["id"]),
                AuditLog.action == "vendor_payment.proof",
            )
        )
        == 1
    )
    # bad type / empty / too big -> 422 at body.file, payment unchanged
    good = j["proof"]["id"]
    r = put_proof(pclient, padmin, upi["id"], b"not an image", name="x.txt")
    assert loc(r) == ["body", "file"]
    r = put_proof(pclient, padmin, upi["id"], b"", name="empty.png")
    assert loc(r) == ["body", "file"]
    small = Settings(max_upload_mb=1)
    monkeypatch.setattr(vrouter, "get_settings", lambda: small)
    monkeypatch.setattr(files_svc, "get_settings", lambda: small)
    big = b"%PDF-" + b"0" * (1024 * 1024)
    r = put_proof(pclient, padmin, upi["id"], big, name="big.pdf")
    assert loc(r) == ["body", "file"]
    monkeypatch.undo()
    again = pclient.get(f"{VP}/{upi['id']}", headers=padmin).json()
    assert again["proof"]["id"] == good
    r = pclient.delete(f"{VP}/{upi['id']}/proof", headers=padmin)
    assert r.status_code == 200 and r.json()["proof_missing"] is True
    assert pclient.get(f"{VP}/{upi['id']}/proof", headers=padmin).status_code == 404
    assert pclient.get(f"{VP}/{uuid.uuid4()}", headers=padmin).status_code == 404
    # a payment is never deleted
    assert pclient.delete(f"{VP}/{upi['id']}", headers=padmin).status_code == 405


# --- list / detail / permissions ------------------------------------------------


def test_list_filters_and_permissions(pclient, padmin, db, fake):
    b1 = make_bill(pclient, padmin, fake, number="B/1")
    b2 = make_bill(
        pclient, padmin, fake, number="B/2", vendor="Shri Infotech", gstin=None
    )
    v1, v2 = vendor_of(db, b1), vendor_of(db, b2)
    a = pay(
        pclient,
        padmin,
        body(v1, "100", [("bill", b1["id"], "100")], reference="UTR-ALPHA", mode="upi"),
    ).json()
    b = pay(
        pclient,
        padmin,
        body(v2, "50", payment_date="2026-11-20", mode="bank_transfer"),
    ).json()
    c = pay(pclient, padmin, body(v1, "70")).json()
    put_proof(pclient, padmin, a["id"], PNG)

    def ids(**q):
        r = pclient.get(VP, headers=padmin, params=q)
        assert r.status_code == 200, r.text
        return [x["id"] for x in r.json()["items"]]

    assert ids() == [c["id"], a["id"], b["id"]]  # newest payment date first
    assert set(ids(vendor_id=str(v1))) == {a["id"], c["id"]}
    assert ids(mode="bank_transfer") == [b["id"]]
    assert ids(date_from="2026-11-25") == [c["id"], a["id"]]
    assert ids(date_to="2026-11-25") == [b["id"]]
    assert ids(proof_missing="true") == [b["id"]]
    assert set(ids(proof_missing="false")) == {a["id"], c["id"]}
    assert ids(q="UTR-ALPHA") == [a["id"]]
    assert ids(q="Shri") == [b["id"]]
    assert ids(q=a["number"]) == [a["id"]]
    assert ids(status="cancelled") == []
    page = pclient.get(VP, headers=padmin, params={"limit": 1}).json()
    assert page["total"] == 3 and len(page["items"]) == 1
    row = next(
        x for x in pclient.get(VP, headers=padmin).json()["items"] if x["id"] == a["id"]
    )
    assert row["vendor_name"] == "Digit Computers Pvt Ltd"
    assert row["applied_to"] == [
        {"target": "bill", "number": b1["number"], "amount": "100.00"}
    ]

    _make(db, "emp@x.com", ["Employee"])
    _make(db, "pm@x.com", ["Purchase Manager"])
    none, pm = _hdr(pclient, "emp@x.com"), _hdr(pclient, "pm@x.com")
    assert pclient.get(VP, headers=none).status_code == 403
    assert pclient.get(f"{VP}/{a['id']}", headers=none).status_code == 403
    assert pay(pclient, none, body(v1, "1")).status_code == 403
    assert put_proof(pclient, none, a["id"], PNG).status_code == 403
    assert pclient.get(VP, headers=pm).status_code == 200
    assert pay(pclient, pm, body(v1, "1")).status_code == 201


def test_bill_detail_payment_fields(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    d = detail(pclient, padmin, bill["id"])
    assert d["paid"] == "0.00" and d["settled"] == "0.00" and d["due"] == "3500.00"
    assert d["payment_status"] == "unpaid" and d["overdue"] is False
    assert d["payments"] == [] and d["vendor_advance"] == "0.00"
    pay(pclient, padmin, body(vid, "1000", [("bill", bill["id"], "1000")]))
    pay(pclient, padmin, body(vid, "500", [("bill", bill["id"], "500")], mode="upi"))
    d = detail(pclient, padmin, bill["id"])
    assert d["paid"] == "1500.00" and d["due"] == "2000.00"
    assert [(p["amount"], p["mode"]) for p in d["payments"]] == [
        ("1000.00", "cash"),
        ("500.00", "upi"),
    ]
    assert d["payments"][0]["number"] == "VPAY/26-27/00001"
    inv = db.get(PurchaseInvoice, uuid.UUID(bill["id"]))
    inv.due_date = date(2026, 11, 30)
    db.flush()
    assert detail(pclient, padmin, bill["id"])["overdue"] is True
    # a draft carries no payment figures
    fake.result = _extracted("B/D", "10")
    dr = upload(pclient, padmin).json()
    dd = detail(pclient, padmin, dr["id"])
    assert dd["paid"] is None and dd["due"] is None and dd["payment_status"] is None
    assert dd["overdue"] is False and dd["payments"] is None
    # payments hidden without vendor_payments.view
    _make(db, "inv@x.com", ["Inventory Manager"])  # purchases.view only
    d2 = pclient.get(f"{URL}/{bill['id']}", headers=_hdr(pclient, "inv@x.com"))
    assert d2.status_code == 200
    assert d2.json()["payments"] is None and d2.json()["paid"] == "1500.00"


def test_purchase_list_payment_status(pclient, padmin, db, fake):
    unpaid = make_bill(pclient, padmin, fake, number="L/1", total="100")
    part = make_bill(pclient, padmin, fake, number="L/2", total="200")
    paid = make_bill(pclient, padmin, fake, number="L/3", total="300")
    late = make_bill(pclient, padmin, fake, number="L/4", total="400")
    vid = vendor_of(db, unpaid)
    pay(pclient, padmin, body(vid, "50", [("bill", part["id"], "50")]))
    pay(pclient, padmin, body(vid, "300", [("bill", paid["id"], "300")]))
    db.get(PurchaseInvoice, uuid.UUID(late["id"])).due_date = date(2026, 12, 1)
    db.get(PurchaseInvoice, uuid.UUID(part["id"])).due_date = date(2099, 1, 1)
    db.flush()

    def ids(**q):
        r = pclient.get(URL, headers=padmin, params={"status": "all", **q})
        assert r.status_code == 200, r.text
        return {x["id"] for x in r.json()["items"]}

    assert ids(payment_status="unpaid") == {unpaid["id"]}
    assert ids(payment_status="partly_paid") == {part["id"]}
    assert ids(payment_status="paid") == {paid["id"]}
    assert ids(payment_status="overdue") == {late["id"]}
    rows = {x["id"]: x for x in pclient.get(URL, headers=padmin).json()["items"]}
    assert rows[unpaid["id"]]["payment_status"] == "unpaid"
    assert rows[late["id"]]["payment_status"] == "overdue"
    assert rows[part["id"]]["payment_status"] == "partly_paid"
    assert rows[paid["id"]]["payment_status"] == "paid"
    assert rows[part["id"]]["due"] == "150.00"


# --- due date -------------------------------------------------------------------


def test_edit_bill_due_date(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    u = f"{URL}/{bill['id']}/due-date"
    r = pclient.patch(u, headers=padmin, json={"due_date": "2026-12-20"})
    assert r.status_code == 200, r.text
    assert r.json()["due_date"] == "2026-12-20"
    audit = db.scalar(
        select(AuditLog).where(
            AuditLog.entity_id == uuid.UUID(bill["id"]),
            AuditLog.action == "purchase_invoice.due_date",
        )
    )
    assert audit is not None and audit.after["due_date"] == "2026-12-20"
    r = pclient.patch(u, headers=padmin, json={"due_date": None})
    assert r.status_code == 200 and r.json()["due_date"] is None
    # drafts can't take one
    fake.result = _extracted("B/D", "10")
    dr = upload(pclient, padmin).json()
    r = pclient.patch(
        f"{URL}/{dr['id']}/due-date", headers=padmin, json={"due_date": "2026-12-20"}
    )
    assert r.status_code == 422
    r = pclient.patch(
        f"{URL}/{uuid.uuid4()}/due-date", headers=padmin, json={"due_date": None}
    )
    assert r.status_code == 404
    _make(db, "emp@x.com", ["Employee"])
    r = pclient.patch(
        u, headers=_hdr(pclient, "emp@x.com"), json={"due_date": "2026-12-20"}
    )
    assert r.status_code == 403


# --- concurrency ----------------------------------------------------------------


def test_concurrent_payments_cannot_overpay_bill(engine, monkeypatch):
    """Two payments of a bill's full due at the same moment, posting on: the
    bill row lock makes the second see the first's allocation."""
    monkeypatch.setattr(psvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(alloc, "today_ist", lambda: TODAY)
    tag = uuid.uuid4().hex[:8]
    when = date(2025, 6, 2)  # its own fiscal year's VPAY series
    with Session(engine) as s:
        had_accounts = set(s.scalars(select(Account.id)))
        seed_chart_of_accounts(s)
        su = create_user(
            s, f"su{tag}@x.com", "Root", "correct horse battery", is_superadmin=True
        )
        su.created_at = su.created_at.replace(year=2000)  # the oldest: posts
        v = Vendor(name=f"Race Vendor {tag}")
        s.add(v)
        s.flush()
        bill = PurchaseInvoice(
            number=f"PI/RACE-{tag}",
            status="confirmed",
            vendor_id=v.id,
            invoice_date=when,
            grand_total=D(1000),
            created_by=su.id,
        )
        s.add(bill)
        s.commit()
        vid, bid, suid = v.id, bill.id, su.id

    data = VendorPaymentIn.model_validate(
        {
            "vendor_id": str(vid),
            "payment_date": when.isoformat(),
            "mode": "cash",
            "amount": "1000",
            "allocations": [{"target": "bill", "id": str(bid), "amount": "1000"}],
        }
    )
    monkeypatch.setattr(vsvc, "check_payment_date", lambda d: None)
    start = threading.Barrier(2)
    results: dict[str, object] = {}

    def worker(name):
        try:
            with Session(engine) as s:
                start.wait(10)
                p = vsvc.record_payment(s, None, data)
                s.commit()
                results[name] = p.id
        except BaseException as e:  # noqa: BLE001 - surfaced below
            results[name] = e

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("A", "B")]
    pids: list[uuid.UUID] = []
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not any(t.is_alive() for t in threads), "deadlock / hang"
        ok = [x for x in results.values() if isinstance(x, uuid.UUID)]
        errs = [x for x in results.values() if not isinstance(x, uuid.UUID)]
        assert len(ok) == 1 and len(errs) == 1, results
        assert isinstance(errs[0], alloc.PaymentError), results
        assert errs[0].status_code == 422
        assert str(errs[0]) == "Bill is already paid"
        with Session(engine) as s:
            assert alloc.bill_paid(s, bid) == D(1000)
            assert (
                s.scalar(
                    select(func.count())
                    .select_from(VendorPayment)
                    .where(VendorPayment.vendor_id == vid)
                )
                == 1
            )
            n = s.scalar(
                select(func.count())
                .select_from(JournalEntry)
                .where(
                    JournalEntry.source_type.in_(
                        ("vendor_payment", "vendor_payment_move")
                    ),
                    JournalEntry.posted_by_id == suid,
                )
            )
            assert n == 2  # the payment and its move to the bill
    finally:
        with Session(engine) as s:
            pids = list(
                s.scalars(
                    select(VendorPayment.id).where(VendorPayment.vendor_id == vid)
                )
            )
            jids = list(
                s.scalars(
                    select(JournalEntry.id).where(JournalEntry.posted_by_id == suid)
                )
            )
        with Session(engine) as s:
            s.execute(text("SET LOCAL session_replication_role = replica"))
            s.execute(delete(JournalLine).where(JournalLine.entry_id.in_(jids)))
            s.execute(delete(JournalEntry).where(JournalEntry.id.in_(jids)))
            s.execute(
                delete(AuditLog).where(
                    or_(
                        AuditLog.entity_id.in_([*pids, *jids, bid, suid]),
                        AuditLog.actor_id == suid,
                    )
                )
            )
            s.commit()
        with Session(engine) as s:
            s.execute(
                delete(VendorPaymentMove).where(VendorPaymentMove.payment_id.in_(pids))
            )
            s.execute(
                delete(VendorPaymentAllocation).where(
                    VendorPaymentAllocation.payment_id.in_(pids)
                )
            )
            s.execute(delete(VendorPayment).where(VendorPayment.id.in_(pids)))
            s.execute(delete(PurchaseInvoice).where(PurchaseInvoice.id == bid))
            s.execute(delete(Vendor).where(Vendor.id == vid))
            s.execute(delete(User).where(User.id == suid))
            s.execute(delete(Account).where(Account.id.not_in(had_accounts)))
            s.execute(
                delete(DocumentSequence).where(
                    DocumentSequence.doc_type.in_(["vendor_payment", "journal"]),
                    DocumentSequence.fiscal_year == "2025-26",
                )
            )
            s.commit()
