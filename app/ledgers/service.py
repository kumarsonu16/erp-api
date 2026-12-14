"""Statements built from journal lines (read-only).

A party's balance is Σ of its lines on 2000 + 1400 (vendor) or 1100 + 2300
(customer): positive = you owe the vendor / the customer owes you. Each
journal entry is one row, with the net of its party lines as the amount.
Move entries (`payment_move`, `vendor_payment_move`) net to zero across the
two accounts and are hidden; one that somehow doesn't net to zero is shown,
so the running balance always ends on the closing balance (Σ all party
lines up to `to`). A replaced opening balance shows its original entry, its
reversal ("Opening balance changed") and the new entry, one row each.

Current figures reuse the payment allocation modules; the payables /
receivables summaries run the same formulas in bulk (one query set for all
parties)."""

import uuid
from collections import defaultdict
from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.accounting.models import Account, JournalEntry, JournalLine
from app.common.time import today_ist
from app.credit_notes.models import CreditNote
from app.customers.models import Customer
from app.debit_notes.models import DebitNote
from app.invoices.models import SalesInvoice
from app.openings.models import PartyOpeningBalance
from app.payments import allocations as palloc
from app.payments.allocations import ZERO, PaymentError
from app.payments.models import CustomerPayment, PaymentAllocation
from app.purchases.models import PurchaseInvoice
from app.sales import pdf as base
from app.sales.quotations import customer_name
from app.settlements.models import DocumentSettlement
from app.vendor_payments import allocations as valloc
from app.vendor_payments.models import VendorPayment, VendorPaymentAllocation
from app.vendors.models import Vendor

HIDDEN_SOURCES = ("payment_move", "vendor_payment_move")
ACCOUNTS = {"vendor": ("2000", "1400"), "customer": ("1100", "2300")}
# source type -> (row wording, wording of its reversal)
WORDING: dict[str, dict[str, tuple[str, str]]] = {
    "vendor": {
        "purchase_invoice": ("Bill", "Bill cancelled"),
        "vendor_payment": ("Payment", "Payment cancelled"),
        "debit_note": ("Debit note", "Debit note cancelled"),
        "settlement": ("Settled for less", "Settlement undone"),
        "party_opening": ("Opening balance", "Opening balance changed"),
    },
    "customer": {
        "sales_invoice": ("Invoice", "Invoice cancelled"),
        "customer_payment": ("Receipt", "Receipt cancelled"),
        "customer_refund": ("Refund", "Refund cancelled"),
        "credit_note": ("Credit note", "Credit note cancelled"),
        "settlement": ("Settled for less", "Settlement undone"),
        "party_opening": ("Opening balance", "Opening balance changed"),
    },
}
DOC_KIND = {
    "purchase_invoice": "purchase_invoice",
    "sales_invoice": "sales_invoice",
    "vendor_payment": "vendor_payment",
    "customer_payment": "customer_payment",
    "customer_refund": "customer_payment",
    "credit_note": "credit_note",
    "debit_note": "debit_note",
}


def fy_start(d: date) -> date:
    return date(d.year if d.month >= 4 else d.year - 1, 4, 1)


# --- party ------------------------------------------------------------------------


def party_info(db: Session, party_type: str, party_id: uuid.UUID) -> dict[str, Any]:
    if party_type == "vendor":
        v = db.get(Vendor, party_id)
        if v is None:
            raise PaymentError("Vendor not found", 404)
        city = " ".join(x for x in (v.city, v.pin) if x)
        lines = [x for x in (v.address, city, v.state) if x]
        return {
            "id": v.id,
            "kind": "vendor",
            "name": v.name,
            "gstin": v.gstin,
            "address": lines,
        }
    c = db.get(Customer, party_id)
    if c is None:
        raise PaymentError("Customer not found", 404)
    return {
        "id": c.id,
        "kind": "customer",
        "name": customer_name(c),
        "gstin": c.gstin,
        "address": base._address_lines(c.billing_address),
    }


# --- documents --------------------------------------------------------------------


