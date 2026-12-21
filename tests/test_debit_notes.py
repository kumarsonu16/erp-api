"""Debit notes (purchase returns): drafts, confirm (stock out, serials,
journal, the advance applied to the bill), cancel, the bill guard, backfill,
ledger rows, permissions."""

import uuid
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import pytest
from sqlalchemy import func, select

from app.accounting import posting
from app.accounting.models import JournalEntry, JournalLine
from app.audit.models import AuditLog
from app.auth.service import create_user
from app.debit_notes import service as svc
from app.debit_notes.models import DebitNoteLineSerial
from app.inventory.models import Product, StockBalance, StockMovement
from app.inventory.service import main_warehouse, remove_stock
from app.invoice_ai.schema import ExtractedLine
from app.payments import service as psvc
from app.purchases.models import PurchaseInvoice, PurchaseInvoiceLine
from app.serials.models import SerialUnit
from app.vendor_payments import allocations as alloc
from app.vendor_payments.models import VendorPayment, VendorPaymentAllocation
from tests.purchase_fixtures import URL, sample1, upload
from tests.test_opening_stock import _user_with
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401
from tests.test_vendor_payments_record import VP, _net, body, pay

D = Decimal
DN = "/api/crm/debit-notes"
J = "/api/crm/journals"
TODAY = date(2026, 12, 5)
P = D("0.01")


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    for mod in (svc, psvc, alloc):
        monkeypatch.setattr(mod, "today_ist", lambda: TODAY)


# --- helpers ------------------------------------------------------------------------


def _r2(x: Decimal) -> Decimal:
    return x.quantize(P, rounding=ROUND_HALF_UP)


def make_bill(pclient, padmin, fake, lines, number="B/1", freight=None):
    """A confirmed intra-state bill. `lines`: (part_code, qty, taxable,
    gst %). The grand total is rounded to the rupee (round_off)."""
    ext, total = [], D(0)
    tt = cg = D(0)
    for part, qty, taxable, pct in lines:
        t = D(taxable)
        half = _r2(t * D(pct) / 200)
        ext.append(
            ExtractedLine(
                description=f"Item {part}",
                part_code=part,
                hsn="94013900",
                quantity=str(qty),
                unit="Nos",
                rate=str((t / D(qty)).quantize(D("0.0001"))),
                taxable_value=str(t),
                cgst_pct=str(D(pct) / 2) if pct else None,
                cgst_amount=str(half) if pct else None,
                sgst_pct=str(D(pct) / 2) if pct else None,
                sgst_amount=str(half) if pct else None,
                total=str(t + 2 * half),
            )
        )
        tt += t
        cg += half
        total += t + 2 * half
    if freight:
        total += D(freight)
    grand = total.quantize(D(1), rounding=ROUND_HALF_UP)
    fake.result = sample1().model_copy(
        update={
            "invoice_number": number,
            "total_taxable": str(tt),
            "total_cgst": str(cg),
            "total_sgst": str(cg),
            "freight": str(freight) if freight else None,
            "round_off": str(grand - total) if grand != total else None,
            "grand_total": str(grand),
            "lines": ext,
        }
    )
    b = upload(pclient, padmin).json()
    r = pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin)
    assert r.status_code == 200, r.text
    return r.json()


def bill_lines(db, bill) -> list[PurchaseInvoiceLine]:
    return list(
        db.scalars(
            select(PurchaseInvoiceLine)
            .where(PurchaseInvoiceLine.purchase_invoice_id == uuid.UUID(bill["id"]))
            .order_by(PurchaseInvoiceLine.line_no)
        )
    )


def vendor_of(db, bill) -> uuid.UUID:
    return db.get(PurchaseInvoice, uuid.UUID(bill["id"])).vendor_id


def serialized(db, part="SER-1", name="SSD 1TB") -> Product:
    p = Product(
        name=name,
        part_code=part,
        unit="Nos",
        gst_rate=D(18),
        tracking_type="serialized",
    )
    db.add(p)
    db.commit()
    return p


def add_units(db, line, n, prefix="S") -> list[SerialUnit]:
    us = [
        SerialUnit(
            product_id=line.product_id,
            serial=f"{prefix}{i}",
            status="in_stock",
            purchase_invoice_line_id=line.id,
        )
        for i in range(1, n + 1)
    ]
    db.add_all(us)
    db.commit()
    return us


def ln(line, qty="1", serials=()):
    return {
        "bill_line_id": str(line.id),
        "qty": qty,
        "serial_ids": [str(s.id if hasattr(s, "id") else s) for s in serials],
    }


