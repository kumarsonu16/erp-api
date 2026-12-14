"""Cash in/out: journal lines on Cash in Hand and Bank, with a running balance."""

import csv
import io
import uuid
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.accounting.labels import source_labels
from app.accounting.models import Account, JournalEntry, JournalLine
from app.business_summary.service import entry_label
from app.customers.models import Customer
from app.payments.service import customer_name_sql
from app.vendors.models import Vendor

ZERO = Decimal("0.00")
CENT = Decimal("0.01")
CODES = {"cash": ("1000",), "bank": ("1010",), "both": ("1000", "1010")}
ROW_CAP = 5000

KINDS = [
    ("receipts", "Receipts from customers"),
    ("refunds", "Refunds to customers"),
    ("supplier_payments", "Payments to suppliers"),
    ("gst_paid", "GST paid"),
    ("other", "Other"),
]
_KIND_OF = {
    "customer_payment": "receipts",
    "customer_refund": "refunds",
    "vendor_payment": "supplier_payments",
    "gst_payment": "gst_paid",
}
HEAD = [
    "Date", "Description", "Party", "Account", "Money in", "Money out", "Running balance",
]  # fmt: skip


def _q(v: Decimal | None) -> Decimal:
    return (v or ZERO).quantize(CENT)


def _party_names(db: Session, entry_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """entry id -> name of the customer / vendor on any of its lines."""
    if not entry_ids:
        return {}
    lines = db.execute(
        select(JournalLine.entry_id, JournalLine.party_type, JournalLine.party_id)
        .where(JournalLine.entry_id.in_(entry_ids), JournalLine.party_id.is_not(None))
        .order_by(JournalLine.line_no)
    ).all()
    ids = {t: {pid for _, pt, pid in lines if pt == t} for t in ("customer", "vendor")}
    names: dict[tuple[str, uuid.UUID], str] = {}
    if ids["customer"]:
        rows = db.execute(
            select(Customer.id, customer_name_sql()).where(
                Customer.id.in_(ids["customer"])
            )
        )
        names.update({("customer", i): n for i, n in rows})
    if ids["vendor"]:
        rows = db.execute(
            select(Vendor.id, Vendor.name).where(Vendor.id.in_(ids["vendor"]))
        )
        names.update({("vendor", i): n for i, n in rows})
    out: dict[uuid.UUID, str] = {}
    for eid, pt, pid in lines:
        if eid not in out and (pt, pid) in names:
            out[eid] = names[(pt, pid)]
    return out


def build_report(
    db: Session, date_from: date, date_to: date, account: str
) -> dict[str, Any]:
    codes = CODES[account]
    base = (
        select(JournalLine)
        .join(Account, Account.id == JournalLine.account_id)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(Account.code.in_(codes))
    )
    opening = _q(
        db.scalar(
            base.with_only_columns(
                func.sum(JournalLine.debit - JournalLine.credit)
            ).where(JournalEntry.entry_date < date_from)
        )
    )
    in_period = (
        JournalEntry.entry_date >= date_from,
        JournalEntry.entry_date <= date_to,
    )
    sums = db.execute(
        base.with_only_columns(
            JournalEntry.source_type,
            func.sum(JournalLine.debit),
            func.sum(JournalLine.credit),
        )
        .where(*in_period)
        .group_by(JournalEntry.source_type)
    ).all()
    kinds = defaultdict(lambda: [ZERO, ZERO])
    for st, dr, cr in sums:
        k = kinds[_KIND_OF.get(st or "", "other")]
        k[0] += _q(dr)
        k[1] += _q(cr)
    by_kind = [
        {"kind": k, "label": lab, "money_in": kinds[k][0], "money_out": kinds[k][1]}
        for k, lab in KINDS
    ]
    money_in = sum((k["money_in"] for k in by_kind), ZERO)
    money_out = sum((k["money_out"] for k in by_kind), ZERO)

    found = db.execute(
        select(JournalEntry, Account.code, JournalLine.debit, JournalLine.credit)
        .select_from(JournalLine)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .join(Account, Account.id == JournalLine.account_id)
        .where(Account.code.in_(codes), *in_period)
        .order_by(JournalEntry.entry_date, JournalEntry.number, JournalLine.line_no)
        .limit(ROW_CAP + 1)
    ).all()
    truncated = len(found) > ROW_CAP
    found = found[:ROW_CAP]
    entries = [e for e, *_ in found]
    labels = source_labels(db, entries)
    parties = _party_names(db, list({e.id for e in entries}))
    rows, balance = [], opening
    for e, code, debit, credit in found:
        balance += _q(debit) - _q(credit)
        rows.append(
            {
                "date": e.entry_date,
                "label": entry_label(e, labels),
                "source_type": e.source_type,
                "source_id": e.source_id,
                "party": parties.get(e.id),
                "account": "cash" if code == "1000" else "bank",
                "money_in": _q(debit),
                "money_out": _q(credit),
                "balance": balance,
            }
        )
    return {
        "from_": date_from,
        "to": date_to,
        "account": account,
        "opening": opening,
        "money_in": money_in,
        "money_out": money_out,
        "closing": opening + money_in - money_out,
        "by_kind": by_kind,
        "rows": rows,
        "truncated": truncated,
    }


def _safe(v: str) -> str:
    """Stop spreadsheets reading a text cell as a formula (CSV injection)."""
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def report_csv(rep: dict[str, Any]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(HEAD)
    for r in rep["rows"]:
        w.writerow(
            [
                r["date"].isoformat(),
                _safe(r["label"]),
                _safe(r["party"] or ""),
                r["account"],
                r["money_in"],
                r["money_out"],
                r["balance"],
            ]
        )
    return buf.getvalue()