def _doc_lookup(
    db: Session, entries: Iterable[Any]
) -> dict[tuple[str, uuid.UUID], tuple[str | None, uuid.UUID | None, str | None]]:
    """(source type, source id) -> (number, document id, document kind) with
    one query per document table (settlements resolve to their bill /
    invoice)."""
    ids: dict[str, set[uuid.UUID]] = defaultdict(set)
    for e in entries:
        if e.source_type and e.source_id:
            ids[e.source_type].add(e.source_id)
    out: dict[
        tuple[str, uuid.UUID], tuple[str | None, uuid.UUID | None, str | None]
    ] = {}
    settled: dict[uuid.UUID, tuple[str, uuid.UUID]] = {}
    if ids["settlement"]:
        for sid, dtype, did in db.execute(
            select(
                DocumentSettlement.id,
                DocumentSettlement.doc_type,
                DocumentSettlement.doc_id,
            ).where(DocumentSettlement.id.in_(ids["settlement"]))
        ):
            settled[sid] = (dtype, did)
            ids[dtype].add(did)
    tables = {
        "purchase_invoice": (PurchaseInvoice, "purchase_invoice"),
        "sales_invoice": (SalesInvoice, "sales_invoice"),
        "vendor_payment": (VendorPayment, "vendor_payment"),
        "customer_payment": (CustomerPayment, "customer_payment"),
        "customer_refund": (CustomerPayment, "customer_payment"),
        "credit_note": (CreditNote, "credit_note"),
        "debit_note": (DebitNote, "debit_note"),
    }
    numbers: dict[tuple[str, uuid.UUID], str | None] = {}
    for src, (model, kind) in tables.items():
        want = ids.get(src)
        if not want:
            continue
        for did, number in db.execute(
            select(model.id, model.number).where(model.id.in_(want))
        ):
            numbers[(src, did)] = number
            out[(src, did)] = (number, did, kind)
    for sid, (dtype, did) in settled.items():
        out[("settlement", sid)] = (
            numbers.get((dtype, did)),
            did,
            DOC_KIND[dtype],
        )
    return out


# --- ledger -----------------------------------------------------------------------


def _net(party_type: str):
    return (
        func.sum(JournalLine.credit - JournalLine.debit)
        if party_type == "vendor"
        else func.sum(JournalLine.debit - JournalLine.credit)
    )


def _party_lines(party_type: str, party_id: uuid.UUID):
    return (
        Account.code.in_(ACCOUNTS[party_type]),
        JournalLine.party_type == party_type,
        JournalLine.party_id == party_id,
    )


def _opening_sum(
    db: Session, party_type: str, party_id: uuid.UUID, before: date
) -> Decimal:
    total = db.scalar(
        select(_net(party_type))
        .select_from(JournalLine)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .join(Account, Account.id == JournalLine.account_id)
        .where(*_party_lines(party_type, party_id), JournalEntry.entry_date < before)
    )
    return Decimal(total or 0).quantize(ZERO)


def _overdue_customer(db: Session, customer_id: uuid.UUID, today: date) -> Decimal:
    return sum(
        (
            d["due"]
            for d in _doc_dues(db, "customer", customer_id)
            if d["due_date"] and d["due_date"] < today
        ),
        ZERO,
    )


def current_figures(
    db: Session, party_type: str, party_id: uuid.UUID, today: date
) -> dict[str, Decimal]:
    if party_type == "vendor":
        return {
            "due": valloc.vendor_due(db, party_id),
            "overdue": valloc.vendor_overdue(db, party_id, today),
            "advance": valloc.vendor_advance(db, party_id),
        }
    return {
        "due": palloc.customer_outstanding(db, party_id),
        "overdue": _overdue_customer(db, party_id, today),
        "advance": palloc.customer_advance(db, party_id)
        + palloc.customer_credit(db, party_id),
    }