def new_note(pclient, hdr, bill, lines, **kw):
    b = {"bill_id": str(bill["id"]), "reason": "returned", "lines": lines, **kw}
    return pclient.post(DN, headers=hdr, json=b)


def note(pclient, hdr, bill, lines, **kw):
    r = new_note(pclient, hdr, bill, lines, **kw)
    assert r.status_code == 201, r.text
    return r.json()


def confirm(pclient, hdr, nid):
    return pclient.post(f"{DN}/{nid}/confirm", headers=hdr)


def confirmed_note(pclient, hdr, bill, lines, **kw):
    n = note(pclient, hdr, bill, lines, **kw)
    r = confirm(pclient, hdr, n["id"])
    assert r.status_code == 200, r.text
    return r.json()


def cancel(pclient, hdr, nid, reason="Entered by mistake"):
    return pclient.post(f"{DN}/{nid}/cancel", headers=hdr, json={"reason": reason})


def holder(db, nid) -> VendorPayment:
    db.expire_all()
    return db.scalars(
        select(VendorPayment).where(VendorPayment.debit_note_id == uuid.UUID(nid))
    ).one()


def rows(db, pid) -> dict[tuple[str, str | None], D]:
    return {
        (a.target, str(a.purchase_invoice_id) if a.purchase_invoice_id else None): (
            a.amount
        )
        for a in db.scalars(
            select(VendorPaymentAllocation)
            .where(VendorPaymentAllocation.payment_id == pid)
            .execution_options(populate_existing=True)
        )
    }


