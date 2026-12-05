"""GST tax invoice PDF: Jinja2 HTML -> WeasyPrint, sharing the sales styles."""

from pathlib import Path
from typing import Any, Literal

from jinja2 import ChoiceLoader, Environment, FileSystemLoader
from markupsafe import Markup
from sqlalchemy.orm import Session

from app.company.service import get_profile
from app.invoices import service as svc
from app.invoices.models import SalesInvoice
from app.sales import pdf as base
from app.sales.models import SalesOrder
from app.sales.words import amount_in_words

Copy = Literal["original", "duplicate", "triplicate"]
COPY_LABELS: dict[str, str] = {
    "original": "Original for Recipient",
    "duplicate": "Duplicate for Transporter",
    "triplicate": "Triplicate for Supplier",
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
_env.filters["qty"] = base.fmt_qty


def filename(inv: SalesInvoice) -> str:
    return base.filename(inv.number) if inv.number else "INV-DRAFT.pdf"


def invoice_banner(status: str) -> str | None:
    return status.upper() if status in ("draft", "cancelled") else None


def _bank(profile: Any) -> dict[str, str | None] | None:
    fields = {
        "account_name": profile.bank_account_name,
        "bank": profile.bank_name,
        "account_number": profile.bank_account_number,
        "ifsc": profile.bank_ifsc,
        "branch": profile.bank_branch,
        "upi": profile.upi_id,
    }
    return fields if any(fields.values()) else None


def render_invoice_pdf(
    db: Session, inv: SalesInvoice, copy: Copy = "original"
) -> bytes:
    profile = get_profile(db)
    lines = svc.get_lines(db, inv.id)
    serials = svc._serials_by_line(db, [ln.id for ln in lines])
    rows = [
        {"ln": ln, "serials": [u.serial for u in serials.get(ln.id, [])]}
        for ln in lines
    ]
    order = db.get(SalesOrder, inv.sales_order_id)
    snap = inv.customer_snapshot or {}
    ship = base._address_lines(inv.ship_to)
    bill = base._address_lines(snap.get("billing_address"))
    ctx: dict[str, Any] = {
        "company": base._company(profile, base._logo_uri(db, profile)),
        "customer": {
            "name": snap.get("name"),
            "gstin": snap.get("gstin"),
            "billing": bill,
        },
        "ship_to": ship,
        "place_of_supply": base._pos(inv.place_of_supply),
        "rows": rows,
        "intra": inv.seller_state_code == inv.place_of_supply,
        "summary": base._tax_summary(lines, True),
        "inv": inv,
        "number": inv.number or "DRAFT",
        "date": base.fmt_date(inv.invoice_date),
        "order_number": order.number if order else None,
        "copy_label": COPY_LABELS[copy],
        "banner": invoice_banner(inv.status),
        "words": amount_in_words(inv.grand_total),
        "bank": _bank(profile),
        "irn_ack_date": base.fmt_date(inv.irn_ack_date),
        "eway_bill_date": base.fmt_date(inv.eway_bill_date),
        "terms": inv.terms,
    }
    css = Markup((base._TEMPLATES / "styles.css").read_text())
    html = _env.get_template("tax_invoice.html").render(css=css, **ctx)
    return base._html_cls()(string=html, base_url=None).write_pdf()