def ledger(
    db: Session,
    party_type: str,
    party_id: uuid.UUID,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, Any]:
    today = today_ist()
    date_to = date_to or today
    date_from = date_from or fy_start(today)
    if date_from > date_to:
        raise PaymentError("'from' is after 'to'", 422)
    party = party_info(db, party_type, party_id)
    opening = _opening_sum(db, party_type, party_id, date_from)

    E = JournalEntry
    entries = db.execute(
        select(
            E.id,
            E.entry_date,
            E.number,
            E.source_type,
            E.source_id,
            E.reverses_id,
            E.narration,
            _net(party_type).label("net"),
        )
        .select_from(JournalLine)
        .join(E, E.id == JournalLine.entry_id)
        .join(Account, Account.id == JournalLine.account_id)
        .where(
            *_party_lines(party_type, party_id),
            E.entry_date >= date_from,
            E.entry_date <= date_to,
        )
        .group_by(E.id)
        .order_by(E.entry_date, E.posted_at, E.number)
    ).all()
    docs = _doc_lookup(db, entries)
    wording = WORDING[party_type]

    rows: list[dict[str, Any]] = []
    balance = opening
    total_net = ZERO
    for e in entries:
        net = Decimal(e.net).quantize(ZERO)
        total_net += net
        if net == 0:  # hidden moves, and anything with no effect
            continue
        balance += net
        label = wording.get(e.source_type, (e.source_type or "Entry",) * 2)
        number, doc_id, kind = docs.get(
            (e.source_type, e.source_id), (None, None, None)
        )
        if e.source_type == "party_opening":
            number = doc_id = None
        rows.append(
            {
                "date": e.entry_date,
                "doc_type": label[1] if e.reverses_id else label[0],
                "doc_kind": kind,
                "doc_number": number,
                "doc_id": doc_id,
                "narration": e.narration,
                "increase": net if net > 0 else ZERO,
                "decrease": -net if net < 0 else ZERO,
                "balance": balance,
            }
        )
    closing = (opening + total_net).quantize(ZERO)
    if balance != closing:  # a shown/hidden mismatch would be a posting bug
        raise RuntimeError("ledger rows do not add up to the closing balance")
    return {
        "party": party,
        "period": {"from": date_from, "to": date_to},
        "opening_balance": opening,
        "rows": rows,
        "closing_balance": closing,
        "current": current_figures(db, party_type, party_id, today),
        "open_documents": open_documents(db, party_type, party_id, today),
    }


# --- open documents / bulk dues ---------------------------------------------------


