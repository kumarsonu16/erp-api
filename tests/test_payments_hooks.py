"""Automatic money moves: invoice issue / cancel, order close / cancel / edit;
payment figures on the invoice and order views; `lock_for`; move history
order."""

import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit.models import AuditLog
from app.invoices import service as isvc
from app.invoices.service import InvoiceError
from app.payments import allocations as alloc
from app.payments import service as psvc
from app.payments.models import (
    CustomerPayment,
    PaymentAllocation,
    PaymentAllocationMove,
    RefundSource,
)
from app.sales.models import SalesOrder
from tests.helpers_sales import make_ctx, stock_in
from tests.test_invoices_issue import _hsn_code, draft, issue
from tests.test_quotations import _customer, _ln, _product, seeded  # noqa: F401
from tests.test_sales_orders import _act, _order

D = Decimal
PAY = "/api/crm/customer-payments"
INV = "/api/crm/sales-invoices"
SO = "/api/crm/sales-orders"
TODAY = date(2026, 12, 5)
PRICE = "847.46"  # + 18% GST, rounded: 1,000 a unit


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(isvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(psvc, "today_ist", lambda: TODAY)


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def cust(db):
    return _customer(db, name=f"Cust {uuid.uuid4().hex[:6]}")


def opened(client, db, ctx, c, qty="5", price=PRICE, stock="20"):
    p = _product(db, hsn=_hsn_code(db))
    stock_in(db, p, stock, "500")
    o = _order(client, ctx, c, [_ln(p, qty, price=price)])
    r = _act(client, ctx.hdr, o["id"], "confirm")
    assert r.status_code == 200, r.text
    o = r.json()
    return SimpleNamespace(c=c, p=p, o=o, line=o["lines"][0])


def pay(client, ctx, c, amount, allocations=(), day="2026-12-01", mode="cash"):
    r = client.post(
        PAY,
        headers=ctx.hdr,
        json={
            "customer_id": str(c.id),
            "payment_date": day,
            "mode": mode,
            "amount": str(amount),
            "allocations": [
                {"target": t, "id": str(i), "amount": str(a)} for t, i, a in allocations
            ],
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def issue_ok(client, ctx, e, qty):
    d = draft(client, ctx, e, qty=qty)
    r = issue(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    return r.json()


def cancel_inv(client, ctx, iid):
    r = client.post(f"{INV}/{iid}/cancel", headers=ctx.hdr, json={"reason": "wrong"})
    assert r.status_code == 200, r.text
    return r.json()


def get_inv(client, ctx, iid):
    return client.get(f"{INV}/{iid}", headers=ctx.hdr).json()


def get_order(client, ctx, oid):
    return client.get(f"{SO}/{oid}", headers=ctx.hdr).json()


def rows(db: Session, pid) -> dict[tuple, D]:
    """(target, order id, invoice id) -> amount for one payment."""
    db.expire_all()
    return {
        (
            a.target,
            str(a.sales_order_id) if a.sales_order_id else None,
            str(a.sales_invoice_id) if a.sales_invoice_id else None,
        ): a.amount
        for a in db.scalars(
            select(PaymentAllocation).where(PaymentAllocation.payment_id == pid)
        )
    }


def moves(db: Session, pid, source=None) -> list[PaymentAllocationMove]:
    q = select(PaymentAllocationMove).where(PaymentAllocationMove.payment_id == pid)
    if source:
        q = q.where(PaymentAllocationMove.source == source)
    return list(db.scalars(q.order_by(PaymentAllocationMove.seq)))


def assert_invariant(db: Session) -> None:
    """Active receipt: Σ allocations + Σ drawn by active refunds = amount;
    cancelled receipt / any refund: no allocations."""
    db.expire_all()
    sums = dict(
        db.execute(
            select(
                PaymentAllocation.payment_id, func.sum(PaymentAllocation.amount)
            ).group_by(PaymentAllocation.payment_id)
        ).all()
    )
    R = CustomerPayment.__table__.alias("r")
    refunded = dict(
        db.execute(
            select(RefundSource.payment_id, func.sum(RefundSource.amount))
            .join(R, R.c.id == RefundSource.refund_id)
            .where(R.c.status == "active")
            .group_by(RefundSource.payment_id)
        ).all()
    )
    for p in db.scalars(select(CustomerPayment)):
        if p.kind == "receipt" and p.status == "active":
            got = sums.get(p.id, D(0)) + refunded.get(p.id, D(0))
            assert got == p.amount, (p.number, got, p.amount)
        else:
            assert p.id not in sums, p.number


def O(e):
    return ("order", e.o["id"], None)


def I(inv):
    return ("invoice", None, inv["id"])


CREDIT = ("credit", None, None)


# --- invoice issue ----------------------------------------------------------------


def test_issue_applies_order_advance_oldest_first(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="20", price="8500")
    assert e.o["grand_total"] == "200600.00"
    newer = pay(client, ctx, c, "100000", [("order", e.o["id"], "100000")])
    older = pay(
        client, ctx, c, "50000", [("order", e.o["id"], "50000")], day="2026-11-20"
    )
    inv = issue_ok(client, ctx, e, "12")
    assert inv["grand_total"] == "120360.00"
    assert rows(db, uuid.UUID(older["id"])) == {I(inv): D("50000.00")}
    assert rows(db, uuid.UUID(newer["id"])) == {
        I(inv): D("70360.00"),
        O(e): D("29640.00"),
    }
    (m_old,) = moves(db, older["id"], "auto_issue")
    assert (m_old.from_target, m_old.to_target, m_old.amount) == (
        "order",
        "invoice",
        D("50000.00"),
    )
    (m_new,) = moves(db, newer["id"], "auto_issue")
    assert m_new.amount == D("70360.00")
    j = get_inv(client, ctx, inv["id"])
    assert j["payment_status"] == "paid"
    assert (j["paid"], j["due"]) == ("120360.00", "0.00")
    assert_invariant(db)


def test_advance_bigger_than_invoice_rest_stays_on_order(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    p = pay(client, ctx, c, "4000", [("order", e.o["id"], "4000")])
    inv = issue_ok(client, ctx, e, "2")
    assert rows(db, p["id"]) == {I(inv): D("2000.00"), O(e): D("2000.00")}
    o = get_order(client, ctx, e.o["id"])
    assert o["status"] == "partly_invoiced"
    assert (o["advance"], o["received"]) == ("2000.00", "4000.00")
    assert_invariant(db)


def test_advance_smaller_than_invoice_partly_paid(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    p = pay(client, ctx, c, "1000", [("order", e.o["id"], "1000")])
    inv = issue_ok(client, ctx, e, "2")
    assert rows(db, p["id"]) == {I(inv): D("1000.00")}
    j = get_inv(client, ctx, inv["id"])
    assert (j["paid"], j["due"], j["payment_status"]) == (
        "1000.00",
        "1000.00",
        "partly_paid",
    )
    assert get_order(client, ctx, e.o["id"])["advance"] == "0.00"
    assert_invariant(db)


def test_issue_without_advance_moves_nothing(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    credit = pay(client, ctx, c, "500")  # credit never auto-applies
    inv = issue_ok(client, ctx, e, "2")
    assert rows(db, credit["id"]) == {CREDIT: D("500.00")}
    assert get_inv(client, ctx, inv["id"])["payment_status"] == "unpaid"


def test_fully_invoiced_order_leftover_advance_to_credit(client, db, ctx):
    """Rounding: 1 unit = ₹118.40 -> 118; the 2-unit order = ₹236.80 -> 237,
    so two 1-unit invoices leave ₹1 of advance once the order is invoiced."""
    c = cust(db)
    e = opened(client, db, ctx, c, qty="2", price="100.34")
    assert e.o["grand_total"] == "237.00"
    p = pay(client, ctx, c, "237", [("order", e.o["id"], "237")])
    inv1 = issue_ok(client, ctx, e, "1")
    assert rows(db, p["id"]) == {I(inv1): D("118.00"), O(e): D("119.00")}
    inv2 = issue_ok(client, ctx, e, "1")
    assert get_order(client, ctx, e.o["id"])["status"] == "invoiced"
    assert rows(db, p["id"]) == {
        I(inv1): D("118.00"),
        I(inv2): D("118.00"),
        CREDIT: D("1.00"),
    }
    (m,) = moves(db, p["id"], "order_close")
    assert (m.from_target, m.to_target, m.amount) == ("order", "credit", D("1.00"))
    assert alloc.customer_credit(db, c.id) == D("1.00")
    assert_invariant(db)


def test_rolled_back_issue_moves_nothing(client, db, ctx, monkeypatch):
    c = cust(db)
    e = opened(client, db, ctx, c)
    p = pay(client, ctx, c, "3000", [("order", e.o["id"], "3000")])
    d = draft(client, ctx, e, qty="2")

    def boom(*a, **kw):
        raise InvoiceError("boom", 409)

    monkeypatch.setattr(isvc, "_audit", boom)
    r = issue(client, ctx, d["id"])
    assert r.status_code == 409, r.text
    assert rows(db, p["id"]) == {O(e): D("3000.00")}
    assert moves(db, p["id"], "auto_issue") == []
    assert get_inv(client, ctx, d["id"])["status"] == "draft"
    assert_invariant(db)


# --- invoice cancel ---------------------------------------------------------------


def test_cancel_invoice_returns_money_to_order(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    adv = pay(client, ctx, c, "1500", [("order", e.o["id"], "1500")])
    inv = issue_ok(client, ctx, e, "2")
    direct = pay(client, ctx, c, "500", [("invoice", inv["id"], "500")])
    assert get_inv(client, ctx, inv["id"])["payment_status"] == "paid"
    cancel_inv(client, ctx, inv["id"])
    assert rows(db, adv["id"]) == {O(e): D("1500.00")}
    assert rows(db, direct["id"]) == {O(e): D("500.00")}
    (m,) = moves(db, direct["id"], "invoice_cancel")
    assert (m.from_target, m.to_target, m.to_order_id) == (
        "invoice",
        "order",
        uuid.UUID(e.o["id"]),
    )
    j = get_inv(client, ctx, inv["id"])
    assert (j["paid"], j["due"], j["payment_status"]) == ("0.00", "0.00", None)
    assert j["payments"] == []
    o = get_order(client, ctx, e.o["id"])
    assert (o["status"], o["advance"], o["received"]) == (
        "confirmed",
        "2000.00",
        "2000.00",
    )
    assert_invariant(db)


def test_cancel_invoice_on_closed_order_goes_to_credit(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    p = pay(client, ctx, c, "4000", [("order", e.o["id"], "4000")])
    inv = issue_ok(client, ctx, e, "2")
    r = _act(client, ctx.hdr, e.o["id"], "close", {"reason": "rest not needed"})
    assert r.status_code == 200, r.text
    assert rows(db, p["id"]) == {I(inv): D("2000.00"), CREDIT: D("2000.00")}
    cancel_inv(client, ctx, inv["id"])
    assert rows(db, p["id"]) == {CREDIT: D("4000.00")}
    (m,) = moves(db, p["id"], "invoice_cancel")
    assert (m.from_target, m.to_target, m.amount) == (
        "invoice",
        "credit",
        D("2000.00"),
    )
    o = get_order(client, ctx, e.o["id"])
    assert (o["status"], o["advance"]) == ("confirmed", "0.00")  # reopened
    assert_invariant(db)


# --- order close / cancel / edit --------------------------------------------------


def test_close_remaining_moves_advance_to_credit(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    p = pay(client, ctx, c, "3000", [("order", e.o["id"], "3000")])
    inv = issue_ok(client, ctx, e, "2")
    r = _act(client, ctx.hdr, e.o["id"], "close", {"reason": "done"})
    assert r.status_code == 200, r.text
    assert r.json()["advance"] == "0.00"
    assert rows(db, p["id"]) == {I(inv): D("2000.00"), CREDIT: D("1000.00")}
    (m,) = moves(db, p["id"], "order_close")
    assert (m.from_target, m.to_target, m.amount) == ("order", "credit", D("1000.00"))
    assert_invariant(db)


def test_cancel_confirmed_order_moves_advance_to_credit(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    p = pay(client, ctx, c, "2500", [("order", e.o["id"], "2500")])
    r = _act(client, ctx.hdr, e.o["id"], "cancel", {"reason": "customer backed out"})
    assert r.status_code == 200, r.text
    assert rows(db, p["id"]) == {CREDIT: D("2500.00")}
    (m,) = moves(db, p["id"], "order_cancel")
    assert (m.from_target, m.to_target, m.amount) == ("order", "credit", D("2500.00"))
    assert alloc.customer_credit(db, c.id) == D("2500.00")
    assert_invariant(db)


def _edit_qty(client, ctx, e, qty):
    return client.put(
        f"{SO}/{e.o['id']}",
        headers=ctx.hdr,
        json={
            "customer_id": str(e.c.id),
            "lines": [
                {
                    "id": e.line["id"],
                    "product_id": str(e.p.id),
                    "qty": qty,
                    "unit_price": PRICE,
                }
            ],
        },
    )


def test_edit_order_down_to_invoiced_moves_advance_to_credit(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    p = pay(client, ctx, c, "3000", [("order", e.o["id"], "3000")])
    inv = issue_ok(client, ctx, e, "2")
    r = _edit_qty(client, ctx, e, "2")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "invoiced"
    assert rows(db, p["id"]) == {I(inv): D("2000.00"), CREDIT: D("1000.00")}
    assert moves(db, p["id"], "order_close")
    assert_invariant(db)


def test_edit_order_below_advance_moves_excess_to_credit_newest_first(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    older = pay(
        client, ctx, c, "2500", [("order", e.o["id"], "2500")], day="2026-11-20"
    )
    newer = pay(client, ctx, c, "2000", [("order", e.o["id"], "2000")])
    r = _edit_qty(client, ctx, e, "3")  # 3,000 left to invoice, 4,500 held
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["advance"]) == ("confirmed", "3000.00")
    assert rows(db, older["id"]) == {O(e): D("2500.00")}
    assert rows(db, newer["id"]) == {O(e): D("500.00"), CREDIT: D("1500.00")}
    (m,) = moves(db, newer["id"], "order_edit")
    assert (m.from_target, m.to_target, m.amount) == ("order", "credit", D("1500.00"))
    assert moves(db, older["id"], "order_edit") == []
    log = db.scalars(
        select(AuditLog)
        .where(
            AuditLog.entity_id == uuid.UUID(e.o["id"]),
            AuditLog.action == "sales_order.updated",
        )
        .order_by(AuditLog.created_at.desc())
    ).first()
    assert log.after["advance_to_credit"] == "1500.00"
    assert_invariant(db)
    # a fitting edit moves nothing
    assert _edit_qty(client, ctx, e, "4").status_code == 200
    assert len(moves(db, newer["id"], "order_edit")) == 1
    assert_invariant(db)


def test_cancel_invoice_on_invoiced_order_returns_money_to_reopened_order(
    client, db, ctx
):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="3")
    p = pay(client, ctx, c, "3000", [("order", e.o["id"], "3000")])
    inv1 = issue_ok(client, ctx, e, "1")
    inv2 = issue_ok(client, ctx, e, "2")
    assert get_order(client, ctx, e.o["id"])["status"] == "invoiced"
    assert rows(db, p["id"]) == {I(inv1): D("1000.00"), I(inv2): D("2000.00")}
    cancel_inv(client, ctx, inv2["id"])
    o = get_order(client, ctx, e.o["id"])
    assert (o["status"], o["advance"]) == ("partly_invoiced", "2000.00")
    assert rows(db, p["id"]) == {I(inv1): D("1000.00"), O(e): D("2000.00")}
    (m,) = moves(db, p["id"], "invoice_cancel")
    assert (m.from_target, m.to_target, m.amount) == (
        "invoice",
        "order",
        D("2000.00"),
    )
    assert_invariant(db)


# --- views ------------------------------------------------------------------------


def test_invoice_and_order_views_show_figures(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    adv = pay(client, ctx, c, "3000", [("order", e.o["id"], "3000")], mode="upi")
    o = get_order(client, ctx, e.o["id"])
    assert (o["advance"], o["received"]) == ("3000.00", "3000.00")
    assert o["payments"] == [
        {
            "id": adv["id"],
            "number": adv["number"],
            "payment_date": "2026-12-01",
            "mode": "upi",
            "amount": "3000.00",
        }
    ]
    inv = issue_ok(client, ctx, e, "4")  # 4,000: 3,000 from advance
    assert (inv["paid"], inv["due"], inv["payment_status"]) == (
        "3000.00",
        "1000.00",
        "partly_paid",
    )
    direct = pay(client, ctx, c, "600", [("invoice", inv["id"], "600")])
    j = get_inv(client, ctx, inv["id"])
    assert (j["paid"], j["due"]) == ("3600.00", "400.00")
    assert [(x["number"], x["amount"]) for x in j["payments"]] == [
        (adv["number"], "3000.00"),
        (direct["number"], "600.00"),
    ]
    o = get_order(client, ctx, e.o["id"])
    assert (o["advance"], o["received"]) == ("0.00", "3600.00")
    assert {x["number"]: x["amount"] for x in o["payments"]} == {
        adv["number"]: "3000.00",
        direct["number"]: "600.00",
    }
    d = draft(client, ctx, e, qty="1")
    assert (d["paid"], d["due"], d["payment_status"], d["payments"]) == (
        "0.00",
        "0.00",
        None,
        [],
    )


def test_invoice_list_payment_status_filter(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="9")
    unpaid = issue_ok(client, ctx, e, "1")
    part = issue_ok(client, ctx, e, "2")
    full = issue_ok(client, ctx, e, "3")
    pay(client, ctx, c, "500", [("invoice", part["id"], "500")])
    pay(client, ctx, c, "3000", [("invoice", full["id"], "3000")])
    draft(client, ctx, e, qty="1")

    def listed(**params):
        r = client.get(
            INV, headers=ctx.hdr, params={"customer_id": str(c.id), **params}
        )
        assert r.status_code == 200, r.text
        return {i["id"]: i for i in r.json()["items"]}

    every = listed()
    assert len(every) == 4
    assert (every[part["id"]]["due"], every[part["id"]]["payment_status"]) == (
        "1500.00",
        "partly_paid",
    )
    assert (every[full["id"]]["due"], every[full["id"]]["payment_status"]) == (
        "0.00",
        "paid",
    )
    drafts = [i for i in every.values() if i["status"] == "draft"]
    assert (drafts[0]["due"], drafts[0]["payment_status"]) == ("0.00", None)
    assert set(listed(payment_status="unpaid")) == {unpaid["id"]}
    assert set(listed(payment_status="partly_paid")) == {part["id"]}
    paid = listed(payment_status="paid")
    assert set(paid) == {full["id"]}
    assert (
        client.get(
            INV,
            headers=ctx.hdr,
            params={"customer_id": str(c.id), "payment_status": "x"},
        ).status_code
        == 422
    )


def test_zero_total_invoice_is_unpaid_only(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c, price="0")
    inv = issue_ok(client, ctx, e, "1")
    assert inv["grand_total"] == "0.00"

    def listed(ps):
        r = client.get(
            INV,
            headers=ctx.hdr,
            params={"customer_id": str(c.id), "payment_status": ps},
        )
        assert r.status_code == 200, r.text
        return {i["id"]: i for i in r.json()["items"]}

    assert set(listed("unpaid")) == {inv["id"]}
    assert listed("unpaid")[inv["id"]]["payment_status"] == "unpaid"
    assert listed("paid") == {} and listed("partly_paid") == {}
    assert get_inv(client, ctx, inv["id"])["payment_status"] == "unpaid"


# --- invariant across flows -------------------------------------------------------


def test_invariant_after_every_flow(client, db, ctx):
    c = cust(db)
    a = opened(client, db, ctx, c)
    b = opened(client, db, ctx, c)
    pay(
        client,
        ctx,
        c,
        "7000",
        [("order", a.o["id"], "3000"), ("order", b.o["id"], "2500")],
    )
    assert_invariant(db)
    pay(client, ctx, c, "1000", [("order", a.o["id"], "1000")], day="2026-11-01")
    assert_invariant(db)
    ia = issue_ok(client, ctx, a, "3")
    assert_invariant(db)
    issue_ok(client, ctx, b, "1")
    assert_invariant(db)
    cancel_inv(client, ctx, ia["id"])
    assert_invariant(db)
    ia2 = issue_ok(client, ctx, a, "2")
    assert_invariant(db)
    assert _act(client, ctx.hdr, a.o["id"], "close", {"reason": "x"}).status_code == 200
    assert_invariant(db)
    cancel_inv(client, ctx, ia2["id"])
    assert_invariant(db)
    assert _act(client, ctx.hdr, b.o["id"], "close", {"reason": "x"}).status_code == 200
    assert_invariant(db)
    # every rupee is now on b's invoice or in credit
    assert alloc.customer_credit(db, c.id) + D("1000.00") == D("8000.00")


# --- locking ----------------------------------------------------------------------


def test_lock_for_locks_every_payment_once_and_returns_rows(
    client, db, ctx, monkeypatch
):
    c = cust(db)
    e = opened(client, db, ctx, c)
    inv = issue_ok(client, ctx, e, "2")
    p1 = pay(client, ctx, c, "1000", [("order", e.o["id"], "1000")], day="2026-11-02")
    p2 = pay(client, ctx, c, "900", [("invoice", inv["id"], "900")])
    p3 = pay(client, ctx, c, "700", day="2026-11-01")  # credit only
    db.commit()
    calls = []
    real = alloc.lock_payments

    def spy(db_, ids):
        ids = list(ids)
        calls.append(ids)
        return real(db_, ids)

    monkeypatch.setattr(alloc, "lock_payments", spy)
    got = alloc.lock_for(
        db,
        order_ids=(uuid.UUID(e.o["id"]),),
        invoice_ids=(uuid.UUID(inv["id"]),),
        credit_of=c.id,
    )
    assert len(calls) == 1
    want = {uuid.UUID(x["id"]) for x in (p1, p2, p3)}
    assert set(calls[0]) == want and calls[0] == sorted(calls[0])
    assert want <= alloc.locked_payment_ids(db)
    assert [r.payment_id for r in got.order] == [uuid.UUID(p1["id"])]
    assert [r.payment_id for r in got.invoice] == [uuid.UUID(p2["id"])]
    assert [r.payment_id for r in got.credit] == [uuid.UUID(p3["id"])]
    db.rollback()


def test_locked_set_follows_nested_transactions(client, db, ctx):
    c = cust(db)
    p = pay(client, ctx, c, "100")
    pid = uuid.UUID(p["id"])
    db.commit()
    alloc.lock_payments(db, [pid])
    assert pid in alloc.locked_payment_ids(db)
    nested = db.begin_nested()
    assert pid in alloc.locked_payment_ids(db)  # outer lock still held
    nested.rollback()
    db.rollback()
    assert pid not in alloc.locked_payment_ids(db)
    nested = db.begin_nested()
    alloc.lock_payments(db, [pid])
    nested.rollback()  # PG drops locks taken in a rolled-back savepoint
    assert pid not in alloc.locked_payment_ids(db)
    db.rollback()


def test_get_payment_lock_marks_locked(client, db, ctx):
    c = cust(db)
    p = pay(client, ctx, c, "100")
    pid = uuid.UUID(p["id"])
    db.commit()
    assert pid not in alloc.locked_payment_ids(db)
    psvc.get_payment(db, pid)
    assert pid not in alloc.locked_payment_ids(db)
    psvc.get_payment(db, pid, lock=True)
    assert pid in alloc.locked_payment_ids(db)
    db.rollback()


def test_move_history_ordered_by_seq(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    p = pay(client, ctx, c, "3000", [("order", e.o["id"], "3000")])
    inv = issue_ok(client, ctx, e, "2")
    cancel_inv(client, ctx, inv["id"])
    ms = moves(db, p["id"])
    assert [m.source for m in ms] == ["manual", "auto_issue", "invoice_cancel"]
    assert [m.seq for m in ms] == sorted(m.seq for m in ms)
    j = client.get(f"{PAY}/{p['id']}", headers=ctx.hdr).json()
    assert [m["source"] for m in j["moves"]] == [
        "manual",
        "auto_issue",
        "invoice_cancel",
    ]
    assert db.get(SalesOrder, uuid.UUID(e.o["id"])).status == "confirmed"


# --- the owner's scenario ---------------------------------------------------------


def test_owner_scenario(client, db, ctx):
    """₹1,82,900 up front on a 3-laptop + 10-mouse order, two partial invoices
    auto-paid, Close remaining -> credit used on a new order's invoice, a
    refund, an invoice cancel, then cancelling the receipt."""
    import io

    from pypdf import PdfReader

    RFND = "/api/crm/customer-refunds"
    c = cust(db)
    laptop = _product(db, name="Laptop", hsn=_hsn_code(db))
    mouse = _product(db, name="Mouse", hsn=_hsn_code(db))
    stock_in(db, laptop, "5", "40000")
    stock_in(db, mouse, "100", "200")

    def figures(outstanding, credit, advance):
        s = client.get(f"/api/crm/customers/{c.id}/payment-summary", headers=ctx.hdr)
        assert s.status_code == 200, s.text
        s = s.json()
        assert (s["outstanding"], s["credit"], s["advance_on_orders"]) == (
            outstanding,
            credit,
            advance,
        )
        assert_invariant(db)

    def confirmed_order(lines):
        o = _order(client, ctx, c, lines)
        r = _act(client, ctx.hdr, o["id"], "confirm")
        assert r.status_code == 200, r.text
        return r.json()

    def invoice(o, qtys):
        lines = {ln["product_id"]: ln["id"] for ln in o["lines"]}
        body = {
            "lines": [
                {
                    "sales_order_line_id": lines[str(p.id)],
                    "qty": q,
                    "serial_unit_ids": [],
                }
                for p, q in qtys
            ]
        }
        r = client.post(f"{SO}/{o['id']}/invoices", headers=ctx.hdr, json=body)
        assert r.status_code == 201, r.text
        r = issue(client, ctx, r.json()["id"])
        assert r.status_code == 200, r.text
        return r.json()

    so1 = confirmed_order(
        [_ln(laptop, "3", price="50000"), _ln(mouse, "10", price="500")]
    )
    assert so1["grand_total"] == "182900.00"
    p1 = pay(client, ctx, c, "182900", [("order", so1["id"], "182900")], mode="upi")
    figures("0.00", "0.00", "182900.00")

    inv1 = invoice(so1, [(laptop, "2"), (mouse, "4")])
    assert inv1["grand_total"] == "120360.00"
    assert (inv1["due"], inv1["payment_status"]) == ("0.00", "paid")
    figures("0.00", "0.00", "62540.00")

    inv2 = invoice(so1, [(mouse, "6")])
    assert inv2["grand_total"] == "3540.00"
    assert (inv2["due"], inv2["payment_status"]) == ("0.00", "paid")
    figures("0.00", "0.00", "59000.00")

    r = _act(client, ctx.hdr, so1["id"], "close", {"reason": "rest not needed"})
    assert r.status_code == 200, r.text
    figures("0.00", "59000.00", "0.00")

    so2 = confirmed_order([_ln(mouse, "60", price="500")])
    inv3 = invoice(so2, [(mouse, "60")])
    assert inv3["grand_total"] == "35400.00"
    figures("35400.00", "59000.00", "0.00")
    r = client.post(f"{INV}/{inv3['id']}/apply-credit", headers=ctx.hdr, json={})
    assert r.status_code == 200, r.text
    assert (r.json()["applied"], r.json()["credit_left"]) == ("35400.00", "23600.00")
    figures("0.00", "23600.00", "0.00")

    r = client.post(
        RFND,
        headers=ctx.hdr,
        json={
            "customer_id": str(c.id),
            "payment_date": "2026-12-05",
            "mode": "cash",
            "amount": "10000",
        },
    )
    assert r.status_code == 201, r.text
    r1 = r.json()
    figures("0.00", "13600.00", "0.00")

    cancel_inv(client, ctx, inv1["id"])  # order closed -> money to credit
    figures("0.00", "133960.00", "0.00")

    r = client.post(f"{PAY}/{p1['id']}/cancel", headers=ctx.hdr, json={"reason": "x"})
    assert r.status_code == 409, r.text
    assert r1["number"] in r.json()["detail"]
    figures("0.00", "133960.00", "0.00")

    r = client.post(f"{RFND}/{r1['id']}/cancel", headers=ctx.hdr, json={"reason": "x"})
    assert r.status_code == 200, r.text
    figures("0.00", "143960.00", "0.00")

    r = client.post(
        f"{PAY}/{p1['id']}/cancel", headers=ctx.hdr, json={"reason": "bounced"}
    )
    assert r.status_code == 200, r.text
    assert get_inv(client, ctx, inv2["id"])["due"] == "3540.00"
    assert get_inv(client, ctx, inv3["id"])["due"] == "35400.00"
    figures("38940.00", "0.00", "0.00")

    r = client.get(f"{PAY}/{p1['id']}/pdf", headers=ctx.hdr)
    assert r.status_code == 200, r.text
    reader = PdfReader(io.BytesIO(r.content))
    t = " ".join(" ".join(pg.extract_text() for pg in reader.pages).split())
    assert "CANCELLED" in t and "applied before cancel" in t.lower()
    assert f"{inv2['number']} 3,540.00" in t
    assert f"{inv3['number']} 35,400.00" in t
    assert "Credit 1,43,960.00" in t
    assert inv1["number"] not in t
