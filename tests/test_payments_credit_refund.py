"""Apply credit (invoice / order), re-allocate, cancel payment, refunds and
cancel refund, the customer payment summary, permissions."""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.audit.models import AuditLog
from app.customers.models import Customer
from app.invoices import service as isvc
from app.numbering.models import DocumentSequence
from app.payments import allocations as alloc
from app.payments import service as psvc
from app.payments.models import (
    CustomerPayment,
    PaymentAllocation,
    PaymentAllocationMove,
    RefundSource,
)
from app.payments.schemas import ReceiptIn, RefundIn
from tests.helpers_sales import make_ctx
from tests.test_payments_hooks import (
    CREDIT,
    INV,
    PAY,
    SO,
    TODAY,
    I,
    O,
    cust,
    get_inv,
    get_order,
    issue_ok,
    moves,
    opened,
    pay,
    rows,
)
from tests.test_quotations import seeded  # noqa: F401
from tests.test_rbac import _hdr, _make
from tests.test_sales_orders import _act, _role_with

D = Decimal
RFND = "/api/crm/customer-refunds"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(isvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(psvc, "today_ist", lambda: TODAY)


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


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


def apply_inv(client, ctx, iid, amount=None, hdr=None):
    return client.post(
        f"{INV}/{iid}/apply-credit",
        headers=hdr or ctx.hdr,
        json={} if amount is None else {"amount": str(amount)},
    )


def apply_order(client, ctx, oid, amount=None, hdr=None):
    return client.post(
        f"{SO}/{oid}/apply-credit",
        headers=hdr or ctx.hdr,
        json={} if amount is None else {"amount": str(amount)},
    )


def realloc(client, ctx, pid, from_id, amount, target, tid=None, hdr=None):
    b = {"from_allocation_id": str(from_id), "amount": str(amount), "target": target}
    if tid is not None:
        b["id"] = str(tid)
    return client.post(f"{PAY}/{pid}/reallocate", headers=hdr or ctx.hdr, json=b)


def cancel(client, ctx, pid, reason="entered twice", hdr=None):
    b = {} if reason is None else {"reason": reason}
    return client.post(f"{PAY}/{pid}/cancel", headers=hdr or ctx.hdr, json=b)


def refund(client, ctx, c, amount, hdr=None, mode="bank_transfer", day="2026-12-05"):
    return client.post(
        RFND,
        headers=hdr or ctx.hdr,
        json={
            "customer_id": str(c.id),
            "payment_date": day,
            "mode": mode,
            "reference": "NEFT-9",
            "amount": str(amount),
            "notes": "returned",
        },
    )


def cancel_refund(client, ctx, rid, reason="wrong", hdr=None):
    b = {} if reason is None else {"reason": reason}
    return client.post(f"{RFND}/{rid}/cancel", headers=hdr or ctx.hdr, json=b)


def alloc_id(client, ctx, pid, target):
    j = client.get(f"{PAY}/{pid}", headers=ctx.hdr).json()
    return next(a["id"] for a in j["allocations"] if a["target"] == target)


def drawn(db, rid) -> dict[str, D]:
    db.expire_all()
    return {
        str(r.payment_id): r.amount
        for r in db.scalars(select(RefundSource).where(RefundSource.refund_id == rid))
    }


# --- apply credit -----------------------------------------------------------------


def test_apply_credit_to_invoice_oldest_credit_first(client, db, ctx):
    c = cust(db)
    newer = pay(client, ctx, c, "1000", day="2026-12-01")
    older = pay(client, ctx, c, "1500", day="2026-11-01")
    e = opened(client, db, ctx, c)
    inv = issue_ok(client, ctx, e, "2")  # 2,000, nothing paid
    r = apply_inv(client, ctx, inv["id"])  # default: min(credit 2,500, due 2,000)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "applied": "2000.00",
        "credit_left": "500.00",
        "due": "0.00",
        "advance": None,
    }
    assert rows(db, older["id"]) == {I(inv): D(1500)}
    assert rows(db, newer["id"]) == {I(inv): D(500), CREDIT: D(500)}
    m = moves(db, older["id"], "apply_credit")
    assert [(x.from_target, x.to_target, x.amount) for x in m] == [
        ("credit", "invoice", D(1500))
    ]
    j = get_inv(client, ctx, inv["id"])
    assert (j["paid"], j["due"], j["payment_status"]) == ("2000.00", "0.00", "paid")
    # already paid: nothing to apply
    assert apply_inv(client, ctx, inv["id"]).status_code == 422
    assert_invariant(db)


