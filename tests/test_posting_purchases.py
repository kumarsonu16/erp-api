import logging
import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.accounting.models import Account, JournalEntry
from app.common.time import today_ist
from app.inventory.models import StockMovement
from app.invoice_ai.schema import ExtractedLine
from app.purchases.models import PurchaseInvoice
from tests.purchase_fixtures import URL, sample1, upload
from tests.test_opening_stock import _cancel as _os_cancel
from tests.test_opening_stock import _confirm as _os_confirm
from tests.test_opening_stock import (
    _draft,
    _product,
    ctx,  # noqa: F401
)
from tests.test_rbac import seeded  # noqa: F401

D = Decimal


def _confirm(client, hdr, inv_id):
    return client.post(f"{URL}/{inv_id}/confirm", headers=hdr)


def _cancel(client, hdr, inv_id, reason=None):
    return client.post(f"{URL}/{inv_id}/cancel", headers=hdr, json={"reason": reason})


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


def _lines(entry):
    """{(code, side): amount} plus party info kept separately."""
    return {(ln.account.code, "Dr" if ln.debit else "Cr"): ln for ln in entry.lines}


def _amounts(entry):
    return {k: (v.debit or v.credit) for k, v in _lines(entry).items()}


def _sum_inventory(db, source_type, source_id):
    total = D(0)
    for e in _entries(db, source_type, source_id):
        for ln in e.lines:
            if ln.account.code == "1200":
                total += ln.debit - ln.credit
    return total


def _bill(**kw):
    return sample1().model_copy(update=kw)


def _upload_confirm(pclient, padmin, fake, **kw):
    if kw:
        fake.result = _bill(**kw)
    b = upload(pclient, padmin).json()
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 200, r.text
    return b["id"]


def test_confirm_posts_purchase_entry(pclient, padmin, db, fake):
    iid = _upload_confirm(pclient, padmin, fake)
    (e,) = _entries(db, "purchase_invoice", iid)
    inv = db.get(PurchaseInvoice, uuid.UUID(iid))
    assert e.entry_date == date(2026, 11, 2) == inv.invoice_date
    assert "PI/26-27/00001" in e.narration and "Digit Computers" in e.narration
    assert _amounts(e) == {
        ("1200", "Dr"): D("12800.00"),
        ("1300", "Dr"): D("1152.00"),
        ("1301", "Dr"): D("1152.00"),
        ("2000", "Cr"): D("15104.00"),
    }
    ap = _lines(e)[("2000", "Cr")]
    assert ap.party_type == "vendor" and ap.party_id == inv.vendor_id
    assert all(ln.party_type is None for ln in e.lines if ln.account.code != "2000")


def _igst_line(**kw):
    base = {
        "description": "Widget",
        "part_code": "W-1",
        "hsn": "94013900",
        "quantity": "1",
        "unit": "Nos",
        "rate": "10000.00",
        "taxable_value": "10000.00",
        "igst_pct": "18",
        "igst_amount": "1800.00",
        "cess": "100.00",
        "total": "11900.00",
    }
    base.update(kw)
    return ExtractedLine(**base)


def test_igst_cess_other_charges(pclient, padmin, db, fake):
    iid = _upload_confirm(
        pclient,
        padmin,
        fake,
        vendor_state="Karnataka",
        vendor_state_code="29",
        total_taxable="10,000.00",
        total_cgst=None,
        total_sgst=None,
        total_igst="1,800.00",
        other_charges="250.00",
        grand_total="12,150.00",
        lines=[_igst_line()],
    )
    (e,) = _entries(db, "purchase_invoice", iid)
    assert _amounts(e) == {
        ("1200", "Dr"): D("10000.00"),
        ("1302", "Dr"): D("1800.00"),
        ("1303", "Dr"): D("100.00"),
        ("5210", "Dr"): D("250.00"),
        ("2000", "Cr"): D("12150.00"),
    }


@pytest.mark.parametrize(
    "round_off,grand,side",
    [("0.40", "15,104.40", "Dr"), ("-0.40", "15,103.60", "Cr")],
)
def test_round_off_signs(pclient, padmin, db, fake, round_off, grand, side):
    iid = _upload_confirm(pclient, padmin, fake, round_off=round_off, grand_total=grand)
    (e,) = _entries(db, "purchase_invoice", iid)
    assert _amounts(e)[("4900", side)] == D("0.40")
    assert len(e.lines) == 5


def test_header_total_mismatch_balances_via_round_off(pclient, padmin, db, fake):
    # Stored grand total is 10.00 above the sum of its parts.
    iid = _upload_confirm(pclient, padmin, fake, grand_total="15,114.00")
    (e,) = _entries(db, "purchase_invoice", iid)
    assert _amounts(e)[("4900", "Dr")] == D("10.00")
    assert _amounts(e)[("2000", "Cr")] == D("15114.00")
    assert sum(ln.debit for ln in e.lines) == sum(ln.credit for ln in e.lines)


def test_cancel_reverses_purchase(pclient, padmin, db, fake):
    iid = _upload_confirm(pclient, padmin, fake)
    r = _cancel(pclient, padmin, iid, "wrong bill")
    assert r.status_code == 200, r.text
    orig, rev = _entries(db, "purchase_invoice", iid)
    assert orig.reversed_by_id == rev.id
    assert rev.entry_date == today_ist()
    assert _sum_inventory(db, "purchase_invoice", iid) == 0
    # a second cancel is idempotent
    assert _cancel(pclient, padmin, iid).status_code == 200
    assert len(_entries(db, "purchase_invoice", iid)) == 2