def entries(db, nid) -> list[JournalEntry]:
    return list(
        db.scalars(
            select(JournalEntry)
            .where(
                JournalEntry.source_type == "debit_note",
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
            k = (x.account.code, "Dr")
            out[k] = out.get(k, D(0)) + x.debit
        if x.credit:
            k = (x.account.code, "Cr")
            out[k] = out.get(k, D(0)) + x.credit
    return out


def balanced(e: JournalEntry) -> bool:
    return sum(x.debit for x in e.lines) == sum(x.credit for x in e.lines)


def on_hand(db, product_id) -> D:
    db.expire_all()
    b = db.scalar(
        select(StockBalance).where(
            StockBalance.product_id == product_id,
            StockBalance.warehouse_id == main_warehouse(db).id,
        )
    )
    return b.on_hand if b else D(0)


def detail(pclient, hdr, bill_id):
    r = pclient.get(f"{URL}/{bill_id}", headers=hdr)
    assert r.status_code == 200, r.text
    return r.json()


def identities(db, vid):
    """Σ Dr = Σ Cr; payable (2000) = Σ bill dues; 1400 = advance."""
    dr, cr = db.execute(
        select(func.sum(JournalLine.debit), func.sum(JournalLine.credit))
    ).one()
    assert D(dr or 0) == D(cr or 0)
    db.expire_all()
    assert _net(db, "2000", vid, "cr") == alloc.vendor_due(db, vid)
    assert _net(db, "1400", vid, "dr") == alloc.vendor_advance(db, vid)


ONE = [("CHAIR-1", 2, "2000.00", 18)]  # 2 at ₹1,000 + 18% = ₹2,360


# --- drafts -------------------------------------------------------------------------


def test_draft_priced_from_the_bill_line(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, ONE)
    (line,) = bill_lines(db, b)
    n = note(pclient, padmin, b, [ln(line, "1")], notes="  ")
    assert n["status"] == "draft" and n["number"] is None and n["notes"] is None
    assert n["bill"]["id"] == b["id"] and n["bill"]["number"] == b["number"]
    assert n["vendor_name"] == "Digit Computers Pvt Ltd"
    (x,) = n["lines"]
    assert D(x["unit_taxable"]) == D("1000.0000") and D(x["gst_rate"]) == D(18)
    assert (D(x["taxable"]), D(x["cgst"]), D(x["sgst"]), D(x["igst"])) == (
        D("1000.00"),
        D("90.00"),
        D("90.00"),
        D(0),
    )
    assert D(x["unit_cost"]) == D("1000.0000") and x["stock_value"] is None
    assert x["bill_line_no"] == 1 and x["description"] == "Item CHAIR-1"
    assert D(n["total"]) == D("1180.00") and D(n["round_off"]) == 0
    assert n["warnings"] == [] and n["payment_id"] is None and n["applied"] is None
    assert n["reason_label"] == "Goods returned"
    r = pclient.get(f"{URL}/{b['id']}/returnable", headers=padmin)
    assert r.status_code == 200, r.text
    (rl,) = r.json()["lines"]
    assert (rl["billed_qty"], rl["returned_qty"], rl["returnable_qty"]) == (
        "2.000",
        "0.000",
        "2.000",
    )
    assert D(rl["free_qty"]) == 2 and rl["serials_returnable"] == []
    assert (
        rl["serials_required"] is False and n["lines"][0]["serials_required"] is False
    )
    assert detail(pclient, padmin, b["id"])["debit_notes"] == [
        {
            "id": n["id"],
            "number": None,
            "date": "2026-12-05",
            "total": "1180.00",
            "status": "draft",
        }
    ]


def test_draft_validation(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, ONE)
    (line,) = bill_lines(db, b)

    def err(r):
        assert r.status_code == 422, r.text
        d = r.json()["detail"][0]
        return d["loc"], d["msg"]

    assert err(new_note(pclient, padmin, b, [ln(line, "3")])) == (
        ["body", "lines", 0, "qty"],
        "Only 2 left to return",
    )
    bad = {"bill_line_id": str(uuid.uuid4()), "qty": "1"}
    assert err(new_note(pclient, padmin, b, [bad]))[0] == [
        "body",
        "lines",
        0,
        "bill_line_id",
    ]
    loc, msg = err(new_note(pclient, padmin, b, [ln(line), ln(line)]))
    assert loc[-1] == "bill_line_id" and msg == "Line is listed twice"
    loc, msg = err(new_note(pclient, padmin, b, [ln(line)], note_date="2026-12-06"))
    assert loc == ["body", "note_date"] and "future" in msg
    loc, msg = err(new_note(pclient, padmin, b, [ln(line)], note_date="2026-11-01"))
    assert loc == ["body", "note_date"] and "bill date" in msg
    r = new_note(pclient, padmin, b, [ln(line)], reason="wrong_item")
    assert r.status_code == 422  # a credit-note reason
    loc, msg = err(new_note(pclient, padmin, {"id": str(uuid.uuid4())}, [ln(line)]))
    assert loc == ["body", "bill_id"]


def test_draft_update_and_delete(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, ONE)
    (line,) = bill_lines(db, b)
    n = note(pclient, padmin, b, [ln(line, "1")])
    r = pclient.put(
        f"{DN}/{n['id']}",
        headers=padmin,
        json={"reason": "excess", "lines": [ln(line, "2")], "notes": "two"},
    )
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["reason_label"] == "Excess quantity" and D(got["total"]) == D(2360)
    assert got["note_date"] == "2026-12-05" and got["notes"] == "two"
    assert pclient.delete(f"{DN}/{n['id']}", headers=padmin).status_code == 204
    assert pclient.get(f"{DN}/{n['id']}", headers=padmin).status_code == 404


# --- money --------------------------------------------------------------------------


def test_bill_due_reduced(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, ONE)
    (line,) = bill_lines(db, b)
    vid = vendor_of(db, b)
    n = confirmed_note(pclient, padmin, b, [ln(line, "1")])
    assert n["status"] == "confirmed" and n["number"] == "DN/26-27/00001"
    assert D(n["applied"]) == D("1180.00") and D(n["advance_left"]) == 0
    p = holder(db, n["id"])
    assert p.kind == "debit_note" and p.mode is None and p.number == n["number"]
    assert p.amount == D("1180.00") and p.payment_date == TODAY
    assert n["payment_id"] == str(p.id)
    assert rows(db, p.id) == {("bill", b["id"]): D("1180.00")}
    d = detail(pclient, padmin, b["id"])
    assert D(d["due"]) == D("1180.00") and d["payment_status"] == "partly_paid"
    assert d["debit_notes"][0]["status"] == "confirmed"
    # stock left at the bill's unit cost
    assert on_hand(db, line.product_id) == 1
    (mv,) = db.scalars(
        select(StockMovement).where(StockMovement.debit_note_id == uuid.UUID(n["id"]))
    ).all()
    assert mv.type == "purchase_return" and mv.qty == -1
    assert mv.unit_cost == D("1000.0000")
    assert D(n["lines"][0]["stock_value"]) == D("1000.00")
    (e,) = entries(db, n["id"])
    assert balanced(e) and e.entry_date == TODAY
    assert amounts(e) == {
        ("1400", "Dr"): D("1180.00"),
        ("1200", "Cr"): D("1000.00"),
        ("1300", "Cr"): D("90.00"),
        ("1301", "Cr"): D("90.00"),
    }
    assert n["journal_entry_id"] == str(e.id)
    identities(db, vid)
    # the holder shows on vendor payments
    got = pclient.get(f"{VP}/{p.id}", headers=padmin).json()
    assert got["kind"] == "debit_note" and got["debit_note_id"] == n["id"]


def test_paid_bill_leaves_advance(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, ONE)
    (line,) = bill_lines(db, b)
    vid = vendor_of(db, b)
    assert pay(pclient, padmin, body(vid, "2360", [("bill", b["id"], "2360")]))
    n = confirmed_note(pclient, padmin, b, [ln(line, "1")])
    assert D(n["applied"]) == 0 and D(n["advance_left"]) == D("1180.00")
    assert rows(db, holder(db, n["id"]).id) == {("advance", None): D("1180.00")}
    d = detail(pclient, padmin, b["id"])
    assert d["payment_status"] == "paid" and D(d["due"]) == 0
    assert D(d["vendor_advance"]) == D("1180.00")
    identities(db, vid)
    led = pclient.get(f"/api/crm/vendors/{vid}/ledger", headers=padmin).json()
    row = [r for r in led["rows"] if r["doc_number"] == n["number"]]
    assert len(row) == 1, led["rows"]
    assert row[0]["doc_type"] == "Debit note" and row[0]["doc_kind"] == "debit_note"
    assert row[0]["doc_id"] == n["id"]
    # the advance pays the vendor's next bill
    b2 = make_bill(pclient, padmin, fake, [("CHAIR-1", 1, "500.00", 0)], number="B/2")
    assert detail(pclient, padmin, b2["id"])["payment_status"] == "paid"
    identities(db, vid)
    # ... after which the note can't be cancelled
    r = cancel(pclient, padmin, n["id"])
    assert r.status_code == 409
    assert r.json()["detail"] == (
        f"This debit note can't be cancelled: ₹500.00 of its advance is used "
        f"on bill {b2['number']}"
    )


def test_holder_rules_on_vendor_payment_screens(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, ONE)
    (line,) = bill_lines(db, b)
    vid = vendor_of(db, b)
    pay(pclient, padmin, body(vid, "2360", [("bill", b["id"], "2360")]))
    n = confirmed_note(pclient, padmin, b, [ln(line, "1")])
    p = holder(db, n["id"])
    r = pclient.post(f"{VP}/{p.id}/cancel", headers=padmin, json={"reason": "x"})
    assert r.status_code == 409
    assert r.json()["detail"] == (
        "This advance comes from a debit note; cancel the debit note"
    )
    # its advance can be re-allocated to another bill
    b2 = make_bill(pclient, padmin, fake, [("CHAIR-1", 1, "100.00", 0)], number="B/2")
    # (auto-pay took ₹100 of it at confirm already)
    assert rows(db, p.id) == {
        ("bill", b2["id"]): D("100.00"),
        ("advance", None): D("1080.00"),
    }
    b3_ = make_bill(pclient, padmin, fake, [("CHAIR-1", 1, "2000.00", 0)], number="B/3")
    # auto-pay used the rest on B/3
    assert ("advance", None) not in rows(db, p.id)
    assert detail(pclient, padmin, b3_["id"])["payment_status"] == "partly_paid"
    identities(db, vid)
    # journals list labels and filters by the note
    js = pclient.get(
        J, headers=padmin, params={"debit_note_id": n["id"], "limit": 50}
    ).json()
    labels = {i["source_type"]: i["source_label"] for i in js["items"]}
    assert labels["debit_note"] == n["number"]
    assert labels["vendor_payment_move"] == n["number"]
    js = pclient.get(J, headers=padmin, params={"bill_id": b["id"]}).json()
    assert "debit_note" in {i["source_type"] for i in js["items"]}


def test_reallocate_holder_advance(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, ONE)
    (line,) = bill_lines(db, b)
    vid = vendor_of(db, b)
    pay(pclient, padmin, body(vid, "2360", [("bill", b["id"], "2360")]))
    # a second bill paid in full first, so auto-pay doesn't use the advance
    other = make_bill(pclient, padmin, fake, [("CHAIR-1", 1, "300.00", 0)], "B/2")
    pay(pclient, padmin, body(vid, "100", [("bill", other["id"], "100")]))
    n = confirmed_note(pclient, padmin, b, [ln(line, "1")])
    p = holder(db, n["id"])
    a = db.scalars(
        select(VendorPaymentAllocation).where(
            VendorPaymentAllocation.payment_id == p.id
        )
    ).one()
    r = pclient.post(
        f"{VP}/{p.id}/reallocate",
        headers=padmin,
        json={
            "from_allocation_id": str(a.id),
            "target": "bill",
            "id": other["id"],
            "amount": "200",
        },
    )
    assert r.status_code == 200, r.text
    assert detail(pclient, padmin, other["id"])["payment_status"] == "paid"
    identities(db, vid)


# --- stock --------------------------------------------------------------------------


def test_stock_value_difference_to_5200(pclient, padmin, db, fake):
    # 300 at ₹1,000.00 in all: unit cost 3.3333, so 300 units are worth 999.99
    b = make_bill(pclient, padmin, fake, [("BOLT-1", 300, "1000.00", 0)])
    (line,) = bill_lines(db, b)
    n = confirmed_note(pclient, padmin, b, [ln(line, "300")])
    assert D(n["total"]) == D("1000.00")
    assert D(n["lines"][0]["stock_value"]) == D("999.99")
    (e,) = entries(db, n["id"])
    assert balanced(e)
    assert amounts(e) == {
        ("1400", "Dr"): D("1000.00"),
        ("1200", "Cr"): D("999.99"),
        ("5200", "Cr"): D("0.01"),
    }
    assert on_hand(db, line.product_id) == 0


def test_rf5_partly_sold_goods(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, [("CHAIR-1", 5, "5000.00", 0)])
    (line,) = bill_lines(db, b)
    p = db.get(Product, line.product_id)
    remove_stock(  # 3 sold
        db,
        actor=None,
        product=p,
        warehouse=main_warehouse(db),
        qty=D(3),
        unit_cost=D(1000),
        vendor_id=None,
        purchase_invoice_id=None,
        movement_type="sales_dispatch",
    )
    db.commit()
    n = note(pclient, padmin, b, [ln(line, "3")])
    assert [w["code"] for w in n["warnings"]] == ["stock"]
    r = confirm(pclient, padmin, n["id"])
    assert r.status_code == 409
    assert r.json()["detail"] == (f"Only 2 of {p.name} on hand; cannot return 3")
    bal = db.scalar(select(StockBalance).where(StockBalance.product_id == p.id))
    bal.reserved = D(1)
    db.commit()
    pclient.put(
        f"{DN}/{n['id']}",
        headers=padmin,
        json={"reason": "returned", "lines": [ln(line, "2")]},
    )
    r = confirm(pclient, padmin, n["id"])
    assert r.status_code == 409
    assert r.json()["detail"] == (
        f"Only 1 of {p.name} is free to return (1 reserved for sales orders); "
        "cannot return 2"
    )
    bal.reserved = D(0)
    db.commit()
    assert confirm(pclient, padmin, n["id"]).status_code == 200


def test_rf5_sold_serial_refused(pclient, padmin, db, fake):
    serialized(db)
    b = make_bill(pclient, padmin, fake, [("SER-1", 3, "3000.00", 18)])
    (line,) = bill_lines(db, b)
    s1, _s2, s3 = add_units(db, line, 3)
    s3.status = "sold"
    db.commit()
    r = new_note(pclient, padmin, b, [ln(line, "1", [s3])])
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"] == (
        "Serial S3 can't be returned on this line: it wasn't received on it, "
        "or is no longer in stock"
    )
    n = note(pclient, padmin, b, [ln(line, "1", [s1])])
    # sold after the draft
    s1.status = "sold"
    db.commit()
    r = confirm(pclient, padmin, n["id"])
    assert r.status_code == 422
    assert r.json()["detail"] == "Serial S1 can't be returned now: it is sold"


def test_cancel_restores_stock_and_serials(pclient, padmin, db, fake):
    serialized(db)
    b = make_bill(pclient, padmin, fake, [("SER-1", 3, "3000.00", 18)])
    (line,) = bill_lines(db, b)
    vid = vendor_of(db, b)
    s1, s2, _s3 = add_units(db, line, 3)
    # picks: whole qty of serials by confirm, units of this line, one live pick
    n = note(pclient, padmin, b, [ln(line, "2", [s1])])
    assert [w["code"] for w in n["warnings"]] == ["serials"]
    r = confirm(pclient, padmin, n["id"])
    assert r.status_code == 422
    assert r.json()["detail"] == "Line 1: pick 2 serial number(s) for SSD 1TB; 1 picked"
    r = new_note(pclient, padmin, b, [ln(line, "1", [s1])])
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"] == (
        "Serial S1 is already on another draft debit note"
    )
    r = pclient.put(
        f"{DN}/{n['id']}",
        headers=padmin,
        json={"reason": "damaged", "lines": [ln(line, "2", [s1, s2])]},
    )
    assert r.status_code == 200, r.text
    r = confirm(pclient, padmin, n["id"])
    assert r.status_code == 200, r.text
    n = r.json()
    assert {s["serial"]: s["status"] for s in n["lines"][0]["serials"]} == {
        "S1": "returned",
        "S2": "returned",
    }
    assert on_hand(db, line.product_id) == 1
    # returnable now: only S3
    rr = pclient.get(f"{URL}/{b['id']}/returnable", headers=padmin).json()
    assert [s["serial"] for s in rr["lines"][0]["serials_returnable"]] == ["S3"]
    assert rr["lines"][0]["serials_required"] is True
    assert n["lines"][0]["serials_required"] is True
    assert rr["lines"][0]["returnable_qty"] == "1.000"
    identities(db, vid)

    r = cancel(pclient, padmin, n["id"], reason="Supplier refused")
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["status"] == "cancelled" and got["cancel_reason"] == "Supplier refused"
    assert D(got["applied"]) == 0 and D(got["advance_left"]) == 0
    db.expire_all()
    assert {u.serial: u.status for u in db.scalars(select(SerialUnit))} == {
        "S1": "in_stock",
        "S2": "in_stock",
        "S3": "in_stock",
    }
    assert on_hand(db, line.product_id) == 3
    p = holder(db, n["id"])
    assert p.status == "cancelled" and rows(db, p.id) == {}
    d = detail(pclient, padmin, b["id"])
    assert D(d["due"]) == D(d["data"]["grand_total"])
    orig, rev = entries(db, n["id"])
    assert rev.reverses_id == orig.id and rev.entry_date == TODAY
    assert got["reversal_entry_id"] == str(rev.id)
    identities(db, vid)
    # the cancelled note keeps its serial record; the units can go again
    assert db.scalar(select(func.count()).select_from(DebitNoteLineSerial)) == 2
    again = confirmed_note(pclient, padmin, b, [ln(line, "1", [s1])])
    assert again["number"] == "DN/26-27/00002"
    assert cancel(pclient, padmin, n["id"]).status_code == 409  # already cancelled


def test_cancel_allowed_when_returned_stock_is_reserved(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, [("CHAIR-1", 2, "2000.00", 0)])
    (line,) = bill_lines(db, b)
    n = confirmed_note(pclient, padmin, b, [ln(line, "1")])
    # cancelling brings stock back in: never blocked by reservations
    bal = db.scalar(
        select(StockBalance).where(StockBalance.product_id == line.product_id)
    )
    bal.reserved = D(1)
    db.commit()
    assert cancel(pclient, padmin, n["id"]).status_code == 200
    assert on_hand(db, line.product_id) == 2


def test_over_return_checked_at_confirm(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, [("CHAIR-1", 3, "3000.00", 0)])
    (line,) = bill_lines(db, b)
    a = note(pclient, padmin, b, [ln(line, "2")])
    c = note(pclient, padmin, b, [ln(line, "2")])
    assert confirm(pclient, padmin, a["id"]).status_code == 200
    got = pclient.get(f"{DN}/{c['id']}", headers=padmin).json()
    assert [w["code"] for w in got["warnings"]] == ["over_return", "stock"]
    r = confirm(pclient, padmin, c["id"])
    assert r.status_code == 422 and r.json()["detail"] == (
        "Line 1: only 1 left to return"
    )


# --- the bill -----------------------------------------------------------------------


def test_bill_cancel_blocked(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, ONE)
    (line,) = bill_lines(db, b)
    n = confirmed_note(pclient, padmin, b, [ln(line, "1")])
    r = pclient.post(f"{URL}/{b['id']}/cancel", headers=padmin, json={})
    assert r.status_code == 409
    assert r.json()["detail"] == f"Cancel debit note {n['number']} first"
    r = pclient.post(f"{URL}/{b['id']}/cancel-and-correct", headers=padmin, json={})
    assert r.status_code == 409
    assert cancel(pclient, padmin, n["id"]).status_code == 200
    r = pclient.post(f"{URL}/{b['id']}/cancel", headers=padmin, json={})
    assert r.status_code == 200, r.text
    r = new_note(pclient, padmin, b, [ln(line, "1")])
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"] == (
        "Bill is cancelled; only a confirmed bill can take a debit note"
    )


