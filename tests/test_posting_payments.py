"""Customer money journals: receipts, refunds and moves between orders,
invoices and credit (all received money enters through 2300 Customer
Advances; 1100 only changes when money lands on / leaves an invoice)."""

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
from app.common.time import today_ist
from app.customers.models import Customer
from app.inventory.models import Product, StockBalance, StockMovement
from app.inventory.service import main_warehouse
from app.invoices import service as isvc
from app.invoices.models import SalesInvoice, SalesInvoiceLine
from app.numbering.models import DocumentSequence
from app.payments import allocations as alloc
from app.payments import service as psvc
from app.payments.models import (
    CustomerPayment,
    PaymentAllocation,
    PaymentAllocationMove,
)
from app.payments.schemas import ReceiptIn
from app.sales import orders as osvc
from app.sales.models import SalesOrder, SalesOrderLine, StockReservation
from tests.helpers_sales import make_ctx
from tests.test_invoices_issue import draft, issue
from tests.test_payments_credit_refund import (
    apply_inv,
    apply_order,
    cancel,
    cancel_refund,
    refund,
)
from tests.test_payments_hooks import (  # noqa: F401
    PAY,
    cancel_inv,
    cust,
    fixed_today,
    issue_ok,
    opened,
    pay,
)
from tests.test_quotations import seeded  # noqa: F401
from tests.test_sales_orders import _act

D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def _entries(db, source_type, source_id=None):
    q = select(JournalEntry).where(JournalEntry.source_type == source_type)
    if source_id is not None:
        q = q.where(JournalEntry.source_id == uuid.UUID(str(source_id)))
    return db.scalars(
        q.order_by(JournalEntry.number).execution_options(populate_existing=True)
    ).all()


def _amounts(entry):
    return {
        (ln.account.code, "Dr" if ln.debit else "Cr"): ln.debit or ln.credit
        for ln in entry.lines
    }


def _parties(entry):
    return {(ln.party_type, ln.party_id) for ln in entry.lines}


def _move_entries(db, pid):
    mids = select(PaymentAllocationMove.id).where(
        PaymentAllocationMove.payment_id == uuid.UUID(str(pid))
    )
    return db.scalars(
        select(JournalEntry)
        .where(
            JournalEntry.source_type == "payment_move",
            JournalEntry.source_id.in_(mids),
        )
        .order_by(JournalEntry.number)
        .execution_options(populate_existing=True)
    ).all()


def _ledger(db, code, cid) -> D:
    """Σ debit - credit on `code` for the customer."""
    got = db.scalar(
        select(func.sum(JournalLine.debit - JournalLine.credit))
        .join(Account, Account.id == JournalLine.account_id)
        .where(Account.code == code, JournalLine.party_id == cid)
    )
    return D(got or 0)


def assert_identities(db, c):
    db.expire_all()
    adv = alloc.customer_advance(db, c.id)
    cred = alloc.customer_credit(db, c.id)
    assert -_ledger(db, "2300", c.id) == adv + cred, (adv, cred)
    assert _ledger(db, "1100", c.id) == alloc.customer_outstanding(db, c.id)
    dr, cr = db.execute(
        select(func.sum(JournalLine.debit), func.sum(JournalLine.credit))
    ).one()
    assert dr == cr


def test_receipt_cash_and_bank(client, db, ctx):
    c = cust(db)
    cash = pay(client, ctx, c, "1000", day="2026-12-02")
    upi = pay(client, ctx, c, "250.50", mode="upi")
    (e,) = _entries(db, "customer_payment", cash["id"])
    assert e.entry_date == date(2026, 12, 2)
    assert e.narration == f"Receipt {cash['number']} — {c.company_name}"
    assert _amounts(e) == {("1000", "Dr"): D("1000.00"), ("2300", "Cr"): D("1000.00")}
    adv = next(ln for ln in e.lines if ln.account.code == "2300")
    assert (adv.party_type, adv.party_id) == ("customer", c.id)
    cash_ln = next(ln for ln in e.lines if ln.account.code == "1000")
    assert cash_ln.party_type is None
    (e2,) = _entries(db, "customer_payment", upi["id"])
    assert _amounts(e2) == {("1010", "Dr"): D("250.50"), ("2300", "Cr"): D("250.50")}
    # credit-only receipts: NULL -> credit moves post nothing
    assert _entries(db, "payment_move") == []
    assert_identities(db, c)


