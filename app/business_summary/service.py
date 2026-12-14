"""Business figures computed from the double-entry journals."""

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.accounting.labels import source_labels
from app.accounting.models import Account, JournalEntry, JournalLine
from app.gst import report as gst_report
from app.ledgers import service as ledgers

ZERO = Decimal("0.00")
CENT = Decimal("0.01")
CASH, BANK = "1000", "1010"
RECENT_LIMIT = 20

_PREFIX = {
    "customer_payment": "Receipt",
    "customer_refund": "Refund",
    "vendor_payment": "Payment",
    "sales_invoice": "Invoice",
    "purchase_invoice": "Bill",
    "payment_move": "Advance applied",
    "vendor_payment_move": "Advance applied",
    "credit_note": "Credit note",
    "debit_note": "Debit note",
    "gst_payment": "GST payment",
}


def _q(v: Decimal | None) -> Decimal:
    return (v or ZERO).quantize(CENT)


def _gst_months(db: Session, today: date) -> list[dict[str, Any]]:
    keep = ("month", "collected", "paid", "paid_to_govt", "to_pay", "credit_carried")
    return [
        {k: m[k] for k in keep}
        for m in gst_report.walk(
            db, gst_report.fy_start(today), today.replace(day=1), today
        )
    ]


def _cash(db: Session, today: date) -> dict[str, Decimal]:
    rows = db.execute(
        select(Account.code, func.sum(JournalLine.debit - JournalLine.credit))
        .join(Account, Account.id == JournalLine.account_id)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(Account.code.in_((CASH, BANK)), JournalEntry.entry_date <= today)
        .group_by(Account.code)
    ).all()
    by = {c: _q(v) for c, v in rows}
    return {"cash": by.get(CASH, ZERO), "bank": by.get(BANK, ZERO)}


def entry_label(e: JournalEntry, labels: dict) -> str:
    number = labels.get((e.source_type, e.source_id)) if e.source_id else None
    prefix = _PREFIX.get(e.source_type or "")
    text = f"{prefix} {number}" if number and prefix else e.narration
    return f"Cancelled: {text}" if e.reverses_id else text


def _recent_cash(db: Session, today: date) -> list[dict[str, Any]]:
    rows = db.execute(
        select(JournalEntry, Account.code, JournalLine.debit, JournalLine.credit)
        .select_from(JournalLine)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .join(Account, Account.id == JournalLine.account_id)
        .where(Account.code.in_((CASH, BANK)), JournalEntry.entry_date <= today)
        .order_by(
            JournalEntry.entry_date.desc(),
            JournalEntry.number.desc(),
            JournalLine.line_no.desc(),
        )
        .limit(RECENT_LIMIT)
    ).all()
    labels = source_labels(db, [e for e, *_ in rows])
    return [
        {
            "date": e.entry_date,
            "label": entry_label(e, labels),
            "source_type": e.source_type,
            "source_id": str(e.source_id) if e.source_id else None,
            "account": "cash" if code == CASH else "bank",
            "money_in": _q(debit),
            "money_out": _q(credit),
        }
        for e, code, debit, credit in rows
    ]


def business_summary(db: Session, today: date) -> dict[str, Any]:
    figures = {}
    for key, kind in (("receivables", "customer"), ("payables", "vendor")):
        t = ledgers.summary(db, kind, limit=1)["totals"]
        figures[key] = {"due": _q(t["due"]), "overdue": _q(t["overdue"])}
    months = _gst_months(db, today)
    return {
        "as_of": today,
        **figures,
        "gst": months[-1],
        "cash": _cash(db, today),
        "gst_months": months,
        "recent_cash": _recent_cash(db, today),
    }
