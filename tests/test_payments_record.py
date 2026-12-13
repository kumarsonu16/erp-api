"""Recording customer payments: allocations to orders / invoices / credit,
caps, dates, proof, list / detail, permissions, concurrency."""

import threading
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.audit.models import AuditLog
from app.config import Settings
from app.customers.models import Customer
from app.files import service as files_svc
from app.invoices import service as isvc
from app.invoices.models import SalesInvoice
from app.numbering.models import DocumentSequence
from app.payments import allocations as alloc
from app.payments import router as prouter
from app.payments import service as psvc
from app.payments.models import (
    CustomerPayment,
    PaymentAllocation,
    PaymentAllocationMove,
)
from app.payments.schemas import ReceiptIn
from app.sales.models import SalesOrder
from tests.helpers_sales import make_ctx, stock_in
from tests.test_invoices_issue import _hsn_code, draft, issue
from tests.test_quotations import _customer, _ln, _product, seeded  # noqa: F401
from tests.test_rbac import _hdr, _make
from tests.test_sales_orders import _act, _order, _role_with

D = Decimal
PAY = "/api/crm/customer-payments"
INV = "/api/crm/sales-invoices"
TODAY = date(2026, 12, 5)
PRICE = "847.46"  # + 18% GST, rounded: 1,000 a unit
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(isvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(psvc, "today_ist", lambda: TODAY)


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def cust(db, name=None):
    return _customer(db, name=name or f"Cust {uuid.uuid4().hex[:6]}")


def opened(client, db, ctx, c, qty="5", confirm=True):
    """Order of one line for customer `c`: each unit is ₹1,000 with 18% GST."""
    p = _product(db, hsn=_hsn_code(db))
    stock_in(db, p, "20", "500")
    o = _order(client, ctx, c, [_ln(p, qty, price=PRICE)])
    if confirm:
        r = _act(client, ctx.hdr, o["id"], "confirm")
        assert r.status_code == 200, r.text
        o = r.json()
    return SimpleNamespace(c=c, p=p, o=o, line=o["lines"][0])


def issued(client, ctx, e, qty="5"):
    d = draft(client, ctx, e, qty=qty)
    r = issue(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    return r.json()


def body(c, amount, allocations=(), mode="cash", **kw):
    return {
        "customer_id": str(c.id),
        "payment_date": "2026-12-01",
        "mode": mode,
        "amount": str(amount),
        "allocations": [
            {"target": t, "id": str(i), "amount": str(a)} for t, i, a in allocations
        ],
        **kw,
    }


def post(client, ctx, b, hdr=None):
    return client.post(PAY, headers=hdr or ctx.hdr, json=b)


def loc(r):
    assert r.status_code == 422, r.text
    return r.json()["detail"][0]["loc"]


def n_payments(db):
    return db.scalar(select(func.count()).select_from(CustomerPayment))


# --- record ---------------------------------------------------------------------


def test_record_against_order_invoice_and_credit(client, db, ctx):
    c = cust(db)
    o = opened(client, db, ctx, c)
    inv = issued(client, ctx, opened(client, db, ctx, c))
    assert inv["grand_total"] == "5000.00"
    r = post(
        client,
        ctx,
        body(
            c,
            "10000",
            [("order", o.o["id"], "4000"), ("invoice", inv["id"], "3000")],
            mode="upi",
            reference="UTR-1",
            notes="advance",
        ),
    )
    assert r.status_code == 201, r.text
    j = r.json()
    assert j["number"] == "RCPT/26-27/00001"
    assert j["kind"] == "receipt" and j["status"] == "active"
    assert j["customer_name"] == c.company_name
    assert j["amount"] == "10000.00" and j["proof_missing"] is True
    got = {
        (a["target"], a["order_number"] or a["invoice_number"], a["amount"])
        for a in j["allocations"]
    }
    assert got == {
        ("order", o.o["number"], "4000.00"),
        ("invoice", inv["number"], "3000.00"),
        ("credit", None, "3000.00"),
    }
    assert sum(D(a["amount"]) for a in j["allocations"]) == D(10000)
    assert all(a["source"] == "manual" for a in j["allocations"])
    assert len(j["moves"]) == 3
    assert all(m["from_target"] is None for m in j["moves"])
    assert {m["to_target"] for m in j["moves"]} == {"order", "invoice", "credit"}

    # live figures
    db.expire_all()
    invoice = db.get(SalesInvoice, uuid.UUID(inv["id"]))
    order = db.get(SalesOrder, uuid.UUID(o.o["id"]))
    assert alloc.invoice_paid(db, invoice.id) == D(3000)
    assert alloc.invoice_due(db, invoice) == D(2000)
    assert alloc.payment_status(invoice) == "partly_paid"
    assert alloc.order_advance(db, order.id) == D(4000)
    assert alloc.order_received(db, order) == D(4000)
    assert alloc.customer_credit(db, c.id) == D(3000)
    assert alloc.customer_outstanding(db, c.id) == D(2000)
    assert db.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.entity_id == uuid.UUID(j["id"]),
            AuditLog.action == "customer_payment.create",
        )
    )

    # detail matches
    r = client.get(f"{PAY}/{j['id']}", headers=ctx.hdr)
    assert r.status_code == 200 and r.json()["number"] == j["number"]
    assert client.get(f"{PAY}/{uuid.uuid4()}", headers=ctx.hdr).status_code == 404


