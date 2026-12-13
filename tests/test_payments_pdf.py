"""Receipt / refund PDFs and the payments summary route."""

import io
from decimal import Decimal

import pytest
from pypdf import PdfReader

from app.invoices import service as isvc
from app.payments import service as psvc
from tests.helpers_sales import make_ctx
from tests.test_payments_credit_refund import RFND, refund
from tests.test_payments_hooks import PAY, TODAY, cust, issue_ok, opened, pay
from tests.test_quotations import seeded  # noqa: F401
from tests.test_rbac import _hdr, _make
from tests.test_sales_orders import _role_with

D = Decimal


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(isvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(psvc, "today_ist", lambda: TODAY)


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    c = make_ctx(client, db)
    c.prof.gstin = "27AAPFU0939F1ZV"
    c.prof.address_line1 = "12 MG Road"
    c.prof.city = "Pune"
    c.prof.state = "Maharashtra"
    db.commit()
    return c


def _flat(r) -> str:
    assert r.status_code == 200, r.text
    reader = PdfReader(io.BytesIO(r.content))
    return " ".join(" ".join(p.extract_text() for p in reader.pages).split())


def test_receipt_pdf_contents(client, db, ctx):
    c = cust(db)
    c.company_name = "Zed Traders"
    c.gstin = "27ABCDE1234F1Z5"
    c.billing_address = {"line1": "5 Park St", "city": "Bengaluru", "pincode": "560001"}
    db.commit()
    e = opened(client, db, ctx, c)
    inv = issue_ok(client, ctx, e, "2")
    p = pay(client, ctx, c, "2500", [("invoice", inv["id"], "1000")], mode="cheque")
    r = client.get(f"{PAY}/{p['id']}/pdf", headers=ctx.hdr)
    assert r.headers["content-type"] == "application/pdf"
    assert "RCPT-26-27-00001.pdf" in r.headers["content-disposition"]
    t = _flat(r)
    for s in (
        p["number"],
        "Payment Receipt",
        "Received with thanks",
        "Authorised Signatory",
        "Zed Traders",
        "27ABCDE1234F1Z5",
        "5 Park St",
        "Rupees Two Thousand Five Hundred Only",
        "12 MG Road",
        inv["number"],
        "Credit",
        "Cheque",
    ):
        assert s in t, s
    assert "CANCELLED" not in t


def test_refund_pdf_title(client, db, ctx):
    c = cust(db)
    p = pay(client, ctx, c, "3000")
    rf = refund(client, ctx, c, "1000").json()
    r = client.get(f"{RFND}/{rf['id']}/pdf", headers=ctx.hdr)
    t = _flat(r)
    assert "Refund Voucher" in t and rf["number"] in t and p["number"] in t
    assert "Received with thanks" not in t
    assert client.get(f"{RFND}/{p['id']}/pdf", headers=ctx.hdr).status_code == 404
    assert client.get(f"{PAY}/{rf['id']}/pdf", headers=ctx.hdr).status_code == 404


def test_cancelled_receipt_pdf_banner_and_applied_before_cancel(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    inv = issue_ok(client, ctx, e, "1")
    p = pay(client, ctx, c, "5000", [("invoice", inv["id"], "1000")])
    r = client.post(
        f"{PAY}/{p['id']}/cancel", headers=ctx.hdr, json={"reason": "bounced"}
    )
    assert r.status_code == 200, r.text
    r = client.get(f"{PAY}/{p['id']}/pdf", headers=ctx.hdr)
    t = _flat(r)
    assert "CANCELLED" in t and "applied before cancel" in t.lower()
    assert inv["number"] in t and "bounced" in t
    assert "Received with thanks" not in t


def test_pdf_needs_download_permission(client, db, ctx):
    c = cust(db)
    p = pay(client, ctx, c, "100")
    rf = refund(client, ctx, c, "10").json()
    _role_with(db, "Payments viewer P", "payments.view")
    _make(db, "pm3@x.com", ["Payments viewer P"])  # payments.view only
    h = _hdr(client, "pm3@x.com")
    assert client.get(f"{PAY}/{p['id']}/pdf", headers=h).status_code == 403
    assert client.get(f"{RFND}/{rf['id']}/pdf", headers=h).status_code == 403
    assert client.get(f"{PAY}/{p['id']}", headers=h).status_code == 200


def test_dashboard_outstanding_receivables(client, db, ctx):
    base = client.get(f"{PAY}/summary", headers=ctx.hdr)
    assert base.status_code == 200, base.text
    b = base.json()
    c = cust(db)
    e = opened(client, db, ctx, c)
    inv = issue_ok(client, ctx, e, "2")  # 2,000 due
    pay(client, ctx, c, "1000", [("invoice", inv["id"], "1000")])
    pay(client, ctx, c, "500")  # credit
    old = pay(client, ctx, c, "700", day="2026-11-20")  # credit, last month
    s = client.get(f"{PAY}/summary", headers=ctx.hdr).json()
    assert D(s["outstanding_receivables"]) - D(b["outstanding_receivables"]) == D(
        "1000"
    )
    assert D(s["credit_total"]) - D(b["credit_total"]) == D("1200")
    assert D(s["receipts_this_month"]) - D(b["receipts_this_month"]) == D("1500")
    client.post(f"{PAY}/{old['id']}/cancel", headers=ctx.hdr, json={"reason": "x"})
    s2 = client.get(f"{PAY}/summary", headers=ctx.hdr).json()
    assert D(s2["credit_total"]) - D(b["credit_total"]) == D("500")
    _make(db, "emp3@x.com", ["Employee"])
    h = _hdr(client, "emp3@x.com")
    assert client.get(f"{PAY}/summary", headers=h).status_code == 403


def test_applied_to_order_invoices_then_orders_then_credit(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    inv = issue_ok(client, ctx, e, "2")
    p = pay(
        client,
        ctx,
        c,
        "3000",
        [("order", e.o["id"], "100"), ("invoice", inv["id"], "1000")],
    )
    assert [a["target"] for a in p["allocations"]] == ["invoice", "order", "credit"]
    (row,) = client.get(PAY, headers=ctx.hdr, params={"customer_id": str(c.id)}).json()[
        "items"
    ]
    assert [a["target"] for a in row["applied_to"]] == ["invoice", "order", "credit"]
    t = _flat(client.get(f"{PAY}/{p['id']}/pdf", headers=ctx.hdr))
    adv = t.index("Advance on")
    assert t.index(inv["number"]) < adv < t.rindex("Credit")
    # a cancelled receipt's "Applied before cancel" keeps the same order
    r = client.post(f"{PAY}/{p['id']}/cancel", headers=ctx.hdr, json={"reason": "x"})
    assert r.status_code == 200, r.text
    t = _flat(client.get(f"{PAY}/{p['id']}/pdf", headers=ctx.hdr))
    assert t.index(inv["number"]) < t.index("Advance on") < t.rindex("Credit")


def test_dashboard_receivables_include_opening_due(client, db, ctx):
    from tests.test_openings import put_c

    c = cust(db)
    before = client.get(f"{PAY}/summary", headers=ctx.hdr).json()
    assert put_c(client, ctx.hdr, c.id, "they_owe", "800").status_code == 200
    s = client.get(f"{PAY}/summary", headers=ctx.hdr).json()
    assert D(s["outstanding_receivables"]) - D(before["outstanding_receivables"]) == 800
    totals = client.get("/api/crm/receivables", headers=ctx.hdr).json()["totals"]
    assert D(s["outstanding_receivables"]) == D(totals["due"])
