"""GET /api/crm/cash-report: cash and bank rows with a running balance."""
# ruff: noqa: F811

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.accounting import posting
from app.accounting.service import LineIn
from app.auth.service import create_user
from app.cash_report import router as crrouter
from app.cash_report import service as crsvc
from tests.purchase_fixtures import padmin, pclient  # noqa: F401
from tests.test_payments_hooks import ctx, cust  # noqa: F401
from tests.test_payments_hooks import pay as cpay
from tests.test_quotations import seeded  # noqa: F401
from tests.test_rbac import _hdr, _make
from tests.test_sales_orders import _role_with

D = Decimal
TODAY = date(2026, 12, 14)
URL = "/api/crm/cash-report"


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(crrouter, "today_ist", lambda: TODAY)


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


def cash_in(db, on, amt, acct="1000", **kw):
    return jv(db, on, [LineIn(acct, debit=D(amt)), LineIn("4000", credit=D(amt))], **kw)


def cash_out(db, on, amt, acct="1000", **kw):
    return jv(db, on, [LineIn(acct, credit=D(amt)), LineIn("5000", debit=D(amt))], **kw)


def get(c, hdr, **params):
    r = c.get(URL, headers=hdr, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_opening_running_and_closing(pclient, padmin, db, root):
    cash_in(db, date(2026, 11, 20), 1000)  # before the period
    cash_out(db, date(2026, 11, 25), 200)
    cash_in(db, date(2026, 12, 2), 500)
    cash_out(db, date(2026, 12, 3), 100)
    cash_in(db, date(2026, 12, 20), 999)  # after `to`
    got = get(pclient, padmin, **{"from": "2026-12-01", "to": "2026-12-10"})
    assert (got["from"], got["to"], got["account"]) == (
        "2026-12-01", "2026-12-10", "both"
    )  # fmt: skip
    assert D(got["opening"]) == 800
    assert D(got["money_in"]) == 500 and D(got["money_out"]) == 100
    assert D(got["closing"]) == 1200
    assert [(r["date"], D(r["balance"])) for r in got["rows"]] == [
        ("2026-12-02", 1300),
        ("2026-12-03", 1200),
    ]
    assert got["rows"][0]["account"] == "cash"
    assert got["truncated"] is False


def test_account_filter_and_both(pclient, padmin, db, root):
    cash_in(db, date(2026, 11, 1), 100, "1000")
    cash_in(db, date(2026, 11, 1), 400, "1010")
    cash_in(db, date(2026, 12, 2), 50, "1000")
    cash_in(db, date(2026, 12, 3), 70, "1010")
    p = {"from": "2026-12-01", "to": "2026-12-14"}
    cash = get(pclient, padmin, account="cash", **p)
    assert D(cash["opening"]) == 100 and D(cash["closing"]) == 150
    assert [r["account"] for r in cash["rows"]] == ["cash"]
    bank = get(pclient, padmin, account="bank", **p)
    assert D(bank["opening"]) == 400 and D(bank["closing"]) == 470
    both = get(pclient, padmin, **p)
    assert D(both["opening"]) == 500 and D(both["closing"]) == 620
    assert [(r["account"], D(r["balance"])) for r in both["rows"]] == [
        ("cash", 550),
        ("bank", 620),
    ]


def test_reversal_appears_in_its_period(pclient, padmin, db, root):
    a = cash_in(db, date(2026, 11, 28), 100)
    posting.reverse_source(
        db, "customer_payment", a, actor=None, reason="x", entry_date=date(2026, 12, 4)
    )
    got = get(pclient, padmin, **{"from": "2026-12-01", "to": "2026-12-14"})
    assert D(got["opening"]) == 100
    (row,) = got["rows"]
    assert D(row["money_out"]) == 100 and D(row["balance"]) == 0
    assert D(got["closing"]) == 0
    nov = get(pclient, padmin, **{"from": "2026-11-01", "to": "2026-11-30"})
    assert D(nov["closing"]) == 100


def test_order_within_a_day(pclient, padmin, db, root):
    for n in (1, 2, 3):
        cash_in(db, date(2026, 12, 2), n)
    got = get(pclient, padmin)
    assert [D(r["money_in"]) for r in got["rows"]] == [1, 2, 3]
    assert [D(r["balance"]) for r in got["rows"]] == [1, 3, 6]


def test_defaults_this_month(pclient, padmin, db, root):
    cash_in(db, date(2026, 11, 30), 10)
    cash_in(db, date(2026, 12, 1), 5)
    got = get(pclient, padmin)
    assert (got["from"], got["to"]) == ("2026-12-01", "2026-12-14")
    assert D(got["opening"]) == 10 and len(got["rows"]) == 1


def test_from_after_to_422(pclient, padmin, root):
    r = pclient.get(
        URL, headers=padmin, params={"from": "2026-12-10", "to": "2026-12-01"}
    )
    assert r.status_code == 422
    r = pclient.get(URL, headers=padmin, params={"account": "safe"})
    assert r.status_code == 422


def test_by_kind(pclient, padmin, db, root):
    cash_in(db, date(2026, 12, 1), 100, kind="customer_payment")
    cash_out(db, date(2026, 12, 2), 30, kind="customer_refund")
    cash_out(db, date(2026, 12, 3), 40, kind="vendor_payment")
    cash_out(db, date(2026, 12, 4), 20, kind="gst_payment")
    cash_in(db, date(2026, 12, 5), 7, kind="party_opening")
    cash_out(db, date(2026, 12, 6), 3, kind=None)
    got = get(pclient, padmin)
    bk = {k["kind"]: k for k in got["by_kind"]}
    assert [k["kind"] for k in got["by_kind"]] == [
        "receipts", "refunds", "supplier_payments", "gst_paid", "other"
    ]  # fmt: skip
    assert [k["label"] for k in got["by_kind"]] == [
        "Receipts from customers",
        "Refunds to customers",
        "Payments to suppliers",
        "GST paid",
        "Other",
    ]
    assert (D(bk["receipts"]["money_in"]), D(bk["receipts"]["money_out"])) == (100, 0)
    assert (D(bk["refunds"]["money_in"]), D(bk["refunds"]["money_out"])) == (0, 30)
    assert D(bk["supplier_payments"]["money_out"]) == 40
    assert D(bk["gst_paid"]["money_out"]) == 20
    assert (D(bk["other"]["money_in"]), D(bk["other"]["money_out"])) == (7, 3)
    assert D(got["money_in"]) == sum(D(k["money_in"]) for k in got["by_kind"])
    assert D(got["money_out"]) == sum(D(k["money_out"]) for k in got["by_kind"])


def test_party_and_label(pclient, padmin, db, ctx):
    c = cust(db)
    p = cpay(pclient, ctx, c, "700")
    got = get(pclient, padmin, **{"from": "2020-01-01"})
    (row,) = got["rows"]
    assert row["label"] == f"Receipt {p['number']}"
    assert row["party"]
    assert row["source_type"] == "customer_payment"
    assert D(row["money_in"]) == 700


def test_truncated(pclient, padmin, db, root, monkeypatch):
    monkeypatch.setattr(crsvc, "ROW_CAP", 3)
    for n in range(5):
        cash_in(db, date(2026, 12, 2), 1)
    got = get(pclient, padmin)
    assert got["truncated"] is True and len(got["rows"]) == 3
    assert D(got["money_in"]) == 5 and D(got["closing"]) == 5


def test_csv(pclient, padmin, db, root):
    cash_in(db, date(2026, 12, 2), 10, narration="=HYPERLINK(1)")
    r = pclient.get(URL + ".csv", headers=padmin)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "cash-report" in r.headers["content-disposition"]
    lines = r.text.strip().splitlines()
    assert lines[0].startswith("Date,")
    assert "'=HYPERLINK(1)" in r.text
    assert len(lines) == 2


def test_permission(pclient, padmin, db):
    _role_with(db, "Nothing C", "customers.view")
    _make(db, "nc@x.com", ["Nothing C"])
    assert pclient.get(URL, headers=_hdr(pclient, "nc@x.com")).status_code == 403
    assert (
        pclient.get(URL + ".csv", headers=_hdr(pclient, "nc@x.com")).status_code == 403
    )
    assert pclient.get(URL).status_code == 401
    _make(db, "acc@x.com", ["Accountant"])
    assert pclient.get(URL, headers=_hdr(pclient, "acc@x.com")).status_code == 200


def test_to_clamped_to_today(pclient, padmin, db, root):
    cash_in(db, date(2026, 12, 2), 10)
    cash_in(db, date(2026, 12, 20), 99)  # future-dated
    got = get(pclient, padmin, **{"from": "2026-12-01", "to": "2027-01-31"})
    assert got["to"] == "2026-12-14"
    assert D(got["money_in"]) == 10 and D(got["closing"]) == 10


def test_gst_payment_and_cancel_rows(pclient, padmin, db, root, monkeypatch):
    from app.gst import service as gsvc

    monkeypatch.setattr(gsvc, "today_ist", lambda: TODAY)
    cash_in(db, date(2026, 12, 1), 1000)
    j = pclient.post(
        "/api/crm/gst-payments", headers=padmin,
        json={"for_month": "2026-11", "paid_on": "2026-12-10", "mode": "cash",
              "cgst": "100.00"},
    )  # fmt: skip
    assert j.status_code == 201, j.text
    number = j.json()["number"]
    got = get(pclient, padmin)
    paid = next(k for k in got["by_kind"] if k["kind"] == "gst_paid")
    assert D(paid["money_out"]) == 100
    row = next(r for r in got["rows"] if r["source_type"] == "gst_payment")
    assert D(row["money_out"]) == 100 and row["label"] == f"GST payment {number}"
    c = pclient.post(
        f"/api/crm/gst-payments/{j.json()['id']}/cancel",
        headers=padmin, json={"reason": "typo"},
    )  # fmt: skip
    assert c.status_code == 200, c.text
    got = get(pclient, padmin)
    back = [r for r in got["rows"] if r["label"].startswith("Cancelled: ")]
    assert len(back) == 1 and D(back[0]["money_in"]) == 100
    assert back[0]["label"] == f"Cancelled: GST payment {number}"
    paid = next(k for k in got["by_kind"] if k["kind"] == "gst_paid")
    assert D(paid["money_in"]) == 100 and D(paid["money_out"]) == 100


def test_closing_matches_business_summary(pclient, padmin, db, root, monkeypatch):
    from app.business_summary import router as bsrouter

    monkeypatch.setattr(bsrouter, "today_ist", lambda: TODAY)
    cash_in(db, date(2026, 11, 3), 700)
    cash_in(db, date(2026, 12, 2), 300, acct="1010")
    cash_out(db, date(2026, 12, 5), 50)
    cash_in(db, date(2026, 12, 30), 999)  # future: in neither
    rep = get(pclient, padmin, **{"from": "2026-12-01"})
    bs = pclient.get("/api/crm/business-summary", headers=padmin).json()
    assert D(rep["closing"]) == D(bs["cash"]["cash"]) + D(bs["cash"]["bank"]) == 950


def test_reversed_receipt_nets_to_zero(pclient, padmin, db, root):
    a = cash_in(db, date(2026, 12, 1), 100)
    posting.reverse_source(
        db, "customer_payment", a, actor=None, reason="x", entry_date=date(2026, 12, 4)
    )
    got = get(pclient, padmin)
    rec = next(k for k in got["by_kind"] if k["kind"] == "receipts")
    assert D(rec["money_in"]) - D(rec["money_out"]) == 0
    assert D(rec["money_in"]) == 100 and D(rec["money_out"]) == 100
