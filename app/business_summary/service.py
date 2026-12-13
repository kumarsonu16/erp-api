"""Business figures computed from the double-entry journals."""

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.accounting.labels import source_labels
from app.accounting.models import Account, JournalEntry, JournalLine
from app.ledgers import service as ledgers

ZERO = Decimal("0.00")
CENT = Decimal("0.01")
OUTPUT_GST = ("2100", "2101", "2102")
INPUT_GST = ("1300", "1301", "1302", "1303")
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
}


def _q(v: Decimal | None) -> Decimal:
    return (v or ZERO).quantize(CENT)


def fy_start(today: date) -> date:
    return date(today.year if today.month >= 4 else today.year - 1, 4, 1)


def _month_keys(start: date, today: date) -> list[str]:
    out, y, m = [], start.year, start.month
    while (y, m) <= (today.year, today.month):
        out.append(f"{y}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _gst_months(db: Session, today: date) -> list[dict[str, Any]]:
    start = fy_start(today)
    net = JournalLine.credit - JournalLine.debit  # output: +, input: -
    output = Account.code.in_(OUTPUT_GST)
    month = func.to_char(JournalEntry.entry_date, "YYYY-MM")
    rows = db.execute(
        select(
            month,
            func.coalesce(func.sum(case((output, net), else_=0)), 0),
            func.coalesce(func.sum(case((output, 0), else_=-net)), 0),
        )
        .select_from(JournalLine)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .join(Account, Account.id == JournalLine.account_id)
        .where(
            Account.code.in_(OUTPUT_GST + INPUT_GST),
            JournalEntry.entry_date >= start,
            JournalEntry.entry_date <= today,
        )
        .group_by(month)
    ).all()
    by_month = {m: (c, p) for m, c, p in rows}
    # Credit carried in from before this FY (input exceeded output)
    before = db.scalar(
        select(func.coalesce(func.sum(net), 0))
        .select_from(JournalLine)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .join(Account, Account.id == JournalLine.account_id)
        .where(
            Account.code.in_(OUTPUT_GST + INPUT_GST),
            JournalEntry.entry_date < start,
        )
    )
    # output (credit - debit) minus input (debit - credit) = sum of credit - debit
    credit_in = max(ZERO, -_q(before))
    out = []
    for key in _month_keys(start, today):
        collected, paid = (_q(x) for x in by_month.get(key, (ZERO, ZERO)))
        available = collected - paid - credit_in
        credit_in = max(ZERO, -available)
        out.append(
            {
                "month": key,
                "collected": collected,
                "paid": paid,
                "to_pay": max(ZERO, available),
                "credit_carried": credit_in,
            }
        )
    return out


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


def _label(e: JournalEntry, labels: dict) -> str:
    number = labels.get((e.source_type, e.source_id)) if e.source_id else None
    prefix = _PREFIX.get(e.source_type or "")
    if number and prefix:
        return f"{prefix} {number}"
    return e.narration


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
            Account.code,
        )
        .limit(RECENT_LIMIT)
    ).all()
    labels = source_labels(db, [e for e, *_ in rows])
    return [
        {
            "date": e.entry_date,
            "label": _label(e, labels),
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