def test_payment_status_and_received_through_invoices(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    inv = issued(client, ctx, e, qty="2")
    invoice = db.get(SalesInvoice, uuid.UUID(inv["id"]))
    assert alloc.payment_status(invoice) == "unpaid"
    r = post(client, ctx, body(c, "2000", [("invoice", inv["id"], "2000")]))
    assert r.status_code == 201, r.text
    db.expire_all()
    assert alloc.payment_status(invoice) == "paid"
    assert alloc.invoice_due(db, invoice) == D(0)
    order = db.get(SalesOrder, uuid.UUID(e.o["id"]))
    assert alloc.order_received(db, order) == D(2000)
    assert alloc.order_open_for_advance(db, order) == D(3000)
    assert alloc.customer_outstanding(db, c.id) == D(0)


def test_invoice_allocation_over_due_422(client, db, ctx):
    c = cust(db)
    inv = issued(client, ctx, opened(client, db, ctx, c))
    r = post(client, ctx, body(c, "6000", [("invoice", inv["id"], "5000.01")]))
    assert loc(r) == ["body", "allocations", 0, "amount"]
    assert n_payments(db) == 0
    r = post(client, ctx, body(c, "6000", [("invoice", inv["id"], "5000")]))
    assert r.status_code == 201, r.text
    assert r.json()["number"] == "RCPT/26-27/00001"  # failed one took no number
    r = post(client, ctx, body(c, "1", [("invoice", inv["id"], "1")]))
    assert loc(r) == ["body", "allocations", 0, "id"]
    assert r.json()["detail"][0]["msg"] == "Invoice is already paid"


def test_order_allocation_over_balance_422(client, db, ctx):
    c = cust(db)
    o = opened(client, db, ctx, c)
    assert o.o["grand_total"] == "5000.00"
    assert post(client, ctx, body(c, "3000", [("order", o.o["id"], "3000")])).is_success
    r = post(client, ctx, body(c, "3000", [("order", o.o["id"], "2000.01")]))
    assert loc(r) == ["body", "allocations", 0, "amount"]
    assert post(client, ctx, body(c, "2000", [("order", o.o["id"], "2000")])).is_success

    # issued invoices are paid as invoice targets: advance only covers the
    # part of the order not yet invoiced
    e = opened(client, db, ctx, c)
    inv = issued(client, ctx, e, qty="3")
    assert inv["grand_total"] == "3000.00"
    r = post(client, ctx, body(c, "2001", [("order", e.o["id"], "2001")]))
    assert loc(r) == ["body", "allocations", 0, "amount"]
    r = post(
        client,
        ctx,
        body(c, "5001", [("invoice", inv["id"], "3000"), ("order", e.o["id"], "2001")]),
    )
    assert loc(r) == ["body", "allocations", 1, "amount"]
    r = post(
        client,
        ctx,
        body(c, "5000", [("invoice", inv["id"], "3000"), ("order", e.o["id"], "2000")]),
    )
    assert r.status_code == 201, r.text
    db.expire_all()
    order = db.get(SalesOrder, uuid.UUID(e.o["id"]))
    assert alloc.order_open_for_advance(db, order) == D(0)
    assert alloc.order_received(db, order) == D(5000)

    # a paid-off invoice doesn't reopen room for advance; a cancelled one does
    e2 = opened(client, db, ctx, c)
    inv2 = issued(client, ctx, e2, qty="3")
    assert post(
        client, ctx, body(c, "3000", [("invoice", inv2["id"], "3000")])
    ).is_success
    r = post(client, ctx, body(c, "2001", [("order", e2.o["id"], "2001")]))
    assert loc(r) == ["body", "allocations", 0, "amount"]
    e3 = opened(client, db, ctx, c)
    inv3 = issued(client, ctx, e3, qty="3")
    r = client.post(
        f"{INV}/{inv3['id']}/cancel", headers=ctx.hdr, json={"reason": "wrong"}
    )
    assert r.status_code == 200, r.text
    assert post(
        client, ctx, body(c, "5000", [("order", e3.o["id"], "5000")])
    ).is_success


def test_allocations_over_amount_422(client, db, ctx):
    c = cust(db)
    o = opened(client, db, ctx, c)
    inv = issued(client, ctx, opened(client, db, ctx, c))
    r = post(
        client,
        ctx,
        body(c, "1000", [("order", o.o["id"], "600"), ("invoice", inv["id"], "500")]),
    )
    assert loc(r) == ["body", "allocations"]
    r = post(
        client,
        ctx,
        body(c, "1000", [("order", o.o["id"], "100"), ("order", o.o["id"], "100")]),
    )
    assert loc(r) == ["body", "allocations", 1, "id"]
    # pydantic: positive amounts only, known targets only
    r = post(client, ctx, body(c, "1000", [("order", o.o["id"], "0")]))
    assert r.status_code == 422
    r = post(client, ctx, body(c, "1000", [("credit", o.o["id"], "10")]))
    assert r.status_code == 422
    r = post(client, ctx, body(c, "0"))
    assert r.status_code == 422
    assert n_payments(db) == 0


def test_targets_must_belong_to_customer_and_be_open_422(client, db, ctx):
    c, other = cust(db), cust(db)
    bad: list[tuple[str, str]] = []
    # another customer's invoice and order
    bad.append(("invoice", issued(client, ctx, opened(client, db, ctx, other))["id"]))
    bad.append(("order", opened(client, db, ctx, other).o["id"]))
    # draft invoice
    bad.append(("invoice", draft(client, ctx, opened(client, db, ctx, c))["id"]))
    # cancelled invoice
    ci = issued(client, ctx, opened(client, db, ctx, c), qty="2")
    r = client.post(
        f"{INV}/{ci['id']}/cancel", headers=ctx.hdr, json={"reason": "wrong"}
    )
    assert r.status_code == 200, r.text
    bad.append(("invoice", ci["id"]))
    # draft order
    bad.append(("order", opened(client, db, ctx, c, confirm=False).o["id"]))
    # cancelled order
    co = opened(client, db, ctx, c)
    r = _act(client, ctx.hdr, co.o["id"], "cancel", {"reason": "no"})
    assert r.status_code == 200, r.text
    bad.append(("order", co.o["id"]))
    # closed order
    cl = opened(client, db, ctx, c)
    issued(client, ctx, cl, qty="2")
    r = _act(client, ctx.hdr, cl.o["id"], "close", {"reason": "done"})
    assert r.status_code == 200, r.text
    bad.append(("order", cl.o["id"]))
    # fully invoiced order
    fi = opened(client, db, ctx, c)
    issued(client, ctx, fi)
    bad.append(("order", fi.o["id"]))
    # unknown ids
    bad.append(("order", str(uuid.uuid4())))
    bad.append(("invoice", str(uuid.uuid4())))

    for target, tid in bad:
        r = post(client, ctx, body(c, "10", [(target, tid, "1")]))
        assert loc(r) == ["body", "allocations", 0, "id"], (target, r.text)
    r = post(client, ctx, {**body(c, "10"), "customer_id": str(uuid.uuid4())})
    assert loc(r) == ["body", "customer_id"]
    assert n_payments(db) == 0


def test_payment_date_future_or_old_fy_422(client, db, ctx):
    c = cust(db)
    for d in ("2026-12-06", "2025-03-31"):
        r = post(client, ctx, {**body(c, "100"), "payment_date": d})
        assert loc(r) == ["body", "payment_date"], d
    r = post(client, ctx, {**body(c, "100"), "payment_date": "2025-04-01"})
    assert r.status_code == 201, r.text
    assert r.json()["number"] == "RCPT/25-26/00001"
    r = post(client, ctx, {**body(c, "100"), "payment_date": "2026-12-05"})
    assert r.status_code == 201, r.text


def test_cheque_fields_kept_only_for_cheques(client, db, ctx):
    c = cust(db)
    extra = {"cheque_date": "2026-12-10", "bank_name": "HDFC", "reference": "000123"}
    j = post(client, ctx, body(c, "100", mode="cheque", **extra)).json()
    assert (j["cheque_date"], j["bank_name"], j["reference"]) == (
        "2026-12-10",
        "HDFC",
        "000123",
    )
    j = post(client, ctx, body(c, "100", mode="upi", **extra)).json()
    assert (j["cheque_date"], j["bank_name"], j["reference"]) == (
        None,
        None,
        "000123",
    )


# --- proof ----------------------------------------------------------------------


def put_proof(client, ctx, pid, data, name="proof.png", hdr=None):
    return client.put(
        f"{PAY}/{pid}/proof",
        headers=hdr or ctx.hdr,
        files={"file": (name, data, "application/octet-stream")},
    )


def test_proof_missing_flag(client, db, ctx):
    c = cust(db)
    cash = post(client, ctx, body(c, "100")).json()
    assert cash["proof_missing"] is False
    upi = post(client, ctx, body(c, "100", mode="upi")).json()
    assert upi["proof_missing"] is True and upi["proof"] is None
    r = put_proof(client, ctx, upi["id"], PNG)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["proof_missing"] is False
    assert j["proof"]["content_type"] == "image/png"
    assert j["proof"]["original_name"] == "proof.png"
    assert db.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.entity_id == uuid.UUID(upi["id"]),
            AuditLog.action == "customer_payment.proof",
        )
    )
    # replace, then remove
    r = put_proof(client, ctx, upi["id"], b"%PDF-1.4 receipt", name="slip.pdf")
    assert r.json()["proof"]["content_type"] == "application/pdf"
    r = client.delete(f"{PAY}/{upi['id']}/proof", headers=ctx.hdr)
    assert r.status_code == 200, r.text
    assert r.json()["proof_missing"] is True and r.json()["proof"] is None

    # cancelled payments take no proof changes
    p = db.get(CustomerPayment, uuid.UUID(upi["id"]))
    p.status = "cancelled"
    db.commit()
    assert put_proof(client, ctx, upi["id"], PNG).status_code == 409
    r = client.delete(f"{PAY}/{upi['id']}/proof", headers=ctx.hdr)
    assert r.status_code == 409
    assert put_proof(client, ctx, uuid.uuid4(), PNG).status_code == 404


