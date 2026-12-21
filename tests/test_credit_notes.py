"""Credit notes (sales returns): drafts, confirm (stock, serials, journal,
money), cancel, the invoice guard, backfill, ledger rows, permissions."""

import threading
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.accounting import posting
from app.accounting.models import JournalEntry
from app.audit.models import AuditLog
from app.auth.service import create_user
from app.credit_notes import service as svc
from app.credit_notes.models import CreditNote, CreditNoteLine, CreditNoteLineSerial
from app.customers.models import Customer
from app.inventory.models import Product, StockMovement
from app.invoices import service as isvc
from app.invoices.models import SalesInvoice, SalesInvoiceLine
from app.numbering.models import DocumentSequence
from app.payments import service as psvc
from app.payments.models import CustomerPayment, PaymentAllocation
from app.sales.models import SalesOrder, SalesOrderLine
from app.serials.models import SerialUnit
from tests.helpers_sales import balance, make_ctx, stock_in
from tests.test_invoices_issue import (
    _hsn_code,
    confirmed,
    draft,
    issue,
    serial_units,
    serialized_product,
)
from tests.test_opening_stock import _user_with
from tests.test_payments_hooks import (
    INV,
    PAY,
    PRICE,
    SO,
    TODAY,
    cust,
    get_inv,
    issue_ok,
    opened,
    pay,
    rows,
)
from tests.test_quotations import _ln, _product, seeded  # noqa: F401
from tests.test_rbac import _hdr, _make
from tests.test_sales_orders import _act, _order

D = Decimal
CN = "/api/crm/credit-notes"
J = "/api/crm/journals"


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    for mod in (isvc, psvc, svc):
        monkeypatch.setattr(mod, "today_ist", lambda: TODAY)


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


# --- helpers ------------------------------------------------------------------------


def sold(client, db, ctx, qty="2", c=None, order_qty=None, price=PRICE):
    """An issued invoice of `qty` units at ₹1,000 each (incl. 18% GST),
    stock bought at 500."""
    c = c or cust(db)
    e = opened(client, db, ctx, c, qty=order_qty or qty, price=price)
    inv = issue_ok(client, ctx, e, qty)
    return SimpleNamespace(c=c, e=e, p=e.p, inv=inv, line=inv["lines"][0])


def ln(inv_line, qty="1", back=True, serials=()):
    return {
        "invoice_line_id": str(inv_line["id"]),
        "qty": qty,
        "back_in_stock": back,
        "serial_ids": [str(s) for s in serials],
    }


def new_note(client, ctx, inv, lines, hdr=None, **kw):
    body = {"invoice_id": str(inv["id"]), "reason": "returned", "lines": lines, **kw}
    return client.post(CN, headers=hdr or ctx.hdr, json=body)


def note(client, ctx, inv, lines, **kw):
    r = new_note(client, ctx, inv, lines, **kw)
    assert r.status_code == 201, r.text
    return r.json()


def confirm(client, ctx, nid, hdr=None):
    return client.post(f"{CN}/{nid}/confirm", headers=hdr or ctx.hdr)


def confirmed_note(client, ctx, inv, lines, **kw):
    n = note(client, ctx, inv, lines, **kw)
    r = confirm(client, ctx, n["id"])
    assert r.status_code == 200, r.text
    return r.json()


def cancel(client, ctx, nid, reason="Entered by mistake", hdr=None):
    return client.post(
        f"{CN}/{nid}/cancel", headers=hdr or ctx.hdr, json={"reason": reason}
    )


def holder(db, nid) -> CustomerPayment:
    db.expire_all()
    return db.scalars(
        select(CustomerPayment).where(
            CustomerPayment.credit_note_id == uuid.UUID(str(nid))
        )
    ).one()


def entries(db, nid) -> list[JournalEntry]:
    return list(
        db.scalars(
            select(JournalEntry)
            .where(
                JournalEntry.source_type == "credit_note",
                JournalEntry.source_id == uuid.UUID(str(nid)),
            )
            .order_by(JournalEntry.reverses_id.is_not(None), JournalEntry.posted_at)
            .execution_options(populate_existing=True)
        )
    )


def amounts(e: JournalEntry) -> dict[tuple[str, str], D]:
    out: dict[tuple[str, str], D] = {}
    for x in e.lines:
        if x.debit:
            out[(x.account.code, "Dr")] = (
                out.get((x.account.code, "Dr"), D(0)) + x.debit
            )
        if x.credit:
            out[(x.account.code, "Cr")] = (
                out.get((x.account.code, "Cr"), D(0)) + x.credit
            )
    return out


def links(db, unit_id) -> list[uuid.UUID]:
    return list(
        db.scalars(
            select(CreditNoteLineSerial.credit_note_line_id).where(
                CreditNoteLineSerial.serial_unit_id == unit_id
            )
        )
    )


def balanced(e: JournalEntry) -> bool:
    return sum(x.debit for x in e.lines) == sum(x.credit for x in e.lines)


# --- drafts -------------------------------------------------------------------------


