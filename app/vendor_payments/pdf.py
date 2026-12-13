"""Payment Voucher PDF for a vendor payment: Jinja2 HTML -> WeasyPrint,
sharing the sales styles and company header."""

import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

from jinja2 import ChoiceLoader, Environment, FileSystemLoader
from markupsafe import Markup
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.company.service import get_profile
from app.payments.pdf import MODE_LABELS
from app.purchases.models import PurchaseInvoice
from app.sales import pdf as base
from app.sales.words import amount_in_words
from app.vendor_payments import service as svc
from app.vendor_payments.models import VendorPayment
from app.vendors.models import Vendor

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


def filename(p: VendorPayment) -> str:
    return base.filename(p.number)


def _bill_labels(db: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Bill number, plus the vendor's own bill no. when it has one."""
    if not ids:
        return {}
    rows = db.execute(
        select(
            PurchaseInvoice.id,
            PurchaseInvoice.number,
            PurchaseInvoice.vendor_invoice_no,
        ).where(PurchaseInvoice.id.in_(ids))
    ).all()
    return {i: (f"{n} (vendor bill {v})" if v else (n or "Bill")) for i, n, v in rows}


def _label(target: str, bill_id: uuid.UUID | None, labels: dict) -> str:
    if target == "bill":
        return labels.get(bill_id, "Bill")
    if target == "opening":
        return "Opening balance"
    return "Advance"


def _applied_before_cancel(
    view: dict[str, Any], labels: dict[uuid.UUID, str]
) -> list[dict[str, Any]]:
    """Replay the moves except the ones that took the money out at cancel:
    where the money sat just before the cancel."""
    held: dict[tuple, dict[str, Any]] = {}

    def bump(target, bid, number, amount):
        if target is None:
            return
        row = held.setdefault(
            (target, bid),
            {
                "label": _label(target, bid, labels),
                "amount": Decimal(0),
                "sort": svc.applied_sort_key(target, number),
            },
        )
        row["amount"] += amount

    for m in view["moves"]:
        if m["source"] == "payment_cancel":
            continue
        bump(m["from_target"], m["from_bill_id"], m["from_bill_number"], -m["amount"])
        bump(m["to_target"], m["to_bill_id"], m["to_bill_number"], m["amount"])
    kept = [r for r in held.values() if r["amount"] > 0]
    kept.sort(key=lambda r: r["sort"])
    return [{"label": r["label"], "amount": r["amount"]} for r in kept]


def _bank_lines(v: Vendor | None) -> list[str]:
    if v is None:
        return []
    pairs = (
        ("Account name", v.bank_account_name),
        ("Bank", v.bank_name),
        ("Account no.", v.bank_account_number),
        ("IFSC", v.bank_ifsc),
        ("UPI", v.bank_upi),
    )
    return [f"{k}: {x}" for k, x in pairs if x]


def voucher_html(db: Session, p: VendorPayment) -> str:
    view = svc.payment_view(db, p)
    profile = get_profile(db)
    vendor = db.get(Vendor, p.vendor_id)
    cancelled = p.status == "cancelled"
    bids = {
        x for m in view["moves"] for x in (m["from_bill_id"], m["to_bill_id"]) if x
    } | {
        a["purchase_invoice_id"]
        for a in view["allocations"]
        if a["purchase_invoice_id"]
    }
    labels = _bill_labels(db, bids)
    if cancelled:
        rows = _applied_before_cancel(view, labels)
    else:
        rows = [
            {
                "label": _label(a["target"], a["purchase_invoice_id"], labels),
                "amount": a["amount"],
            }
            for a in view["allocations"]
        ]
    ctx: dict[str, Any] = {
        "company": base._company(profile, base._logo_uri(db, profile)),
        "vendor": {
            "name": vendor.name if vendor else "",
            "gstin": vendor.gstin if vendor else None,
            "address": [
                ln.strip() for ln in (vendor.address or "").splitlines() if ln.strip()
            ]
            if vendor
            else [],
            "bank": _bank_lines(vendor),
        },
        "p": p,
        "title": "Payment Voucher",
        "number": p.number,
        "date": base.fmt_date(p.payment_date),
        "cheque_date": base.fmt_date(p.cheque_date),
        "mode": MODE_LABELS.get(p.mode or "", p.mode),
        "words": amount_in_words(p.amount),
        "banner": "CANCELLED" if cancelled else None,
        "applied_title": "Applied before cancel" if cancelled else "Applied to",
        "rows": rows,
    }
    css = Markup((base._TEMPLATES / "styles.css").read_text())
    return _env.get_template("vendor_payment_voucher.html").render(css=css, **ctx)


def render_voucher_pdf(db: Session, p: VendorPayment) -> bytes:
    return base._html_cls()(string=voucher_html(db, p), base_url=None).write_pdf()
