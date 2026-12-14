"""Thin layer over the journal engine used by business services to post
source-linked entries. Runs in the caller's transaction."""

import logging
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.accounting.models import JournalEntry, JournalLine
from app.accounting.service import LineIn, post_journal, reverse_journal
from app.auth.models import User
from app.common.time import to_ist_date, today_ist
from app.credit_notes.models import CreditNote, CreditNoteLine
from app.customers.models import Customer
from app.debit_notes.models import DebitNote, DebitNoteLine
from app.gst.models import GstPayment
from app.invoices.models import SalesInvoice, SalesInvoiceLine
from app.opening_stock.models import OpeningStockEntry, OpeningStockLine
from app.openings.models import PartyOpeningBalance
from app.payments.models import CustomerPayment, PaymentAllocationMove
from app.purchases.models import PurchaseInvoice, PurchaseInvoiceLine
from app.sales.quotations import customer_name
from app.settlements.models import DocumentSettlement
from app.stock_adjustments.models import StockAdjustment, StockAdjustmentLine
from app.vendor_payments.models import VendorPayment, VendorPaymentMove
from app.vendors.models import Vendor

log = logging.getLogger(__name__)

SOURCE_TYPES: tuple[str, ...] = (
    "purchase_invoice",
    "opening_stock",
    "sales_invoice",
    "sales_invoice_cost",
    "customer_payment",
    "customer_refund",
    "payment_move",
    "vendor_payment",
    "vendor_payment_move",
    "party_opening",
    "settlement",
    "stock_adjustment",
    "credit_note",
    "debit_note",
    "gst_payment",
)

_CASH_ACCOUNTS = {
    "cash": "1000",
    "upi": "1010",
    "bank_transfer": "1010",
    "cheque": "1010",
}


def cash_account(mode: str) -> str:
    try:
        return _CASH_ACCOUNTS[mode]
    except KeyError:
        raise ValueError(f"Unknown payment mode {mode!r}") from None


def system_actor(db: Session) -> User:
    user = db.scalar(
        select(User)
        .where(User.is_superadmin.is_(True), User.is_active.is_(True))
        .order_by(User.created_at, User.id)
        .limit(1)
    )
    if user is None:
        raise RuntimeError("No active superadmin available to post journals")
    return user


def post(
    db: Session,
    *,
    entry_date: date,
    narration: str,
    lines: list[LineIn],
    actor: User | None,
    source_type: str,
    source_id: uuid.UUID,
) -> JournalEntry:
    kept = [ln for ln in lines if ln.debit or ln.credit]
    if len(kept) < 2:
        raise ValueError("A journal needs at least 2 non-zero lines")
    return post_journal(
        db,
        entry_date=entry_date,
        narration=narration,
        lines=kept,
        actor=actor or system_actor(db),
        source_type=source_type,
        source_id=source_id,
    )


def original_entry(
    db: Session, source_type: str, source_id: uuid.UUID
) -> JournalEntry | None:
    return db.scalar(
        select(JournalEntry)
        .where(
            JournalEntry.source_type == source_type,
            JournalEntry.source_id == source_id,
            JournalEntry.reverses_id.is_(None),
        )
        .order_by(JournalEntry.posted_at, JournalEntry.id)
        .limit(1)
    )


def reverse_source(
    db: Session,
    source_type: str,
    source_id: uuid.UUID,
    *,
    actor: User | None,
    reason: str,
    entry_date: date | None = None,
) -> JournalEntry | None:
    orig = original_entry(db, source_type, source_id)
    if orig is None:
        log.warning("No journal to reverse for %s %s", source_type, source_id)
        return None
    if orig.reversed_by_id is not None:
        return None
    return reverse_journal(
        db,
        orig.id,
        actor=actor or system_actor(db),
        reason=reason,
        entry_date=entry_date,
    )


_PAISE = Decimal("0.01")


def post_purchase_invoice(
    db: Session, inv: PurchaseInvoice, actor: User | None
) -> JournalEntry | None:
    """Dr inventory, input taxes, cess, purchase charges / Cr payables. Any gap
    between the stored grand total and the sum of its parts goes to 4900."""
    rows = db.execute(
        select(PurchaseInvoiceLine.taxable, PurchaseInvoiceLine.cess).where(
            PurchaseInvoiceLine.purchase_invoice_id == inv.id
        )
    ).all()
    zero = Decimal(0)
    taxable = sum((r.taxable or zero for r in rows), zero)
    cess = sum((r.cess or zero for r in rows), zero)
    debits = [
        ("1200", taxable),
        ("1300", inv.cgst or zero),
        ("1301", inv.sgst or zero),
        ("1302", inv.igst or zero),
        ("1303", cess),
        ("5210", inv.other_charges or zero),
    ]
    lines = [LineIn(code, debit=amt) for code, amt in debits]
    grand_total = inv.grand_total or zero
    diff = grand_total - sum((amt for _, amt in debits), zero)
    if grand_total == 0 and diff == 0 and not any(amt for _, amt in debits):
        return None  # fully zero bill: nothing to post
    if diff > 0:
        lines.append(LineIn("4900", debit=diff))
    elif diff < 0:
        lines.append(LineIn("4900", credit=-diff))
    lines.append(
        LineIn("2000", credit=grand_total, party_type="vendor", party_id=inv.vendor_id)
    )
    vendor = db.get(Vendor, inv.vendor_id)
    narration = f"Purchase {inv.number} \u2014 {vendor.name if vendor else '?'}"
    if inv.vendor_invoice_no:
        narration += f" (bill {inv.vendor_invoice_no})"
    return post(
        db,
        entry_date=inv.invoice_date,
        narration=narration,
        lines=lines,
        actor=actor,
        source_type="purchase_invoice",
        source_id=inv.id,
    )