def test_get_proof_streams_inline_with_payments_view_only(client, db, ctx):
    c = cust(db)
    upi = post(client, ctx, body(c, "100", mode="upi")).json()
    assert client.get(f"{PAY}/{upi['id']}/proof", headers=ctx.hdr).status_code == 404
    assert put_proof(client, ctx, upi["id"], PNG, name="slip.png").status_code == 200
    _make(db, "se-proof@x.com", ["Sales Executive"])  # payments.view, no files.*
    se = _hdr(client, "se-proof@x.com")
    r = client.get(f"{PAY}/{upi['id']}/proof", headers=se)
    assert r.status_code == 200, r.text
    assert r.content == PNG and r.headers["content-type"] == "image/png"
    assert r.headers["content-disposition"].startswith("inline;")
    assert "slip.png" in r.headers["content-disposition"]
    # refunds share the route
    post(client, ctx, body(c, "500"))
    rf = client.post(
        "/api/crm/customer-refunds",
        headers=ctx.hdr,
        json={
            "customer_id": str(c.id),
            "payment_date": "2026-12-01",
            "mode": "upi",
            "amount": "50",
        },
    )
    assert rf.status_code == 201, rf.text
    rid = rf.json()["id"]
    assert put_proof(client, ctx, rid, PNG).status_code == 200
    assert client.get(f"{PAY}/{rid}/proof", headers=se).content == PNG
    assert client.get(f"{PAY}/{uuid.uuid4()}/proof", headers=se).status_code == 404
    _make(db, "emp-proof@x.com", ["Employee"])
    none = _hdr(client, "emp-proof@x.com")
    assert client.get(f"{PAY}/{upi['id']}/proof", headers=none).status_code == 403