def test_apply_credit_to_order_as_advance(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)  # 5,000
    p = pay(client, ctx, c, "4000", [("order", e.o["id"], "1000")])  # credit 3,000
    r = apply_order(client, ctx, e.o["id"], "500")
    assert r.status_code == 200, r.text
    assert r.json() == {
        "applied": "500.00",
        "credit_left": "2500.00",
        "due": None,
        "advance": "1500.00",
    }
    assert rows(db, p["id"]) == {O(e): D(1500), CREDIT: D(2500)}
    # default: min(credit 2,500, room 3,500)
    assert apply_order(client, ctx, e.o["id"]).json()["applied"] == "2500.00"
    assert rows(db, p["id"]) == {O(e): D(4000)}
    assert get_order(client, ctx, e.o["id"])["advance"] == "4000.00"
    # room capped: 1,000 left on the order, more credit than that
    pay(client, ctx, c, "3000")
    r = apply_order(client, ctx, e.o["id"])
    assert r.json() == {
        "applied": "1000.00",
        "credit_left": "2000.00",
        "due": None,
        "advance": "5000.00",
    }
    assert get_order(client, ctx, e.o["id"])["advance"] == "5000.00"
    assert {m.source for m in moves(db, p["id"]) if m.from_target} == {"apply_credit"}
    assert_invariant(db)