def post_opening_stock(
    db: Session, entry: OpeningStockEntry, actor: User | None
) -> JournalEntry | None:
    """Dr inventory / Cr opening balance equity for qty x unit cost."""
    value = sum(
        (
            ln.qty * ln.unit_cost
            for ln in db.scalars(
                select(OpeningStockLine).where(OpeningStockLine.entry_id == entry.id)
            )
        ),
        Decimal(0),
    ).quantize(_PAISE)
    if value == 0:
        return None  # zero-cost stock: no journal
    return post(
        db,
        entry_date=entry.entry_date,
        narration=f"Opening stock {entry.number}",
        lines=[LineIn("1200", debit=value), LineIn("3200", credit=value)],
        actor=actor,
        source_type="opening_stock",
        source_id=entry.id,
    )


def post_stock_adjustment(
    db: Session, adj: StockAdjustment, actor: User | None
) -> JournalEntry | None:
    """Netted per document: stock in worth more than stock out is
    Dr 1200 inventory / Cr 5200 adjustments; the other way round reverses the
    sides. Nothing is posted when the lines net to zero."""
    net = Decimal(0)
    for ln in db.scalars(
        select(StockAdjustmentLine).where(StockAdjustmentLine.adjustment_id == adj.id)
    ):
        v = ln.value or Decimal(0)
        net += v if ln.direction == "in" else -v
    net = net.quantize(_PAISE)
    if net == 0:
        return None
    gain = abs(net)
    inv, adjust = (
        (LineIn("1200", debit=gain), LineIn("5200", credit=gain))
        if net > 0
        else (LineIn("5200", debit=gain), LineIn("1200", credit=gain))
    )
    return post(
        db,
        entry_date=adj.adj_date,
        narration=f"Stock adjustment {adj.number}",
        lines=[inv, adjust],
        actor=actor,
        source_type="stock_adjustment",
        source_id=adj.id,
    )


def post_sales_invoice(
    db: Session,
    inv: SalesInvoice,
    actor: User | None,
    *,
    sale_entry: bool = True,
    cost_entry: bool = True,
) -> tuple[JournalEntry | None, JournalEntry | None]:
    """Sale entry (Dr receivable / Cr sales, output taxes, round-off) and cost
    entry (Dr COGS / Cr inventory), both dated the invoice date. Either is
    None when its value is zero (or when switched off: the backfill posts
    each source on its own)."""
    zero = Decimal(0)
    credits = [
        ("4000", inv.taxable_total or zero),
        ("2100", inv.cgst_total or zero),
        ("2101", inv.sgst_total or zero),
        ("2102", inv.igst_total or zero),
    ]
    grand = inv.grand_total or zero
    lines = [LineIn(code, credit=amt) for code, amt in credits]
    diff = grand - sum((amt for _, amt in credits), zero)
    if diff > 0:
        lines.append(LineIn("4900", credit=diff))
    elif diff < 0:
        lines.append(LineIn("4900", debit=-diff))
    lines.append(
        LineIn("1100", debit=grand, party_type="customer", party_id=inv.customer_id)
    )
    name = (inv.customer_snapshot or {}).get("name") or "?"
    sale = None
    if sale_entry and (grand != 0 or any(amt for _, amt in credits)):
        sale = post(
            db,
            entry_date=inv.invoice_date,
            narration=f"Sales invoice {inv.number} \u2014 {name}",
            lines=lines,
            actor=actor,
            source_type="sales_invoice",
            source_id=inv.id,
        )
    cost_value = sum(
        (
            ln.qty * (ln.unit_cost or zero)
            for ln in db.scalars(
                select(SalesInvoiceLine).where(SalesInvoiceLine.invoice_id == inv.id)
            )
        ),
        zero,
    ).quantize(_PAISE)
    cost = None
    if cost_entry and cost_value != 0:
        cost = post(
            db,
            entry_date=inv.invoice_date,
            narration=f"Cost of goods {inv.number}",
            lines=[LineIn("5000", debit=cost_value), LineIn("1200", credit=cost_value)],
            actor=actor,
            source_type="sales_invoice_cost",
            source_id=inv.id,
        )
    return sale, cost