def test_cancel_and_correct_one_reversal_one_new_entry(pclient, padmin, db, fake):
    iid = _upload_confirm(pclient, padmin, fake)
    r = pclient.post(
        f"{URL}/{iid}/cancel-and-correct", headers=padmin, json={"reason": "fix"}
    )
    assert r.status_code == 200, r.text
    orig, rev = _entries(db, "purchase_invoice", iid)
    assert orig.reversed_by_id == rev.id
    draft_id = r.json()["draft"]["id"]
    assert _confirm(pclient, padmin, draft_id).status_code == 200
    (new,) = _entries(db, "purchase_invoice", draft_id)
    assert new.id not in (orig.id, rev.id)
    total = db.scalar(
        select(func.count())
        .select_from(JournalEntry)
        .where(JournalEntry.source_type == "purchase_invoice")
    )
    assert total == 3


def test_cancel_without_journal_succeeds_and_warns(
    pclient, padmin, db, fake, caplog, monkeypatch
):
    # dev data from before posting existed: confirmed with no journal
    monkeypatch.setattr(
        "app.purchases.service.post_purchase_invoice", lambda *a, **kw: None
    )
    iid = _upload_confirm(pclient, padmin, fake)
    assert _entries(db, "purchase_invoice", iid) == []
    with caplog.at_level(logging.WARNING, logger="app.accounting.posting"):
        r = _cancel(pclient, padmin, iid)
    assert r.status_code == 200, r.text
    assert db.get(PurchaseInvoice, uuid.UUID(iid)).status == "cancelled"
    assert _entries(db, "purchase_invoice", iid) == []
    assert "No journal to reverse" in caplog.text


def test_posting_failure_rolls_back_confirm(pclient, padmin, db, fake):
    acct = db.scalar(select(Account).where(Account.code == "1200"))
    acct.is_active = False
    db.commit()
    b = upload(pclient, padmin).json()
    with pytest.raises(ValueError, match="[Ii]nactive|Unknown"):
        _confirm(pclient, padmin, b["id"])
    db.expire_all()
    inv = db.get(PurchaseInvoice, uuid.UUID(b["id"]))
    assert inv.status == "draft" and inv.number is None
    assert db.scalar(select(func.count()).select_from(StockMovement)) == 0
    assert db.scalar(select(func.count()).select_from(JournalEntry)) == 0
    # the PI number was not consumed
    acct.is_active = True
    db.commit()
    r = _confirm(pclient, padmin, b["id"])
    assert r.json()["number"] == "PI/26-27/00001"


def test_opening_stock_confirm_and_cancel(client, ctx, db):  # noqa: F811
    p = _product(db)
    d = _draft(
        client,
        ctx,
        [
            {"product_id": str(p.id), "qty": "3", "unit_cost": "33.333"},
            {"product_id": str(p.id), "qty": "2", "unit_cost": "10"},
        ],
        entry_date="2026-04-01",
    )
    assert _os_confirm(client, ctx, d["id"]).status_code == 200
    (e,) = _entries(db, "opening_stock", d["id"])
    assert e.entry_date == date(2026, 4, 1)
    assert _amounts(e) == {("1200", "Dr"): D("120.00"), ("3200", "Cr"): D("120.00")}
    assert _os_cancel(client, ctx, d["id"], "oops").status_code == 200
    orig, rev = _entries(db, "opening_stock", d["id"])
    assert orig.reversed_by_id == rev.id and rev.entry_date == today_ist()
    assert _sum_inventory(db, "opening_stock", d["id"]) == 0


def test_zero_value_opening_stock_confirms_and_cancels(client, ctx, db, caplog):  # noqa: F811
    p = _product(db)
    d = _draft(client, ctx, [{"product_id": str(p.id), "qty": "3", "unit_cost": "0"}])
    assert _os_confirm(client, ctx, d["id"]).status_code == 200
    assert _entries(db, "opening_stock", d["id"]) == []
    assert _os_cancel(client, ctx, d["id"], "n/a").status_code == 200
    assert _entries(db, "opening_stock", d["id"]) == []


def _legacy_purchase(db, *, taxable, grand_total):
    from app.accounting.posting import post_purchase_invoice
    from app.purchases.models import PurchaseInvoiceLine
    from app.vendors.models import Vendor
    from tests.test_opening_stock import _product
    from tests.test_rbac import _make

    admin = _make(db, "legacy@x.test", is_superadmin=True)
    v = Vendor(name="Legacy")
    db.add(v)
    db.flush()
    inv = PurchaseInvoice(
        status="confirmed",
        created_by=admin.id,
        number="PI/26-27/90001",
        vendor_id=v.id,
        invoice_date=date(2026, 11, 2),
        grand_total=grand_total,
    )
    db.add(inv)
    db.flush()
    db.add(
        PurchaseInvoiceLine(
            purchase_invoice_id=inv.id,
            line_no=1,
            product_id=_product(db).id,
            description="x",
            qty=Decimal(1),
            rate=taxable,
            taxable=taxable,
        )
    )
    db.flush()
    return post_purchase_invoice(db, inv, None)


def test_purchase_posting_tolerates_null_grand_total(seeded, db):  # noqa: F811
    e = _legacy_purchase(db, taxable=Decimal(100), grand_total=None)
    assert e is not None
    # payable is 0, the 100 of parts is balanced through 4900
    assert _amounts(e) == {("1200", "Dr"): D("100"), ("4900", "Cr"): D("100")}


def test_purchase_posting_null_grand_total_zero_bill_posts_nothing(seeded, db):  # noqa: F811
    assert _legacy_purchase(db, taxable=Decimal(0), grand_total=None) is None
