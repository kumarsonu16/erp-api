"""GET /api/crm/gst-report: the month-walk, periods, documents list, CSV."""
# ruff: noqa: F811

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.accounting import posting
from app.accounting.service import LineIn
from app.auth.service import create_user
from app.business_summary import router as bsrouter
from app.credit_notes import service as cnsvc
from app.debit_notes import service as dnsvc
from app.gst import report_router as grouter
from app.gst import service as gsvc
from app.gst.report import _safe
from app.invoices import service as isvc
from app.payments import service as psvc
from app.vendor_payments import allocations as alloc
from tests.purchase_fixtures import URL as BILL_URL
from tests.purchase_fixtures import fake, padmin, pclient  # noqa: F401
from tests.test_credit_notes import confirmed_note, ctx, ln, sold  # noqa: F401
from tests.test_debit_notes import ONE, bill_lines, make_bill
from tests.test_debit_notes import confirmed_note as confirmed_dn
from tests.test_debit_notes import ln as dln
from tests.test_payments_hooks import TODAY as INV_TODAY
from tests.test_payments_hooks import cancel_inv
from tests.test_quotations import seeded  # noqa: F401
from tests.test_rbac import _hdr, _make
from tests.test_sales_orders import _role_with

D = Decimal
TODAY = date(2026, 12, 14)
URL = "/api/crm/gst-report"
PAY = "/api/crm/gst-payments"


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    for m in (gsvc, grouter, isvc, psvc, cnsvc, bsrouter, dnsvc, alloc):
        monkeypatch.setattr(m, "today_ist", lambda: TODAY)


@pytest.fixture
def acct(client, db, seeded):
    create_user(db, "root@x.com", "Root", "correct horse battery", is_superadmin=True)
    _make(db, "gr@x.com", ["Accountant"])
    return _hdr(client, "gr@x.com")


def jv(db, on, lines, kind="customer_payment", sid=None):
    sid = sid or uuid.uuid4()
    posting.post(
        db, entry_date=on, narration="test entry", actor=None,
        lines=lines, source_type=kind, source_id=sid,
    )  # fmt: skip
    return sid


def output(db, on, amount, code="2100"):
    return jv(db, on, [LineIn("1000", debit=D(amount)), LineIn(code, credit=D(amount))])


def inward(db, on, amount, code="1300"):
    return jv(db, on, [LineIn(code, debit=D(amount)), LineIn("1000", credit=D(amount))])


