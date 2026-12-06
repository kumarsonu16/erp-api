"""Payment receipt / refund voucher PDF: Jinja2 HTML -> WeasyPrint, sharing the
sales styles and company header."""

import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

from jinja2 import ChoiceLoader, Environment, FileSystemLoader
from markupsafe import Markup
from sqlalchemy.orm import Session

from app.company.service import get_profile
from app.customers.models import Customer
from app.payments import service as svc
from app.payments.allocations import PaymentError
from app.payments.models import CustomerPayment
from app.sales import pdf as base
from app.sales.quotations import customer_name
from app.sales.words import amount_in_words

MODE_LABELS = {
    "cash": "Cash",
    "upi": "UPI",
    "bank_transfer": "Bank transfer",
    "cheque": "Cheque",
}

_env = Environment(
    loader=ChoiceLoader(
        [
            FileSystemLoader(Path(__file__).parent / "templates"),
            FileSystemLoader(base._TEMPLATES),
        ]
    ),
    autoescape=True,
)
_env.filters["inr"] = base.format_inr


def filename(p: CustomerPayment) -> str:
    return base.filename(p.number)


def _label(target: str, order: str | None, invoice: str | None) -> str:
    if target == "order":
        return f"Advance on {order}"
    if target == "invoice":
        return invoice or "Invoice"
    return "Credit"


def _applied_before_cancel(view: dict[str, Any]) -> list[dict[str, Any]]:
    """Replay the moves except the ones that took the money out at cancel:
    where the money sat just before the cancel. Refund draws (credit -> out)
    and refund-cancel returns (in -> credit) replay too; a receipt can only
    be cancelled once no active refund drew from it, so they net to zero by
    the cancel."""
    held: dict[tuple, dict[str, Any]] = {}

    def bump(target, oid, iid, order, invoice, amount):
        if target is None:
            return
        row = held.setdefault(
            (target, oid, iid),
            {
                "label": _label(target, order, invoice),
                "amount": Decimal(0),
                "sort": svc.applied_sort_key(target, invoice or order),
            },
        )
        row["amount"] += amount

    for m in view["moves"]:
        if m["source"] == "payment_cancel":
            continue
        bump(
            m["from_target"],
            m["from_order_id"],
            m["from_invoice_id"],
            m["from_order_number"],
            m["from_invoice_number"],
            -m["amount"],
        )
        bump(
            m["to_target"],
            m["to_order_id"],
            m["to_invoice_id"],
            m["to_order_number"],
            m["to_invoice_number"],
            m["amount"],
        )
    kept = [r for r in held.values() if r["amount"] > 0]
    kept.sort(key=lambda r: r["sort"])
    return [{"label": r["label"], "amount": r["amount"]} for r in kept]


def payment_html(db: Session, p: CustomerPayment) -> str:
    view = svc.payment_view(db, p)
    profile = get_profile(db)
    cust = db.get(Customer, p.customer_id)
    is_refund = p.kind == "refund"
    cancelled = p.status == "cancelled"
    rows: list[dict[str, Any]]
    if is_refund:
        rows = [
            {"label": link["number"], "amount": link["amount"]}
            for link in view["refund_links"]
        ]
    elif cancelled:
        rows = _applied_before_cancel(view)
    else:
        rows = [
            {
                "label": _label(a["target"], a["order_number"], a["invoice_number"]),
                "amount": a["amount"],
            }
            for a in view["allocations"]  # already invoices, orders, credit
        ]
        # money paid back out by active refunds: applied + refunded = amount
        rows += [
            {"label": f"Refunded ({link['number']})", "amount": link["amount"]}
            for link in view["refund_links"]
            if link["status"] == "active"
        ]
    if is_refund:
        applied_title = "Paid out of receipts"
    elif cancelled:
        applied_title = "Applied before cancel"
    else:
        applied_title = "Applied to"
    ctx: dict[str, Any] = {
        "company": base._company(profile, base._logo_uri(db, profile)),
        "customer": {
            "name": customer_name(cust) if cust else "",
            "gstin": cust.gstin if cust else None,
            "billing": base._address_lines(cust.billing_address if cust else None),
        },
        "p": p,
        "title": "Refund Voucher" if is_refund else "Payment Receipt",
        "is_refund": is_refund,
        "number": p.number,
        "date": base.fmt_date(p.payment_date),
        "cheque_date": base.fmt_date(p.cheque_date),
        "mode": MODE_LABELS.get(p.mode, p.mode),
        "words": amount_in_words(p.amount),
        "banner": "CANCELLED" if cancelled else None,
        "applied_title": applied_title,
        "rows": rows,
    }
    css = Markup((base._TEMPLATES / "styles.css").read_text())
    return _env.get_template("payment_receipt.html").render(css=css, **ctx)


def render_payment_pdf(db: Session, p: CustomerPayment) -> bytes:
    html = payment_html(db, p)
    return base._html_cls()(string=html, base_url=None).write_pdf()


def get_of_kind(db: Session, payment_id: uuid.UUID, kind: str) -> CustomerPayment:
    """404 (PaymentError) for a missing id or the other kind's id."""
    p = svc.get_payment(db, payment_id)
    if p.kind != kind:
        raise PaymentError("Payment not found", 404)
    return p