def test_draft_priced_from_the_invoice_line(client, db, ctx):
    s = sold(client, db, ctx, "2")
    n = note(client, ctx, s.inv, [ln(s.line, "1")], notes="  box dented ")
    assert n["status"] == "draft" and n["number"] is None
    assert n["note_date"] == "2026-12-05" and n["notes"] == "box dented"
    assert n["invoice"]["number"] == s.inv["number"]
    assert n["customer_id"] == str(s.c.id)
    line = n["lines"][0]
    assert line["qty"] == "1.000" and line["back_in_stock"] is True
    assert D(line["unit_taxable"]) == D("847.46") and D(line["gst_rate"]) == 18
    assert D(line["taxable"]) == D("847.46")
    assert D(line["cgst"]) == D("76.27") and D(line["sgst"]) == D("76.27")
    assert D(line["igst"]) == 0
    assert D(n["taxable_total"]) == D("847.46")
    assert D(n["total"]) == D("1000.00") and D(n["round_off"]) == D("0.00")
    assert n["applied"] is None and n["credit_left"] is None


def test_draft_validation(client, db, ctx):
    s = sold(client, db, ctx, "2")
    r = new_note(client, ctx, s.inv, [ln(s.line, "3")])
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"][-1] == "qty"
    assert "2" in r.json()["detail"][0]["msg"]
    r = new_note(client, ctx, s.inv, [ln(s.line, "1"), ln(s.line, "1")])
    assert r.status_code == 422 and "twice" in r.json()["detail"][0]["msg"]
    other = sold(client, db, ctx, "1")
    r = new_note(client, ctx, s.inv, [ln(other.line, "1")])
    assert r.status_code == 422 and "not on this invoice" in r.text
    r = new_note(client, ctx, s.inv, [ln(s.line, "1")], note_date="2026-12-01")
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"][-1] == "note_date"
    assert "before the invoice date" in r.json()["detail"][0]["msg"]
    r = new_note(client, ctx, s.inv, [ln(s.line, "1")], note_date="2026-12-06")
    assert r.status_code == 422 and "future" in r.text
    r = new_note(client, ctx, s.inv, [ln(s.line, "1")], reason="nope")
    assert r.status_code == 422
    # only an issued invoice
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e)
    r = new_note(client, ctx, d, [ln(d["lines"][0], "1")])
    assert r.status_code == 422 and "issued" in r.text


def test_draft_update_and_delete(client, db, ctx):
    s = sold(client, db, ctx, "3")
    n = note(client, ctx, s.inv, [ln(s.line, "1")])
    r = client.put(
        f"{CN}/{n['id']}",
        headers=ctx.hdr,
        json={"reason": "damaged", "lines": [ln(s.line, "2", back=False)]},
    )
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["reason"] == "damaged" and j["lines"][0]["qty"] == "2.000"
    assert j["lines"][0]["back_in_stock"] is False
    assert D(j["total"]) == D("2000.00")
    assert client.delete(f"{CN}/{n['id']}", headers=ctx.hdr).status_code == 204
    assert client.get(f"{CN}/{n['id']}", headers=ctx.hdr).status_code == 404
    done = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    r = client.put(
        f"{CN}/{done['id']}",
        headers=ctx.hdr,
        json={"reason": "damaged", "lines": [ln(s.line, "1")]},
    )
    assert r.status_code == 409
    assert client.delete(f"{CN}/{done['id']}", headers=ctx.hdr).status_code == 409


def test_returnable_and_qty_cap(client, db, ctx):
    s = sold(client, db, ctx, "3")
    r = client.get(f"{INV}/{s.inv['id']}/returnable", headers=ctx.hdr)
    assert r.status_code == 200, r.text
    row = r.json()["lines"][0]
    assert row["invoice_line_id"] == s.line["id"]
    assert row["serials_required"] is False
    d0 = note(client, ctx, s.inv, [ln(s.line, "1")])
    assert d0["lines"][0]["serials_required"] is False
    client.delete(f"{CN}/{d0['id']}", headers=ctx.hdr)
    assert (row["invoiced_qty"], row["returned_qty"], row["returnable_qty"]) == (
        "3.000",
        "0.000",
        "3.000",
    )
    confirmed_note(client, ctx, s.inv, [ln(s.line, "2")])
    row = client.get(f"{INV}/{s.inv['id']}/returnable", headers=ctx.hdr).json()[
        "lines"
    ][0]
    assert row["returned_qty"] == "2.000" and row["returnable_qty"] == "1.000"
    # a draft made before goes over the cap once the other is confirmed
    n = note(client, ctx, s.inv, [ln(s.line, "1")])
    confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    r = confirm(client, ctx, n["id"])
    assert r.status_code == 422 and "nothing left to return" in r.text.lower()


# --- RF1: money ---------------------------------------------------------------------