def test_bill_cancel_drops_draft_picks(pclient, padmin, db, fake):
    serialized(db)
    b = make_bill(pclient, padmin, fake, [("SER-1", 2, "2000.00", 18)])
    (line,) = bill_lines(db, b)
    s1, _ = add_units(db, line, 2)
    n = note(pclient, padmin, b, [ln(line, "1", [s1])])
    # a picked unit can't be deleted on its own
    r = pclient.delete(f"/api/crm/serials/{s1.id}", headers=padmin)
    assert r.status_code == 409
    assert "draft debit note" in r.json()["detail"]
    r = pclient.post(f"{URL}/{b['id']}/cancel", headers=padmin, json={})
    assert r.status_code == 200, r.text
    got = pclient.get(f"{DN}/{n['id']}", headers=padmin).json()
    assert got["lines"][0]["serials"] == []
    assert [w["code"] for w in got["warnings"]] == ["bill_not_confirmed"]
    r = confirm(pclient, padmin, n["id"])
    assert r.status_code == 409
    assert pclient.delete(f"{DN}/{n['id']}", headers=padmin).status_code == 204


def test_full_return_rule(pclient, padmin, db, fake):
    lines = [
        ("CHAIR-1", 3, "1000.00", 18),
        ("DESK-1", 1, "499.99", 18),
        ("LAMP-1", 7, "100.00", 18),
    ]
    b = make_bill(pclient, padmin, fake, lines, freight="50")
    inv = db.get(PurchaseInvoice, uuid.UUID(b["id"]))
    assert inv.grand_total == D("1938.00") and inv.other_charges == D("50.00")
    la, lb, lc = bill_lines(db, b)
    vid = vendor_of(db, b)
    one = confirmed_note(pclient, padmin, b, [ln(la, "1"), ln(lc, "2")])
    assert D(one["taxable_total"]) == D("361.90")
    assert D(one["total"]) == D("427.00") and D(one["round_off"]) == D("-0.04")
    two = confirmed_note(pclient, padmin, b, [ln(la, "2"), ln(lb, "1"), ln(lc, "5")])
    # the last note takes what is left of the goods (freight isn't returned)
    assert D(two["total"]) == D("1461.00") and D(two["round_off"]) == D("0.05")
    assert D(one["taxable_total"]) + D(two["taxable_total"]) == D("1599.99")
    for k in ("cgst", "sgst"):
        assert D(one[k]) + D(two[k]) == inv.cgst
    for n in (one, two):
        (e,) = entries(db, n["id"])
        assert balanced(e)
    assert amounts(entries(db, two["id"])[0])[("4900", "Cr")] == D("0.05")
    d = detail(pclient, padmin, b["id"])
    assert D(d["due"]) == D("50.00")
    identities(db, vid)
    rr = pclient.get(f"{URL}/{b['id']}/returnable", headers=padmin).json()
    assert {x["returnable_qty"] for x in rr["lines"]} == {"0.000"}