def test_apply_credit_more_than_available_422(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    inv = issue_ok(client, ctx, e, "3")  # due 3,000
    other = opened(client, db, ctx, c)
    # no credit at all
    assert apply_inv(client, ctx, inv["id"]).status_code == 422
    assert apply_order(client, ctx, other.o["id"]).status_code == 422
    p = pay(client, ctx, c, "1000")
    r = apply_inv(client, ctx, inv["id"], "1500")  # above the credit
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"] == ["body", "amount"]
    pay(client, ctx, c, "9000")  # credit 10,000 now
    assert apply_inv(client, ctx, inv["id"], "3000.01").status_code == 422  # > due
    assert apply_order(client, ctx, other.o["id"], "5000.01").status_code == 422
    # a draft invoice / an order that isn't open
    draft_only = opened(client, db, ctx, c)
    assert (
        _act(client, ctx.hdr, draft_only.o["id"], "cancel", {"reason": "x"}).status_code
        == 200
    )
    assert apply_order(client, ctx, draft_only.o["id"]).status_code == 422
    assert rows(db, p["id"]) == {CREDIT: D(1000)}
    assert_invariant(db)


# --- re-allocate ------------------------------------------------------------------


def test_reallocate_credit_to_other_open_invoice(client, db, ctx):
    c = cust(db)
    a = opened(client, db, ctx, c)
    b = opened(client, db, ctx, c)
    ia = issue_ok(client, ctx, a, "1")  # 1,000
    ib = issue_ok(client, ctx, b, "2")  # 2,000
    p = pay(client, ctx, c, "3000", [("invoice", ia["id"], "1000")])  # credit 2,000
    cid = alloc_id(client, ctx, p["id"], "credit")
    r = realloc(client, ctx, p["id"], cid, "1500", "invoice", ib["id"])
    assert r.status_code == 200, r.text
    assert rows(db, p["id"]) == {I(ia): D(1000), I(ib): D(1500), CREDIT: D(500)}
    assert moves(db, p["id"], "reallocate")[0].to_invoice_id is not None
    # over the invoice's due (500 left)
    cid = alloc_id(client, ctx, p["id"], "credit")
    assert (
        realloc(client, ctx, p["id"], cid, "500.01", "invoice", ib["id"]).status_code
        == 422
    )
    # more than the row holds
    assert (
        realloc(client, ctx, p["id"], cid, "600", "order", a.o["id"]).status_code == 422
    )
    # credit -> open order as advance, then order -> credit back
    r = realloc(client, ctx, p["id"], cid, "500", "order", a.o["id"])
    assert r.status_code == 200, r.text
    oid = alloc_id(client, ctx, p["id"], "order")
    assert realloc(client, ctx, p["id"], oid, "200", "credit").status_code == 200
    assert rows(db, p["id"]) == {
        I(ia): D(1000),
        I(ib): D(1500),
        O(a): D(300),
        CREDIT: D(200),
    }
    # order -> another open order
    other = opened(client, db, ctx, c)
    oid = alloc_id(client, ctx, p["id"], "order")
    assert (
        realloc(client, ctx, p["id"], oid, "300", "order", other.o["id"]).status_code
        == 200
    )
    assert rows(db, p["id"])[O(other)] == D(300)
    # another customer's invoice / same place
    c2 = cust(db)
    foreign = issue_ok(client, ctx, opened(client, db, ctx, c2), "1")
    cid = alloc_id(client, ctx, p["id"], "credit")
    assert (
        realloc(client, ctx, p["id"], cid, "100", "invoice", foreign["id"]).status_code
        == 422
    )
    assert realloc(client, ctx, p["id"], cid, "100", "credit").status_code == 422
    assert_invariant(db)


def test_reallocate_from_invoice_422(client, db, ctx):
    c = cust(db)
    a = opened(client, db, ctx, c)
    ia = issue_ok(client, ctx, a, "1")
    p = pay(client, ctx, c, "1000", [("invoice", ia["id"], "1000")])
    iid = alloc_id(client, ctx, p["id"], "invoice")
    r = realloc(client, ctx, p["id"], iid, "100", "credit")
    assert r.status_code == 422, r.text
    assert rows(db, p["id"]) == {I(ia): D(1000)}
    # an allocation of another payment
    q = pay(client, ctx, c, "100")
    qid = alloc_id(client, ctx, q["id"], "credit")
    assert (
        realloc(client, ctx, p["id"], qid, "50", "order", a.o["id"]).status_code == 422
    )


# --- cancel payment ---------------------------------------------------------------


def test_cancel_payment_restores_invoice_due(client, db, ctx):
    c = cust(db)
    a = opened(client, db, ctx, c)
    b = opened(client, db, ctx, c)
    ia = issue_ok(client, ctx, a, "2")  # 2,000
    p = pay(
        client,
        ctx,
        c,
        "3000",
        [("invoice", ia["id"], "2000"), ("order", b.o["id"], "500")],
    )
    assert get_inv(client, ctx, ia["id"])["due"] == "0.00"
    r = cancel(client, ctx, p["id"], " duplicate ")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "cancelled" and j["cancel_reason"] == "duplicate"
    assert j["cancelled_at"] and j["cancelled_by"]
    assert j["number"] == p["number"] and j["allocations"] == []
    out = [(m["from_target"], m["to_target"], m["amount"]) for m in j["moves"]]
    assert out[:3] == [
        (None, "invoice", "2000.00"),
        (None, "order", "500.00"),
        (None, "credit", "500.00"),
    ]
    assert sorted(out[3:]) == [
        ("credit", None, "500.00"),
        ("invoice", None, "2000.00"),
        ("order", None, "500.00"),
    ]
    assert get_inv(client, ctx, ia["id"])["due"] == "2000.00"
    assert get_order(client, ctx, b.o["id"])["advance"] == "0.00"
    assert alloc.customer_credit(db, c.id) == D(0)
    # the number stays used
    assert pay(client, ctx, c, "1")["number"] != p["number"]
    assert db.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.action == "customer_payment.cancel",
            AuditLog.entity_id == p["id"],
        )
    )
    # once only; and no proof on a cancelled payment
    assert cancel(client, ctx, p["id"]).status_code == 409
    assert db.get(CustomerPayment, p["id"]) is not None  # never deleted
    assert_invariant(db)


def test_cancel_payment_reason_required_422(client, db, ctx):
    c = cust(db)
    p = pay(client, ctx, c, "100")
    for reason in (None, "", "   "):
        r = cancel(client, ctx, p["id"], reason)
        assert r.status_code == 422, r.text
    db.expire_all()
    assert db.get(CustomerPayment, p["id"]).status == "active"
    assert rows(db, p["id"]) == {CREDIT: D(100)}


def test_cancel_partly_refunded_payment_409(client, db, ctx):
    c = cust(db)
    p = pay(client, ctx, c, "1000")
    rf = refund(client, ctx, c, "300")
    assert rf.status_code == 201, rf.text
    r = cancel(client, ctx, p["id"])
    assert r.status_code == 409, r.text
    assert rows(db, p["id"]) == {CREDIT: D(700)}
    # a refund isn't cancelled through the payment route
    assert cancel(client, ctx, rf.json()["id"]).status_code == 409
    assert cancel_refund(client, ctx, rf.json()["id"]).status_code == 200
    assert cancel(client, ctx, p["id"]).status_code == 200
    assert_invariant(db)


# --- refunds ----------------------------------------------------------------------