def _doc_dues(
    db: Session, party_type: str, party_id: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    """Confirmed bills / issued invoices with something due (one query), for
    one party or all."""
    if party_type == "vendor":
        A = VendorPaymentAllocation
        paid = (
            select(A.purchase_invoice_id.label("did"), func.sum(A.amount).label("p"))
            .where(A.target == "bill")
            .group_by(A.purchase_invoice_id)
            .subquery()
        )
        settled = (
            select(
                DocumentSettlement.doc_id.label("did"),
                func.sum(DocumentSettlement.amount).label("s"),
            )
            .where(
                DocumentSettlement.doc_type == "purchase_invoice",
                DocumentSettlement.status == "active",
            )
            .group_by(DocumentSettlement.doc_id)
            .subquery()
        )
        M, owner, status, kind = (
            PurchaseInvoice,
            PurchaseInvoice.vendor_id,
            "confirmed",
            "purchase_invoice",
        )
    else:
        P = PaymentAllocation
        paid = (
            select(P.sales_invoice_id.label("did"), func.sum(P.amount).label("p"))
            .where(P.target == "invoice")
            .group_by(P.sales_invoice_id)
            .subquery()
        )
        settled = palloc.settled_by_invoice()
        settled = select(
            settled.c.iid.label("did"), settled.c.settled.label("s")
        ).subquery()
        M, owner, status, kind = (
            SalesInvoice,
            SalesInvoice.customer_id,
            "issued",
            "sales_invoice",
        )
    due = M.grand_total - func.coalesce(paid.c.p, 0) - func.coalesce(settled.c.s, 0)
    q = (
        select(M.id, M.number, M.invoice_date, M.due_date, owner, due)
        .select_from(M)
        .outerjoin(paid, paid.c.did == M.id)
        .outerjoin(settled, settled.c.did == M.id)
        .where(M.status == status, due > 0)
        .order_by(M.invoice_date, M.number)
    )
    if party_id is not None:
        q = q.where(owner == party_id)
    return [
        {
            "id": i,
            "kind": kind,
            "number": number,
            "date": d,
            "due_date": dd,
            "party_id": pid,
            "due": Decimal(amount).quantize(ZERO),
        }
        for i, number, d, dd, pid, amount in db.execute(q)
    ]


def _opening_dues(
    db: Session, party_type: str, party_id: uuid.UUID | None = None
) -> dict[uuid.UUID, tuple[date, Decimal]]:
    """party id -> (as_of, still due) for openings that are owed (we_owe /
    they_owe) and not fully paid."""
    owed = "we_owe" if party_type == "vendor" else "they_owe"
    if party_type == "vendor":
        A, P, who = VendorPaymentAllocation, VendorPayment, VendorPayment.vendor_id
    else:
        A, P, who = PaymentAllocation, CustomerPayment, CustomerPayment.customer_id
    applied_q = (
        select(who, func.sum(A.amount))
        .join(P, P.id == A.payment_id)
        .where(A.target == "opening")
        .group_by(who)
    )
    O = PartyOpeningBalance
    q = select(O.party_id, O.as_of, O.amount).where(
        O.party_type == party_type, O.direction == owed
    )
    if party_id is not None:
        q = q.where(O.party_id == party_id)
        applied_q = applied_q.where(who == party_id)
    applied = {pid: Decimal(a) for pid, a in db.execute(applied_q)}
    out = {}
    for pid, as_of, amount in db.execute(q):
        left = (amount - applied.get(pid, 0)).quantize(ZERO)
        if left > 0:
            out[pid] = (as_of, left)
    return out


def open_documents(
    db: Session, party_type: str, party_id: uuid.UUID, today: date
) -> list[dict[str, Any]]:
    out = [
        {
            "id": None,
            "kind": None,
            "number": "Opening balance",
            "date": as_of,
            "due_date": None,
            "due": left,
            "overdue": False,
        }
        for as_of, left in _opening_dues(db, party_type, party_id).values()
    ]
    out += [
        {
            **{k: d[k] for k in ("id", "kind", "number", "date", "due_date", "due")},
            "overdue": d["due_date"] is not None and d["due_date"] < today,
        }
        for d in _doc_dues(db, party_type, party_id)
    ]
    return out


# --- payables / receivables -------------------------------------------------------


def _advances(db: Session, party_type: str) -> dict[uuid.UUID, Decimal]:
    if party_type == "vendor":
        A, P, who = VendorPaymentAllocation, VendorPayment, VendorPayment.vendor_id
        cond = A.target == "advance"
    else:
        A, P, who = PaymentAllocation, CustomerPayment, CustomerPayment.customer_id
        cond = A.target.in_(("order", "credit"))
    return {
        pid: Decimal(a).quantize(ZERO)
        for pid, a in db.execute(
            select(who, func.sum(A.amount))
            .join(P, P.id == A.payment_id)
            .where(cond)
            .group_by(who)
        )
    }


def summary(
    db: Session,
    party_type: str,
    *,
    only: str | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Per-party due / overdue / advance / oldest unpaid date. Default: every
    party with a due or an advance; `only` = due | overdue narrows to those
    with a due / overdue. Sorted by due (largest first), then name. Totals
    cover every matching party."""
    today = today_ist()
    figs: dict[uuid.UUID, dict[str, Any]] = defaultdict(
        lambda: {"due": ZERO, "overdue": ZERO, "advance": ZERO, "oldest": None}
    )

    def touch(pid, due=ZERO, overdue=ZERO, oldest=None):
        f = figs[pid]
        f["due"] += due
        f["overdue"] += overdue
        if oldest is not None and (f["oldest"] is None or oldest < f["oldest"]):
            f["oldest"] = oldest

    for d in _doc_dues(db, party_type):
        late = d["due_date"] is not None and d["due_date"] < today
        touch(d["party_id"], d["due"], d["due"] if late else ZERO, d["date"])
    for pid, (as_of, left) in _opening_dues(db, party_type).items():
        touch(pid, left, ZERO, as_of)
    for pid, adv in _advances(db, party_type).items():
        figs[pid]["advance"] += adv

    names: dict[uuid.UUID, str] = {}
    if figs:
        if party_type == "vendor":
            names = dict(
                db.execute(
                    select(Vendor.id, Vendor.name).where(Vendor.id.in_(list(figs)))
                ).all()
            )
        else:
            names = {
                c.id: customer_name(c)
                for c in db.scalars(select(Customer).where(Customer.id.in_(list(figs))))
            }
    needle = (q or "").strip().lower()
    items = []
    for pid, f in figs.items():
        if f["due"] <= 0 and f["advance"] <= 0:
            continue
        if only == "due" and f["due"] <= 0:
            continue
        if only == "overdue" and f["overdue"] <= 0:
            continue
        name = names.get(pid, "?")
        if needle and needle not in name.lower():
            continue
        items.append(
            {
                "party_id": pid,
                "name": name,
                "due": f["due"],
                "overdue": f["overdue"],
                "advance": f["advance"],
                "oldest_unpaid_date": f["oldest"],
            }
        )
    items.sort(key=lambda i: (-i["due"], i["name"].lower()))
    totals = {
        k: sum((i[k] for i in items), ZERO) for k in ("due", "overdue", "advance")
    }
    return {
        "items": items[offset : offset + limit],
        "total": len(items),
        "limit": limit,
        "offset": offset,
        "totals": totals,
    }
