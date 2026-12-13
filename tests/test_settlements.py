"""Settle for less: close a bill's / invoice's small remainder as a discount."""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.accounting.models import JournalLine
from app.audit.models import AuditLog
from app.invoices import service as isvc
from app.payments import allocations as palloc
from app.payments import service as psvc
from app.purchases.models import PurchaseInvoice
from app.settlements.models import DocumentSettlement
from app.vendor_payments import allocations as alloc
from tests.purchase_fixtures import URL
from tests.test_payments_hooks import (
    INV,
    cancel_inv,
    ctx,  # noqa: F401
    cust,
    get_inv,
    issue_ok,
    opened,
)
from tests.test_payments_hooks import (
    pay as cpay,
)
from tests.test_quotations import seeded  # noqa: F401
from tests.test_rbac import _hdr, _make
from tests.test_vendor_payments_record import (
    _amounts,
    _entries,
    _net,
    body,
    detail,
    make_bill,
    pay,
    vendor_of,
)

D = Decimal
TODAY = date(2026, 12, 5)
BILL = f"{URL}"


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(psvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(isvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(alloc, "today_ist", lambda: TODAY)


def settle_bill(c, hdr, bill_id, amount="50", reason="round-off"):
    return c.post(
        f"{BILL}/{bill_id}/settle",
        headers=hdr,
        json={"amount": amount, "reason": reason},
    )


def settle_inv(c, hdr, inv_id, amount="50", reason="round-off"):
    return c.post(
        f"{INV}/{inv_id}/settle", headers=hdr, json={"amount": amount, "reason": reason}
    )


def part_paid_bill(pclient, padmin, db, fake, paid="3450"):
    bill = make_bill(pclient, padmin, fake)  # 3,500
    vid = vendor_of(db, bill)
    r = pay(pclient, padmin, body(vid, paid, [("bill", bill["id"], paid)]))
    assert r.status_code == 201, r.text
    return bill, vid


def invoice_2000(client, db, ctx, paid="1950"):  # noqa: F811
    c = cust(db)
    e = opened(client, db, ctx, c)
    inv = issue_ok(client, ctx, e, "2")  # 2,000
    if paid:
        cpay(client, ctx, c, paid, [("invoice", inv["id"], paid)])
    return c, inv


def test_settle_bill_after_part_payment(pclient, padmin, db, fake):
    bill, vid = part_paid_bill(pclient, padmin, db, fake)
    r = settle_bill(pclient, padmin, bill["id"])
    assert r.status_code == 201, r.text
    s = r.json()
    assert (s["amount"], s["status"], s["doc_type"]) == (
        "50.00",
        "active",
        "purchase_invoice",
    )
    d = detail(pclient, padmin, bill["id"])
    assert (d["paid"], d["settled"], d["due"], d["payment_status"]) == (
        "3450.00",
        "50.00",
        "0.00",
        "paid",
    )
    assert [x["id"] for x in d["settlements"]] == [s["id"]]
    (e,) = _entries(db, "settlement", s["id"])
    assert _amounts(e) == {("2000", "Dr"): D("50"), ("4200", "Cr"): D("50")}
    assert _net(db, "2000", vid, "cr") == alloc.vendor_due(db, vid) == D(0)
    (a,) = db.scalars(
        select(AuditLog).where(AuditLog.action == "settlement.created")
    ).all()
    assert a.entity_id == uuid.UUID(bill["id"])


def test_settle_invoice(client, db, ctx):  # noqa: F811
    c, inv = invoice_2000(client, db, ctx)
    r = settle_inv(client, ctx.hdr, inv["id"])
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    (en,) = _entries(db, "settlement", sid)
    assert _amounts(en) == {("5300", "Dr"): D("50"), ("1100", "Cr"): D("50")}
    cr = next(ln for ln in en.lines if ln.credit)
    assert cr.party_id == c.id
    j = get_inv(client, ctx, inv["id"])
    assert (j["paid"], j["settled"], j["due"], j["payment_status"]) == (
        "1950.00",
        "50.00",
        "0.00",
        "paid",
    )
    assert [x["id"] for x in j["settlements"]] == [sid]
    # list filter and the customer's figures use the settled due
    page = client.get(INV, headers=ctx.hdr, params={"payment_status": "paid"}).json()
    row = next(x for x in page["items"] if x["id"] == inv["id"])
    assert (row["due"], row["payment_status"]) == ("0.00", "paid")
    assert palloc.customer_outstanding(db, c.id) == D(0)


def test_customer_summary_after_settle(client, db, ctx):  # noqa: F811
    c, inv = invoice_2000(client, db, ctx, paid="1000")
    url = f"/api/crm/customers/{c.id}/payment-summary"
    assert settle_inv(client, ctx.hdr, inv["id"], "50").status_code == 201
    r = client.get(url, headers=ctx.hdr)
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["outstanding"] == "950.00"
    (row,) = s["open_invoices"]
    assert (row["total"], row["paid"], row["settled"], row["due"]) == (
        "2000.00",
        "1000.00",
        "50.00",
        "950.00",
    )
    # settling the rest closes it: no longer open, nothing outstanding
    assert settle_inv(client, ctx.hdr, inv["id"], "950").status_code == 201
    s = client.get(url, headers=ctx.hdr).json()
    assert s["open_invoices"] == [] and s["outstanding"] == "0.00"


def test_settle_more_than_due_refused(pclient, padmin, db, fake):
    bill, _ = part_paid_bill(pclient, padmin, db, fake)
    r = settle_bill(pclient, padmin, bill["id"], "50.01")
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "amount"]
    assert settle_bill(pclient, padmin, bill["id"], "0").status_code == 422
    assert settle_bill(pclient, padmin, bill["id"], reason="  ").status_code == 422
    assert settle_bill(pclient, padmin, bill["id"], "50").status_code == 201
    # nothing due any more
    assert settle_bill(pclient, padmin, bill["id"], "1").status_code == 422
    assert db.scalar(select(func.count()).select_from(DocumentSettlement)) == 1


def test_settle_not_open_document_refused(pclient, padmin, client, db, fake, ctx):  # noqa: F811
    bill, _ = part_paid_bill(pclient, padmin, db, fake)
    assert pclient.post(f"{URL}/{bill['id']}/cancel", headers=padmin).status_code == 200
    assert settle_bill(pclient, padmin, bill["id"]).status_code == 409
    assert settle_bill(pclient, padmin, uuid.uuid4()).status_code == 404
    assert settle_inv(client, ctx.hdr, uuid.uuid4()).status_code == 404


def test_pay_after_settle_capped(pclient, padmin, db, fake):
    bill = make_bill(pclient, padmin, fake)
    vid = vendor_of(db, bill)
    assert settle_bill(pclient, padmin, bill["id"], "50").status_code == 201
    r = pay(pclient, padmin, body(vid, "3500", [("bill", bill["id"], "3500")]))
    assert r.status_code == 422, r.text
    r = pay(pclient, padmin, body(vid, "3450", [("bill", bill["id"], "3450")]))
    assert r.status_code == 201, r.text
    d = detail(pclient, padmin, bill["id"])
    assert (d["due"], d["payment_status"]) == ("0.00", "paid")
    assert settle_bill(pclient, padmin, bill["id"], "1").status_code == 422


def test_receipt_and_credit_capped_after_settle(client, db, ctx):  # noqa: F811
    c, inv = invoice_2000(client, db, ctx, paid="1000")
    assert settle_inv(client, ctx.hdr, inv["id"], "50").status_code == 201  # due 950
    r = client.post(
        "/api/crm/customer-payments",
        headers=ctx.hdr,
        json={
            "customer_id": str(c.id),
            "payment_date": "2026-12-01",
            "mode": "cash",
            "amount": "1000",
            "allocations": [{"target": "invoice", "id": inv["id"], "amount": "1000"}],
        },
    )
    assert r.status_code == 422
    # unallocated receipt becomes credit; applying it takes only the due
    cpay(client, ctx, c, "3000")
    r = client.post(
        f"/api/crm/sales-invoices/{inv['id']}/apply-credit", headers=ctx.hdr
    )
    assert r.status_code == 200, r.text
    assert (r.json()["applied"], r.json()["due"]) == ("950.00", "0.00")
    assert get_inv(client, ctx, inv["id"])["payment_status"] == "paid"


def test_undo_settlement_restores_due(pclient, padmin, db, fake):
    bill, vid = part_paid_bill(pclient, padmin, db, fake)
    sid = settle_bill(pclient, padmin, bill["id"]).json()["id"]
    r = pclient.post(f"/api/crm/settlements/{sid}/undo", headers=padmin, json={})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "reversed" and r.json()["reversed_at"]
    d = detail(pclient, padmin, bill["id"])
    assert (d["settled"], d["due"], d["payment_status"], d["settlements"]) == (
        "0.00",
        "50.00",
        "partly_paid",
        [],
    )
    es = _entries(db, "settlement", sid)  # the entry and its reversal
    assert len(es) == 2
    orig = next(x for x in es if x.reversed_by_id is not None)
    assert orig.reversed_by_id == next(x for x in es if x is not orig).id
    net = db.scalar(
        select(func.coalesce(func.sum(JournalLine.credit - JournalLine.debit), 0))
        .join(JournalLine.account)
        .where(JournalLine.account.has(code="4200"))
    )
    assert D(net) == D(0)
    assert _net(db, "2000", vid, "cr") == alloc.vendor_due(db, vid) == D(50)
    assert (
        pclient.post(f"/api/crm/settlements/{sid}/undo", headers=padmin).status_code
        == 409
    )
    assert (
        pclient.post(
            f"/api/crm/settlements/{uuid.uuid4()}/undo", headers=padmin
        ).status_code
        == 404
    )
    assert (
        db.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "settlement.undone")
        )
        == 1
    )
    # can settle again after the undo
    assert settle_bill(pclient, padmin, bill["id"], "50").status_code == 201