def test_refund_up_to_credit(client, db, ctx):
    c = cust(db)
    newer = pay(client, ctx, c, "2000", day="2026-12-01")
    older = pay(client, ctx, c, "1000", day="2026-11-01")
    r = refund(client, ctx, c, "1500")
    assert r.status_code == 201, r.text
    j = r.json()
    assert j["number"] == "RFND/26-27/00001"
    assert (j["kind"], j["status"], j["amount"]) == ("refund", "active", "1500.00")
    assert j["allocations"] == [] and j["proof_missing"] is True
    assert {x["number"]: x["amount"] for x in j["refund_links"]} == {
        older["number"]: "1000.00",
        newer["number"]: "500.00",
    }
    assert rows(db, older["id"]) == {}
    assert rows(db, newer["id"]) == {CREDIT: D(1500)}
    assert drawn(db, j["id"]) == {older["id"]: D(1000), newer["id"]: D(500)}
    m = moves(db, older["id"])[-1]
    assert (m.from_target, m.to_target, m.amount) == ("credit", None, D(1000))
    assert alloc.customer_credit(db, c.id) == D(1500)
    # the receipt shows the refund that drew from it
    rec = client.get(f"{PAY}/{older['id']}", headers=ctx.hdr).json()
    assert [(x["number"], x["status"]) for x in rec["refund_links"]] == [
        (j["number"], "active")
    ]
    # proof through the same routes
    pr = client.put(
        f"{PAY}/{j['id']}/proof",
        headers=ctx.hdr,
        files={"file": ("neft.png", PNG, "image/png")},
    )
    assert pr.status_code == 200, pr.text
    assert pr.json()["proof_missing"] is False
    assert client.delete(f"{PAY}/{j['id']}/proof", headers=ctx.hdr).status_code == 200
    # listed with kind=refund
    lst = client.get(PAY, headers=ctx.hdr, params={"kind": "refund"}).json()
    assert [x["number"] for x in lst["items"]] == [j["number"]]
    assert_invariant(db)


def test_refund_over_credit_422(client, db, ctx):
    c = cust(db)
    pay(client, ctx, c, "1000")
    r = refund(client, ctx, c, "1000.01")
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"] == ["body", "amount"]
    r = refund(client, ctx, c, "100", day="2026-12-31")  # future
    assert r.status_code == 422
    # nothing used: the first refund still gets 00001
    assert refund(client, ctx, c, "1000").json()["number"] == "RFND/26-27/00001"
    assert refund(client, ctx, c, "1").status_code == 422  # no credit left
    assert_invariant(db)


def test_cancel_refund_restores_credit_on_same_payments(client, db, ctx):
    c = cust(db)
    newer = pay(client, ctx, c, "2000", day="2026-12-01")
    older = pay(client, ctx, c, "1000", day="2026-11-01")
    rf = refund(client, ctx, c, "1500").json()
    # meanwhile some of newer's credit goes on an order
    e = opened(client, db, ctx, c)
    assert apply_order(client, ctx, e.o["id"], "1000").status_code == 200
    assert rows(db, newer["id"]) == {O(e): D(1000), CREDIT: D(500)}
    assert cancel_refund(client, ctx, rf["id"], None).status_code == 422
    assert cancel_refund(client, ctx, rf["id"], "  ").status_code == 422
    r = cancel_refund(client, ctx, rf["id"], "bounced")
    assert r.status_code == 200, r.text
    j = r.json()
    assert (j["status"], j["cancel_reason"]) == ("cancelled", "bounced")
    assert rows(db, older["id"]) == {CREDIT: D(1000)}
    assert rows(db, newer["id"]) == {O(e): D(1000), CREDIT: D(1000)}
    m = moves(db, older["id"])[-1]
    assert (m.from_target, m.to_target, m.source) == (None, "credit", "refund_cancel")
    db.expire_all()
    row = db.scalar(
        select(PaymentAllocation).where(PaymentAllocation.payment_id == older["id"])
    )
    assert row.source == "refund_cancel"
    assert alloc.customer_credit(db, c.id) == D(2000)
    assert cancel_refund(client, ctx, rf["id"]).status_code == 409
    # a receipt isn't a refund
    assert cancel_refund(client, ctx, older["id"]).status_code == 404
    assert_invariant(db)


# --- summary ----------------------------------------------------------------------