def post_credit_note(
    db: Session, note: CreditNote, actor: User | None
) -> JournalEntry | None:
    """Sales return, dated the note date: Dr 4000 Sales (taxable), Dr
    2100 / 2101 / 2102 output GST, round-off to 4900 / Cr 2300 Customer
    Advances (the customer) for the total; goods back in stock Dr 1200 /
    Cr 5000 at the cost they left at. None when every amount is zero."""
    zero = Decimal(0)
    debits = [
        ("4000", note.taxable_total or zero),
        ("2100", note.cgst or zero),
        ("2101", note.sgst or zero),
        ("2102", note.igst or zero),
    ]
    total = note.total or zero
    lines = [LineIn(code, debit=amt) for code, amt in debits]
    diff = total - sum((amt for _, amt in debits), zero)
    if diff > 0:
        lines.append(LineIn("4900", debit=diff))
    elif diff < 0:
        lines.append(LineIn("4900", credit=-diff))
    lines.append(
        LineIn("2300", credit=total, party_type="customer", party_id=note.customer_id)
    )
    stock = sum(
        (
            v or zero
            for v in db.scalars(
                select(CreditNoteLine.stock_value).where(
                    CreditNoteLine.credit_note_id == note.id,
                    CreditNoteLine.back_in_stock.is_(True),
                )
            )
        ),
        zero,
    ).quantize(_PAISE)
    if stock:
        lines += [LineIn("1200", debit=stock), LineIn("5000", credit=stock)]
    if not stock and total == 0 and not any(amt for _, amt in debits):
        return None
    inv = db.get(SalesInvoice, note.invoice_id)
    narration = (
        f"Credit note {note.number} \u2014 {_customer_name(db, note.customer_id)}"
    )
    if inv is not None and inv.number:
        narration += f" (invoice {inv.number})"
    return post(
        db,
        entry_date=note.note_date,
        narration=narration,
        lines=lines,
        actor=actor,
        source_type="credit_note",
        source_id=note.id,
    )


def post_debit_note(
    db: Session, note: DebitNote, actor: User | None
) -> JournalEntry | None:
    """Purchase return, dated the note date: Dr 1400 Vendor Advances (the
    vendor) for the total / Cr 1200 inventory for the stock value that left,
    Cr 1300 / 1301 / 1302 input GST, Cr 1303 cess; the gap between the
    returned taxable value and that stock value to 5200, round-off to 4900.
    None when every amount is zero."""
    zero = Decimal(0)
    total = note.total or zero
    taxable = note.taxable_total or zero
    stock = sum(
        (
            v or zero
            for v in db.scalars(
                select(DebitNoteLine.stock_value).where(
                    DebitNoteLine.debit_note_id == note.id
                )
            )
        ),
        zero,
    ).quantize(_PAISE)
    credits = [
        ("1200", stock),
        ("1300", note.cgst or zero),
        ("1301", note.sgst or zero),
        ("1302", note.igst or zero),
        ("1303", note.cess or zero),
    ]
    lines = [LineIn("1400", debit=total, party_type="vendor", party_id=note.vendor_id)]
    lines += [LineIn(code, credit=amt) for code, amt in credits]
    gap = taxable - stock  # returned value above (below) its stock value
    if gap > 0:
        lines.append(LineIn("5200", credit=gap))
    elif gap < 0:
        lines.append(LineIn("5200", debit=-gap))
    diff = total - taxable - sum((amt for code, amt in credits if code != "1200"), zero)
    if diff > 0:
        lines.append(LineIn("4900", credit=diff))
    elif diff < 0:
        lines.append(LineIn("4900", debit=-diff))
    if total == 0 and not stock and not any(amt for _, amt in credits) and not gap:
        return None
    bill = db.get(PurchaseInvoice, note.bill_id)
    vendor = db.get(Vendor, note.vendor_id)
    narration = f"Debit note {note.number} \u2014 {vendor.name if vendor else '?'}"
    if bill is not None and bill.number:
        narration += f" (bill {bill.number})"
    return post(
        db,
        entry_date=note.note_date,
        narration=narration,
        lines=lines,
        actor=actor,
        source_type="debit_note",
        source_id=note.id,
    )


def _customer_name(db: Session, customer_id: uuid.UUID) -> str:
    c = db.get(Customer, customer_id)
    return customer_name(c) if c else "?"


def _money_entry(
    db: Session, p: CustomerPayment, actor: User | None, *, refund: bool
) -> JournalEntry:
    amt, cid = p.amount, p.customer_id
    if refund:  # Dr 2300 / Cr cash or bank
        lines = [
            LineIn("2300", debit=amt, party_type="customer", party_id=cid),
            LineIn(cash_account(p.mode), credit=amt),
        ]
    else:  # Dr cash or bank / Cr 2300
        lines = [
            LineIn(cash_account(p.mode), debit=amt),
            LineIn("2300", credit=amt, party_type="customer", party_id=cid),
        ]
    label = "Refund" if refund else "Receipt"
    return post(
        db,
        entry_date=p.payment_date,
        narration=f"{label} {p.number} \u2014 {_customer_name(db, cid)}",
        lines=lines,
        actor=actor,
        source_type="customer_refund" if refund else "customer_payment",
        source_id=p.id,
    )


