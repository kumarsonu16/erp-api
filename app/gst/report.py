"""GST month-walk and report, from the journals.

Output GST (21xx) is collected on sales, input GST (13xx) is paid on
purchases, and payments to the government (source `gst_payment`) are attributed
to the month they settle (`for_month`), not the day they were paid. Everything
else falls in the month of its entry date.

    available = collected - paid on purchases - credit in - paid to government
    to_pay = max(0, available), credit carried = max(0, -available)
"""

import csv
import io
import uuid
from calendar import monthrange
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select, text
from sqlalchemy.orm import Session

from app.accounting.labels import source_labels
from app.accounting.models import Account, JournalEntry, JournalLine
from app.credit_notes.models import CreditNote
from app.debit_notes.models import DebitNote
from app.gst.models import GstPayment
from app.invoices.models import SalesInvoice, SalesInvoiceLine
from app.purchases.models import PurchaseInvoice
from app.vendors.models import Vendor

ZERO = Decimal("0.00")
CENT = Decimal("0.01")
PAYMENT = "gst_payment"
# head -> (output account, input account); there is no output cess account
HEADS: dict[str, tuple[str | None, str]] = {
    "cgst": ("2100", "1300"),
    "sgst": ("2101", "1301"),
    "igst": ("2102", "1302"),
    "cess": (None, "1303"),
}
OUTPUT = {o: h for h, (o, _) in HEADS.items() if o}
INPUT = {i: h for h, (_, i) in HEADS.items()}
KINDS = {
    "sales_invoice": ("Invoice", "Sales"),
    "credit_note": ("Credit note", "Sales"),
    "purchase_invoice": ("Bill", "Purchases"),
    "debit_note": ("Debit note", "Purchases"),
    "gst_payment": ("GST payment", "Payments"),
}


def _q(v: Decimal | None) -> Decimal:
    return (v or ZERO).quantize(CENT)


def fy_start(today: date) -> date:
    return date(today.year if today.month >= 4 else today.year - 1, 4, 1)


def month_key(d: date) -> str:
    return f"{d.year}-{d.month:02d}"