def test_customer_summary_figures(client, db, ctx):
    c = cust(db)
    a = opened(client, db, ctx, c)
    b = opened(client, db, ctx, c)
    ia = issue_ok(client, ctx, a, "2")  # 2,000
    ib = issue_ok(client, ctx, b, "1")  # 1,000
    p1 = pay(
        client,
        ctx,
        c,
        "4000",
        [("invoice", ia["id"], "500"), ("order", b.o["id"], "1500")],
        day="2026-11-01",
    )  # credit 2,000
    p2 = pay(client, ctx, c, "1000", [("invoice", ib["id"], "1000")])
    rf = refund(client, ctx, c, "300").json()
    gone = pay(client, ctx, c, "50", day="2026-12-02")
    assert cancel(client, ctx, gone["id"]).status_code == 200
    r = client.get(f"/api/crm/customers/{c.id}/payment-summary", headers=ctx.hdr)
    assert r.status_code == 200, r.text
    s = r.json()
    assert (s["outstanding"], s["advance_on_orders"], s["credit"]) == (
        "1500.00",
        "1500.00",
        "1700.00",
    )
    assert s["open_invoices"] == [
        {
            "id": ia["id"],
            "number": ia["number"],
            "invoice_date": ia["invoice_date"],
            "total": "2000.00",
            "paid": "500.00",
            "settled": "0.00",
            "due": "1500.00",
        }
    ]
    assert [(h["number"], h["kind"], h["status"]) for h in s["history"]] == [
        (rf["number"], "refund", "active"),
        (gone["number"], "receipt", "cancelled"),
        (p2["number"], "receipt", "active"),
        (p1["number"], "receipt", "active"),
    ]
    assert s["history"][0]["amount"] == "300.00"
    missing = client.get(
        "/api/crm/customers/00000000-0000-0000-0000-000000000000/payment-summary",
        headers=ctx.hdr,
    )
    assert missing.status_code == 404


# --- permissions ------------------------------------------------------------------