def test_unpaid_invoice_due_reduced(client, db, ctx):
    s = sold(client, db, ctx, "2")
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    assert n["status"] == "confirmed" and n["number"] == "CN/26-27/00001"
    assert D(n["applied"]) == D("1000.00") and D(n["credit_left"]) == D("0.00")
    p = holder(db, n["id"])
    assert p.kind == "credit_note" and p.mode is None and p.number == n["number"]
    assert p.amount == D("1000.00") and p.payment_date == TODAY
    assert rows(db, p.id) == {("invoice", None, s.inv["id"]): D("1000.00")}
    inv = get_inv(client, ctx, s.inv["id"])
    assert D(inv["due"]) == D("1000.00") and inv["payment_status"] == "partly_paid"
    assert inv["credit_notes"] == [
        {
            "id": n["id"],
            "number": n["number"],
            "date": "2026-12-05",
            "total": "1000.00",
            "status": "confirmed",
        }
    ]


def test_rf1_paid_invoice_leaves_whole_credit(client, db, ctx):
    s = sold(client, db, ctx, "2")
    pay(client, ctx, s.c, "2000", [("invoice", s.inv["id"], "2000")])
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    assert D(n["applied"]) == D("0.00") and D(n["credit_left"]) == D("1000.00")
    p = holder(db, n["id"])
    assert rows(db, p.id) == {("credit", None, None): D("1000.00")}
    inv = get_inv(client, ctx, s.inv["id"])
    assert inv["payment_status"] == "paid" and D(inv["due"]) == 0
    assert D(inv["customer_credit"]) == D("1000.00")
    led = client.get(f"/api/crm/customers/{s.c.id}/ledger", headers=ctx.hdr).json()
    assert D(led["current"]["advance"]) == D("1000.00")
    assert D(led["current"]["due"]) == 0
    assert D(led["closing_balance"]) == D("-1000.00")


def test_ledger_row_label(client, db, ctx):
    s = sold(client, db, ctx, "2")
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    led = client.get(f"/api/crm/customers/{s.c.id}/ledger", headers=ctx.hdr).json()
    row = [r for r in led["rows"] if r["doc_number"] == n["number"]]
    assert len(row) == 1, led["rows"]
    assert row[0]["doc_type"] == "Credit note" and row[0]["doc_kind"] == "credit_note"
    assert row[0]["doc_id"] == n["id"] and D(row[0]["decrease"]) == D("1000.00")
    assert cancel(client, ctx, n["id"]).status_code == 200
    led = client.get(f"/api/crm/customers/{s.c.id}/ledger", headers=ctx.hdr).json()
    types = [r["doc_type"] for r in led["rows"] if r["doc_number"] == n["number"]]
    assert types == ["Credit note", "Credit note cancelled"]
    # the journals list labels it too
    js = client.get(
        J, headers=ctx.hdr, params={"credit_note_id": n["id"], "limit": 50}
    ).json()
    labels = {i["source_type"]: i["source_label"] for i in js["items"]}
    assert labels["credit_note"] == n["number"]
    assert labels["payment_move"] == n["number"]


# --- RF2: concurrent confirms -------------------------------------------------------


