"""Backfill of vendor payments, their moves, opening balances and settlements:
history created with posting off ends up with the journals live posting gives."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from app.accounting import posting
from app.accounting.models import JournalEntry
from app.auth.service import create_user
from app.openings import service as open_service
from app.purchases.models import PurchaseInvoice
from app.settlements import service as set_service
from app.settlements.models import DocumentSettlement
from app.vendor_payments import allocations as valloc
from app.vendor_payments import service as vsvc
from app.vendor_payments.models import VendorPaymentMove
from tests.helpers_sales import make_ctx
from tests.purchase_fixtures import URL, upload
from tests.test_backfill_journals import (
    _balances,
    _count,
    _delta,
    _entry,
    _per_source,
    _posting_off,
)
from tests.test_openings import put_c, put_v
from tests.test_payments_hooks import cust, fixed_today, issue_ok, opened  # noqa: F401
from tests.test_payments_hooks import pay as cpay
from tests.test_quotations import seeded  # noqa: F401
from tests.test_settlements import settle_bill, settle_inv
from tests.test_vendor_payments_record import (
    VP,
    _extracted,
    body,
    pay,
    vendor_of,
)

D = Decimal
NEW = ("vendor_payment", "vendor_payment_move", "party_opening", "settlement")


@pytest.fixture
def ctx(pclient, client, db, seeded, padmin):  # noqa: F811
    create_user(db, "root@x.com", "Root", "correct horse battery", is_superadmin=True)
    c = make_ctx(client, db)
    c.padmin = padmin
    return c


def _off2(m):
    nothing = lambda *a, **k: None
    _posting_off(m)
    m.setattr(vsvc, "post_vendor_payment", nothing)
    m.setattr(vsvc, "reverse_source", nothing)
    m.setattr(valloc, "post_vendor_move", nothing)
    m.setattr(set_service, "post_settlement", nothing)
    m.setattr(set_service, "reverse_source", nothing)
    m.setattr(open_service, "post_party_opening", nothing)


def bill_for(pclient, h, db, fake, total, number, vid=None, name="Vend"):
    """A confirmed bill; with `vid`, for that existing vendor."""
    fake.result = _extracted(number, total, vendor=name, gstin=None)
    b = upload(pclient, h).json()
    if vid is not None:
        d = db.get(PurchaseInvoice, uuid.UUID(b["id"]))
        d.corrected = {"data": d.extracted, "vendor_id": str(vid)}
        db.commit()
    r = pclient.post(f"{URL}/{b['id']}/confirm", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def history(pclient, client, db, ctx, fake, tag):
    """Vendor: replaced opening, payments (applied to bill, opening, advance),
    auto-pay, bill cancel, cancelled payment, settled and undone settlement.
    Customer: opening credit and a settled invoice. Returns (vendor id,
    customer)."""
    h = ctx.padmin
    name = f"Vend {tag}"
    b1 = bill_for(pclient, h, db, fake, "3000", f"{tag}-1", name=name)
    vid = vendor_of(db, b1)
    assert put_v(pclient, h, vid, "we_owe", "5000").status_code == 200
    assert put_v(pclient, h, vid, "we_owe", "6000", "2026-05-01").status_code == 200
    r = pay(pclient, h, body(vid, "4000", [("bill", b1["id"], "3000")]))  # 1000 adv
    assert r.status_code == 201, r.text
    p2 = pay(pclient, h, body(vid, "1000", [("opening", None, "1000")])).json()
    p3 = pay(pclient, h, body(vid, "700", mode="upi")).json()
    cx = pclient.post(f"{VP}/{p3['id']}/cancel", headers=h, json={"reason": "bad"})
    assert cx.status_code == 200, cx.text
    b2 = bill_for(pclient, h, db, fake, "1500", f"{tag}-2", vid, name)  # auto-pay
    assert settle_bill(pclient, h, b2["id"], "100").status_code == 201
    s2 = settle_bill(pclient, h, b2["id"], "50").json()
    u = pclient.post(f"/api/crm/settlements/{s2['id']}/undo", headers=h, json={})
    assert u.status_code == 200, u.text
    c1 = pclient.post(f"{URL}/{b1['id']}/cancel", headers=h, json={"reason": "dup"})
    assert c1.status_code == 200, c1.text
    assert p2["id"]
    # customer: opening credit, invoice paid part and settled
    c = cust(db)
    assert put_c(client, ctx.hdr, c.id, "credit", "400").status_code == 200
    e = opened(client, db, ctx, c, qty="3")
    inv = issue_ok(client, ctx, e, "2")
    cpay(client, ctx, c, "1950", [("invoice", inv["id"], "1950")])
    assert settle_inv(client, ctx.hdr, inv["id"], "50").status_code == 201
    return vid, c


@pytest.fixture
def unposted(pclient, client, db, ctx, fake, monkeypatch):
    with monkeypatch.context() as m:
        _off2(m)
        out = history(pclient, client, db, ctx, fake, "A")
    assert _count(db) == 0
    return out


def test_backfill_round2_matches_live(pclient, client, db, ctx, fake, unposted):
    vid, c = unposted
    report = posting.backfill(db, None)
    back = _per_source(db)
    before = _balances(db)
    vid2, c2 = history(pclient, client, db, ctx, fake, "B")  # posting on
    live_delta = _delta(_balances(db), before)
    assert before == live_delta
    assert _balances(db, vid) == _balances(db, vid2)
    assert _balances(db, c.id) == _balances(db, c2.id)
    live_only = {s: n - back[s] for s, n in _per_source(db).items()}
    # the replaced vendor opening has 3 entries live (old, reversal, new)
    assert live_only.pop("party_opening") == 4 and back["party_opening"] == 2
    assert live_only == {s: n for s, n in back.items() if s != "party_opening"}
    for s in NEW:
        assert back[s] > 0, s
        assert report.posted.get(s, 0) + report.reversed.get(s, 0) == back[s]
    # replaced opening: one entry for the live opening
    assert report.reversed["settlement"] == 1
    assert report.reversed["vendor_payment"] == 1


def test_backfill_round2_idempotent(db, unposted):
    first = posting.backfill(db, None)
    n = _count(db)
    assert n == sum(first.posted.values()) + sum(first.reversed.values())
    second = posting.backfill(db, None)
    assert second.posted == {} and second.reversed == {}
    assert _count(db) == n


def test_backfill_round2_dry_run(db, unposted):
    report = posting.backfill(db, None, dry_run=True)
    assert report.posted["vendor_payment"] == 3  # two payments + cancelled one
    assert report.total_debit == report.total_credit > 0
    assert _count(db) == 0


def _bill(db, number):
    return db.scalar(select(PurchaseInvoice).where(PurchaseInvoice.number == number))


def test_backfill_round2_dates(pclient, client, db, ctx, fake, monkeypatch):
    h = ctx.padmin
    with monkeypatch.context() as m:
        _off2(m)
        b = bill_for(pclient, h, db, fake, "3000", "D-1", name="Vend D")
        vid = vendor_of(db, b)
        put_v(pclient, h, vid, "advance", "500", "2026-04-01")
        p = pay(pclient, h, body(vid, "1000", [("bill", b["id"], "400")])).json()
        p3 = pay(pclient, h, body(vid, "700")).json()
        pclient.post(f"{VP}/{p3['id']}/cancel", headers=h, json={"reason": "x"})
        s = settle_bill(pclient, h, b["id"], "50").json()
        pclient.post(f"/api/crm/settlements/{s['id']}/undo", headers=h, json={})
    stamp = datetime(2026, 12, 4, 20, 0, tzinfo=UTC)  # 2026-12-05 01:30 IST
    stamp2 = datetime(2026, 12, 6, 20, 0, tzinfo=UTC)  # 2026-12-07 IST
    db.execute(
        update(DocumentSettlement)
        .where(DocumentSettlement.id == uuid.UUID(s["id"]))
        .values(created_at=stamp, reversed_at=stamp2)
    )
    from app.vendor_payments.models import VendorPayment

    db.execute(
        update(VendorPayment)
        .where(VendorPayment.id == uuid.UUID(p3["id"]))
        .values(cancelled_at=stamp2)
    )
    db.commit()
    posting.backfill(db, None)
    db.expire_all()
    pid = uuid.UUID(p["id"])
    assert _entry(db, "vendor_payment", pid).entry_date == date(2026, 12, 1)
    (mv,) = [
        m
        for m in db.scalars(
            select(VendorPaymentMove).where(VendorPaymentMove.payment_id == pid)
        )
        if m.to_target == "bill"
    ]
    assert _entry(db, "vendor_payment_move", mv.id).entry_date == date(2026, 12, 1)
    assert _entry(db, "settlement", uuid.UUID(s["id"])).entry_date == date(2026, 12, 5)
    rev = _entry(db, "settlement", uuid.UUID(s["id"]), reversal=True)
    assert rev.entry_date == date(2026, 12, 7)
    prev = _entry(db, "vendor_payment", uuid.UUID(p3["id"]), reversal=True)
    assert prev.entry_date == date(2026, 12, 7)
    op = db.scalar(
        select(JournalEntry).where(JournalEntry.source_type == "party_opening")
    )
    assert op.entry_date == date(2026, 4, 1)
    assert _count(db) > 0


def test_backfill_over_live_postings_skips_all(pclient, client, db, ctx, fake):
    history(pclient, client, db, ctx, fake, "L")  # posting on
    n = _count(db)
    assert n > 0
    report = posting.backfill(db, None)
    assert report.posted == {} and report.reversed == {}
    assert report.skipped > 0
    assert _count(db) == n
