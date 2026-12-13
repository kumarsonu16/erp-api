"""Backfill: history created with posting off ends up with the same journals
as the same history posted live."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select, update

from app.accounting import posting
from app.accounting.models import Account, JournalEntry, JournalLine
from app.auth.service import create_user
from app.invoices import service as isvc
from app.invoices.models import SalesInvoice, SalesInvoiceLine
from app.opening_stock import service as os_service
from app.payments import allocations as alloc
from app.payments import service as psvc
from app.payments.models import CustomerPayment, PaymentAllocationMove
from app.purchases import service as pur_service
from tests.helpers_sales import make_ctx
from tests.purchase_fixtures import fake, pclient, pstorage, upload  # noqa: F401
from tests.test_invoices_issue import draft, issue
from tests.test_opening_stock import _cancel as _os_cancel
from tests.test_opening_stock import _confirm as _os_confirm
from tests.test_opening_stock import _draft as _os_draft
from tests.test_opening_stock import _line as _os_line
from tests.test_opening_stock import _product as _os_product
from tests.test_payments_credit_refund import cancel, cancel_refund, refund
from tests.test_payments_hooks import (  # noqa: F401
    cancel_inv,
    cust,
    fixed_today,
    issue_ok,
    opened,
    pay,
)
from tests.test_posting_purchases import _bill
from tests.test_posting_purchases import _cancel as _pi_cancel
from tests.test_posting_purchases import _confirm as _pi_confirm
from tests.test_quotations import seeded  # noqa: F401

D = Decimal


@pytest.fixture
def ctx(pclient, client, db, seeded):  # noqa: F811
    create_user(db, "root@x.com", "Root", "correct horse battery", is_superadmin=True)
    return make_ctx(client, db)


def _posting_off(m):
    nothing = lambda *a, **k: None
    for mod, names in (
        (pur_service, ("post_purchase_invoice", "reverse_source")),
        (isvc, ("post_sales_invoice", "reverse_source")),
        (psvc, ("post_receipt", "post_refund", "reverse_source")),
        (alloc, ("post_move",)),
        (os_service, ("post_opening_stock", "reverse_source")),
    ):
        for n in names:
            m.setattr(mod, n, nothing)


def history(client, db, ctx, fake, tag):  # noqa: F811
    """Every document type, incl. cancelled ones and moves. Returns the
    customer."""
    c = cust(db)
    e = opened(client, db, ctx, c, qty="6")
    pay(client, ctx, c, "2000", [("order", e.o["id"], "2000")], day="2026-12-01")
    inv = issue_ok(client, ctx, e, "3")  # auto_issue move
    p2 = pay(client, ctx, c, "1000", [("invoice", inv["id"], "1000")], day="2026-12-04")
    p3 = pay(client, ctx, c, "700", mode="upi", day="2026-12-05")  # cancelled
    assert cancel(client, ctx, p3["id"]).status_code == 200
    pay(client, ctx, c, "900", day="2026-12-05")
    r1 = refund(client, ctx, c, "300", day="2026-12-05").json()
    r2 = refund(client, ctx, c, "100", day="2026-12-05").json()
    assert cancel_refund(client, ctx, r2["id"]).status_code == 200
    inv2 = issue_ok(client, ctx, e, "1")
    cancel_inv(client, ctx, inv2["id"])
    assert r1["id"] and p2["id"]
    # purchases and opening stock
    for n, cancelled in ((1, False), (2, True)):
        fake.result = _bill(invoice_number=f"{tag}-{n}")
        b = upload(client, ctx.hdr).json()
        rr = _pi_confirm(client, ctx.hdr, b["id"])
        assert rr.status_code == 200, rr.text
        if cancelled:
            assert _pi_cancel(client, ctx.hdr, b["id"], "dup").status_code == 200
    for n, cancelled in ((1, False), (2, True)):
        pr = _os_product(db, f"Item {tag}{n}")
        d = _os_draft(client, ctx, [_os_line(pr, "5", "100")], entry_date="2026-10-01")
        assert _os_confirm(client, ctx, d["id"]).status_code == 200
        if cancelled:
            assert _os_cancel(client, ctx, d["id"], "oops").status_code == 200
    return c


def _balances(db, customer_id=None):
    q = (
        select(Account.code, func.sum(JournalLine.debit - JournalLine.credit))
        .join(Account, Account.id == JournalLine.account_id)
        .group_by(Account.code)
    )
    if customer_id is not None:
        q = q.where(JournalLine.party_id == customer_id)
    return {k: v for k, v in db.execute(q) if v}


def _delta(after, before):
    return {
        k: after.get(k, 0) - before.get(k, 0)
        for k in set(after) | set(before)
        if after.get(k, 0) != before.get(k, 0)
    }


def _count(db):
    return db.scalar(select(func.count()).select_from(JournalEntry))


@pytest.fixture
def unposted(client, db, ctx, fake, monkeypatch):  # noqa: F811
    with monkeypatch.context() as m:
        _posting_off(m)
        c = history(client, db, ctx, fake, "A")
    assert _count(db) == 0
    return c


def _per_source(db):
    return {
        s: db.scalar(
            select(func.count())
            .select_from(JournalEntry)
            .where(JournalEntry.source_type == s)
        )
        for s in posting.SOURCE_TYPES
    }


def test_backfill_matches_live_posting(client, db, ctx, fake, unposted):  # noqa: F811
    report = posting.backfill(db, None)
    after_backfill = _per_source(db)
    before = _balances(db)
    live = history(client, db, ctx, fake, "B")  # same history, posting on
    live_delta = _delta(_balances(db), before)
    assert _balances(db, unposted.id) == _balances(db, live.id)
    # the backfill produced exactly what live posting produced (per account)
    assert before == live_delta
    # ... and the same number of entries per source
    live_only = {s: n - after_backfill[s] for s, n in _per_source(db).items()}
    assert live_only == after_backfill
    for s, n in after_backfill.items():
        assert report.posted.get(s, 0) + report.reversed.get(s, 0) == n
    assert report.posted == EXPECTED_POSTED
    assert report.reversed == EXPECTED_REVERSED
    assert report.skipped == EXPECTED_SKIPPED
    moves = db.scalar(
        select(func.count())
        .select_from(PaymentAllocationMove)
        .join(CustomerPayment, CustomerPayment.id == PaymentAllocationMove.payment_id)
        .where(CustomerPayment.customer_id == unposted.id)
    )
    assert moves == 9


# Customer history: 2 invoices (1 cancelled), 4 receipts (1 cancelled), 2 refunds
# (1 cancelled), 2 purchase bills and 2 opening stock entries (1 cancelled each).
EXPECTED_POSTED = {
    "purchase_invoice": 2,
    "opening_stock": 2,
    "sales_invoice": 2,
    "sales_invoice_cost": 2,
    "customer_payment": 4,
    "customer_refund": 2,
    "payment_move": 2,
}
EXPECTED_REVERSED = {
    "purchase_invoice": 1,
    "opening_stock": 1,
    "sales_invoice": 1,
    "sales_invoice_cost": 1,
    "customer_payment": 1,
    "customer_refund": 1,
}
# 9 moves in all (customer A + its receipts); 7 never post (no invoice end)
EXPECTED_SKIPPED = 7


def test_backfill_twice_posts_nothing(db, unposted):
    first = posting.backfill(db, None)
    n = _count(db)
    assert n == sum(first.posted.values()) + sum(first.reversed.values()) == 22
    second = posting.backfill(db, None)
    assert second.posted == {} and second.reversed == {}
    assert second.skipped == first.skipped + 16  # 16 originals now present
    assert _count(db) == n


def test_dry_run_writes_nothing(db, unposted):
    report = posting.backfill(db, None, dry_run=True)
    assert report.posted == EXPECTED_POSTED
    assert report.reversed == EXPECTED_REVERSED
    assert report.total_debit == report.total_credit == D("63112.00")
    assert _count(db) == 0


def test_balanced_totals(db, unposted):
    report = posting.backfill(db, None)
    assert report.total_debit == report.total_credit == D("63112.00")
    dr, cr = db.execute(
        select(func.sum(JournalLine.debit), func.sum(JournalLine.credit))
    ).one()
    assert (dr, cr) == (D("63112.00"), D("63112.00"))


def _entry(db, source_type, source_id, *, reversal=False):
    return db.scalar(
        select(JournalEntry)
        .where(
            JournalEntry.source_type == source_type,
            JournalEntry.source_id == source_id,
            JournalEntry.reverses_id.is_not(None)
            if reversal
            else JournalEntry.reverses_id.is_(None),
        )
        .execution_options(populate_existing=True)
    )


def _moves(db, payment_id):
    return db.scalars(
        select(PaymentAllocationMove)
        .where(PaymentAllocationMove.payment_id == uuid.UUID(str(payment_id)))
        .order_by(PaymentAllocationMove.seq)
    ).all()


def test_entry_dates(client, db, ctx, monkeypatch):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="6")
    with monkeypatch.context() as m:
        _posting_off(m)
        p1 = pay(
            client, ctx, c, "1000", [("order", e.o["id"], "1000")], day="2026-12-01"
        )
        inv = issue(client, ctx, draft(client, ctx, e, qty="2")["id"], "2026-12-03")
        inv = inv.json()
        # applied with a new receipt: dated the receipt's payment date
        p2 = pay(
            client, ctx, c, "500", [("invoice", inv["id"], "500")], day="2026-12-04"
        )
        p3 = pay(client, ctx, c, "300", day="2026-12-02")
        inv2 = issue_ok(client, ctx, e, "1")
        cancel_inv(client, ctx, inv2["id"])
        assert cancel(client, ctx, p3["id"]).status_code == 200
    # cancelled_at 2026-12-04 20:00 UTC = 2026-12-05 01:30 IST
    stamp = datetime(2026, 12, 4, 20, 0, tzinfo=UTC)
    db.execute(
        update(SalesInvoice)
        .where(SalesInvoice.id == uuid.UUID(inv2["id"]))
        .values(cancelled_at=stamp)
    )
    db.execute(
        update(CustomerPayment)
        .where(CustomerPayment.id == uuid.UUID(p3["id"]))
        .values(cancelled_at=stamp)
    )
    db.commit()
    posting.backfill(db, None)
    db.expire_all()
    auto = next(mv for mv in _moves(db, p1["id"]) if mv.source == "auto_issue")
    assert _entry(db, "payment_move", auto.id).entry_date == date(2026, 12, 3)
    (with_receipt,) = _moves(db, p2["id"])
    assert _entry(db, "payment_move", with_receipt.id).entry_date == date(2026, 12, 4)
    for src, sid in (
        ("sales_invoice", inv2["id"]),
        ("sales_invoice_cost", inv2["id"]),
        ("customer_payment", p3["id"]),
    ):
        rev = _entry(db, src, uuid.UUID(sid), reversal=True)
        assert rev.entry_date == date(2026, 12, 5), src
    assert _entry(db, "customer_payment", uuid.UUID(p3["id"])).entry_date == date(
        2026, 12, 2
    )


def test_missing_receipt_with_posted_moves(client, db, ctx, monkeypatch):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="3")
    with monkeypatch.context() as m:
        m.setattr(psvc, "post_receipt", lambda *a, **k: None)
        p = pay(
            client,
            ctx,
            c,
            "1500",
            [("invoice", issue_ok(client, ctx, e, "1")["id"], "1000")],
        )
    assert len(_moves(db, p["id"])) == 2  # NULL -> invoice, NULL -> credit
    live = _count(db)
    assert _per_source(db)["payment_move"] == 1
    report = posting.backfill(db, None)
    assert report.posted == {"customer_payment": 1}  # live move not doubled
    assert report.reversed == {}
    assert _count(db) == live + 1
    assert _per_source(db)["payment_move"] == 1
    _assert_identities(db, c)


def _assert_identities(db, c):
    db.expire_all()
    adv = alloc.customer_advance(db, c.id) + alloc.customer_credit(db, c.id)
    bal = _balances(db, c.id)
    assert -bal.get("2300", 0) == adv
    assert bal.get("1100", 0) == alloc.customer_outstanding(db, c.id)


def test_receipt_cancelled_while_allocated(client, db, ctx, monkeypatch):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="3")
    with monkeypatch.context() as m:
        _posting_off(m)
        inv = issue_ok(client, ctx, e, "1")
        p = pay(
            client, ctx, c, "600", [("invoice", inv["id"], "600")], day="2026-12-02"
        )
        assert cancel(client, ctx, p["id"]).status_code == 200
    mvs = _moves(db, p["id"])
    assert [(m.from_target, m.to_target) for m in mvs] == [
        (None, "invoice"),
        ("invoice", None),
    ]
    report = posting.backfill(db, None)
    assert report.posted == {
        "sales_invoice": 1,
        "sales_invoice_cost": 1,
        "customer_payment": 1,
        "payment_move": 2,
    }
    assert report.reversed == {"customer_payment": 1}
    ids = [mv.id for mv in mvs]
    counts = db.execute(
        select(JournalEntry.source_type, func.count())
        .where(
            JournalEntry.source_id.in_([uuid.UUID(p["id"]), *ids]),
        )
        .group_by(JournalEntry.source_type)
    ).all()
    assert dict(counts) == {"customer_payment": 2, "payment_move": 2}
    _assert_identities(db, c)
    assert posting.backfill(db, None).posted == {}
    assert _per_source(db)["payment_move"] == 2


def test_sale_present_cost_missing(client, db, ctx, monkeypatch):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="3")
    real = posting.post_sales_invoice
    with monkeypatch.context() as m:
        m.setattr(
            isvc,
            "post_sales_invoice",
            lambda db_, inv, actor: real(db_, inv, actor, cost_entry=False),
        )
        issue_ok(client, ctx, e, "1")
    per = _per_source(db)
    assert (per["sales_invoice"], per["sales_invoice_cost"]) == (1, 0)
    report = posting.backfill(db, None)
    assert report.posted == {"sales_invoice_cost": 1}
    assert report.skipped == 1  # the existing sale entry
    per = _per_source(db)
    assert (per["sales_invoice"], per["sales_invoice_cost"]) == (1, 1)
    assert _balances(db, c.id) == {"1100": D("1000.00")}


def test_zero_cost_invoice_has_no_cost_entry(client, db, ctx, monkeypatch):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="3")
    with monkeypatch.context() as m:
        _posting_off(m)
        inv = issue_ok(client, ctx, e, "1")
    db.execute(
        update(SalesInvoiceLine)
        .where(SalesInvoiceLine.invoice_id == uuid.UUID(inv["id"]))
        .values(unit_cost=D(0))
    )
    db.commit()
    first = posting.backfill(db, None)
    assert first.posted == {"sales_invoice": 1}
    assert first.skipped == 1  # the zero cost entry
    assert _per_source(db)["sales_invoice_cost"] == 0
    again = posting.backfill(db, None)
    assert again.posted == {} and again.reversed == {}
    assert again.skipped == 2  # sale present, cost still zero