def test_rf2_two_notes_racing_cannot_over_return(engine, monkeypatch):
    nothing = lambda *a, **k: None
    monkeypatch.setattr(svc, "post_credit_note", nothing)
    monkeypatch.setattr(svc, "_apply_money", nothing)
    monkeypatch.setattr(svc, "_check_date", lambda *a, **k: None)
    tag = uuid.uuid4().hex[:8]
    when = date(2020, 4, 2)  # own fiscal series, removed afterwards
    with Session(engine) as s:
        p = Product(name=f"Race ret {tag}", unit="nos", gst_rate=D(18))
        c = Customer(
            client_id=f"C{tag}",
            customer_type="company",
            company_name="Race Ret Co",
            gst_registration_type="regular",
            place_of_supply="27",
        )
        s.add_all([p, c])
        s.flush()
        o = SalesOrder(
            number=f"SO/RT-{tag}",
            order_date=when,
            customer_id=c.id,
            status="invoiced",
            place_of_supply="27",
            seller_state_code="27",
        )
        s.add(o)
        s.flush()
        ol = SalesOrderLine(
            sales_order_id=o.id,
            product_id=p.id,
            line_no=1,
            description=p.name,
            hsn_code="8517",
            qty=D(3),
            invoiced_qty=D(3),
            unit="nos",
            unit_price=D(100),
        )
        s.add(ol)
        s.flush()
        inv = SalesInvoice(
            number=f"INV/RT-{tag}",
            status="issued",
            sales_order_id=o.id,
            customer_id=c.id,
            invoice_date=when,
            place_of_supply="27",
            seller_state_code="27",
            taxable_total=D(300),
            cgst_total=D(27),
            sgst_total=D(27),
            grand_total=D(354),
        )
        s.add(inv)
        s.flush()
        il = SalesInvoiceLine(
            invoice_id=inv.id,
            sales_order_line_id=ol.id,
            line_no=1,
            product_id=p.id,
            description=p.name,
            qty=D(3),
            unit="nos",
            unit_price=D(100),
            gst_rate=D(18),
            taxable_value=D(300),
            cgst=D(27),
            sgst=D(27),
            line_total=D(354),
            unit_cost=D(50),
        )
        s.add(il)
        s.flush()
        nids = []
        for _ in range(2):
            n = CreditNote(
                invoice_id=inv.id, customer_id=c.id, note_date=when, reason="other"
            )
            s.add(n)
            s.flush()
            s.add(
                CreditNoteLine(
                    credit_note_id=n.id,
                    invoice_line_id=il.id,
                    product_id=p.id,
                    qty=D(2),
                    back_in_stock=False,
                    unit_taxable=D(100),
                    gst_rate=D(18),
                    position=1,
                )
            )
            nids.append(n.id)
        s.commit()
        pid, cid, oid, iid = p.id, c.id, o.id, inv.id

    actor = SimpleNamespace(id=None)
    start = threading.Barrier(2)
    results: dict[int, object] = {}

    def worker(i):
        try:
            with Session(engine) as s:
                start.wait(10)
                svc.confirm_note(s, actor, nids[i])
                results[i] = "ok"
        except svc.CreditNoteError as e:
            results[i] = e.status_code
        except Exception as e:  # noqa: BLE001
            results[i] = repr(e)

    try:
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        assert sorted(results.values(), key=str) == [422, "ok"], results
        with Session(engine) as s:
            sts = sorted(
                s.scalars(select(CreditNote.status).where(CreditNote.id.in_(nids)))
            )
            assert sts == ["confirmed", "draft"]
    finally:
        with Session(engine) as s:
            s.execute(text("SET LOCAL session_replication_role = replica"))
            s.execute(delete(AuditLog).where(AuditLog.entity_id.in_(nids)))
            s.commit()
        with Session(engine) as s:
            s.execute(delete(CreditNote).where(CreditNote.id.in_(nids)))
            s.execute(
                delete(SalesInvoiceLine).where(SalesInvoiceLine.invoice_id == iid)
            )
            s.execute(delete(SalesInvoice).where(SalesInvoice.id == iid))
            s.execute(
                delete(SalesOrderLine).where(SalesOrderLine.sales_order_id == oid)
            )
            s.execute(delete(SalesOrder).where(SalesOrder.id == oid))
            s.execute(delete(Product).where(Product.id == pid))
            s.execute(delete(Customer).where(Customer.id == cid))
            s.execute(
                delete(DocumentSequence).where(
                    DocumentSequence.doc_type == "credit_note",
                    DocumentSequence.fiscal_year == "2020-21",
                )
            )
            s.commit()


# --- RF3: cancel --------------------------------------------------------------------


def test_rf3_cancel_refused_while_credit_used(client, db, ctx):
    s = sold(client, db, ctx, "2", order_qty="5")
    pay(client, ctx, s.c, "2000", [("invoice", s.inv["id"], "2000")])
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    # refunded
    r = client.post(
        "/api/crm/customer-refunds",
        headers=ctx.hdr,
        json={
            "customer_id": str(s.c.id),
            "payment_date": "2026-12-05",
            "mode": "cash",
            "amount": "300",
        },
    )
    assert r.status_code == 201, r.text
    refund = r.json()
    r = cancel(client, ctx, n["id"])
    assert r.status_code == 409, r.text
    msg = r.json()["detail"]
    assert msg.startswith("Move the credit back first") and refund["number"] in msg
    r = client.post(
        f"/api/crm/customer-refunds/{refund['id']}/cancel",
        headers=ctx.hdr,
        json={"reason": "wrong"},
    )
    assert r.status_code == 200, r.text
    # on another order as advance
    r = client.post(
        f"{SO}/{s.e.o['id']}/apply-credit", headers=ctx.hdr, json={"amount": "400"}
    )
    assert r.status_code == 200, r.text
    r = cancel(client, ctx, n["id"])
    assert r.status_code == 409
    assert s.e.o["number"] in r.json()["detail"]
    # the holder's money can be moved back like any credit
    p = holder(db, n["id"])
    adv = db.scalars(
        select(PaymentAllocation).where(
            PaymentAllocation.payment_id == p.id, PaymentAllocation.target == "order"
        )
    ).one()
    r = client.post(
        f"{PAY}/{p.id}/reallocate",
        headers=ctx.hdr,
        json={"from_allocation_id": str(adv.id), "amount": "400", "target": "credit"},
    )
    assert r.status_code == 200, r.text
    # a credit holder can't be cancelled as a payment
    r = client.post(f"{PAY}/{p.id}/cancel", headers=ctx.hdr, json={"reason": "x"})
    assert r.status_code == 409 and "credit note" in r.json()["detail"]
    on_hand = balance(db, s.p.id).on_hand
    r = cancel(client, ctx, n["id"], "  wrong goods  ")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "cancelled" and j["cancel_reason"] == "wrong goods"
    assert j["applied"] is None or D(j["applied"]) == 0
    p = holder(db, n["id"])
    assert p.status == "cancelled" and rows(db, p.id) == {}
    assert balance(db, s.p.id).on_hand == on_hand - 1
    es = entries(db, n["id"])
    assert len(es) == 2 and es[0].reversed_by_id == es[1].id
    assert es[1].entry_date == TODAY
    inv = get_inv(client, ctx, s.inv["id"])
    assert inv["payment_status"] == "paid" and D(inv["customer_credit"]) == 0
    assert cancel(client, ctx, n["id"]).status_code == 409  # already cancelled