def post_receipt(db: Session, p: CustomerPayment, actor: User | None) -> JournalEntry:
    """Dr cash / bank (by mode) / Cr 2300 Customer Advances, the full amount,
    dated the payment date."""
    return _money_entry(db, p, actor, refund=False)


def post_refund(db: Session, r: CustomerPayment, actor: User | None) -> JournalEntry:
    """Dr 2300 Customer Advances / Cr cash / bank (by the refund's mode),
    dated the refund's payment date."""
    return _money_entry(db, r, actor, refund=True)


_AR_TARGETS = ("invoice", "opening")


def _ar_label(db: Session, target: str | None, invoice_id: uuid.UUID | None) -> str:
    if target == "opening":
        return "opening balance"
    inv = db.get(SalesInvoice, invoice_id) if invoice_id else None
    return inv.number if inv else "?"


def post_move(
    db: Session,
    mv: PaymentAllocationMove,
    *,
    customer_id: uuid.UUID,
    entry_date: date,
    actor: User | None,
) -> JournalEntry | None:
    """Money landing on an invoice or the opening balance: Dr 2300 / Cr 1100;
    leaving one (to an order, credit or out of the payment): Dr 1100 /
    Cr 2300. Any move with no such end, or one such end to another, posts
    nothing (same account, or covered by the receipt / refund entry)."""
    to_inv, from_inv = mv.to_target in _AR_TARGETS, mv.from_target in _AR_TARGETS
    if to_inv == from_inv:
        return None
    pay = db.get(CustomerPayment, mv.payment_id)
    pay_no = pay.number if pay else "?"
    if to_inv:
        inv_no = _ar_label(db, mv.to_target, mv.to_invoice_id)
    else:
        inv_no = _ar_label(db, mv.from_target, mv.from_invoice_id)
    party = {"party_type": "customer", "party_id": customer_id}
    amt = mv.amount
    if to_inv:
        narration = f"Advance applied to {inv_no} ({pay_no})"
        lines = [
            LineIn("2300", debit=amt, **party),
            LineIn("1100", credit=amt, **party),
        ]
    else:
        narration = f"Advance returned from {inv_no} ({pay_no})"
        lines = [
            LineIn("1100", debit=amt, **party),
            LineIn("2300", credit=amt, **party),
        ]
    return post(
        db,
        entry_date=entry_date,
        narration=narration,
        lines=lines,
        actor=actor,
        source_type="payment_move",
        source_id=mv.id,
    )


def post_vendor_payment(
    db: Session, p: VendorPayment, actor: User | None
) -> JournalEntry:
    """Dr 1400 Vendor Advances (vendor) / Cr cash or bank (by mode), the full
    amount, dated the payment date."""
    assert p.mode is not None, "an opening advance posts through party_opening"
    vendor = db.get(Vendor, p.vendor_id)
    return post(
        db,
        entry_date=p.payment_date,
        narration=f"Payment {p.number} \u2014 {vendor.name if vendor else '?'}",
        lines=[
            LineIn("1400", debit=p.amount, party_type="vendor", party_id=p.vendor_id),
            LineIn(cash_account(p.mode), credit=p.amount),
        ],
        actor=actor,
        source_type="vendor_payment",
        source_id=p.id,
    )


GST_HEADS = (("cgst", "2100"), ("sgst", "2101"), ("igst", "2102"))


def post_gst_payment(db: Session, p: GstPayment, actor: User | None) -> JournalEntry:
    """Dr output CGST / SGST / IGST (each head above zero) / Cr cash (mode
    cash) or bank (other modes), dated the day paid. There is no output cess
    account, so cess is never posted (it is always 0)."""
    lines = [
        LineIn(code, debit=getattr(p, head))
        for head, code in GST_HEADS
        if getattr(p, head)
    ]
    lines.append(LineIn(cash_account(p.mode), credit=p.total))
    return post(
        db,
        entry_date=p.paid_on,
        narration=f"GST payment {p.number} \u2014 {p.for_month:%Y-%m}",
        lines=lines,
        actor=actor,
        source_type="gst_payment",
        source_id=p.id,
    )


_AP_TARGETS = ("bill", "opening")