def test_proof_bad_type_or_too_big_422_payment_unchanged(client, db, ctx, monkeypatch):
    c = cust(db)
    upi = post(client, ctx, body(c, "100", mode="upi")).json()
    r = put_proof(client, ctx, upi["id"], b"hello, not an image", name="x.txt")
    assert loc(r) == ["body", "file"]
    r = put_proof(client, ctx, upi["id"], b"", name="empty.png")
    assert loc(r) == ["body", "file"]
    small = Settings(max_upload_mb=1)
    monkeypatch.setattr(prouter, "get_settings", lambda: small)
    monkeypatch.setattr(files_svc, "get_settings", lambda: small)
    big = b"%PDF-" + b"0" * (1024 * 1024)
    r = put_proof(client, ctx, upi["id"], big, name="big.pdf")
    assert loc(r) == ["body", "file"]
    j = client.get(f"{PAY}/{upi['id']}", headers=ctx.hdr).json()
    assert j["proof"] is None and j["proof_missing"] is True

    # a bad replacement keeps the proof already attached
    monkeypatch.undo()
    good = put_proof(client, ctx, upi["id"], PNG).json()["proof"]["id"]
    r = put_proof(client, ctx, upi["id"], b"not an image either", name="y.txt")
    assert loc(r) == ["body", "file"]
    j = client.get(f"{PAY}/{upi['id']}", headers=ctx.hdr).json()
    assert j["proof"]["id"] == good and j["proof_missing"] is False
    db.expire_all()
    assert str(db.get(CustomerPayment, uuid.UUID(upi["id"])).proof_file_id) == good