def test_cancel_refused_when_credit_on_another_invoice(client, db, ctx):
    s = sold(client, db, ctx, "2")
    pay(client, ctx, s.c, "2000", [("invoice", s.inv["id"], "2000")])
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    other = sold(client, db, ctx, "1", c=s.c)
    r = client.post(f"{INV}/{other.inv['id']}/apply-credit", headers=ctx.hdr)
    assert r.status_code == 200, r.text
    r = cancel(client, ctx, n["id"])
    assert r.status_code == 409
    assert r.json()["detail"] == (
        "This credit note can't be cancelled: ₹1000.00 of its credit is used "
        f"on invoice {other.inv['number']}"
    )


def test_cancel_refused_when_restocked_goods_gone(client, db, ctx):
    s = sold(client, db, ctx, "2", order_qty="2")
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "2")])
    # sell everything that is on hand now
    left = balance(db, s.p.id).on_hand
    o = _order(client, ctx, s.c, [_ln(s.p, str(int(left)), price=PRICE)])
    assert _act(client, ctx.hdr, o["id"], "confirm").status_code == 200
    r = cancel(client, ctx, n["id"])
    assert r.status_code == 409 and "free" in r.json()["detail"]


# --- RF4: full return ---------------------------------------------------------------


def test_rf4_last_note_takes_invoice_total_less_earlier(client, db, ctx):
    c = cust(db)
    prods = [_product(db, name=f"P{i}", hsn=_hsn_code(db)) for i in range(3)]
    for p in prods:
        stock_in(db, p, "10", "100")
    prices = ["333.33", "101.11", "47.47"]
    qtys = ["3", "7", "2"]
    o = _order(
        client,
        ctx,
        c,
        [_ln(p, q, price=pr) for p, q, pr in zip(prods, qtys, prices, strict=True)],
    )
    o = _act(client, ctx.hdr, o["id"], "confirm").json()
    r = client.post(
        f"{SO}/{o['id']}/invoices",
        headers=ctx.hdr,
        json={
            "lines": [
                {"sales_order_line_id": x["id"], "qty": x["qty"], "serial_unit_ids": []}
                for x in o["lines"]
            ]
        },
    )
    assert r.status_code == 201, r.text
    inv = issue(client, ctx, r.json()["id"]).json()
    lines = inv["lines"]
    first = confirmed_note(
        client, ctx, inv, [ln(lines[0], "1"), ln(lines[1], "3"), ln(lines[2], "1")]
    )
    second = confirmed_note(client, ctx, inv, [ln(lines[0], "1"), ln(lines[1], "4")])
    last = confirmed_note(client, ctx, inv, [ln(lines[0], "1"), ln(lines[2], "1")])
    notes = [first, second, last]
    assert D(last["total"]) == D(inv["grand_total"]) - D(first["total"]) - D(
        second["total"]
    )
    for f in ("taxable_total", "cgst", "sgst", "igst"):
        key = f if f == "taxable_total" else f"{f}_total"
        assert sum(D(x[f]) for x in notes) == D(inv[key]), f
    for x in notes:
        e = entries(db, x["id"])[0]
        assert balanced(e)
        assert amounts(e)[("2300", "Cr")] == D(x["total"])
    # nothing left to return
    r = client.get(f"{INV}/{inv['id']}/returnable", headers=ctx.hdr).json()
    assert all(x["returnable_qty"] == "0.000" for x in r["lines"])


# --- stock, serials, journal --------------------------------------------------------


def test_restock_cost_and_journal(client, db, ctx):
    s = sold(client, db, ctx, "2")  # left at 500 each
    stock_in(db, s.p, "2", "800")  # average moves away from 500
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    mv = db.scalars(
        select(StockMovement).where(StockMovement.credit_note_id == uuid.UUID(n["id"]))
    ).one()
    assert mv.type == "sales_return" and mv.qty == 1 and mv.unit_cost == D(500)
    assert mv.sales_invoice_id is None
    assert D(n["lines"][0]["stock_value"]) == D("500.00")
    e = entries(db, n["id"])[0]
    assert e.entry_date == TODAY and n["number"] in e.narration
    assert amounts(e) == {
        ("4000", "Dr"): D("847.46"),
        ("2100", "Dr"): D("76.27"),
        ("2101", "Dr"): D("76.27"),
        ("2300", "Cr"): D("1000.00"),
        ("1200", "Dr"): D("500.00"),
        ("5000", "Cr"): D("500.00"),
    }
    assert [x.party_id for x in e.lines if x.account.code == "2300"] == [s.c.id]
    assert n["journal_entry_id"] == str(e.id)
    # cancel takes it back out at the same cost
    assert cancel(client, ctx, n["id"]).status_code == 200
    back = db.scalars(
        select(StockMovement).where(
            StockMovement.credit_note_id == uuid.UUID(n["id"]), StockMovement.qty < 0
        )
    ).one()
    assert back.unit_cost == D(500) and back.type == "sales_return"