def get(c, hdr, **params):
    r = c.get(URL, headers=hdr, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def pay_govt(c, hdr, for_month, paid_on, **heads):
    r = c.post(
        PAY, headers=hdr,
        json={"for_month": for_month, "paid_on": paid_on, "mode": "cash", **heads},
    )  # fmt: skip
    assert r.status_code == 201, r.text
    return r.json()


def test_month_heads_and_totals(client, db, acct):
    output(db, date(2026, 11, 3), "100", "2100")
    output(db, date(2026, 11, 4), "100", "2101")
    output(db, date(2026, 11, 5), "50", "2102")
    inward(db, date(2026, 11, 6), "30", "1300")
    inward(db, date(2026, 11, 6), "5", "1303")
    got = get(client, acct, period="month", month="2026-11")
    assert got["period"] == {
        "from": "2026-11-01",
        "to": "2026-11-30",
        "label": "November 2026",
    }
    heads = {h["head"]: h for h in got["heads"]}
    assert [h["head"] for h in got["heads"]] == ["cgst", "sgst", "igst", "cess"]
    assert heads["cgst"] == {
        "head": "cgst", "collected": "100.00", "paid": "30.00", "paid_to_govt": "0.00",
    }  # fmt: skip
    assert heads["cess"]["collected"] == "0.00" and heads["cess"]["paid"] == "5.00"
    assert got["credit_in"] == "0.00"
    assert got["available"] == got["to_pay"] == "215.00"
    assert got["credit_carried"] == "0.00"
    (m,) = got["months"]
    assert m["month"] == "2026-11" and m["collected"] == "250.00"


def test_payment_counts_in_for_month_not_paid_month(client, db, acct):
    """Review focus 1: November GST paid in December reduces November."""
    output(db, date(2026, 11, 3), "1000")
    pay_govt(client, acct, "2026-11", "2026-12-10", cgst="400")
    nov = get(client, acct, period="month", month="2026-11")
    assert nov["heads"][0]["paid_to_govt"] == "400.00"
    assert nov["to_pay"] == "600.00" and nov["available"] == "600.00"
    dec = get(client, acct, period="month", month="2026-12")
    assert dec["heads"][0]["paid_to_govt"] == "0.00"
    assert dec["to_pay"] == "0.00" and dec["credit_in"] == "0.00"
    # overpaying November carries credit into December
    pay_govt(client, acct, "2026-11", "2026-12-11", cgst="700")
    nov = get(client, acct, period="month", month="2026-11")
    assert nov["to_pay"] == "0.00" and nov["credit_carried"] == "100.00"
    dec = get(client, acct, period="month", month="2026-12")
    assert dec["credit_in"] == "100.00" and dec["credit_carried"] == "100.00"


def test_cancelled_payment_nets_out_in_for_month(client, db, acct):
    output(db, date(2026, 11, 3), "1000")
    p = pay_govt(client, acct, "2026-11", "2026-12-10", cgst="400")
    r = client.post(f"{PAY}/{p['id']}/cancel", headers=acct, json={"reason": "x"})
    assert r.status_code == 200, r.text
    got = get(client, acct, period="month", month="2026-11")
    assert got["to_pay"] == "1000.00" and got["heads"][0]["paid_to_govt"] == "0.00"
    # both the payment and its reversal are listed, one row each, negative reversal
    pays = [d for d in got["documents"] if d["group"] == "Payments"]
    assert [d["cgst"] for d in pays] == ["400.00", "-400.00"]
    assert pays[0]["kind"] == "GST payment" and pays[0]["label"] == p["number"]
    assert pays[0]["total"] == "400.00"


def test_quarter_and_fy_walk(client, db, acct):
    inward(db, date(2026, 2, 10), "700")  # FY 25-26 credit
    output(db, date(2026, 3, 10), "200")  # 500 carried into April
    output(db, date(2026, 4, 10), "300")  # 200 credit left
    output(db, date(2026, 5, 10), "100")
    output(db, date(2026, 7, 10), "900")
    q1 = get(client, acct, period="quarter", month="2026-05")
    assert q1["period"] == {
        "from": "2026-04-01",
        "to": "2026-06-30",
        "label": "Q1 FY 2026-27",
    }
    assert q1["credit_in"] == "500.00"
    assert q1["heads"][0]["collected"] == "400.00"
    assert q1["available"] == "-100.00" and q1["credit_carried"] == "100.00"
    assert q1["to_pay"] == "0.00"
    assert [m["month"] for m in q1["months"]] == ["2026-04", "2026-05", "2026-06"]
    q2 = get(client, acct, period="quarter", month="2026-08")
    assert q2["credit_in"] == "100.00" and q2["to_pay"] == "800.00"
    fy = get(client, acct, period="fy", month="2026-12")
    assert (
        fy["period"]["from"] == "2026-04-01" and fy["period"]["to"] == "2026-12-31"
    )  # clamped to now
    assert fy["period"]["label"] == "FY 2026-27"
    # months after the current one (December) are not included
    assert [m["month"] for m in fy["months"]][-1] == "2026-12"
    assert fy["credit_in"] == "500.00" and fy["heads"][0]["collected"] == "1300.00"
    assert fy["to_pay"] == "800.00"
    q4 = get(client, acct, period="quarter", month="2026-02")
    assert (
        q4["period"]["from"] == "2026-01-01"
        and q4["period"]["label"] == "Q4 FY 2025-26"
    )
    assert q4["credit_in"] == "0.00" and q4["credit_carried"] == "500.00"
    # a future month has nothing
    fut = get(client, acct, period="month", month="2027-02")
    assert fut["months"] == [] and fut["documents"] == [] and fut["to_pay"] == "0.00"


def test_defaults_to_current_month(client, db, acct):
    output(db, date(2026, 12, 2), "100")
    got = get(client, acct)
    assert got["period"]["label"] == "December 2026"
    assert got["to_pay"] == "100.00"


def test_documents_invoice_credit_note_and_cancel(client, db, acct, ctx):
    s = sold(client, db, ctx, qty="2")
    cn = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    got = get(client, acct, period="month", month=INV_TODAY.strftime("%Y-%m"))
    docs = {d["kind"]: d for d in got["documents"]}
    inv, note = docs["Invoice"], docs["Credit note"]
    assert inv["group"] == "Sales" and note["group"] == "Sales"
    assert inv["label"] == s.inv["number"] and note["label"] == cn["number"]
    assert inv["source_type"] == "sales_invoice" and note["source_id"] == cn["id"]
    assert inv["party"] and inv["party"] == note["party"]
    assert D(inv["taxable"]) > 0 and D(note["taxable"]) == -D(inv["taxable"]) / 2
    assert D(inv["cgst"]) + D(inv["sgst"]) + D(inv["igst"]) == D(inv["total"]) > 0
    assert D(note["total"]) == -D(inv["total"]) / 2  # credit note is negative collected
    assert D(got["heads"][0]["collected"]) + D(got["heads"][1]["collected"]) + D(
        got["heads"][2]["collected"]
    ) == D(inv["total"]) + D(note["total"])
    assert all(d["cess"] == "0.00" for d in got["documents"])


def test_other_and_purchase_groups(client, db, acct):
    inward(db, date(2026, 12, 3), "90", "1301")
    sid = jv(
        db, date(2026, 12, 4),
        [LineIn("1301", debit=D(10)), LineIn("1000", credit=D(10))],
        kind="purchase_invoice",
    )  # fmt: skip
    got = get(client, acct)
    kinds = {d["kind"]: d for d in got["documents"]}
    assert kinds["Other"]["group"] == "Other" and kinds["Other"]["sgst"] == "90.00"
    assert kinds["Bill"]["group"] == "Purchases" and kinds["Bill"]["source_id"] == str(
        sid
    )
    assert kinds["Bill"]["party"] is None and kinds["Bill"]["taxable"] == "0.00"


def test_csv_and_safe(client, db, acct):
    output(db, date(2026, 12, 2), "100")
    r = client.get(URL + ".csv", headers=acct, params={"period": "month"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    lines = r.text.strip().splitlines()
    assert (
        lines[0]
        == "Date,Type,Number,Party,GSTIN,Taxable,CGST,SGST,IGST,Cess,Total,Group"
    )
    assert lines[1].startswith(
        "2026-12-02,Other,test entry,,,0.00,100.00,0.00,0.00,0.00,100.00,Other"
    )
    for v in ("=1+1", "+1", "-1", "@x", " =1", "\t+1"):
        assert _safe(v) == "'" + v
    assert _safe("Acme") == "Acme"


def test_validation_and_permission(client, db, acct):
    for p in ({"period": "week"}, {"month": "2026-13"}, {"month": "bad"}):
        assert client.get(URL, headers=acct, params=p).status_code == 422
    _role_with(db, "Nothing G", "customers.view")
    _make(db, "ng@x.com", ["Nothing G"])
    h = _hdr(client, "ng@x.com")
    assert client.get(URL, headers=h).status_code == 403
    assert client.get(URL + ".csv", headers=h).status_code == 403
    assert client.get(URL).status_code == 401


def summary_gst(client, hdr):
    r = client.get("/api/crm/business-summary", headers=hdr)
    assert r.status_code == 200, r.text
    return r.json()


def test_period_header_follows_months_and_matches_summary(client, db, acct):
    """Oct owes 1000, Nov is a 700 credit month, Dec nets 300 against it."""
    output(db, date(2026, 10, 5), "1000")
    inward(db, date(2026, 11, 5), "700")
    output(db, date(2026, 12, 5), "300")
    dec = get(client, acct, period="month", month="2026-12")
    assert (dec["credit_in"], dec["to_pay"], dec["credit_carried"]) == (
        "700.00", "0.00", "400.00",
    )  # fmt: skip
    tile = summary_gst(client, acct)["gst"]
    assert tile["to_pay"] == dec["to_pay"] and tile["credit_carried"] == "400.00"
    q = get(client, acct, period="quarter", month="2026-12")
    assert (q["credit_in"], q["to_pay"], q["credit_carried"]) == (
        "0.00", "1000.00", "400.00",
    )  # fmt: skip
    assert q["heads"][0]["collected"] == "1300.00" and q["heads"][0]["paid"] == "700.00"
    fy = get(client, acct, period="fy", month="2026-12")
    assert (fy["to_pay"], fy["credit_carried"]) == ("1000.00", "400.00")
    nov = get(client, acct, period="month", month="2026-11")
    assert (nov["credit_in"], nov["to_pay"], nov["credit_carried"]) == (
        "0.00", "0.00", "700.00",
    )  # fmt: skip
    gm = {m["month"]: m for m in summary_gst(client, acct)["gst_months"]}
    for m in fy["months"]:
        assert gm[m["month"]]["to_pay"] == m["to_pay"]
        assert gm[m["month"]]["credit_carried"] == m["credit_carried"]


def test_future_dated_entries_are_ignored(client, db, acct):
    output(db, date(2026, 12, 5), "100")
    output(db, date(2026, 12, 20), "900")  # after today (Dec 14)
    got = get(client, acct)
    assert got["to_pay"] == "100.00" and len(got["documents"]) == 1
    assert summary_gst(client, acct)["gst"]["collected"] == "100.00"


def test_bill_debit_note_and_cancel_rows(pclient, padmin, db, fake, acct):
    b = make_bill(pclient, padmin, fake, ONE, number="B/1")
    (line,) = bill_lines(db, b)
    dn = confirmed_dn(pclient, padmin, b, [dln(line, "1")])
    b2 = make_bill(pclient, padmin, fake, ONE, number="B/2")
    r = pclient.post(
        f"{BILL_URL}/{b2['id']}/cancel", headers=padmin, json={"reason": "x"}
    )
    assert r.status_code == 200, r.text
    got = get(pclient, padmin, period="fy", month="2026-12")
    docs = got["documents"]
    bill = next(d for d in docs if d["label"] == b["number"])
    assert bill["kind"] == "Bill" and bill["group"] == "Purchases"
    assert (bill["taxable"], bill["cgst"], bill["sgst"], bill["total"]) == (
        "2000.00", "180.00", "180.00", "360.00",
    )  # fmt: skip
    assert bill["party"] == "Digit Computers Pvt Ltd" and bill["gstin"]
    note = next(d for d in docs if d["kind"] == "Debit note")
    assert note["label"] == dn["number"] and note["group"] == "Purchases"
    assert (note["taxable"], note["cgst"], note["total"]) == (
        "-1000.00",
        "-90.00",
        "-180.00",
    )
    rows = [d for d in docs if d["label"] == b2["number"]]
    assert [(d["taxable"], d["total"]) for d in rows] == [
        ("2000.00", "360.00"), ("-2000.00", "-360.00"),
    ]  # fmt: skip
    # CGST paid: 180 (bill) - 90 (debit note) + 0 (cancelled pair)
    assert got["heads"][0]["paid"] == "90.00"


def test_cancelled_invoice_rows(client, db, acct, ctx):
    s = sold(client, db, ctx, qty="2")
    cancel_inv(client, ctx, s.inv["id"])
    docs = get(client, acct, period="fy", month="2026-12")["documents"]
    rows = [d for d in docs if d["label"] == s.inv["number"]]
    assert len(rows) == 2 and rows[0]["kind"] == "Invoice"
    assert D(rows[0]["taxable"]) > 0 and D(rows[1]["taxable"]) == -D(rows[0]["taxable"])
    assert D(rows[1]["total"]) == -D(rows[0]["total"]) < 0


def test_fy_boundary_carry_ignores_earlier_unpaid(client, db, acct):
    output(db, date(2025, 4, 10), "100")  # owed in FY 25-26, never paid
    inward(db, date(2026, 3, 10), "50")  # 50 credit at the end of FY 25-26
    rep = get(client, acct, period="fy", month="2026-04")
    assert rep["months"][0]["month"] == "2026-04"
    assert rep["months"][0]["credit_in"] == "50.00"
    mar = get(client, acct, period="month", month="2026-03")["months"][0]
    assert mar["credit_carried"] == "50.00"
    apr = get(client, acct, period="month", month="2026-04")["months"][0]
    assert apr["credit_in"] == "50.00"
    summary = client.get("/api/crm/business-summary", headers=acct).json()
    ms = {m["month"]: m for m in summary["gst_months"]}
    assert ms["2026-04"]["credit_carried"] == "50.00"
