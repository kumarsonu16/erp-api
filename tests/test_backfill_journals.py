"""Backfill: history created with posting off ends up with the same journals
as the same history posted live."""

from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.accounting import posting
from app.accounting.models import Account, JournalEntry, JournalLine
from app.auth.service import create_user
from app.invoices import service as isvc
from app.opening_stock import service as os_service
from app.payments import allocations as alloc
from app.payments import service as psvc
from app.payments.models import PaymentAllocationMove
from app.purchases import service as pur_service
from tests.helpers_sales import make_ctx
from tests.purchase_fixtures import fake, pclient, pstorage, upload  # noqa: F401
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


def test_backfill_matches_live_posting(client, db, ctx, fake, unposted):  # noqa: F811
    report = posting.backfill(db, None)
    assert report.skipped >= 0
    before = _balances(db)
    live = history(client, db, ctx, fake, "B")  # posting on
    live_delta = _delta(_balances(db), before)
    assert _balances(db, unposted.id) == _balances(db, live.id)
    assert _balances(db) == {
        k: before.get(k, 0) + live_delta.get(k, 0)
        for k in set(before) | set(live_delta)
    }
    # same totals per account as the live history alone
    assert {k: v for k, v in before.items() if v} == live_delta
    # per-source counts: both ran the same history
    kinds = {
        s: db.scalar(
            select(func.count())
            .select_from(JournalEntry)
            .where(JournalEntry.source_type == s)
        )
        for s in posting.SOURCE_TYPES
    }
    assert all(n % 2 == 0 for n in kinds.values()), kinds
    assert report.reversed["customer_payment"] == 1


def test_backfill_twice_posts_nothing(db, unposted):
    first = posting.backfill(db, None)
    n = _count(db)
    assert n > 0 and sum(first.posted.values()) + sum(first.reversed.values()) == n
    second = posting.backfill(db, None)
    assert second.posted == {} and second.reversed == {}
    assert _count(db) == n


def test_dry_run_writes_nothing(db, unposted):
    report = posting.backfill(db, None, dry_run=True)
    assert sum(report.posted.values()) > 0
    assert report.total_debit == report.total_credit > 0
    assert _count(db) == 0


def test_balanced_totals(db, unposted):
    report = posting.backfill(db, None)
    assert report.total_debit == report.total_credit > 0
    assert set(report.posted) <= set(posting.SOURCE_TYPES)


def test_missing_receipt_with_posted_moves(client, db, ctx, monkeypatch):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="3")
    with monkeypatch.context() as m:
        m.setattr(psvc, "post_receipt", lambda *a, **k: None)
        pay(
            client,
            ctx,
            c,
            "1500",
            [("invoice", issue_ok(client, ctx, e, "1")["id"], "1000")],
        )
    assert db.scalar(select(func.count()).select_from(PaymentAllocationMove)) >= 1
    moves_before = _count(db)
    report = posting.backfill(db, None)
    assert report.posted.get("customer_payment") == 1
    assert report.posted.get("payment_move") is None  # live move not doubled
    assert _count(db) >= moves_before
    db.expire_all()
    adv = alloc.customer_advance(db, c.id) + alloc.customer_credit(db, c.id)
    bal = _balances(db, c.id)
    assert -bal.get("2300", 0) == adv
    assert bal.get("1100", 0) == alloc.customer_outstanding(db, c.id)


def test_zero_cost_invoice_rerun_is_quiet(client, db, ctx, monkeypatch):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="3")
    with monkeypatch.context() as m:
        _posting_off(m)
        issue_ok(client, ctx, e, "1")
    posting.backfill(db, None)
    again = posting.backfill(db, None)
    assert again.posted == {} and again.reversed == {}