def test_round_off_and_igst(client, db, ctx):
    c = cust(db)
    c.place_of_supply = "29"  # inter-state
    db.commit()
    s = sold(client, db, ctx, "3", c=c, price="99.99")
    assert D(s.line["igst"]) > 0
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    # 99.99 + 18.00 igst = 117.99 -> 118
    assert D(n["igst"]) == D("18.00") and D(n["cgst"]) == 0
    assert D(n["total"]) == D("118.00") and D(n["round_off"]) == D("0.01")
    e = entries(db, n["id"])[0]
    assert amounts(e)[("4900", "Dr")] == D("0.01")
    assert amounts(e)[("2102", "Dr")] == D("18.00")
    assert balanced(e)


def test_not_back_in_stock_serial_defective(client, db, ctx):
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["S1", "S2", "S3"])
    e = confirmed(client, db, ctx, qty="2", stock=None, p=p)
    d = draft(client, ctx, e, "2", serials=[units["S1"].id, units["S2"].id])
    inv = issue(client, ctx, d["id"]).json()
    line = inv["lines"][0]
    r = client.get(f"{INV}/{inv['id']}/returnable", headers=ctx.hdr).json()
    assert {x["serial"] for x in r["lines"][0]["serials_returnable"]} == {"S1", "S2"}
    assert r["lines"][0]["serials_required"] is True
    # serial picks are required, from this invoice line only
    r = new_note(client, ctx, inv, [ln(line, "1", serials=[units["S3"].id])])
    assert r.status_code == 422 and "S3" in r.text
    r = new_note(client, ctx, inv, [ln(line, "1.5")])
    assert r.status_code == 422
    n = note(client, ctx, inv, [ln(line, "1", back=False)])
    r = confirm(client, ctx, n["id"])
    assert r.status_code == 422 and "serial" in r.text.lower()
    on_hand = balance(db, p.id).on_hand
    r = client.put(
        f"{CN}/{n['id']}",
        headers=ctx.hdr,
        json={
            "reason": "damaged",
            "lines": [ln(line, "1", back=False, serials=[units["S1"].id])],
        },
    )
    assert r.status_code == 200, r.text
    assert [x["serial"] for x in r.json()["lines"][0]["serials"]] == ["S1"]
    assert r.json()["lines"][0]["serials_required"] is True
    # another draft can't take the same unit
    r = new_note(client, ctx, inv, [ln(line, "1", serials=[units["S1"].id])])
    assert r.status_code == 422 and "another draft" in r.text
    r = confirm(client, ctx, n["id"])
    assert r.status_code == 200, r.text
    n = r.json()
    db.expire_all()
    u = db.get(SerialUnit, units["S1"].id)
    assert u.status == "defective" and u.customer_id is None
    assert links(db, units["S1"].id) == [uuid.UUID(n["lines"][0]["id"])]
    assert balance(db, p.id).on_hand == on_hand  # no stock movement
    assert (
        db.scalar(
            select(func.count())
            .select_from(StockMovement)
            .where(StockMovement.credit_note_id == uuid.UUID(n["id"]))
        )
        == 0
    )
    e1 = entries(db, n["id"])[0]
    assert ("1200", "Dr") not in amounts(e1) and n["lines"][0]["stock_value"] is None
    # the other back in stock
    n2 = confirmed_note(client, ctx, inv, [ln(line, "1", serials=[units["S2"].id])])
    db.expire_all()
    assert db.get(SerialUnit, units["S2"].id).status == "in_stock"
    assert balance(db, p.id).on_hand == on_hand + 1
    r = client.get(f"{INV}/{inv['id']}/returnable", headers=ctx.hdr).json()
    assert r["lines"][0]["serials_returnable"] == []
    # cancel: both units are sold to the customer again
    for x in (n, n2):
        assert cancel(client, ctx, x["id"]).status_code == 200
    db.expire_all()
    for sname in ("S1", "S2"):
        u = db.get(SerialUnit, units[sname].id)
        assert u.status == "sold" and u.customer_id == e.c.id
    # provenance is kept on the cancelled notes
    assert links(db, units["S1"].id) == [uuid.UUID(n["lines"][0]["id"])]
    assert balance(db, p.id).on_hand == on_hand


def test_cancel_refused_when_returned_serial_resold(client, db, ctx):
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["R1"])
    e = confirmed(client, db, ctx, qty="1", stock=None, p=p)
    d = draft(client, ctx, e, "1", serials=[units["R1"].id])
    inv = issue(client, ctx, d["id"]).json()
    n = confirmed_note(
        client, ctx, inv, [ln(inv["lines"][0], "1", serials=[units["R1"].id])]
    )
    e2 = confirmed(client, db, ctx, qty="1", stock=None, p=p)
    d2 = draft(client, ctx, e2, "1", serials=[units["R1"].id])
    assert issue(client, ctx, d2["id"]).status_code == 200
    r = cancel(client, ctx, n["id"])
    assert r.status_code == 409 and "R1" in r.json()["detail"]
    # not returnable on the first invoice any more
    r = client.get(f"{INV}/{inv['id']}/returnable", headers=ctx.hdr).json()
    assert r["lines"][0]["serials_returnable"] == []