def test_receipt_applied_to_invoice_dated_payment_date(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="5")
    inv = issue_ok(client, ctx, e, "2")
    p = pay(client, ctx, c, "1500", [("invoice", inv["id"], "1500")], day="2026-12-02")
    (rcpt,) = _entries(db, "customer_payment", p["id"])
    (mv,) = _move_entries(db, p["id"])
    assert mv.entry_date == date(2026, 12, 2)
    assert mv.number > rcpt.number
    assert mv.narration == f"Advance applied to {inv['number']} ({p['number']})"
    assert _amounts(mv) == {("2300", "Dr"): D("1500.00"), ("1100", "Cr"): D("1500.00")}
    assert _parties(mv) == {("customer", c.id)}
    assert_identities(db, c)


def test_auto_issue_move_dated_invoice_date(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="3")
    p = pay(client, ctx, c, "2500", [("order", e.o["id"], "2500")], day="2026-12-01")
    d = draft(client, ctx, e, qty="2")
    r = issue(client, ctx, d["id"], "2026-12-03")
    assert r.status_code == 200, r.text
    inv = r.json()
    # auto_issue posts, dated the invoice date (not today)
    (mv,) = _move_entries(db, p["id"])
    assert mv.entry_date == date(2026, 12, 3)
    assert _amounts(mv) == {("2300", "Dr"): D("2000.00"), ("1100", "Cr"): D("2000.00")}
    assert mv.narration == f"Advance applied to {inv['number']} ({p['number']})"
    assert_identities(db, c)
    assert alloc.customer_advance(db, c.id) == D("500.00")


def test_order_credit_moves_post_nothing(client, db, ctx):
    c = cust(db)
    e1 = opened(client, db, ctx, c, qty="3")
    e2 = opened(client, db, ctx, c, qty="3")
    pay(client, ctx, c, "2000", [("order", e1.o["id"], "2000")])
    issue_ok(client, ctx, e1, "1")  # 1000 order -> invoice (posts)
    before = len(_entries(db, "payment_move"))
    r = _act(client, ctx.hdr, e1.o["id"], "close", {"reason": "rest not needed"})
    assert r.status_code == 200, r.text  # order -> credit
    r = apply_order(client, ctx, e2.o["id"])  # credit -> order
    assert r.status_code == 200, r.text
    assert len(_entries(db, "payment_move")) == before == 1
    assert_identities(db, c)


def test_refund_and_cancel_refund(client, db, ctx):
    c = cust(db)
    pay(client, ctx, c, "1000")
    r = refund(client, ctx, c, "400", mode="bank_transfer", day="2026-12-04")
    assert r.status_code == 201, r.text
    rf = r.json()
    (e,) = _entries(db, "customer_refund", rf["id"])
    assert e.entry_date == date(2026, 12, 4)
    assert e.narration == f"Refund {rf['number']} — {c.company_name}"
    assert _amounts(e) == {("2300", "Dr"): D("400.00"), ("1010", "Cr"): D("400.00")}
    adv = next(ln for ln in e.lines if ln.account.code == "2300")
    assert (adv.party_type, adv.party_id) == ("customer", c.id)
    assert _entries(db, "payment_move") == []
    assert_identities(db, c)
    r = cancel_refund(client, ctx, rf["id"], reason="paid twice")
    assert r.status_code == 200, r.text
    orig, rev = _entries(db, "customer_refund", rf["id"])
    assert rev.reverses_id == orig.id and rev.entry_date == today_ist()
    assert rev.narration == f"Reversal of {orig.number}: paid twice"
    assert _entries(db, "payment_move") == []
    assert_identities(db, c)


def test_cancel_payment_on_invoice(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="5")
    inv = issue_ok(client, ctx, e, "2")
    p = pay(client, ctx, c, "2500", [("invoice", inv["id"], "2000")], mode="cheque")
    r = cancel(client, ctx, p["id"], reason="bounced")
    assert r.status_code == 200, r.text
    applied, back = _move_entries(db, p["id"])
    assert _amounts(applied)[("1100", "Cr")] == D("2000.00")
    assert _amounts(back) == {
        ("1100", "Dr"): D("2000.00"),
        ("2300", "Cr"): D("2000.00"),
    }
    assert back.entry_date == today_ist()
    assert _parties(back) == {("customer", c.id)}
    assert back.narration == f"Advance returned from {inv['number']} ({p['number']})"
    orig, rev = _entries(db, "customer_payment", p["id"])
    assert rev.reverses_id == orig.id and rev.number > back.number
    assert rev.narration == f"Reversal of {orig.number}: bounced"
    assert _amounts(rev) == {("2300", "Dr"): D("2500.00"), ("1010", "Cr"): D("2500.00")}
    assert_identities(db, c)
    assert _ledger(db, "2300", c.id) == 0


