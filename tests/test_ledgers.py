"""Vendor / customer ledgers, statement PDFs, payables and receivables."""

import io
import uuid
from datetime import date
from decimal import Decimal

import pytest
from pypdf import PdfReader

from app.invoices import service as isvc
from app.ledgers import service as lsvc
from app.payments import allocations as palloc
from app.payments import service as psvc
from app.purchases.models import PurchaseInvoice
from app.vendor_payments import allocations as alloc
from app.vendors.models import Vendor
from tests.purchase_fixtures import URL
from tests.test_openings import put_c, put_v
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
from tests.test_vendor_payments_record import (
    body,
    make_bill,
    pay,
    vendor_of,
)

D = Decimal
TODAY = date(2026, 12, 5)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(psvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(isvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(alloc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(lsvc, "today_ist", lambda: TODAY)


def text_of(r) -> str:
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/pdf"
    reader = PdfReader(io.BytesIO(r.content))
    return " ".join(" ".join(p.extract_text() for p in reader.pages).split())


def vledger(c, hdr, vid, **q):
    return c.get(f"/api/crm/vendors/{vid}/ledger", headers=hdr, params=q)


def cledger(c, hdr, cid, **q):
    return c.get(f"/api/crm/customers/{cid}/ledger", headers=hdr, params=q)


def shape(rows):
    return [
        (r["doc_type"], D(r["increase"]), D(r["decrease"]), D(r["balance"]))
        for r in rows
    ]


def shri_scenario(pclient, padmin, db, fake):
    """Opening 40,000 we_owe, bill 3,500 (2 Nov), payment 20,000 (1 Dec) on
    the opening balance: 40,000 / 43,500 / 23,500."""
    bill = make_bill(pclient, padmin, fake, "3500", "B/1")
    vid = vendor_of(db, bill)
    db.get(Vendor, vid).name = "SHRI INFOTECH"
    db.commit()
    assert put_v(pclient, padmin, vid, "we_owe", "40000").status_code == 200
    r = pay(pclient, padmin, body(vid, "20000", [("opening", None, "20000")]))
    assert r.status_code == 201, r.text
    return bill, vid


def test_vendor_ledger_rows_and_balances(pclient, padmin, db, fake):
    bill, vid = shri_scenario(pclient, padmin, db, fake)
    r = vledger(pclient, padmin, vid)
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["party"]["name"] == "SHRI INFOTECH"
    assert got["period"] == {"from": "2026-04-01", "to": "2026-12-05"}
    assert D(got["opening_balance"]) == 0
    assert shape(got["rows"]) == [
        ("Opening balance", D(40000), 0, D(40000)),
        ("Bill", D(3500), 0, D(43500)),
        ("Payment", 0, D(20000), D(23500)),
    ]
    assert D(got["closing_balance"]) == D("23500")
    bill_row = got["rows"][1]
    assert bill_row["doc_number"].startswith("PI/")
    assert bill_row["doc_id"] == bill["id"]
    assert got["rows"][2]["doc_number"].startswith("VPAY/")
    assert got["rows"][0]["doc_number"] is None
    cur = got["current"]
    assert (D(cur["due"]), D(cur["overdue"]), D(cur["advance"])) == (D(23500), 0, 0)
    assert [d["number"] for d in got["open_documents"]][-1] == bill_row["doc_number"]
    t = text_of(pclient.get(f"/api/crm/vendors/{vid}/ledger/pdf", headers=padmin))
    assert "Statement of account" in t
    assert "You owe SHRI INFOTECH ₹23,500.00" in t
    assert "Debit" not in t and "Credit" not in t


def test_vendor_owes_us_footer(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake, "3500", "B/1")
    vid = vendor_of(db, bill)
    db.get(Vendor, vid).name = "SHRI INFOTECH"
    db.commit()
    assert (
        pay(
            pclient, padmin, body(vid, "5500", [("bill", bill["id"], "3500")])
        ).status_code
        == 201
    )
    t = text_of(pclient.get(f"/api/crm/vendors/{vid}/ledger/pdf", headers=padmin))
    assert "SHRI INFOTECH owes you ₹2,000.00" in t


def test_moves_hidden(pclient, padmin, db, fake):
    b1 = make_bill(pclient, padmin, fake, "3500", "B/1")
    vid = vendor_of(db, b1)
    r = pay(pclient, padmin, body(vid, "5000"))  # advance, 1 Dec
    assert r.status_code == 201, r.text
    # auto-pay at confirm: the move is dated the bill date (2 Nov), before
    # the advance payment itself
    make_bill(pclient, padmin, fake, "3500", "B/2")
    got = vledger(pclient, padmin, vid, **{"from": "2026-01-01"}).json()
    assert [r["doc_type"] for r in got["rows"]] == ["Bill", "Bill", "Payment"]
    assert shape(got["rows"])[-1][3] == D(2000)
    assert D(got["closing_balance"]) == D(2000)
    cur = got["current"]
    assert D(cur["due"]) - D(cur["advance"]) == D(got["closing_balance"])
    assert D(cur["advance"]) == D(1500)
    assert D(cur["due"]) == alloc.vendor_due(db, vid)


def test_cancelled_bill_two_rows(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake, "3500", "B/1")
    vid = vendor_of(db, bill)
    r = pclient.post(f"{URL}/{bill['id']}/cancel", headers=padmin, json={})
    assert r.status_code == 200, r.text
    # the reversal is dated the real today, which may be past the fake one
    got = vledger(pclient, padmin, vid, to="2099-01-01").json()
    assert shape(got["rows"]) == [
        ("Bill", D(3500), 0, D(3500)),
        ("Bill cancelled", 0, D(3500), 0),
    ]
    assert got["rows"][1]["doc_number"] == got["rows"][0]["doc_number"]
    assert D(got["closing_balance"]) == 0


def test_period_opening_balance(pclient, padmin, db, fake):
    _, vid = shri_scenario(pclient, padmin, db, fake)
    got = vledger(pclient, padmin, vid, **{"from": "2026-11-15"}).json()
    assert D(got["opening_balance"]) == D(43500)
    assert shape(got["rows"]) == [("Payment", 0, D(20000), D(23500))]
    got = vledger(
        pclient, padmin, vid, **{"from": "2026-11-02", "to": "2026-11-30"}
    ).json()
    assert D(got["opening_balance"]) == D(40000)
    assert shape(got["rows"]) == [("Bill", D(3500), 0, D(43500))]
    assert D(got["closing_balance"]) == D(43500)
    assert (
        vledger(
            pclient, padmin, vid, **{"from": "2026-12-02", "to": "2026-12-01"}
        ).status_code
        == 422
    )


def test_empty_period_screen_and_pdf(pclient, padmin, db, fake):
    _, vid = shri_scenario(pclient, padmin, db, fake)
    q = {"from": "2026-12-02", "to": "2026-12-03"}
    got = vledger(pclient, padmin, vid, **q).json()
    assert got["rows"] == []
    assert D(got["opening_balance"]) == D(got["closing_balance"]) == D(23500)
    r = pclient.get(f"/api/crm/vendors/{vid}/ledger/pdf", headers=padmin, params=q)
    t = text_of(r)
    assert "Statement of account" in t and "You owe SHRI INFOTECH ₹23,500.00" in t
    # a party with nothing at all
    v2 = Vendor(name="Quiet Vendor")
    db.add(v2)
    db.commit()
    got = vledger(pclient, padmin, v2.id).json()
    assert got["rows"] == [] and D(got["closing_balance"]) == 0
    assert (
        pclient.get(f"/api/crm/vendors/{v2.id}/ledger/pdf", headers=padmin).status_code
        == 200
    )
    assert vledger(pclient, padmin, uuid.uuid4()).status_code == 404


def test_opening_replaced_shows_each_entry(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake, "3500", "B/1")
    vid = vendor_of(db, bill)
    assert put_v(pclient, padmin, vid, "we_owe", "40000").status_code == 200
    assert put_v(pclient, padmin, vid, "we_owe", "30000").status_code == 200
    got = vledger(pclient, padmin, vid, to="2099-01-01").json()
    types = [r["doc_type"] for r in got["rows"]]
    assert types.count("Opening balance") == 2
    assert types.count("Opening balance changed") == 1
    assert D(got["closing_balance"]) == D(33500)


def test_rahul_example_closes_at_zero(client, db, ctx):  # noqa: F811
    c = cust(db)
    c.company_name = "Rahul Sharma"
    db.commit()
    e = opened(client, db, ctx, c, qty="16", price="1000")
    assert e.o["grand_total"] == "18880.00"
    cpay(client, ctx, c, "18880", [("order", e.o["id"], "18880")])
    issue_ok(client, ctx, e, "16")
    got = cledger(client, ctx.hdr, c.id).json()
    assert sorted(shape(got["rows"])) == sorted(
        [
            ("Invoice", D(18880), 0, 0),
            ("Receipt", 0, D(18880), D(-18880)),
        ]
    )
    assert D(got["closing_balance"]) == 0
    assert D(got["current"]["due"]) == 0 and D(got["current"]["advance"]) == 0
    assert got["rows"][0]["doc_number"] and got["rows"][1]["doc_number"]
    t = text_of(client.get(f"/api/crm/customers/{c.id}/ledger/pdf", headers=ctx.hdr))
    assert "Statement of account" in t and "Rahul Sharma" in t


def test_customer_footers(client, db, ctx):  # noqa: F811
    c = cust(db)
    c.company_name = "GST Individual"
    db.commit()
    cpay(client, ctx, c, "10000")  # unallocated: customer credit
    t = text_of(client.get(f"/api/crm/customers/{c.id}/ledger/pdf", headers=ctx.hdr))
    assert "You hold ₹10,000.00 for GST Individual" in t
    assert put_c(client, ctx.hdr, c.id, "they_owe", "770").status_code == 200
    c2 = cust(db)
    c2.company_name = "Rahul Sharma"
    db.commit()
    assert put_c(client, ctx.hdr, c2.id, "they_owe", "770").status_code == 200
    t = text_of(client.get(f"/api/crm/customers/{c2.id}/ledger/pdf", headers=ctx.hdr))
    assert "Rahul Sharma owes you ₹770.00" in t


def test_closing_equals_current_due_minus_advance(client, db, ctx):  # noqa: F811
    c = cust(db)
    assert put_c(client, ctx.hdr, c.id, "they_owe", "1000").status_code == 200
    e = opened(client, db, ctx, c, qty="5")
    cpay(client, ctx, c, "3000", [("order", e.o["id"], "3000")])
    cpay(client, ctx, c, "700")  # credit
    issue_ok(client, ctx, e, "2")
    got = cledger(client, ctx.hdr, c.id, **{"from": "2026-01-01"}).json()
    cur = got["current"]
    assert D(cur["due"]) == palloc.customer_outstanding(db, c.id)
    assert D(cur["advance"]) == palloc.customer_advance(
        db, c.id
    ) + palloc.customer_credit(db, c.id)
    assert D(got["closing_balance"]) == D(cur["due"]) - D(cur["advance"])
    # running balance of the last row is the closing balance
    assert D(got["rows"][-1]["balance"]) == D(got["closing_balance"])


def test_payables_receivables_totals_and_filters(pclient, padmin, db, fake, ctx):  # noqa: F811
    b1 = make_bill(pclient, padmin, fake, "3500", "B/1")
    v1 = vendor_of(db, b1)
    db.get(PurchaseInvoice, uuid.UUID(b1["id"])).due_date = date(
        2026, 11, 20
    )  # overdue
    b2 = make_bill(
        pclient, padmin, fake, "2000", "B/2", vendor="Other Vendor", gstin=None
    )
    v2 = vendor_of(db, b2)
    db.get(Vendor, v2).name = "Zeta Supplies"
    assert (
        pay(pclient, padmin, body(v1, "500", [("bill", b1["id"], "500")])).status_code
        == 201
    )
    v3 = Vendor(name="Advance Only")
    db.add(v3)
    db.commit()
    assert pay(pclient, padmin, body(v3.id, "800")).status_code == 201

    r = pclient.get("/api/crm/payables", headers=padmin)
    assert r.status_code == 200, r.text
    got = r.json()
    by = {i["name"]: i for i in got["items"]}
    assert set(by) == {"Digit Computers Pvt Ltd", "Zeta Supplies", "Advance Only"}
    d = by["Digit Computers Pvt Ltd"]
    assert (D(d["due"]), D(d["overdue"]), D(d["advance"])) == (D(3000), D(3000), 0)
    assert D(d["due"]) == alloc.vendor_due(db, v1)
    assert d["oldest_unpaid_date"] == "2026-11-02"
    assert d["party_id"] == str(v1)
    assert (D(by["Zeta Supplies"]["due"]), D(by["Zeta Supplies"]["overdue"])) == (
        D(2000),
        0,
    )
    assert D(by["Advance Only"]["advance"]) == D(800)
    assert by["Advance Only"]["oldest_unpaid_date"] is None
    assert got["total"] == 3
    assert {k: D(v) for k, v in got["totals"].items()} == {
        "due": D(5000),
        "overdue": D(3000),
        "advance": D(800),
    }
    # due-first ordering
    assert got["items"][0]["name"] == "Digit Computers Pvt Ltd"

    only_due = pclient.get(
        "/api/crm/payables", headers=padmin, params={"only": "due"}
    ).json()
    assert {i["name"] for i in only_due["items"]} == {
        "Digit Computers Pvt Ltd",
        "Zeta Supplies",
    }
    assert D(only_due["totals"]["due"]) == D(5000)
    over = pclient.get(
        "/api/crm/payables", headers=padmin, params={"only": "overdue"}
    ).json()
    assert [i["name"] for i in over["items"]] == ["Digit Computers Pvt Ltd"]
    q = pclient.get("/api/crm/payables", headers=padmin, params={"q": "zeta"}).json()
    assert [i["name"] for i in q["items"]] == ["Zeta Supplies"]
    page = pclient.get(
        "/api/crm/payables", headers=padmin, params={"limit": 1, "offset": 1}
    ).json()
    assert len(page["items"]) == 1 and page["total"] == 3
    assert D(page["totals"]["due"]) == D(5000)

    # receivables: advance = order advance + credit
    c = cust(db)
    c.company_name = "Rahul Sharma"
    db.commit()
    e = opened(pclient, db, ctx, c, qty="5")
    cpay(pclient, ctx, c, "700")
    cpay(pclient, ctx, c, "3000", [("order", e.o["id"], "3000")])
    issue_ok(pclient, ctx, e, "2")
    r = pclient.get("/api/crm/receivables", headers=ctx.hdr)
    assert r.status_code == 200, r.text
    got = r.json()
    (row,) = [i for i in got["items"] if i["name"] == "Rahul Sharma"]
    assert D(row["due"]) == palloc.customer_outstanding(db, c.id)
    assert D(row["advance"]) == palloc.customer_advance(
        db, c.id
    ) + palloc.customer_credit(db, c.id)
    assert row["party_id"] == str(c.id)
    assert (
        pclient.get(
            "/api/crm/receivables", headers=ctx.hdr, params={"only": "overdue"}
        ).json()["items"]
        == []
    )


def test_permissions(pclient, padmin, db, fake, ctx):  # noqa: F811
    bill = make_bill(pclient, padmin, fake, "3500", "B/1")
    vid = vendor_of(db, bill)
    c = cust(db)
    cid = c.id
    _role_with(db, "VP view", "vendor_payments.view", "payments.view")
    _role_with(
        db,
        "VP both",
        "vendor_payments.view",
        "vendor_payments.download",
        "payments.view",
        "payments.download",
    )
    _role_with(db, "Nothing L", "customers.view")
    _make(db, "lv@x.com", ["VP view"])
    _make(db, "lb@x.com", ["VP both"])
    _make(db, "ln@x.com", ["Nothing L"])
    hv, hb, hn = (_hdr(pclient, f"{x}@x.com") for x in ("lv", "lb", "ln"))
    for url in (
        f"/api/crm/vendors/{vid}/ledger",
        f"/api/crm/customers/{cid}/ledger",
        "/api/crm/payables",
        "/api/crm/receivables",
    ):
        assert pclient.get(url, headers=hv).status_code == 200, url
        assert pclient.get(url, headers=hn).status_code == 403, url
        assert pclient.get(url).status_code == 401, url
    for url in (
        f"/api/crm/vendors/{vid}/ledger/pdf",
        f"/api/crm/customers/{cid}/ledger/pdf",
    ):
        assert pclient.get(url, headers=hv).status_code == 403, url
        assert pclient.get(url, headers=hn).status_code == 403, url
        assert pclient.get(url, headers=hb).status_code == 200, url
    # vendor side needs the vendor permission, customer side the payments one
    _role_with(db, "Only cust pay", "payments.view", "payments.download")
    _make(db, "lc@x.com", ["Only cust pay"])
    hc = _hdr(pclient, "lc@x.com")
    assert pclient.get(f"/api/crm/vendors/{vid}/ledger", headers=hc).status_code == 403
    assert pclient.get("/api/crm/payables", headers=hc).status_code == 403
    assert (
        pclient.get(f"/api/crm/customers/{cid}/ledger/pdf", headers=hc).status_code
        == 200
    )
    assert (
        pclient.get(f"/api/crm/customers/{uuid.uuid4()}/ledger", headers=hb).status_code
        == 404
    )