def test_resold_serial_provenance_survives_later_drafts(client, db, ctx):
    """CN1 returns S; S is sold again on INV2; a draft CN2 on INV2 picks S
    (and another is created and deleted): CN1 still knows its unit and its
    cancel is refused because S is sold."""
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["S"])
    sid = units["S"].id
    e = confirmed(client, db, ctx, qty="1", stock=None, p=p)
    inv1 = issue(client, ctx, draft(client, ctx, e, "1", serials=[sid])["id"]).json()
    cn1 = confirmed_note(client, ctx, inv1, [ln(inv1["lines"][0], "1", serials=[sid])])
    e2 = confirmed(client, db, ctx, qty="1", stock=None, p=p)
    inv2 = issue(client, ctx, draft(client, ctx, e2, "1", serials=[sid])["id"]).json()
    line2 = inv2["lines"][0]
    gone = note(client, ctx, inv2, [ln(line2, "1", serials=[sid])])
    assert client.delete(f"{CN}/{gone['id']}", headers=ctx.hdr).status_code == 204
    cn2 = note(client, ctx, inv2, [ln(line2, "1", back=False, serials=[sid])])
    assert [x["serial"] for x in cn2["lines"][0]["serials"]] == ["S"]
    # a second draft can't take it while CN2 holds it
    r = new_note(client, ctx, inv2, [ln(line2, "1", serials=[sid])])
    assert r.status_code == 422 and "another draft" in r.text
    assert uuid.UUID(cn1["lines"][0]["id"]) in links(db, sid)
    r = cancel(client, ctx, cn1["id"])
    assert r.status_code == 409
    assert r.json()["detail"] == "Cannot cancel: serial S is sold"
    # CN2 confirmed (S defective now, not with any customer): still refused,
    # S belongs to CN2's return now
    assert confirm(client, ctx, cn2["id"]).status_code == 200
    r = cancel(client, ctx, cn1["id"])
    assert r.status_code == 409
    assert r.json()["detail"].startswith("Cannot cancel: serial S is")
    db.expire_all()
    assert db.get(SerialUnit, sid).status == "defective"
    # cancel CN2 first, then S is sold on INV2 again: CN1 stays refused
    assert cancel(client, ctx, cn2["id"]).status_code == 200
    r = cancel(client, ctx, cn1["id"])
    assert r.json()["detail"] == "Cannot cancel: serial S is sold"
    r = client.get(f"{CN}/{cn1['id']}", headers=ctx.hdr).json()
    assert [x["serial"] for x in r["lines"][0]["serials"]] == ["S"]


def test_cancel_free_stock_summed_per_product(client, db, ctx):
    c = cust(db)
    p = _product(db, hsn=_hsn_code(db))
    stock_in(db, p, "4", "500")
    o = _order(client, ctx, c, [_ln(p, "2", price=PRICE), _ln(p, "2", price=PRICE)])
    o = _act(client, ctx.hdr, o["id"], "confirm").json()
    r = client.post(
        f"{SO}/{o['id']}/invoices",
        headers=ctx.hdr,
        json={
            "lines": [
                {"sales_order_line_id": x["id"], "qty": "2", "serial_unit_ids": []}
                for x in o["lines"]
            ]
        },
    )
    inv = issue(client, ctx, r.json()["id"]).json()
    n = confirmed_note(
        client, ctx, inv, [ln(inv["lines"][0], "2"), ln(inv["lines"][1], "2")]
    )
    assert balance(db, p.id).on_hand == 4
    # reserve 1 of the 4: each movement (2) fits, the note's 4 don't
    o2 = _order(client, ctx, c, [_ln(p, "1", price=PRICE)])
    assert _act(client, ctx.hdr, o2["id"], "confirm").status_code == 200
    r = cancel(client, ctx, n["id"])
    assert r.status_code == 409
    assert "only 3 of" in r.json()["detail"] and "returned 4" in r.json()["detail"]


# --- invoice guard, list, permissions ------------------------------------------------


def test_invoice_cancel_blocked(client, db, ctx):
    s = sold(client, db, ctx, "2")
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    r = client.post(
        f"{INV}/{s.inv['id']}/cancel", headers=ctx.hdr, json={"reason": "x"}
    )
    assert r.status_code == 409
    assert r.json()["detail"] == f"Cancel credit note {n['number']} first"
    assert cancel(client, ctx, n["id"]).status_code == 200
    r = client.post(
        f"{INV}/{s.inv['id']}/cancel", headers=ctx.hdr, json={"reason": "x"}
    )
    assert r.status_code == 200, r.text
    # a cancelled invoice takes no credit note
    r = new_note(client, ctx, s.inv, [ln(s.line, "1")])
    assert r.status_code == 422