# --- list -----------------------------------------------------------------------


def test_list_filters_and_search(client, db, ctx):
    a, b = cust(db, "Alpha Stores"), cust(db, "Bravo Mart")
    p1 = post(
        client, ctx, {**body(a, "100"), "payment_date": "2026-11-01"}
    ).json()  # cash
    p2 = post(
        client, ctx, body(a, "200", mode="upi", reference="UTR-ZX81")
    ).json()  # proof missing
    p3 = post(
        client,
        ctx,
        {**body(b, "300", mode="bank_transfer"), "payment_date": "2026-12-03"},
    ).json()
    put_proof(client, ctx, p3["id"], PNG)

    def ids(**params):
        r = client.get(PAY, headers=ctx.hdr, params=params)
        assert r.status_code == 200, r.text
        j = r.json()
        return [i["id"] for i in j["items"]], j["total"]

    got, total = ids()
    assert total == 3 and got == [p3["id"], p2["id"], p1["id"]]  # newest first
    assert ids(kind="receipt")[1] == 3
    assert ids(kind="refund")[1] == 0
    assert ids(mode="upi")[0] == [p2["id"]]
    assert ids(customer_id=str(b.id))[0] == [p3["id"]]
    assert ids(date_from="2026-12-02")[0] == [p3["id"]]
    assert ids(date_to="2026-11-30")[0] == [p1["id"]]
    assert ids(proof_missing="true")[0] == [p2["id"]]
    assert set(ids(proof_missing="false")[0]) == {p1["id"], p3["id"]}
    assert ids(status="active")[1] == 3
    assert ids(status="cancelled")[1] == 0
    assert ids(q="zx81")[0] == [p2["id"]]
    assert ids(q="bravo")[0] == [p3["id"]]
    assert ids(q=p1["number"])[0] == [p1["id"]]
    got, total = ids(limit=1, offset=1)
    assert got == [p2["id"]] and total == 3

    r = client.get(PAY, headers=ctx.hdr, params={"q": "UTR-ZX81"}).json()["items"][0]
    assert r["customer_name"] == "Alpha Stores" and r["mode"] == "upi"
    assert r["proof_missing"] is True and r["amount"] == "200.00"
    assert r["applied_to"] == [{"target": "credit", "number": None, "amount": "200.00"}]
    assert client.get(PAY, headers=ctx.hdr, params={"mode": "card"}).status_code == 422