def month_keys(first: date, last: date) -> list[str]:
    out, y, m = [], first.year, first.month
    while (y, m) <= (last.year, last.month):
        out.append(f"{y}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _month_expr():
    """YYYY-MM a journal line counts in (a GST payment: its for_month)."""
    return func.to_char(
        case(
            (JournalEntry.source_type == PAYMENT, GstPayment.for_month),
            else_=JournalEntry.entry_date,
        ),
        "YYYY-MM",
    )


def _joined(stmt):
    return (
        stmt.select_from(JournalLine)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .join(Account, Account.id == JournalLine.account_id)
        .outerjoin(
            GstPayment,
            (JournalEntry.source_type == PAYMENT)
            & (GstPayment.id == JournalEntry.source_id),
        )
    )


def _counted(today: date):
    return (JournalEntry.source_type == PAYMENT) | (JournalEntry.entry_date <= today)


def walk(db: Session, first: date, last: date, today: date) -> list[dict[str, Any]]:
    """Month rows from `first` to `last` (month starts). Credit brought in is
    whatever input credit all earlier months left over. Entries dated after
    `today` are ignored (GST payments excepted: they count by for_month)."""
    keys = month_keys(first, last)
    if not keys:
        return []
    month = _month_expr()
    net = JournalLine.credit - JournalLine.debit
    rows = db.execute(
        _joined(
            select(
                month,
                Account.code,
                JournalEntry.source_type == PAYMENT,
                func.coalesce(func.sum(net), 0),
            )
        )
        .where(
            Account.code.in_(list(OUTPUT) + list(INPUT)),
            month <= keys[-1],
            _counted(today),
        )
        .group_by(text("1, 2, 3"))
    ).all()
    heads: dict[str, dict[str, list[Decimal]]] = {}
    before = ZERO
    for m, code, is_pay, v in rows:
        v = _q(v)
        before += v
        if m < keys[0]:
            continue
        # [collected, paid on purchases, paid to government] per head
        cell = heads.setdefault(m, {}).setdefault(
            OUTPUT.get(code) or INPUT[code], [ZERO, ZERO, ZERO]
        )
        if code in OUTPUT and is_pay:
            cell[2] -= v
        elif code in OUTPUT:
            cell[0] += v
        else:
            cell[1] -= v
    # before = everything up to the last month; take away the walked months
    for m in keys:
        for c, p, g in heads.get(m, {}).values():
            before -= c - p - g
    credit_in = max(ZERO, -before)
    out = []
    for key in keys:
        hs = {h: tuple(heads.get(key, {}).get(h, [ZERO, ZERO, ZERO])) for h in HEADS}
        collected = sum((c for c, _, _ in hs.values()), ZERO)
        paid = sum((p for _, p, _ in hs.values()), ZERO)
        govt = sum((g for _, _, g in hs.values()), ZERO)
        start_in = credit_in
        available = collected - paid - credit_in - govt
        credit_in = max(ZERO, -available)
        out.append(
            {
                "month": key,
                "collected": collected,
                "paid": paid,
                "paid_to_govt": govt,
                "credit_in": start_in,
                "available": available,
                "to_pay": max(ZERO, available),
                "credit_carried": credit_in,
                "heads": hs,
            }
        )
    return out


# ---- the report ----------------------------------------------------------


class ReportError(Exception):
    pass


def period_bounds(period: str, month: date) -> tuple[date, date, str]:
    """(first month start, last month start, label) for the period."""
    if period == "month":
        return month, month, month.strftime("%B %Y")
    if period == "quarter":
        # Apr-Jun, Jul-Sep, Oct-Dec, Jan-Mar are calendar quarters
        first = date(month.year, month.month - (month.month - 1) % 3, 1)
        n = ((first.month - 4) % 12) // 3 + 1
        end = first.month + 2
        last = date(first.year, end, 1)
        return first, last, f"Q{n} FY {_fy_label(fy_start(first))}"
    if period == "fy":
        first = fy_start(month)
        return first, date(first.year + 1, 3, 1), f"FY {_fy_label(first)}"
    raise ReportError("period must be month, quarter or fy")


def _fy_label(first: date) -> str:
    return f"{first.year}-{(first.year + 1) % 100:02d}"


def _end(d: date) -> date:
    return date(d.year, d.month, monthrange(d.year, d.month)[1])


def _sign(e: JournalEntry) -> int:
    base = -1 if e.source_type in ("credit_note", "debit_note") else 1
    return -base if e.reverses_id else base


def _parties(
    db: Session, entries: list[JournalEntry]
) -> dict[tuple[str, uuid.UUID], tuple[str | None, str | None, Decimal]]:
    """(source_type, id) -> (party, gstin, taxable); one query per kind."""
    ids: dict[str, set[uuid.UUID]] = {}
    for e in entries:
        if e.source_id:
            ids.setdefault(e.source_type or "", set()).add(e.source_id)
    out: dict[tuple[str, uuid.UUID], tuple[str | None, str | None, Decimal]] = {}
    if sids := ids.get("sales_invoice"):
        tax = dict(
            db.execute(
                select(
                    SalesInvoiceLine.invoice_id,
                    func.sum(SalesInvoiceLine.taxable_value),
                )
                .where(SalesInvoiceLine.invoice_id.in_(sids))
                .group_by(SalesInvoiceLine.invoice_id)
            ).all()
        )
        for i, snap in db.execute(
            select(SalesInvoice.id, SalesInvoice.customer_snapshot).where(
                SalesInvoice.id.in_(sids)
            )
        ):
            snap = snap or {}
            out[("sales_invoice", i)] = (
                snap.get("name"),
                snap.get("gstin"),
                _q(tax.get(i)),
            )
    if sids := ids.get("credit_note"):
        for i, snap, t in db.execute(
            select(
                CreditNote.id, SalesInvoice.customer_snapshot, CreditNote.taxable_total
            )
            .join(SalesInvoice, SalesInvoice.id == CreditNote.invoice_id)
            .where(CreditNote.id.in_(sids))
        ):
            snap = snap or {}
            out[("credit_note", i)] = (snap.get("name"), snap.get("gstin"), _q(t))
    if sids := ids.get("purchase_invoice"):
        for i, name, gstin, t in db.execute(
            select(
                PurchaseInvoice.id, Vendor.name, Vendor.gstin, PurchaseInvoice.taxable
            )
            .outerjoin(Vendor, Vendor.id == PurchaseInvoice.vendor_id)
            .where(PurchaseInvoice.id.in_(sids))
        ):
            out[("purchase_invoice", i)] = (name, gstin, _q(t))
    if sids := ids.get("debit_note"):
        for i, name, gstin, t in db.execute(
            select(DebitNote.id, Vendor.name, Vendor.gstin, DebitNote.taxable_total)
            .join(Vendor, Vendor.id == DebitNote.vendor_id)
            .where(DebitNote.id.in_(sids))
        ):
            out[("debit_note", i)] = (name, gstin, _q(t))
    return out


def _documents(
    db: Session, first: date, last: date, today: date
) -> list[dict[str, Any]]:
    keys = month_keys(first, last)
    month = _month_expr()
    codes = list(OUTPUT) + list(INPUT)
    rows = db.execute(
        _joined(
            select(JournalEntry, Account.code, JournalLine.debit, JournalLine.credit)
        )
        .where(
            Account.code.in_(codes),
            month >= keys[0],
            month <= keys[-1],
            _counted(today),
        )
        .order_by(JournalEntry.entry_date, JournalEntry.number)
    ).all()
    entries: dict[uuid.UUID, JournalEntry] = {}
    heads: dict[uuid.UUID, dict[str, Decimal]] = {}
    for e, code, debit, credit in rows:
        entries[e.id] = e
        h = heads.setdefault(e.id, dict.fromkeys(HEADS, ZERO))
        if code in OUTPUT:
            h[OUTPUT[code]] += (
                credit - debit if e.source_type != PAYMENT else debit - credit
            )
        else:
            h[INPUT[code]] += debit - credit
    ordered = list(entries.values())
    labels = source_labels(db, ordered)
    parties = _parties(db, ordered)
    docs = []
    for e in ordered:
        kind, group = KINDS.get(e.source_type or "", ("Other", "Other"))
        party, gstin, taxable = (
            parties.get((e.source_type or "", e.source_id), (None, None, ZERO))
            if e.source_id
            else (None, None, ZERO)
        )
        h = {k: _q(v) for k, v in heads[e.id].items()}
        docs.append(
            {
                "date": e.entry_date,
                "kind": kind,
                "label": (
                    labels.get((e.source_type, e.source_id)) if e.source_id else None
                )
                or e.narration,
                "source_type": e.source_type,
                "source_id": str(e.source_id) if e.source_id else None,
                "party": party,
                "gstin": gstin,
                "taxable": taxable * _sign(e) if e.source_type != PAYMENT else ZERO,
                **h,
                "total": sum(h.values(), ZERO),
                "group": group,
            }
        )
    return docs


def build_report(db: Session, period: str, month: date, today: date) -> dict[str, Any]:
    first, last, label = period_bounds(period, month)
    last = min(last, today.replace(day=1))
    months: list[dict[str, Any]] = []
    if first <= last:
        # walk the whole FY so the carry into `first` is the same one the
        # Business summary shows, then keep the period's months
        fy = fy_start(first)
        months = [
            m for m in walk(db, fy, last, today) if m["month"] >= month_key(first)
        ]
    heads = []
    for h in HEADS:
        c = sum((m["heads"][h][0] for m in months), ZERO)
        p = sum((m["heads"][h][1] for m in months), ZERO)
        g = sum((m["heads"][h][2] for m in months), ZERO)
        heads.append({"head": h, "collected": c, "paid": p, "paid_to_govt": g})
    credit_in = months[0]["credit_in"] if months else ZERO
    to_pay = sum((m["to_pay"] for m in months), ZERO)
    carried = months[-1]["credit_carried"] if months else ZERO
    available = to_pay - carried
    return {
        "period": {
            "from_": first,
            "to": _end(last) if months else _end(first),
            "label": label,
        },
        "heads": heads,
        "credit_in": credit_in,
        "available": available,
        "to_pay": to_pay,
        "credit_carried": carried,
        "months": [{k: v for k, v in m.items() if k != "heads"} for m in months],
        "documents": _documents(db, first, last, today) if months else [],
    }


CSV_HEAD = [
    "Date", "Type", "Number", "Party", "GSTIN", "Taxable",
    "CGST", "SGST", "IGST", "Cess", "Total", "Group",
]  # fmt: skip


def _safe(v: str) -> str:
    """Stop spreadsheets reading a text cell as a formula (CSV injection)."""
    return (
        "'" + v
        if v.lstrip()[:1] in ("=", "+", "-", "@") or v[:1] in ("\t", "\r")
        else v
    )


def report_csv(rep: dict[str, Any]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_HEAD)
    for d in rep["documents"]:
        w.writerow(
            [
                d["date"].isoformat(),
                d["kind"],
                _safe(d["label"] or ""),
                _safe(d["party"] or ""),
                _safe(d["gstin"] or ""),
                d["taxable"], d["cgst"], d["sgst"], d["igst"], d["cess"],
                d["total"],
                d["group"],
            ]
        )  # fmt: skip
    return buf.getvalue()