def test_list_and_detail(client, db, ctx):
    s = sold(client, db, ctx, "3")
    a = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    b = note(client, ctx, s.inv, [ln(s.line, "1")], reason="damaged")
    other = sold(client, db, ctx, "1")
    c = confirmed_note(client, ctx, other.inv, [ln(other.line, "1")])
    r = client.get(CN, headers=ctx.hdr)
    assert r.status_code == 200 and r.json()["total"] == 3
    item = next(i for i in r.json()["items"] if i["id"] == a["id"])
    assert item["invoice_number"] == s.inv["number"]
    assert item["customer_name"] == s.inv["customer_name"]
    assert D(item["total"]) == D("1000.00") and item["status"] == "confirmed"

    def ids(**params):
        got = client.get(CN, headers=ctx.hdr, params=params).json()["items"]
        return {i["id"] for i in got}

    assert ids(status="draft") == {b["id"]}
    assert ids(invoice_id=s.inv["id"]) == {a["id"], b["id"]}
    assert ids(customer_id=str(other.c.id)) == {c["id"]}
    assert ids(q=c["number"]) == {c["id"]}
    assert ids(q=other.inv["number"]) == {c["id"]}
    assert ids(date_from="2026-12-06") == set()
    assert len(ids(limit=1)) == 1
    got = client.get(f"{CN}/{a['id']}", headers=ctx.hdr).json()
    assert got["payment_id"] == str(holder(db, a["id"]).id)
    assert got["reason_label"] == "Goods returned"
    assert got["lines"][0]["product"]["id"] == str(s.p.id)
    acts = {
        x.action
        for x in db.scalars(
            select(AuditLog).where(AuditLog.entity_id == uuid.UUID(a["id"]))
        )
    }
    assert {"credit_note.created", "credit_note.confirmed"} <= acts


def test_permissions(client, db, ctx):
    s = sold(client, db, ctx, "3")
    acc = _make(db, "cnacc@x.com", ["Accountant"])
    assert acc
    acc_h = _hdr(client, "cnacc@x.com")
    _make(db, "cnsm@x.com", ["Sales Manager"])
    sm_h = _hdr(client, "cnsm@x.com")
    none_h = _user_with(db, client, "cnnone@x.com", "invoices.view")
    assert client.get(CN, headers=none_h).status_code == 403
    assert new_note(client, ctx, s.inv, [ln(s.line, "1")], hdr=none_h).status_code == (
        403
    )
    assert client.get(CN, headers=acc_h).status_code == 200
    r = new_note(client, ctx, s.inv, [ln(s.line, "1")], hdr=acc_h)
    assert r.status_code == 201, r.text
    nid = r.json()["id"]
    assert confirm(client, ctx, nid, hdr=acc_h).status_code == 200
    assert cancel(client, ctx, nid, hdr=acc_h).status_code == 403
    assert cancel(client, ctx, nid, hdr=sm_h).status_code == 200
    r = client.get(f"{INV}/{s.inv['id']}/returnable", headers=none_h)
    assert r.status_code == 403


def test_backfill_credit_note(client, db, ctx, monkeypatch):
    create_user(db, "cnroot@x.com", "Root", "correct horse battery", is_superadmin=True)
    s = sold(client, db, ctx, "3")
    with monkeypatch.context() as m:
        nothing = lambda *a, **k: None
        m.setattr(svc, "post_credit_note", nothing)
        m.setattr(svc, "reverse_source", nothing)
        a = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
        b = confirmed_note(client, ctx, s.inv, [ln(s.line, "1", back=False)])
        assert cancel(client, ctx, b["id"]).status_code == 200
        note(client, ctx, s.inv, [ln(s.line, "1")])  # a draft: ignored

    def count():
        return db.scalar(
            select(func.count())
            .select_from(JournalEntry)
            .where(JournalEntry.source_type == "credit_note")
        )

    assert count() == 0
    report = posting.backfill(db, None)
    assert report.posted.get("credit_note") == 2
    assert report.reversed.get("credit_note") == 1
    assert count() == 3
    ea = entries(db, a["id"])[0]
    assert ea.entry_date == TODAY and balanced(ea)
    assert amounts(ea)[("1200", "Dr")] == D("500.00")
    eb = entries(db, b["id"])
    assert len(eb) == 2 and ("1200", "Dr") not in amounts(eb[0])
    again = posting.backfill(db, None)
    assert again.posted.get("credit_note") is None and count() == 3


def test_payment_views_and_product_history_link_the_note(client, db, ctx):
    s = sold(client, db, ctx, "2")
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    p = holder(db, n["id"])
    d = client.get(f"{PAY}/{p.id}", headers=ctx.hdr).json()
    assert d["kind"] == "credit_note" and d["credit_note_id"] == n["id"]
    items = client.get(PAY, headers=ctx.hdr, params={"limit": 50}).json()["items"]
    row = next(i for i in items if i["id"] == str(p.id))
    assert row["kind"] == "credit_note" and row["credit_note_id"] == n["id"]
    mv = client.get(f"/api/crm/products/{s.p.id}", headers=ctx.hdr).json()["movements"]
    back = next(m for m in mv if m["credit_note_id"] == n["id"])
    assert back["credit_note_number"] == n["number"]
    assert back["debit_note_id"] is None