def test_identities_through_owner_flow(client, db, ctx):
    c = cust(db)
    e1 = opened(client, db, ctx, c, qty="5")
    e2 = opened(client, db, ctx, c, qty="2")
    p = pay(client, ctx, c, "3000", [("order", e1.o["id"], "3000")])
    assert_identities(db, c)
    i1 = issue_ok(client, ctx, e1, "2")  # auto-pay 2000; 1000 still advance
    assert_identities(db, c)
    r = _act(client, ctx.hdr, e1.o["id"], "close", {"reason": "rest not needed"})
    assert r.status_code == 200, r.text  # 1000 -> credit
    assert_identities(db, c)
    i2 = issue_ok(client, ctx, e2, "1")
    assert_identities(db, c)
    r = apply_inv(client, ctx, i2["id"], "500")
    assert r.status_code == 200, r.text
    assert_identities(db, c)
    r = refund(client, ctx, c, "300")
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert_identities(db, c)
    assert cancel_refund(client, ctx, rid).status_code == 200
    assert_identities(db, c)
    # Review Focus 3: invoice cancel on a closed order -> money to credit
    cancel_inv(client, ctx, i1["id"])
    assert alloc.customer_credit(db, c.id) == D("2500.00")
    assert_identities(db, c)
    r = cancel(client, ctx, p["id"])
    assert r.status_code == 200, r.text
    assert_identities(db, c)
    assert _ledger(db, "2300", c.id) == 0
    assert _ledger(db, "1100", c.id) == D("1000.00")


def test_receipt_posting_failure_rolls_back(client, db, ctx):
    c = cust(db)
    acct = db.scalar(select(Account).where(Account.code == "2300"))
    acct.is_active = False
    db.commit()
    with pytest.raises(ValueError, match="[Ii]nactive|Unknown"):
        client.post(
            PAY,
            headers=ctx.hdr,
            json={
                "customer_id": str(c.id),
                "payment_date": "2026-12-01",
                "mode": "cash",
                "amount": "100",
                "allocations": [],
            },
        )
    db.rollback()
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(CustomerPayment)) == 0
    assert db.scalar(select(func.count()).select_from(PaymentAllocation)) == 0
    assert db.scalar(select(func.count()).select_from(JournalEntry)) == 0
    acct.is_active = True
    db.commit()
    assert pay(client, ctx, c, "100")["number"] == "RCPT/26-27/00001"


