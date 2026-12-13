"""Sales invoice journals: sale + cost entries on issue, reversal on cancel."""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.accounting.models import Account, JournalEntry
from app.common.time import today_ist
from app.inventory.models import StockMovement
from app.invoices.models import SalesInvoice
from tests.helpers_sales import balance, make_ctx, stock_in
from tests.test_invoices_issue import (  # noqa: F401
    _hsn_code,
    confirmed,
    draft,
    fixed_today,
    issue,
)
from tests.test_payments_hooks import cust, opened, pay
from tests.test_quotations import _customer, _ln, _product, seeded  # noqa: F401
from tests.test_sales_orders import _act, _order

D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def _entries(db, source_type, source_id):
    return db.scalars(
        select(JournalEntry)
        .where(
            JournalEntry.source_type == source_type,
            JournalEntry.source_id == uuid.UUID(str(source_id)),
        )
        .order_by(JournalEntry.reverses_id.is_not(None), JournalEntry.posted_at)
        .execution_options(populate_existing=True)
    ).all()


def _amounts(entry):
    return {
        (ln.account.code, "Dr" if ln.debit else "Cr"): ln.debit or ln.credit
        for ln in entry.lines
    }


def _issue(client, ctx, e, qty="2", day=None):
    d = draft(client, ctx, e, qty)
    r = issue(client, ctx, d["id"], day)
    assert r.status_code == 200, r.text
    return r.json()


def _order_of(client, ctx, c, p, price, qty="3"):
    o = _order(client, ctx, c, [_ln(p, qty, price=price)])
    r = _act(client, ctx.hdr, o["id"], "confirm")
    assert r.status_code == 200, r.text
    return r.json()


def test_issue_posts_sale_and_cost(client, db, ctx):
    c = _customer(db, name="Ravi Kumar")
    p1 = _product(db, hsn=_hsn_code(db))
    p2 = _product(db, hsn=_hsn_code(db))
    stock_in(db, p1, "10", "500")
    stock_in(db, p2, "10", "123.4567")
    o = _order(client, ctx, c, [_ln(p1, "2", price="1000"), _ln(p2, "3", price="200")])
    o = _act(client, ctx.hdr, o["id"], "confirm").json()
    body = {
        "lines": [
            {"sales_order_line_id": ln["id"], "qty": ln["qty"], "serial_unit_ids": []}
            for ln in o["lines"]
        ]
    }
    d = client.post(
        f"/api/crm/sales-orders/{o['id']}/invoices", headers=ctx.hdr, json=body
    ).json()
    inv = issue(client, ctx, d["id"]).json()
    assert inv["taxable_total"] == "2600.00"
    assert inv["cgst_total"] == "234.00" and inv["sgst_total"] == "234.00"
    assert inv["grand_total"] == "3068.00" and inv["round_off"] == "0.00"
    (sale,) = _entries(db, "sales_invoice", inv["id"])
    assert sale.entry_date.isoformat() == "2026-12-05"
    assert sale.narration == f"Sales invoice {inv['number']} — Ravi Kumar"
    assert _amounts(sale) == {
        ("1100", "Dr"): D("3068.00"),
        ("4000", "Cr"): D("2600.00"),
        ("2100", "Cr"): D("234.00"),
        ("2101", "Cr"): D("234.00"),
    }
    ar = next(ln for ln in sale.lines if ln.account.code == "1100")
    assert (ar.party_type, str(ar.party_id)) == ("customer", str(c.id))
    (cost,) = _entries(db, "sales_invoice_cost", inv["id"])
    assert cost.narration == f"Cost of goods {inv['number']}"
    # 2 x 500 + 3 x 123.4567 = 1370.3701 -> 1370.37
    assert _amounts(cost) == {
        ("5000", "Dr"): D("1370.37"),
        ("1200", "Cr"): D("1370.37"),
    }
    assert all(ln.party_type is None for ln in cost.lines)


def test_igst_invoice(client, db, ctx):
    c = _customer(db, name="Far Away", pos="29")
    p = _product(db, hsn=_hsn_code(db))
    stock_in(db, p, "10", "500")
    o = _order_of(client, ctx, c, p, "1000", "2")

    class E:  # same shape as `confirmed`
        pass

    e = E()
    e.o, e.line = o, o["lines"][0]
    inv = _issue(client, ctx, e, "2")
    assert inv["igst_total"] == "360.00" and inv["cgst_total"] == "0.00"
    (sale,) = _entries(db, "sales_invoice", inv["id"])
    assert _amounts(sale) == {
        ("1100", "Dr"): D("2360.00"),
        ("4000", "Cr"): D("2000.00"),
        ("2102", "Cr"): D("360.00"),
    }