def test_undo_invoice_settlement(client, db, ctx):  # noqa: F811
    c, inv = invoice_2000(client, db, ctx)
    sid = settle_inv(client, ctx.hdr, inv["id"]).json()["id"]
    r = client.post(f"/api/crm/settlements/{sid}/undo", headers=ctx.hdr)
    assert r.status_code == 200, r.text
    j = get_inv(client, ctx, inv["id"])
    assert (j["due"], j["payment_status"]) == ("50.00", "partly_paid")
    assert palloc.customer_outstanding(db, c.id) == D(50)


def test_cancel_settled_bill_undoes_first(pclient, padmin, db, fake):
    bill, vid = part_paid_bill(pclient, padmin, db, fake)
    sid = settle_bill(pclient, padmin, bill["id"]).json()["id"]
    r = pclient.post(f"{URL}/{bill['id']}/cancel", headers=padmin, json={})
    assert r.status_code == 200, r.text
    row = db.get(DocumentSettlement, uuid.UUID(sid))
    db.refresh(row)
    assert row.status == "reversed"
    es = _entries(db, "settlement", sid)
    assert len(es) == 2 and any(x.reversed_by_id is not None for x in es)
    d = detail(pclient, padmin, bill["id"])
    assert (d["status"], d["settled"], d["due"], d["settlements"]) == (
        "cancelled",
        "0.00",
        "0.00",
        [],
    )
    # everything reversed: payable nil, the payment's money back as advance
    assert _net(db, "2000", vid, "cr") == D(0)
    assert alloc.vendor_advance(db, vid) == D(3450)