def post_vendor_move(
    db: Session,
    mv: VendorPaymentMove,
    *,
    vendor_id: uuid.UUID,
    entry_date: date,
    actor: User | None,
) -> JournalEntry | None:
    """Money landing on a bill or the opening balance: Dr 2000 / Cr 1400;
    leaving one (to advance, or out of the payment): Dr 1400 / Cr 2000. A move
    with both or neither end on a bill / opening balance posts nothing (same
    accounts, or covered by the payment entry)."""
    to_ap = mv.to_target in _AP_TARGETS
    from_ap = mv.from_target in _AP_TARGETS
    if to_ap == from_ap:
        return None
    pay = db.get(VendorPayment, mv.payment_id)
    pay_no = pay.number if pay else "?"
    party = {"party_type": "vendor", "party_id": vendor_id}
    amt = mv.amount
    if to_ap:
        what = _ap_label(db, mv.to_target, mv.to_bill_id)
        narration = f"Advance applied to {what} ({pay_no})"
        lines = [
            LineIn("2000", debit=amt, **party),
            LineIn("1400", credit=amt, **party),
        ]
    else:
        what = _ap_label(db, mv.from_target, mv.from_bill_id)
        narration = f"Advance returned from {what} ({pay_no})"
        lines = [
            LineIn("1400", debit=amt, **party),
            LineIn("2000", credit=amt, **party),
        ]
    return post(
        db,
        entry_date=entry_date,
        narration=narration,
        lines=lines,
        actor=actor,
        source_type="vendor_payment_move",
        source_id=mv.id,
    )


def _ap_label(db: Session, target: str | None, bill_id: uuid.UUID | None) -> str:
    if target == "opening":
        return "opening balance"
    bill = db.get(PurchaseInvoice, bill_id) if bill_id else None
    return (bill.number if bill else None) or "bill"


# --- backfill -------------------------------------------------------------------


@dataclass
class BackfillReport:
    posted: dict[str, int] = field(default_factory=dict)
    reversed: dict[str, int] = field(default_factory=dict)
    skipped: int = 0
    total_debit: Decimal = Decimal(0)
    total_credit: Decimal = Decimal(0)


def _bump(counts: dict[str, int], key: str) -> None:
    counts[key] = counts.get(key, 0) + 1


def _reverse_if_open(
    db: Session,
    report: BackfillReport,
    source_type: str,
    source_id: uuid.UUID,
    *,
    actor: User,
    reason: str | None,
    on: date,
) -> None:
    orig = original_entry(db, source_type, source_id)
    if orig is None or orig.reversed_by_id is not None:
        return
    reverse_source(
        db,
        source_type,
        source_id,
        actor=actor,
        reason=reason or "Cancelled",
        entry_date=on,
    )
    _bump(report.reversed, source_type)


def _post_once(
    db: Session, report: BackfillReport, source_type: str, source_id, poster
) -> None:
    """Run `poster()` unless the source already has its original entry."""
    if original_entry(db, source_type, source_id) is not None or poster() is None:
        report.skipped += 1
    else:
        _bump(report.posted, source_type)


def _add_round2(db: Session, report: BackfillReport, user: User, add) -> None:
    """Events for vendor payments and their moves, opening balances and
    settlements. Sort keys never precede what an entry builds on: a move sorts
    no earlier than its payment, its bills and the opening balance; a
    settlement no earlier than its document; a settlement's undo comes before
    the cancel of its document on the same day."""
    # a replaced opening has several entries under one id: only the current
    # state is backfilled (one entry; none for a deleted one, whose row is gone)
    openings = db.scalars(
        select(PartyOpeningBalance).order_by(
            PartyOpeningBalance.created_at, PartyOpeningBalance.id
        )
    ).all()
    for o in openings:
        add(
            o.as_of,
            0,
            lambda o=o: _post_once(
                db,
                report,
                "party_opening",
                o.id,
                lambda: post_party_opening(db, o, user),
            ),
        )
    opening_as_of = {(o.party_type, o.party_id): o.as_of for o in openings}

    vpays = db.scalars(
        select(VendorPayment).order_by(VendorPayment.created_at, VendorPayment.id)
    ).all()
    vby = {p.id: p for p in vpays}
    for p in vpays:
        if p.kind in ("opening", "debit_note"):  # an advance holder: no cash moved
            continue
        add(
            p.payment_date,
            0,
            lambda p=p: _post_once(
                db,
                report,
                "vendor_payment",
                p.id,
                lambda: post_vendor_payment(db, p, user),
            ),
        )
        if p.status == "cancelled":
            on = to_ist_date(p.cancelled_at) if p.cancelled_at else p.payment_date
            add(
                max(on, p.payment_date),
                2,
                lambda p=p, on=on: _reverse_if_open(
                    db,
                    report,
                    "vendor_payment",
                    p.id,
                    actor=user,
                    reason=p.cancel_reason,
                    on=on,
                ),
            )

    def bill_date(bill_id: uuid.UUID | None) -> date | None:
        bill = db.get(PurchaseInvoice, bill_id) if bill_id else None
        return bill.invoice_date if bill else None

    for mv in db.scalars(select(VendorPaymentMove).order_by(VendorPaymentMove.seq)):
        pay = vby[mv.payment_id]
        ends = [bill_date(mv.to_bill_id), bill_date(mv.from_bill_id)]
        if mv.source == "auto_confirm" and any(ends):
            on = max(d for d in ends if d)
        elif mv.source == "manual" and mv.from_target is None:
            on = pay.payment_date  # applied while recording the payment
        else:
            on = to_ist_date(mv.created_at)
        floor = [pay.payment_date, *(d for d in ends if d)]
        if "opening" in (mv.to_target, mv.from_target):
            op = opening_as_of.get(("vendor", pay.vendor_id))
            if op:
                floor.append(op)
        add(
            max(on, *floor),
            1,
            lambda mv=mv, on=on, pay=pay: _post_once(
                db,
                report,
                "vendor_payment_move",
                mv.id,
                lambda: post_vendor_move(
                    db, mv, vendor_id=pay.vendor_id, entry_date=on, actor=user
                ),
            ),
        )

    for s in db.scalars(
        select(DocumentSettlement).order_by(
            DocumentSettlement.created_at, DocumentSettlement.id
        )
    ):
        if s.doc_type == "purchase_invoice":
            doc = db.get(PurchaseInvoice, s.doc_id)
            party = ("vendor", doc.vendor_id) if doc else None
        else:
            doc = db.get(SalesInvoice, s.doc_id)
            party = ("customer", doc.customer_id) if doc else None
        if doc is None or party is None:
            continue
        made = to_ist_date(s.created_at)
        base = max(made, doc.invoice_date) if doc.invoice_date else made
        add(
            base,
            1,
            lambda s=s, doc=doc, party=party, made=made: _post_once(
                db,
                report,
                "settlement",
                s.id,
                lambda: post_settlement(
                    db,
                    s,
                    party_type=party[0],
                    party_id=party[1],
                    number=doc.number or "?",
                    actor=user,
                    entry_date=made,
                ),
            ),
        )
        if s.status == "reversed":
            on = to_ist_date(s.reversed_at) if s.reversed_at else made
            # phase 1: before a same-day cancel of the document (phase 2)
            add(
                max(on, base),
                1,
                lambda s=s, on=on: _reverse_if_open(
                    db,
                    report,
                    "settlement",
                    s.id,
                    actor=user,
                    reason="Settlement undone",
                    on=on,
                ),
            )