# --- list / permissions / backfill --------------------------------------------------


def test_list_and_detail(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, [("CHAIR-1", 3, "3000.00", 0)])
    (line,) = bill_lines(db, b)
    a = confirmed_note(pclient, padmin, b, [ln(line, "1")])
    c = note(pclient, padmin, b, [ln(line, "1")], reason="damaged")
    r = pclient.get(DN, headers=padmin)
    assert r.status_code == 200 and r.json()["total"] == 2
    item = next(i for i in r.json()["items"] if i["id"] == a["id"])
    assert item["bill_number"] == b["number"]
    assert item["vendor_invoice_no"] == "B/1"
    assert item["vendor_name"] == "Digit Computers Pvt Ltd"
    assert D(item["total"]) == D("1000.00") and item["status"] == "confirmed"

    def ids(**params):
        got = pclient.get(DN, headers=padmin, params=params).json()["items"]
        return {i["id"] for i in got}

    assert ids(status="draft") == {c["id"]}
    assert ids(bill_id=b["id"]) == {a["id"], c["id"]}
    assert ids(vendor_id=str(vendor_of(db, b))) == {a["id"], c["id"]}
    assert ids(q=a["number"]) == {a["id"]}
    assert ids(q=b["number"]) == {a["id"], c["id"]}
    assert ids(q="digit") == {a["id"], c["id"]}
    assert ids(date_from="2026-12-06") == set()
    assert len(ids(limit=1)) == 1
    acts = {
        x.action
        for x in db.scalars(
            select(AuditLog).where(AuditLog.entity_id == uuid.UUID(a["id"]))
        )
    }
    assert {"debit_note.created", "debit_note.confirmed"} <= acts


