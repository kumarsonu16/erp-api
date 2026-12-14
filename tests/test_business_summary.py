"""GET /api/crm/business-summary: figures computed from the journals."""
# ruff: noqa: F811

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.accounting import posting
from app.accounting.service import LineIn
from app.auth.service import create_user
from app.business_summary import router as bsrouter
from app.gst.models import GstPayment
from app.invoices import service as isvc
from app.ledgers import service as lsvc
from app.payments import service as psvc
from app.purchases.models import PurchaseInvoice
from app.vendor_payments import allocations as alloc
from tests.purchase_fixtures import fake, padmin, pclient  # noqa: F401
from tests.test_payments_hooks import (
    ctx,  # noqa: F401
    cust,
    issue_ok,
    opened,
)
from tests.test_payments_hooks import pay as cpay
from tests.test_quotations import seeded  # noqa: F401
from tests.test_rbac import _hdr, _make
from tests.test_sales_orders import _role_with
from tests.test_vendor_payments_record import body, make_bill, pay, vendor_of

D = Decimal
TODAY = date(2026, 12, 5)
URL = "/api/crm/business-summary"


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    for m in (psvc, isvc, alloc, lsvc, bsrouter):
        monkeypatch.setattr(m, "today_ist", lambda: TODAY)


@pytest.fixture
def root(db, seeded):
    return create_user(
        db, "root@x.com", "Root", "correct horse battery", is_superadmin=True
    )


def jv(db, on, lines, kind="customer_payment", sid=None, narration="test entry"):
    sid = sid or uuid.uuid4()
    posting.post(
        db, entry_date=on, narration=narration, actor=None,
        lines=lines, source_type=kind, source_id=sid,
    )  # fmt: skip
    return sid


def output(db, on, amount, code="2102"):
    return jv(db, on, [LineIn("1000", debit=D(amount)), LineIn(code, credit=D(amount))])


def inward(db, on, amount, code="1300"):
    return jv(db, on, [LineIn(code, debit=D(amount)), LineIn("1000", credit=D(amount))])


def get(c, hdr):
    r = c.get(URL, headers=hdr)
    assert r.status_code == 200, r.text
    return r.json()


def months(got):
    return {
        m["month"]: (
            D(m["collected"]), D(m["paid"]), D(m["to_pay"]), D(m["credit_carried"])
        )
        for m in got["gst_months"]
    }  # fmt: skip


def test_tiles_match_receivables_payables(pclient, padmin, db, fake, ctx):
    b1 = make_bill(pclient, padmin, fake, "3500", "B/1")
    v1 = vendor_of(db, b1)
    db.get(PurchaseInvoice, uuid.UUID(b1["id"])).due_date = date(2026, 11, 20)
    db.commit()
    assert (
        pay(pclient, padmin, body(v1, "500", [("bill", b1["id"], "500")])).status_code
        == 201
    )
    c = cust(db)
    e = opened(pclient, db, ctx, c, qty="5")
    issue_ok(pclient, ctx, e, "2")
    got = get(pclient, padmin)
    assert got["as_of"] == "2026-12-05"
    pt = pclient.get("/api/crm/payables", headers=padmin).json()["totals"]
    rt = pclient.get("/api/crm/receivables", headers=ctx.hdr).json()["totals"]
    assert D(got["payables"]["due"]) == D(pt["due"]) == D(3000)
    assert D(got["payables"]["overdue"]) == D(pt["overdue"]) == D(3000)
    assert D(got["receivables"]["due"]) == D(rt["due"]) > 0
    assert D(got["receivables"]["overdue"]) == D(rt["overdue"])


def test_cash_and_bank_balances(pclient, padmin, db, fake, ctx):
    b = make_bill(pclient, padmin, fake, "3500", "B/1")
    v = vendor_of(db, b)
    c = cust(db)
    cpay(pclient, ctx, c, "700")
    assert pay(pclient, padmin, body(v, "500", mode="upi")).status_code == 201
    got = get(pclient, padmin)
    assert D(got["cash"]["cash"]) == D(700)
    assert D(got["cash"]["bank"]) == D(-500)


def test_gst_month_to_pay(pclient, padmin, db, root):
    output(db, date(2026, 12, 2), "1800")
    inward(db, date(2026, 12, 3), "900")
    got = get(pclient, padmin)
    assert got["gst"] == {
        "month": "2026-12", "collected": "1800.00", "paid": "900.00",
        "paid_to_govt": "0.00", "to_pay": "900.00", "credit_carried": "0.00",
    }  # fmt: skip


def test_gst_credit_carried_forward(pclient, padmin, db, root):
    output(db, date(2026, 11, 2), "100")
    inward(db, date(2026, 11, 3), "500")
    output(db, date(2026, 12, 2), "300")
    m = months(get(pclient, padmin))
    assert m["2026-11"] == (D(100), D(500), 0, D(400))
    assert m["2026-12"] == (D(300), 0, 0, D(100))