def test_customer_name_same_in_list_and_detail(client, db, ctx):
    c = _customer(db, name="")  # blank company name -> contact name
    c.contact_name = "Ravi Kumar"
    db.commit()
    pid = post(client, ctx, body(c, "100")).json()["id"]
    detail = client.get(f"{PAY}/{pid}", headers=ctx.hdr).json()
    row = client.get(PAY, headers=ctx.hdr, params={"q": "ravi"}).json()["items"]
    assert detail["customer_name"] == "Ravi Kumar"
    assert [r["customer_name"] for r in row] == ["Ravi Kumar"]
    c.contact_name = ""  # both blank -> client id
    db.commit()
    detail = client.get(f"{PAY}/{pid}", headers=ctx.hdr).json()
    row = client.get(PAY, headers=ctx.hdr, params={"customer_id": str(c.id)}).json()
    assert detail["customer_name"] == c.client_id
    assert row["items"][0]["customer_name"] == c.client_id


# --- allocation service ---------------------------------------------------------


def test_move_and_add_require_locked_payment(client, db, ctx):
    c = cust(db)
    o = opened(client, db, ctx, c)
    pid = post(client, ctx, body(c, "500")).json()["id"]
    db.commit()  # new transaction: nothing locked
    p = db.get(CustomerPayment, uuid.UUID(pid))
    (credit,) = db.scalars(
        select(PaymentAllocation).where(PaymentAllocation.payment_id == p.id)
    ).all()
    with pytest.raises(ValueError, match="lock"):
        alloc.move(
            db,
            None,
            credit,
            D(100),
            "order",
            order_id=uuid.UUID(o.o["id"]),
            source="reallocate",
        )
    with pytest.raises(ValueError, match="lock"):
        alloc.add(db, None, p, D(1), "credit", source="manual")
    db.rollback()

    locked = alloc.lock_payments(db, [p.id])
    assert list(locked) == [p.id]
    (credit,) = alloc.lock_rows(db, customer_credit_of=c.id)
    alloc.move(
        db,
        None,
        credit,
        D(100),
        "order",
        order_id=uuid.UUID(o.o["id"]),
        source="reallocate",
    )
    db.commit()
    db.expire_all()
    order = db.get(SalesOrder, uuid.UUID(o.o["id"]))
    assert alloc.order_advance(db, order.id) == D(100)
    assert alloc.customer_credit(db, c.id) == D(400)
    moves = db.scalars(
        select(PaymentAllocationMove).where(PaymentAllocationMove.payment_id == p.id)
    ).all()
    # one test transaction: equal created_at, so compare without order
    assert sorted((m.from_target or "", m.to_target, m.amount) for m in moves) == [
        ("", "credit", D(500)),
        ("credit", "order", D(100)),
    ]
    # the lock set belongs to the transaction that took the locks
    p = db.get(CustomerPayment, p.id)
    with pytest.raises(ValueError, match="lock"):
        alloc.add(db, None, p, D(1), "credit", source="manual")
    db.rollback()


def test_credit_rows_oldest_payment_first(client, db, ctx):
    c, other = cust(db), cust(db)
    late = post(client, ctx, {**body(c, "300"), "payment_date": "2026-12-04"}).json()
    early = post(client, ctx, {**body(c, "100"), "payment_date": "2026-11-01"}).json()
    mid = post(client, ctx, {**body(c, "200"), "payment_date": "2026-11-20"}).json()
    post(client, ctx, {**body(other, "999"), "payment_date": "2026-10-01"})
    db.commit()
    rows = alloc.credit_rows(db, c.id)
    assert [str(r.payment_id) for r in rows] == [early["id"], mid["id"], late["id"]]
    assert [r.amount for r in rows] == [D(100), D(200), D(300)]
    # their payments are now locked for this transaction
    assert {r.payment_id for r in rows} <= alloc.locked_payment_ids(db)
    db.rollback()


# --- permissions ----------------------------------------------------------------


def test_permissions(client, db, ctx):
    c = cust(db)
    pid = post(client, ctx, body(c, "100", mode="upi")).json()["id"]
    _role_with(db, "Payments viewer R", "payments.view")
    _make(db, "pm@x.com", ["Payments viewer R"])  # payments.view only
    _make(db, "emp@x.com", ["Employee"])  # nothing on payments
    _make(db, "se@x.com", ["Sales Executive"])  # view + create
    view_only, none, se = (
        _hdr(client, "pm@x.com"),
        _hdr(client, "emp@x.com"),
        _hdr(client, "se@x.com"),
    )
    assert post(client, ctx, body(c, "1"), hdr=view_only).status_code == 403
    assert put_proof(client, ctx, pid, PNG, hdr=view_only).status_code == 403
    r = client.delete(f"{PAY}/{pid}/proof", headers=view_only)
    assert r.status_code == 403
    assert client.get(PAY, headers=view_only).status_code == 200
    assert client.get(f"{PAY}/{pid}", headers=view_only).status_code == 200
    assert client.get(PAY, headers=none).status_code == 403
    assert client.get(f"{PAY}/{pid}", headers=none).status_code == 403
    assert post(client, ctx, body(c, "1"), hdr=se).status_code == 201
    assert put_proof(client, ctx, pid, PNG, hdr=se).status_code == 200
    # payments are cancelled, never deleted
    assert client.delete(f"{PAY}/{pid}", headers=ctx.hdr).status_code == 405