def test_permissions(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, [("CHAIR-1", 3, "3000.00", 0)])
    (line,) = bill_lines(db, b)
    _make(db, "dnacc@x.com", ["Accountant"])
    acc = _hdr(pclient, "dnacc@x.com")
    _make(db, "dnpm@x.com", ["Purchase Manager"])
    pm = _hdr(pclient, "dnpm@x.com")
    none = _user_with(db, pclient, "dnnone@x.com", "purchases.view")
    assert pclient.get(DN, headers=none).status_code == 403
    assert new_note(pclient, none, b, [ln(line)]).status_code == 403
    r = pclient.get(f"{URL}/{b['id']}/returnable", headers=none)
    assert r.status_code == 403
    assert pclient.get(DN, headers=acc).status_code == 200
    r = new_note(pclient, acc, b, [ln(line)])
    assert r.status_code == 201, r.text
    nid = r.json()["id"]
    assert confirm(pclient, acc, nid).status_code == 200
    assert cancel(pclient, acc, nid).status_code == 403
    assert cancel(pclient, pm, nid).status_code == 200


def test_backfill_debit_note(pclient, padmin, db, fake, monkeypatch):
    create_user(db, "dnroot@x.com", "Root", "correct horse battery", is_superadmin=True)
    b = make_bill(pclient, padmin, fake, [("CHAIR-1", 3, "3000.00", 18)])
    (line,) = bill_lines(db, b)
    with monkeypatch.context() as m:
        nothing = lambda *a, **k: None
        m.setattr(svc, "post_debit_note", nothing)
        m.setattr(svc, "reverse_source", nothing)
        a = confirmed_note(pclient, padmin, b, [ln(line, "1")])
        c = confirmed_note(pclient, padmin, b, [ln(line, "1")])
        assert cancel(pclient, padmin, c["id"]).status_code == 200
        note(pclient, padmin, b, [ln(line, "1")])  # a draft: ignored

    def count():
        return db.scalar(
            select(func.count())
            .select_from(JournalEntry)
            .where(JournalEntry.source_type == "debit_note")
        )

    assert count() == 0
    report = posting.backfill(db, None)
    assert report.posted.get("debit_note") == 2
    assert report.reversed.get("debit_note") == 1
    assert count() == 3
    ea = entries(db, a["id"])[0]
    assert ea.entry_date == TODAY and balanced(ea)
    assert amounts(ea)[("1200", "Cr")] == D("1000.00")
    assert amounts(ea)[("1400", "Dr")] == D("1180.00")
    again = posting.backfill(db, None)
    assert again.posted.get("debit_note") is None and count() == 3