def backfill(
    db: Session, actor: User | None, *, dry_run: bool = False
) -> BackfillReport:
    """Post journals for documents created before live posting existed.

    Events are ordered by date, then originals before moves before reversals
    (so a reversal never precedes its original and a move never precedes its
    receipt); within a date, by type then the document's insertion order. One
    commit per document; a dry run flushes everything and rolls back at the
    end. Sources that already have an original entry are skipped, so it is
    safe to run again, and it completes partly posted history per source."""
    user = actor or system_actor(db)
    report = BackfillReport()
    events: list[tuple[date, int, object]] = []

    def add(on: date, phase: int, fn) -> None:
        events.append((on, phase, fn))

    for pi in db.scalars(
        select(PurchaseInvoice)
        .where(
            PurchaseInvoice.status.in_(("confirmed", "cancelled")),
            PurchaseInvoice.invoice_date.is_not(None),
        )
        .order_by(PurchaseInvoice.created_at, PurchaseInvoice.id)
    ):
        add(
            pi.invoice_date,
            0,
            lambda pi=pi: _post_once(
                db,
                report,
                "purchase_invoice",
                pi.id,
                lambda: post_purchase_invoice(db, pi, user),
            ),
        )
        if pi.status == "cancelled":
            on = to_ist_date(pi.cancelled_at) if pi.cancelled_at else pi.invoice_date
            # sort key: max(cancel date, doc date); the entry is dated `on`
            add(
                max(on, pi.invoice_date),
                2,
                lambda pi=pi, on=on: _reverse_if_open(
                    db,
                    report,
                    "purchase_invoice",
                    pi.id,
                    actor=user,
                    reason=pi.cancel_reason,
                    on=on,
                ),
            )

    for os_ in db.scalars(
        select(OpeningStockEntry)
        .where(
            OpeningStockEntry.status.in_(("confirmed", "cancelled")),
            OpeningStockEntry.number.is_not(None),
        )
        .order_by(OpeningStockEntry.created_at, OpeningStockEntry.id)
    ):
        add(
            os_.entry_date,
            0,
            lambda os_=os_: _post_once(
                db,
                report,
                "opening_stock",
                os_.id,
                lambda: post_opening_stock(db, os_, user),
            ),
        )
        if os_.status == "cancelled":
            on = to_ist_date(os_.cancelled_at) if os_.cancelled_at else os_.entry_date
            add(
                max(on, os_.entry_date),
                2,
                lambda os_=os_, on=on: _reverse_if_open(
                    db,
                    report,
                    "opening_stock",
                    os_.id,
                    actor=user,
                    reason=os_.cancel_reason,
                    on=on,
                ),
            )

    for sa in db.scalars(
        select(StockAdjustment)
        .where(
            StockAdjustment.status.in_(("confirmed", "cancelled")),
            StockAdjustment.number.is_not(None),
        )
        .order_by(StockAdjustment.created_at, StockAdjustment.id)
    ):
        add(
            sa.adj_date,
            0,
            lambda sa=sa: _post_once(
                db,
                report,
                "stock_adjustment",
                sa.id,
                lambda: post_stock_adjustment(db, sa, user),
            ),
        )
        if sa.status == "cancelled":
            on = to_ist_date(sa.cancelled_at) if sa.cancelled_at else sa.adj_date
            add(
                max(on, sa.adj_date),
                2,
                lambda sa=sa, on=on: _reverse_if_open(
                    db,
                    report,
                    "stock_adjustment",
                    sa.id,
                    actor=user,
                    reason=sa.cancel_reason,
                    on=on,
                ),
            )

    for gp in db.scalars(
        select(GstPayment).order_by(GstPayment.created_at, GstPayment.id)
    ):
        add(
            gp.paid_on,
            0,
            lambda gp=gp: _post_once(
                db,
                report,
                "gst_payment",
                gp.id,
                lambda: post_gst_payment(db, gp, user),
            ),
        )
        if gp.status == "cancelled":
            on = to_ist_date(gp.cancelled_at) if gp.cancelled_at else gp.paid_on
            add(
                max(on, gp.paid_on),
                2,
                lambda gp=gp, on=on: _reverse_if_open(
                    db,
                    report,
                    "gst_payment",
                    gp.id,
                    actor=user,
                    reason=gp.cancel_reason,
                    on=on,
                ),
            )

    def post_invoice(inv: SalesInvoice) -> None:
        # the sale and cost entries are independent sources
        need_sale = original_entry(db, "sales_invoice", inv.id) is None
        need_cost = original_entry(db, "sales_invoice_cost", inv.id) is None
        report.skipped += (not need_sale) + (not need_cost)
        if not (need_sale or need_cost):
            return
        sale, cost = post_sales_invoice(
            db, inv, user, sale_entry=need_sale, cost_entry=need_cost
        )
        for need, entry, src in (
            (need_sale, sale, "sales_invoice"),
            (need_cost, cost, "sales_invoice_cost"),
        ):
            if need and entry is None:
                report.skipped += 1
            elif need:
                _bump(report.posted, src)

    def reverse_invoice(inv: SalesInvoice, on: date) -> None:
        for src in ("sales_invoice", "sales_invoice_cost"):
            _reverse_if_open(
                db, report, src, inv.id, actor=user, reason=inv.cancel_reason, on=on
            )

    for inv in db.scalars(
        select(SalesInvoice)
        .where(
            SalesInvoice.status.in_(("issued", "cancelled")),
            SalesInvoice.invoice_date.is_not(None),
        )
        .order_by(SalesInvoice.created_at, SalesInvoice.id)
    ):
        add(inv.invoice_date, 0, lambda inv=inv: post_invoice(inv))
        if inv.status == "cancelled":
            on = to_ist_date(inv.cancelled_at) if inv.cancelled_at else inv.invoice_date
            add(
                max(on, inv.invoice_date),
                2,
                lambda inv=inv, on=on: reverse_invoice(inv, on),
            )

    for cn in db.scalars(
        select(CreditNote)
        .where(
            CreditNote.status.in_(("confirmed", "cancelled")),
            CreditNote.number.is_not(None),
        )
        .order_by(CreditNote.created_at, CreditNote.id)
    ):
        add(
            cn.note_date,
            0,
            lambda cn=cn: _post_once(
                db,
                report,
                "credit_note",
                cn.id,
                lambda: post_credit_note(db, cn, user),
            ),
        )
        if cn.status == "cancelled":
            on = to_ist_date(cn.cancelled_at) if cn.cancelled_at else cn.note_date
            add(
                max(on, cn.note_date),
                2,
                lambda cn=cn, on=on: _reverse_if_open(
                    db,
                    report,
                    "credit_note",
                    cn.id,
                    actor=user,
                    reason=cn.cancel_reason,
                    on=on,
                ),
            )

    for dn in db.scalars(
        select(DebitNote)
        .where(
            DebitNote.status.in_(("confirmed", "cancelled")),
            DebitNote.number.is_not(None),
        )
        .order_by(DebitNote.created_at, DebitNote.id)
    ):
        add(
            dn.note_date,
            0,
            lambda dn=dn: _post_once(
                db,
                report,
                "debit_note",
                dn.id,
                lambda: post_debit_note(db, dn, user),
            ),
        )
        if dn.status == "cancelled":
            on = to_ist_date(dn.cancelled_at) if dn.cancelled_at else dn.note_date
            add(
                max(on, dn.note_date),
                2,
                lambda dn=dn, on=on: _reverse_if_open(
                    db,
                    report,
                    "debit_note",
                    dn.id,
                    actor=user,
                    reason=dn.cancel_reason,
                    on=on,
                ),
            )

    payments = db.scalars(
        select(CustomerPayment).order_by(CustomerPayment.created_at, CustomerPayment.id)
    ).all()
    for p in payments:
        if p.kind in ("opening", "credit_note"):  # a credit holder: no cash moved
            continue
        refund = p.kind == "refund"
        src = "customer_refund" if refund else "customer_payment"
        poster = post_refund if refund else post_receipt
        add(
            p.payment_date,
            0,
            lambda p=p, src=src, poster=poster: _post_once(
                db, report, src, p.id, lambda: poster(db, p, user)
            ),
        )
        if p.status == "cancelled":
            on = to_ist_date(p.cancelled_at) if p.cancelled_at else p.payment_date
            add(
                max(on, p.payment_date),
                2,
                lambda p=p, src=src, on=on: _reverse_if_open(
                    db,
                    report,
                    src,
                    p.id,
                    actor=user,
                    reason=p.cancel_reason,
                    on=on,
                ),
            )

    by_id = {p.id: p for p in payments}

    def move_date(mv: PaymentAllocationMove) -> date:
        if mv.source == "auto_issue":
            inv = db.get(SalesInvoice, mv.to_invoice_id or mv.from_invoice_id)
            if inv is not None and inv.invoice_date is not None:
                return inv.invoice_date
        elif mv.source == "manual" and mv.from_target is None:
            return by_id[mv.payment_id].payment_date
        return to_ist_date(mv.created_at)

    for mv in db.scalars(
        select(PaymentAllocationMove).order_by(PaymentAllocationMove.seq)
    ):
        on = move_date(mv)
        add(
            on,
            1,
            lambda mv=mv, on=on: _post_once(
                db,
                report,
                "payment_move",
                mv.id,
                lambda: post_move(
                    db,
                    mv,
                    customer_id=by_id[mv.payment_id].customer_id,
                    entry_date=on,
                    actor=user,
                ),
            ),
        )

    _add_round2(db, report, user, add)

    # a reversal sorts at max(cancel date, doc date) but is dated the cancel date
    events.sort(key=lambda e: (e[0], e[1]))  # stable: insertion order inside
    for _, _, fn in events:
        try:
            fn()
            db.flush()
        except Exception:
            db.rollback()
            raise
        if not dry_run:
            db.commit()

    dr, cr = db.execute(
        select(func.sum(JournalLine.debit), func.sum(JournalLine.credit))
    ).one()
    report.total_debit = Decimal(dr or 0)
    report.total_credit = Decimal(cr or 0)
    if dry_run:
        db.rollback()
    return report