# --- concurrency ----------------------------------------------------------------


def test_concurrent_payments_cannot_overpay_invoice(engine, monkeypatch):
    """Two receipts paying an invoice's full due at the same moment: the
    order / invoice locks make the second see the first's allocation."""
    monkeypatch.setattr(psvc, "today_ist", lambda: TODAY)
    # a committed-DB race on allocations; the journals aren't seeded there
    monkeypatch.setattr(psvc, "post_receipt", lambda *a, **kw: None)
    monkeypatch.setattr(alloc, "post_move", lambda *a, **kw: None)
    when = date(2025, 6, 2)  # its own fiscal year's receipt series
    tag = uuid.uuid4().hex[:8]
    with Session(engine) as s:
        c = Customer(
            client_id=f"C{tag}",
            customer_type="company",
            company_name="Race Pay Co",
            gst_registration_type="regular",
            place_of_supply="27",
        )
        s.add(c)
        s.flush()
        o = SalesOrder(
            number=f"SO/PAY-{tag}",
            order_date=when,
            customer_id=c.id,
            status="invoiced",
            place_of_supply="27",
            seller_state_code="27",
            grand_total=D(1000),
        )
        s.add(o)
        s.flush()
        inv = SalesInvoice(
            number=f"INV/PAY-{tag}",
            status="issued",
            sales_order_id=o.id,
            customer_id=c.id,
            invoice_date=when,
            grand_total=D(1000),
        )
        s.add(inv)
        s.commit()
        cid, oid, iid = c.id, o.id, inv.id

    data = ReceiptIn.model_validate(
        {
            "customer_id": str(cid),
            "payment_date": when.isoformat(),
            "mode": "cash",
            "amount": "1000",
            "allocations": [{"target": "invoice", "id": str(iid), "amount": "1000"}],
        }
    )
    start = threading.Barrier(2)
    results: dict[str, object] = {}

    def worker(name):
        try:
            with Session(engine) as s:
                start.wait(10)
                p = psvc.record_receipt(s, None, data)
                s.commit()
                results[name] = p.id
        except BaseException as e:  # noqa: BLE001 - surfaced below
            results[name] = e

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("A", "B")]
    pids: list[uuid.UUID] = []
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        ok = [v for v in results.values() if isinstance(v, uuid.UUID)]
        errs = [v for v in results.values() if not isinstance(v, uuid.UUID)]
        pids = ok
        assert len(ok) == 1 and len(errs) == 1, results
        assert isinstance(errs[0], alloc.PaymentError), results
        assert errs[0].status_code == 422
        # the second sees the first's allocation: nothing left to pay
        assert errs[0].loc == ["body", "allocations", 0, "id"]
        assert str(errs[0]) == "Invoice is already paid"
        with Session(engine) as s:
            assert alloc.invoice_paid(s, iid) == D(1000)
            assert (
                s.scalar(
                    select(func.count())
                    .select_from(CustomerPayment)
                    .where(CustomerPayment.customer_id == cid)
                )
                == 1
            )
    finally:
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
            s.execute(
                delete(PaymentAllocationMove).where(
                    PaymentAllocationMove.payment_id.in_(pids)
                )
            )
            s.execute(
                delete(PaymentAllocation).where(PaymentAllocation.payment_id.in_(pids))
            )
            s.execute(delete(CustomerPayment).where(CustomerPayment.id.in_(pids)))
            s.execute(delete(SalesInvoice).where(SalesInvoice.id == iid))
            s.execute(delete(SalesOrder).where(SalesOrder.id == oid))
            s.execute(delete(Customer).where(Customer.id == cid))
            s.execute(
                delete(DocumentSequence).where(
                    DocumentSequence.doc_type == "payment_received",
                    DocumentSequence.fiscal_year == "2025-26",
                )
            )
            s.commit()