def test_serialized_product_without_recorded_serials_needs_no_picks(
    pclient, padmin, db, fake
):
    serialized(db)
    b = make_bill(pclient, padmin, fake, [("SER-1", 2, "2000.00", 18)])
    (line,) = bill_lines(db, b)
    # stock came in without serial records (none were captured on the bill)
    rl = pclient.get(f"{URL}/{b['id']}/returnable", headers=padmin).json()["lines"][0]
    assert rl["serials_required"] is False
    n = note(pclient, padmin, b, [ln(line, "1", [])])
    assert n["lines"][0]["serials_required"] is False
    assert confirm(pclient, padmin, n["id"]).status_code == 200


def test_payment_views_and_product_history_link_the_note(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, ONE)
    (line,) = bill_lines(db, b)
    n = confirmed_note(pclient, padmin, b, [ln(line, "1")])
    p = holder(db, n["id"])
    d = pclient.get(f"{VP}/{p.id}", headers=padmin).json()
    assert d["kind"] == "debit_note" and d["debit_note_id"] == n["id"]
    items = pclient.get(VP, headers=padmin, params={"limit": 50}).json()["items"]
    row = next(i for i in items if i["id"] == str(p.id))
    assert row["kind"] == "debit_note" and row["debit_note_id"] == n["id"]
    mv = pclient.get(f"/api/crm/products/{line.product_id}", headers=padmin).json()[
        "movements"
    ]
    out = next(m for m in mv if m["debit_note_id"] == n["id"])
    assert out["debit_note_number"] == n["number"] and out["credit_note_id"] is None