def test_gst_credit_from_previous_fy(pclient, padmin, db, root):
    inward(db, date(2026, 2, 10), "700")
    output(db, date(2026, 3, 10), "200")  # 500 credit carried into April
    output(db, date(2026, 4, 10), "300")
    m = months(get(pclient, padmin))
    assert m["2026-04"] == (D(300), 0, 0, D(200))
    assert m["2026-05"] == (0, 0, 0, D(200))
    got = get(pclient, padmin)
    assert D(got["gst"]["credit_carried"]) == D(200)


def test_cancel_in_later_month(pclient, padmin, db, root):
    sid = output(db, date(2026, 9, 5), "1000")
    posting.reverse_source(
        db,
        "customer_payment",
        sid,
        actor=None,
        reason="x",
        entry_date=date(2026, 10, 6),
    )
    output(db, date(2026, 11, 5), "400")
    m = months(get(pclient, padmin))
    assert m["2026-09"] == (D(1000), 0, D(1000), 0)
    assert m["2026-10"] == (D(-1000), 0, 0, D(1000))
    assert m["2026-11"] == (D(400), 0, 0, D(600))


def test_gst_payment_nets_in_for_month(pclient, padmin, db, root):
    output(db, date(2026, 11, 2), "1000")
    sid = uuid.uuid4()
    gp = GstPayment(
        id=sid, number="GSTP/26-27/00001", for_month=date(2026, 11, 1),
        paid_on=TODAY, mode="cash", cgst=D(400), sgst=0, igst=0, cess=0,
        total=D(400), status="confirmed",
    )  # fmt: skip
    db.add(gp)
    db.flush()
    jv(
        db, TODAY, [LineIn("2100", debit=D(400)), LineIn("1000", credit=D(400))],
        kind="gst_payment", sid=sid,
    )  # fmt: skip
    got = get(pclient, padmin)
    nov = next(m for m in got["gst_months"] if m["month"] == "2026-11")
    assert nov["paid_to_govt"] == "400.00" and nov["to_pay"] == "600.00"
    dec = got["gst"]
    assert dec["month"] == "2026-12" and dec["paid_to_govt"] == "0.00"
    assert dec["to_pay"] == "0.00"
    # overpaid November carries into December
    jv(
        db, TODAY, [LineIn("2100", debit=D(700)), LineIn("1000", credit=D(700))],
        kind="gst_payment", sid=sid,
    )  # fmt: skip
    got = get(pclient, padmin)
    assert months(got)["2026-11"] == (D(1000), 0, 0, D(100))
    assert got["gst"]["credit_carried"] == "100.00"


def test_all_months_listed(pclient, padmin, db, root):
    got = get(pclient, padmin)
    assert [m["month"] for m in got["gst_months"]] == [
        f"2026-{n:02d}" for n in range(4, 13)
    ]
    assert all(D(m["collected"]) == 0 == D(m["to_pay"]) for m in got["gst_months"])
    assert got["gst"]["month"] == "2026-12"
    assert got["recent_cash"] == []


def test_recent_cash_order_and_reversals(pclient, padmin, db, root):
    a = jv(
        db,
        date(2026, 12, 1),
        [LineIn("1000", debit=D(100)), LineIn("4000", credit=D(100))],
    )
    jv(
        db,
        date(2026, 12, 3),
        [LineIn("1010", debit=D(50)), LineIn("4000", credit=D(50))],
    )
    jv(
        db, date(2026, 12, 3), [LineIn("1000", credit=D(30)), LineIn("5000", debit=D(30))],
        kind="vendor_payment", narration="Paid rent",
    )  # fmt: skip
    posting.reverse_source(
        db, "customer_payment", a, actor=None, reason="x", entry_date=date(2026, 12, 4)
    )
    rows = get(pclient, padmin)["recent_cash"]
    assert [
        (r["date"], r["account"], D(r["money_in"]), D(r["money_out"])) for r in rows
    ] == [
        ("2026-12-04", "cash", 0, D(100)),
        ("2026-12-03", "cash", 0, D(30)),
        ("2026-12-03", "bank", D(50), 0),
        ("2026-12-01", "cash", D(100), 0),
    ]
    assert rows[1]["label"] == "Paid rent"
    assert rows[0]["label"].startswith("Cancelled: ")
    assert rows[0]["source_type"] == "customer_payment"
    for n in range(25):
        jv(
            db,
            date(2026, 12, 2),
            [LineIn("1000", debit=D(1)), LineIn("4000", credit=D(1))],
        )
    rows = get(pclient, padmin)["recent_cash"]
    assert len(rows) == 20
    assert [r["date"] for r in rows] == sorted((r["date"] for r in rows), reverse=True)


def test_receipt_label(pclient, padmin, db, ctx):
    c = cust(db)
    p = cpay(pclient, ctx, c, "700")
    (row,) = get(pclient, padmin)["recent_cash"]
    assert row["label"] == f"Receipt {p['number']}"
    assert D(row["money_in"]) == 700


def test_permission(pclient, padmin, db):
    _role_with(db, "Nothing R", "customers.view")
    _make(db, "nr@x.com", ["Nothing R"])
    assert pclient.get(URL, headers=_hdr(pclient, "nr@x.com")).status_code == 403
    assert pclient.get(URL).status_code == 401
    _make(db, "acc@x.com", ["Accountant"])
    assert pclient.get(URL, headers=_hdr(pclient, "acc@x.com")).status_code == 200