def test_cancel_and_correct_settled_bill(pclient, padmin, db, fake):
    bill, _ = part_paid_bill(pclient, padmin, db, fake)
    sid = settle_bill(pclient, padmin, bill["id"]).json()["id"]
    r = pclient.post(f"{URL}/{bill['id']}/cancel-and-correct", headers=padmin, json={})
    assert r.status_code == 200, r.text
    assert db.get(DocumentSettlement, uuid.UUID(sid)).status == "reversed"


def test_cancel_settled_invoice_undoes_first(client, db, ctx):  # noqa: F811
    c, inv = invoice_2000(client, db, ctx)
    sid = settle_inv(client, ctx.hdr, inv["id"]).json()["id"]
    cancel_inv(client, ctx, inv["id"])
    row = db.get(DocumentSettlement, uuid.UUID(sid))
    db.refresh(row)
    assert row.status == "reversed"
    es = _entries(db, "settlement", sid)
    assert len(es) == 2 and any(x.reversed_by_id is not None for x in es)
    j = get_inv(client, ctx, inv["id"])
    assert (j["status"], j["settled"], j["due"], j["settlements"]) == (
        "cancelled",
        "0.00",
        "0.00",
        [],
    )
    net = db.scalar(
        select(func.coalesce(func.sum(JournalLine.debit - JournalLine.credit), 0))
        .where(JournalLine.party_id == c.id)
        .join(JournalLine.account)
        .where(JournalLine.account.has(code="1100"))
    )
    assert D(net) == D(0)