@pytest.mark.parametrize(
    ("price", "side", "amount"),
    [("100.10", "Dr", "0.12"), ("100.60", "Cr", "0.30")],
)
def test_round_off_signs(client, db, ctx, price, side, amount):
    c = _customer(db, name="Round Co")
    p = _product(db, hsn=_hsn_code(db))
    stock_in(db, p, "10", "50")
    o = _order_of(client, ctx, c, p, price, "1")

    class E:
        pass

    e = E()
    e.o, e.line = o, o["lines"][0]
    inv = _issue(client, ctx, e, "1")
    (sale,) = _entries(db, "sales_invoice", inv["id"])
    amts = _amounts(sale)
    assert amts[("4900", side)] == D(amount)
    assert abs(D(inv["round_off"])) == D(amount)
    assert amts[("1100", "Dr")] == D(inv["grand_total"])


def test_zero_cost_skips_cost_entry(client, db, ctx):
    e = confirmed(client, db, ctx, qty="2", stock="10", cost="0")
    inv = _issue(client, ctx, e, "2")
    assert len(_entries(db, "sales_invoice", inv["id"])) == 1
    assert _entries(db, "sales_invoice_cost", inv["id"]) == []


def test_cancel_reverses_both(client, db, ctx):
    e = confirmed(client, db, ctx)
    inv = _issue(client, ctx, e)
    r = client.post(
        f"/api/crm/sales-invoices/{inv['id']}/cancel",
        headers=ctx.hdr,
        json={"reason": "Wrong customer"},
    )
    assert r.status_code == 200, r.text
    for src in ("sales_invoice", "sales_invoice_cost"):
        orig, rev = _entries(db, src, inv["id"])
        assert rev.reverses_id == orig.id and rev.entry_date == today_ist()
        assert {(ln.account.code, ln.credit, ln.debit) for ln in rev.lines} == {
            (ln.account.code, ln.debit, ln.credit) for ln in orig.lines
        }


def _backdated(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c, qty="5")
    p = pay(client, ctx, c, "1500", [("order", e.o["id"], "1500")])
    inv = _issue(client, ctx, e, "2", day="2026-03-31")
    return inv, p


def test_backdated_previous_fy_issue(client, db, ctx):
    inv, _ = _backdated(client, db, ctx)
    assert inv["invoice_date"] == "2026-03-31"
    (sale,) = _entries(db, "sales_invoice", inv["id"])
    (cost,) = _entries(db, "sales_invoice_cost", inv["id"])
    for e in (sale, cost):
        assert e.entry_date.isoformat() == "2026-03-31"
        assert e.number.startswith("JV/25-26/")


@pytest.mark.xfail(strict=True, reason="payment moves post in Task 4")
def test_backdated_issue_advance_move_dated_invoice_date(client, db, ctx):
    _backdated(client, db, ctx)
    moves = db.scalars(
        select(JournalEntry).where(JournalEntry.source_type == "payment_move")
    ).all()
    assert moves
    for m in moves:
        assert m.entry_date.isoformat() == "2026-03-31"
        assert m.number.startswith("JV/25-26/")


def test_issue_failure_rolls_back(client, db, ctx):
    e = confirmed(client, db, ctx, qty="2", stock="10")
    d = draft(client, ctx, e, "2")
    acct = db.scalar(select(Account).where(Account.code == "4000"))
    acct.is_active = False
    db.commit()
    with pytest.raises(ValueError, match="[Ii]nactive|Unknown"):
        issue(client, ctx, d["id"])
    db.rollback()
    db.expire_all()
    inv = db.get(SalesInvoice, uuid.UUID(d["id"]))
    assert inv.status == "draft" and inv.number is None
    assert balance(db, e.p.id).on_hand == 10
    assert (
        db.scalar(
            select(func.count())
            .select_from(StockMovement)
            .where(StockMovement.sales_invoice_id == inv.id)
        )
        == 0
    )
    assert db.scalar(select(func.count()).select_from(JournalEntry)) == 0
    acct.is_active = True
    db.commit()
    assert issue(client, ctx, d["id"]).json()["number"] == "INV/26-27/00001"
