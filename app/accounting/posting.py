"""Thin layer over the journal engine used by business services to post
source-linked entries. Runs in the caller's transaction."""

import logging
import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounting.models import JournalEntry
from app.accounting.service import LineIn, post_journal, reverse_journal
from app.auth.models import User
from app.customers.models import Customer
from app.invoices.models import SalesInvoice, SalesInvoiceLine
from app.opening_stock.models import OpeningStockEntry, OpeningStockLine
from app.payments.models import CustomerPayment, PaymentAllocationMove
from app.purchases.models import PurchaseInvoice, PurchaseInvoiceLine
from app.sales.quotations import customer_name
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
    diff = inv.grand_total - sum((amt for _, amt in debits), zero)
    if inv.grand_total == 0 and diff == 0 and not any(amt for _, amt in debits):
        return None  # fully zero bill: nothing to post
    if diff > 0:
        lines.append(LineIn("4900", debit=diff))
    elif diff < 0:
        lines.append(LineIn("4900", credit=-diff))
    lines.append(
        LineIn(
            "2000", credit=inv.grand_total, party_type="vendor", party_id=inv.vendor_id
        )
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


def post_sales_invoice(
    db: Session, inv: SalesInvoice, actor: User | None
) -> tuple[JournalEntry | None, JournalEntry | None]:
    """Sale entry (Dr receivable / Cr sales, output taxes, round-off) and cost
    entry (Dr COGS / Cr inventory), both dated the invoice date. Either is
    None when its value is zero."""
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
    if grand != 0 or any(amt for _, amt in credits):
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
    if cost_value != 0:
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


def post_move(
    db: Session,
    mv: PaymentAllocationMove,
    *,
    customer_id: uuid.UUID,
    entry_date: date,
    actor: User | None,
) -> JournalEntry | None:
    """Money landing on an invoice: Dr 2300 / Cr 1100; leaving one (to an
    order, credit or out of the payment): Dr 1100 / Cr 2300. Any move with
    no invoice end, or invoice to invoice, posts nothing (same account, or
    covered by the receipt / refund entry)."""
    to_inv, from_inv = mv.to_target == "invoice", mv.from_target == "invoice"
    if to_inv == from_inv:
        return None
    iid = mv.to_invoice_id if to_inv else mv.from_invoice_id
    inv = db.get(SalesInvoice, iid)
    pay = db.get(CustomerPayment, mv.payment_id)
    inv_no = inv.number if inv else "?"
    pay_no = pay.number if pay else "?"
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