def test_concurrent_issue_and_receipt_no_deadlock(engine, monkeypatch):
    """Committed DB with the chart of accounts and a superadmin, posting on:
    A issues an invoice on an order holding an advance (auto-pay move +
    sale / cost entries) while B records a receipt for the same customer
    applied to another invoice (receipt + move entries). Both commit."""
    monkeypatch.setattr(isvc, "require_profile_ready", lambda db: None)
    monkeypatch.setattr(isvc, "_check_fy_bound", lambda d, loc=None: None)
    monkeypatch.setattr(psvc, "check_payment_date", lambda d: None)
    tag = uuid.uuid4().hex[:8]
    when = date(2020, 4, 1)  # own fiscal series, removed afterwards
    with Session(engine) as s:
        had_accounts = set(s.scalars(select(Account.id)))
        seed_chart_of_accounts(s)
        su = create_user(s, f"su{tag}@x.com", "Root", "correct horse battery",
                         is_superadmin=True)  # fmt: skip
        su.created_at = su.created_at.replace(year=2000)  # the oldest: posts
        p = Product(name=f"Race kit {tag}", unit="nos", gst_rate=D(0),
                    tracking_type="quantity")  # fmt: skip
        cust_ = Customer(client_id=f"C{tag}", customer_type="company",
                         company_name="Race Co", gst_registration_type="regular",
                         place_of_supply="27")  # fmt: skip
        s.add_all([p, cust_])
        s.flush()
        s.add(StockBalance(product_id=p.id, warehouse_id=main_warehouse(s).id,
                           on_hand=D(5), reserved=D(0), damaged=D(0),
                           avg_cost=D(40)))  # fmt: skip
        oids, iids = [], []
        for i, status in enumerate(("draft", "issued")):
            o = SalesOrder(number=f"SO/TEST-{tag}/{i}", order_date=when,
                           customer_id=cust_.id, status="confirmed",
                           place_of_supply="27", seller_state_code="27",
                           grand_total=D(100))  # fmt: skip
            s.add(o)
            s.flush()
            ol = SalesOrderLine(sales_order_id=o.id, product_id=p.id, line_no=1,
                                description=p.name, hsn_code="8517", qty=D(1),
                                unit="nos", unit_price=D(100))  # fmt: skip
            s.add(ol)
            s.flush()
            inv = SalesInvoice(status=status, sales_order_id=o.id,
                               customer_id=cust_.id, invoice_date=when)  # fmt: skip
            if status == "issued":  # B's target: already issued, 100 due
                inv.number = f"INV/TEST-{tag}"
                inv.grand_total = D(100)
            s.add(inv)
            s.flush()
            s.add(SalesInvoiceLine(invoice_id=inv.id, sales_order_line_id=ol.id,
                                   line_no=1, product_id=p.id, description=p.name,
                                   qty=D(1), unit="nos", unit_price=D(100)))  # fmt: skip
            oids.append(o.id)
            iids.append(inv.id)
        s.commit()
        adv = psvc.record_receipt(s, None, ReceiptIn(
            customer_id=cust_.id, payment_date=when, mode="cash", amount=D(100),
            allocations=[{"target": "order", "id": oids[0], "amount": D(60)}],
        ))  # fmt: skip
        s.commit()
        pid, cid, suid = p.id, cust_.id, su.id
        pay_ids = [adv.id]

    start = threading.Barrier(2)
    results: dict[str, object] = {}

    def issuer():
        try:
            with Session(engine) as s:
                start.wait(10)
                inv = isvc.get_invoice(s, iids[0])
                osvc.get_order(s, inv.sales_order_id, lock=True)
                inv = isvc.get_invoice(s, iids[0], lock=True)
                isvc.issue(s, None, inv, when)
                s.commit()
                results["A"] = "ok"
        except BaseException as e:  # noqa: BLE001 - surfaced below
            results["A"] = e

    def receiver():
        try:
            with Session(engine) as s:
                start.wait(10)
                got = psvc.record_receipt(s, None, ReceiptIn(
                    customer_id=cid, payment_date=when, mode="upi", amount=D(100),
                    allocations=[
                        {"target": "invoice", "id": iids[1], "amount": D(100)}
                    ],
                ))  # fmt: skip
                pay_ids.append(got.id)
                s.commit()
                results["B"] = "ok"
        except BaseException as e:  # noqa: BLE001 - surfaced below
            results["B"] = e

    threads = [threading.Thread(target=issuer), threading.Thread(target=receiver)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert not any(t.is_alive() for t in threads), "deadlock / hang"
        assert results == {"A": "ok", "B": "ok"}, results
        with Session(engine) as s:
            moves = s.scalars(
                select(JournalEntry).where(
                    JournalEntry.source_type == "payment_move",
                    JournalEntry.posted_by_id == suid,
                )
            ).all()
            assert len(moves) == 2  # A's auto-pay, B's receipt applied
            rcpts = s.scalars(
                select(JournalEntry).where(
                    JournalEntry.source_type == "customer_payment",
                    JournalEntry.source_id.in_(pay_ids),
                )
            ).all()
            assert len(rcpts) == 2
    finally:
        for t in threads:
            t.join(timeout=30)
        with Session(engine) as s:
            jids = list(
                s.scalars(
                    select(JournalEntry.id).where(JournalEntry.posted_by_id == suid)
                )
            )
            s.execute(text("SET LOCAL session_replication_role = replica"))
            s.execute(delete(JournalLine).where(JournalLine.entry_id.in_(jids)))
            s.execute(delete(JournalEntry).where(JournalEntry.id.in_(jids)))
            s.execute(delete(StockMovement).where(StockMovement.product_id == pid))
            s.execute(
                delete(AuditLog).where(
                    or_(
                        AuditLog.entity_id.in_([*iids, *pay_ids, *jids, suid]),
                        AuditLog.actor_id == suid,
                    )
                )
            )
            s.commit()
        with Session(engine) as s:
            s.execute(
                delete(PaymentAllocationMove).where(
                    PaymentAllocationMove.payment_id.in_(pay_ids)
                )
            )
            s.execute(
                delete(PaymentAllocation).where(
                    PaymentAllocation.payment_id.in_(pay_ids)
                )
            )
            s.execute(delete(CustomerPayment).where(CustomerPayment.id.in_(pay_ids)))
            s.execute(
                delete(StockReservation).where(StockReservation.product_id == pid)
            )
            s.execute(
                delete(SalesInvoiceLine).where(SalesInvoiceLine.invoice_id.in_(iids))
            )
            s.execute(delete(SalesInvoice).where(SalesInvoice.id.in_(iids)))
            s.execute(
                delete(SalesOrderLine).where(SalesOrderLine.sales_order_id.in_(oids))
            )
            s.execute(delete(SalesOrder).where(SalesOrder.id.in_(oids)))
            s.execute(delete(StockBalance).where(StockBalance.product_id == pid))
            s.execute(delete(Product).where(Product.id == pid))
            s.execute(delete(Customer).where(Customer.id == cid))
            s.execute(delete(User).where(User.id == suid))
            s.execute(delete(Account).where(Account.id.not_in(had_accounts)))
            s.execute(
                delete(DocumentSequence).where(
                    DocumentSequence.fiscal_year == "2020-21",
                    DocumentSequence.doc_type.in_(
                        ["tax_invoice", "payment_received", "journal"]
                    ),
                )
            )
            s.commit()