def test_permissions_create_vs_delete(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    inv = issue_ok(client, ctx, e, "1")
    p = pay(client, ctx, c, "5000")
    _role_with(db, "Payments viewer C", "payments.view")
    _make(db, "pm2@x.com", ["Payments viewer C"])  # payments.view only
    _make(db, "se2@x.com", ["Sales Executive"])  # view + create
    _make(db, "emp2@x.com", ["Employee"])  # nothing
    view, se, none = (
        _hdr(client, "pm2@x.com"),
        _hdr(client, "se2@x.com"),
        _hdr(client, "emp2@x.com"),
    )
    summary = f"/api/crm/customers/{c.id}/payment-summary"
    assert client.get(summary, headers=view).status_code == 200
    assert client.get(summary, headers=none).status_code == 403
    # create-type: view-only refused, create allowed
    assert apply_inv(client, ctx, inv["id"], "100", hdr=view).status_code == 403
    assert apply_order(client, ctx, e.o["id"], "100", hdr=view).status_code == 403
    cid = alloc_id(client, ctx, p["id"], "credit")
    assert (
        realloc(client, ctx, p["id"], cid, "1", "credit", hdr=view).status_code == 403
    )
    assert refund(client, ctx, c, "1", hdr=view).status_code == 403
    assert apply_inv(client, ctx, inv["id"], "100", hdr=se).status_code == 200
    assert apply_order(client, ctx, e.o["id"], "100", hdr=se).status_code == 200
    cid = alloc_id(client, ctx, p["id"], "credit")
    r = realloc(client, ctx, p["id"], cid, "100", "order", e.o["id"], hdr=se)
    assert r.status_code == 200, r.text
    rf = refund(client, ctx, c, "10", hdr=se)
    assert rf.status_code == 201, rf.text
    # cancels need payments.delete
    assert cancel_refund(client, ctx, rf.json()["id"], hdr=se).status_code == 403
    assert cancel(client, ctx, p["id"], hdr=se).status_code == 403
    assert cancel_refund(client, ctx, rf.json()["id"]).status_code == 200
    assert cancel(client, ctx, p["id"]).status_code == 200
    assert_invariant(db)


# --- review fixes -----------------------------------------------------------------


def test_lock_for_skips_credit_of_payments_committed_after_read(engine, monkeypatch):
    """A receipt committed between reading the customer's payment ids and
    locking them adds credit on an unlocked payment: it is left alone this
    time (no KeyError / ValueError)."""
    # a committed-DB race on locks; the journals aren't seeded there
    monkeypatch.setattr(psvc, "post_receipt", lambda *a, **kw: None)
    monkeypatch.setattr(psvc, "post_refund", lambda *a, **kw: None)
    monkeypatch.setattr(alloc, "post_move", lambda *a, **kw: None)
    when = date(2025, 6, 2)  # previous FY: its own receipt / refund series
    tag = uuid.uuid4().hex[:8]
    with Session(engine) as s:
        c = Customer(
            client_id=f"C{tag}",
            customer_type="company",
            company_name="Race Credit Co",
            gst_registration_type="regular",
            place_of_supply="27",
        )
        s.add(c)
        s.commit()
        cid = c.id

    def receipt(s, amount):
        data = ReceiptIn.model_validate(
            {
                "customer_id": str(cid),
                "payment_date": when.isoformat(),
                "mode": "cash",
                "amount": amount,
            }
        )
        p = psvc.record_receipt(s, None, data)
        s.commit()
        return p.id

    real = alloc.lock_payments
    late: list[uuid.UUID] = []

    def racing(db_, ids):
        if not late:
            late.append(uuid.uuid4())  # guard: inject once
            with Session(engine) as other:
                late[0] = receipt(other, "500")
        return real(db_, ids)

    try:
        with Session(engine) as s:
            first = receipt(s, "1000")
        monkeypatch.setattr(alloc, "lock_payments", racing)
        with Session(engine) as s:
            r = psvc.record_refund(
                s,
                None,
                RefundIn.model_validate(
                    {
                        "customer_id": str(cid),
                        "payment_date": when.isoformat(),
                        "mode": "cash",
                        "amount": "1000",
                    }
                ),
            )
            s.commit()
            assert r.number == "RFND/25-26/00001"
        monkeypatch.setattr(alloc, "lock_payments", real)
        with Session(engine) as s:
            left = {
                a.payment_id: (a.target, a.amount)
                for a in s.scalars(
                    select(PaymentAllocation).where(
                        PaymentAllocation.payment_id.in_([first, late[0]])
                    )
                )
            }
            assert left == {late[0]: ("credit", D(500))}
    finally:
        monkeypatch.setattr(alloc, "lock_payments", real)
        with Session(engine) as s:
            pids = list(
                s.scalars(
                    select(CustomerPayment.id).where(CustomerPayment.customer_id == cid)
                )
            )
        with Session(engine) as s:  # audit_logs are append-only
            s.execute(text("SET LOCAL session_replication_role = replica"))
            s.execute(delete(AuditLog).where(AuditLog.entity_id.in_(pids)))
            s.commit()
        with Session(engine) as s:
            s.execute(delete(RefundSource).where(RefundSource.refund_id.in_(pids)))
            s.execute(
                delete(PaymentAllocationMove).where(
                    PaymentAllocationMove.payment_id.in_(pids)
                )
            )
            s.execute(
                delete(PaymentAllocation).where(PaymentAllocation.payment_id.in_(pids))
            )
            s.execute(delete(CustomerPayment).where(CustomerPayment.id.in_(pids)))
            s.execute(delete(Customer).where(Customer.id == cid))
            s.execute(
                delete(DocumentSequence).where(
                    DocumentSequence.doc_type.in_(
                        ("payment_received", "customer_refund")
                    ),
                    DocumentSequence.fiscal_year == "2025-26",
                )
            )
            s.commit()


def test_cancel_refund_source_not_active_receipt_409(client, db, ctx):
    c = cust(db)
    p = pay(client, ctx, c, "1000")
    rf = refund(client, ctx, c, "300").json()
    # simulate a source that is no longer an active receipt
    db.expire_all()
    db.get(CustomerPayment, p["id"]).status = "cancelled"
    db.commit()
    r = cancel_refund(client, ctx, rf["id"])
    assert r.status_code == 409, r.text
    db.expire_all()
    assert db.get(CustomerPayment, rf["id"]).status == "active"


def test_cancel_payment_locks_invoice_parent_orders(client, db, ctx, monkeypatch):
    c = cust(db)
    a = opened(client, db, ctx, c)
    ia = issue_ok(client, ctx, a, "1")
    p = pay(client, ctx, c, "1000", [("invoice", ia["id"], "1000")])
    calls = []
    real = psvc.lock_docs

    def spy(db_, oids, iids):
        calls.append(({str(x) for x in oids}, {str(x) for x in iids}))
        return real(db_, oids, iids)

    monkeypatch.setattr(psvc, "lock_docs", spy)
    assert cancel(client, ctx, p["id"]).status_code == 200
    assert calls == [({a.o["id"]}, {ia["id"]})]