def post_settlement(
    db: Session,
    s: DocumentSettlement,
    *,
    party_type: str,
    party_id: uuid.UUID,
    number: str,
    actor: User | None,
    entry_date: date | None = None,
) -> JournalEntry:
    """Settled for less, dated `entry_date` (default IST today). Vendor bill:
    Dr 2000 Accounts Payable (vendor) / Cr 4200 Discount Received. Customer
    invoice: Dr 5300 Discount Allowed / Cr 1100 Receivable (customer)."""
    party = {"party_type": party_type, "party_id": party_id}
    amt = s.amount
    if s.doc_type == "purchase_invoice":
        lines = [LineIn("2000", debit=amt, **party), LineIn("4200", credit=amt)]
    else:
        lines = [LineIn("5300", debit=amt), LineIn("1100", credit=amt, **party)]
    return post(
        db,
        entry_date=entry_date or today_ist(),
        narration=f"Settled for less \u2014 {number}",
        lines=lines,
        actor=actor,
        source_type="settlement",
        source_id=s.id,
    )


def post_party_opening(db: Session, o: PartyOpeningBalance, actor: User | None):
    """The opening balance's entry, dated `as_of`. Vendor we_owe: Dr 3200
    Opening Balance Equity / Cr 2000 (vendor); advance: Dr 1400 (vendor) /
    Cr 3200. Customer they_owe: Dr 1100 (customer) / Cr 3200; credit: Dr
    3200 / Cr 2300 (customer)."""
    party = {"party_type": o.party_type, "party_id": o.party_id}
    amt = o.amount
    if o.party_type == "vendor":
        v = db.get(Vendor, o.party_id)
        name = v.name if v else "?"
        if o.direction == "we_owe":
            lines = [LineIn("3200", debit=amt), LineIn("2000", credit=amt, **party)]
        else:
            lines = [LineIn("1400", debit=amt, **party), LineIn("3200", credit=amt)]
    else:
        name = _customer_name(db, o.party_id)
        if o.direction == "they_owe":
            lines = [LineIn("1100", debit=amt, **party), LineIn("3200", credit=amt)]
        else:
            lines = [LineIn("3200", debit=amt), LineIn("2300", credit=amt, **party)]
    return post(
        db,
        entry_date=o.as_of,
        narration=f"Opening balance \u2014 {name}",
        lines=lines,
        actor=actor,
        source_type="party_opening",
        source_id=o.id,
    )