def test_settlement_permissions(pclient, padmin, client, db, fake, ctx):  # noqa: F811
    bill, _ = part_paid_bill(pclient, padmin, db, fake)
    _c, inv = invoice_2000(client, db, ctx)
    _make(db, "emp@x.com", ["Employee"])
    _make(db, "pm@x.com", ["Purchase Manager"])
    _make(db, "sm@x.com", ["Sales Manager"])
    emp, pm, sm = (_hdr(pclient, f"{n}@x.com") for n in ("emp", "pm", "sm"))
    assert settle_bill(pclient, emp, bill["id"]).status_code == 403
    assert settle_inv(pclient, emp, inv["id"]).status_code == 403
    assert settle_bill(pclient, sm, bill["id"]).status_code == 403
    assert settle_inv(pclient, pm, inv["id"]).status_code == 403
    bs = settle_bill(pclient, pm, bill["id"], "20")
    assert bs.status_code == 201, bs.text
    iss = settle_inv(pclient, sm, inv["id"], "20")
    assert iss.status_code == 201, iss.text
    undo = "/api/crm/settlements/{}/undo"
    assert pclient.post(undo.format(bs.json()["id"]), headers=emp).status_code == 403
    assert pclient.post(undo.format(bs.json()["id"]), headers=sm).status_code == 403
    assert pclient.post(undo.format(iss.json()["id"]), headers=pm).status_code == 403
    assert pclient.post(undo.format(bs.json()["id"]), headers=pm).status_code == 200
    assert pclient.post(undo.format(iss.json()["id"]), headers=sm).status_code == 200


def test_settled_not_overdue(pclient, padmin, db, fake):
    bill, _ = part_paid_bill(pclient, padmin, db, fake)
    b = db.get(PurchaseInvoice, uuid.UUID(bill["id"]))
    b.due_date = date(2026, 12, 1)
    db.commit()
    assert detail(pclient, padmin, bill["id"])["overdue"] is True
    assert settle_bill(pclient, padmin, bill["id"], "20").status_code == 201
    d = detail(pclient, padmin, bill["id"])
    assert (d["overdue"], d["due"]) == (True, "30.00")  # still due: still overdue
    assert alloc.vendor_overdue(db, b.vendor_id, TODAY) == D(30)
    assert settle_bill(pclient, padmin, bill["id"], "30").status_code == 201
    d = detail(pclient, padmin, bill["id"])
    assert (d["overdue"], d["due"], d["payment_status"]) == (False, "0.00", "paid")
    assert alloc.vendor_overdue(db, b.vendor_id, TODAY) == D(0)
    rows = pclient.get(URL, headers=padmin, params={"payment_status": "overdue"})
    assert bill["id"] not in [x["id"] for x in rows.json()["items"]]
    rows = pclient.get(URL, headers=padmin, params={"payment_status": "paid"})
    assert bill["id"] in [x["id"] for x in rows.json()["items"]]


def test_sales_invoice_overdue_filter(client, db, ctx):  # noqa: F811
    from app.invoices.models import SalesInvoice

    c, inv = invoice_2000(client, db, ctx, paid="500")  # partly paid, 1,500 due
    _, unpaid = invoice_2000(client, db, ctx, paid="")
    _, paid_inv = invoice_2000(client, db, ctx, paid="2000")

    def ids(status):
        r = client.get(INV, headers=ctx.hdr, params={"payment_status": status})
        assert r.status_code == 200, r.text
        return {x["id"] for x in r.json()["items"]}

    def row_status(i):
        r = client.get(INV, headers=ctx.hdr, params={"customer_id": str(c.id)})
        return next(x["payment_status"] for x in r.json()["items"] if x["id"] == i)

    assert ids("overdue") == set()  # no due dates yet
    for i, d in ((inv["id"], date(2026, 12, 1)), (unpaid["id"], date(2026, 12, 5))):
        db.get(SalesInvoice, uuid.UUID(i)).due_date = d
    db.get(SalesInvoice, uuid.UUID(paid_inv["id"])).due_date = date(2026, 12, 1)
    db.commit()
    # due date 5 Dec is not past (today = 5 Dec); 1 Dec is; a paid invoice never is
    assert ids("overdue") == {inv["id"]}
    assert inv["id"] not in ids("partly_paid")
    assert unpaid["id"] in ids("unpaid")
    assert paid_inv["id"] in ids("paid")
    assert row_status(inv["id"]) == "overdue"
    # settling the rest clears the overdue
    assert settle_inv(client, ctx.hdr, inv["id"], "1500").status_code == 201
    assert ids("overdue") == set()
    assert inv["id"] in ids("paid")
