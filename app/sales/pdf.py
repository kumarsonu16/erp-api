"""Quotation and sales order PDFs: Jinja2 HTML -> WeasyPrint.

`base.html` / `styles.css` are document-neutral so other sales documents
(e.g. the GST tax invoice) can extend them.
"""

import base64
import logging
import os
import sys
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.company.models import CompanyProfile
from app.company.service import get_profile
from app.customers.gst import STATES
from app.files.models import StoredFile
from app.files.storage import get_storage
from app.sales import orders, quotations
from app.sales.models import Quotation, SalesOrder
from app.sales.words import amount_in_words

log = logging.getLogger(__name__)

_TEMPLATES = Path(__file__).parent / "templates"
_env = Environment(loader=FileSystemLoader(_TEMPLATES), autoescape=True)
_CENT = Decimal("0.01")


def format_inr(amount: Decimal) -> str:
    """2 dp with Indian digit grouping: 120000.5 -> '1,20,000.50'."""
    q = Decimal(amount).quantize(_CENT, rounding=ROUND_HALF_UP)
    sign = "-" if q < 0 else ""
    whole, frac = f"{abs(q):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join([*groups, tail])
    return f"{sign}{whole}.{frac}"


def fmt_date(d: date | None) -> str:
    return d.strftime("%d-%m-%Y") if d else ""


def fmt_qty(q: Decimal) -> str:
    s = f"{q:f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


_env.filters["inr"] = format_inr
_env.filters["qty"] = fmt_qty


def filename(number: str) -> str:
    return number.replace("/", "-") + ".pdf"


def _logo_uri(db: Session, profile: CompanyProfile) -> str | None:
    """Embedded logo; any storage or lookup problem renders without it."""
    if profile.logo_file_id is None:
        return None
    try:
        f = db.scalar(select(StoredFile).where(StoredFile.id == profile.logo_file_id))
        if f is None:
            return None
        data = get_storage().get(f.key)
        return f"data:{f.content_type};base64,{base64.b64encode(data).decode()}"
    except Exception:  # noqa: BLE001 - a missing logo must never block the PDF
        log.warning("Company logo unavailable; rendering PDF without it")
        return None


def _address_lines(a: dict[str, Any] | None) -> list[str]:
    if not a:
        return []
    city = " ".join(x for x in (a.get("city"), a.get("pincode")) if x)
    state = STATES.get(a.get("state_code") or "")
    return [x for x in (a.get("line1"), a.get("line2"), city, state) if x]


def _company(profile: CompanyProfile, logo: str | None) -> dict[str, Any]:
    city = " ".join(x for x in (profile.city, profile.pin) if x)
    return {
        "name": profile.legal_name,
        "trade_name": profile.trade_name,
        "gstin": profile.gstin,
        "address": [
            x
            for x in (profile.address_line1, profile.address_line2, city, profile.state)
            if x
        ],
        "phone": profile.phone,
        "email": profile.email,
        "logo": logo,
    }


def _pos(code: str | None) -> str:
    if not code:
        return ""
    name = STATES.get(code)
    return f"{code} – {name}" if name else code


def _tax_summary(lines: list[Any], intra: bool) -> list[dict[str, Decimal]]:
    by_rate: dict[Decimal, dict[str, Decimal]] = defaultdict(
        lambda: (
            {"taxable": Decimal(0), "cgst": Decimal(0), "sgst": Decimal(0)}
            | {"igst": Decimal(0)}
        )
    )
    for ln in lines:
        row = by_rate[ln.gst_rate]
        row["taxable"] += ln.taxable_value
        row["cgst"] += ln.cgst
        row["sgst"] += ln.sgst
        row["igst"] += ln.igst
    return [{"rate": r, **by_rate[r]} for r in sorted(by_rate)]


def _context(
    db: Session, doc: Quotation | SalesOrder, lines: list[Any], *, show_gst: bool
) -> dict[str, Any]:
    profile = get_profile(db)
    snap = doc.customer_snapshot or {}
    intra = doc.seller_state_code == doc.place_of_supply
    if show_gst:
        total = doc.grand_total
    else:
        total = doc.taxable_total + doc.round_off
    return {
        "company": _company(profile, _logo_uri(db, profile)),
        "customer": {
            "name": snap.get("name"),
            "gstin": snap.get("gstin"),
            "billing": _address_lines(snap.get("billing_address")),
            "shipping": _address_lines(snap.get("shipping_address")),
        },
        "place_of_supply": _pos(doc.place_of_supply),
        "lines": lines,
        "show_gst": show_gst,
        "intra": intra,
        "summary": _tax_summary(lines, intra) if show_gst else [],
        "doc": doc,
        "total": total,
        "words": amount_in_words(total),
        "notes": doc.notes,
    }


class PdfEngineUnavailable(Exception):
    """WeasyPrint (or its pango libraries) can't be loaded on this server."""


@lru_cache(maxsize=1)
def _html_cls() -> Any:
    """Import WeasyPrint lazily: it needs pango at import time, which must
    not break the rest of the app (or the test suite) when missing."""
    brew = "/opt/homebrew/lib"
    if (
        sys.platform == "darwin"
        and not os.environ.get("DYLD_FALLBACK_LIBRARY_PATH")
        and os.path.isdir(brew)
    ):
        os.environ["DYLD_FALLBACK_LIBRARY_PATH"] = brew
    try:
        from weasyprint import HTML
    except (OSError, ImportError) as e:
        log.error("PDF engine unavailable: %s", e)
        raise PdfEngineUnavailable(str(e)) from e
    return HTML


def _render(template: str, ctx: dict[str, Any]) -> bytes:
    css = Markup((_TEMPLATES / "styles.css").read_text())
    html = _env.get_template(template).render(css=css, **ctx)
    return _html_cls()(string=html, base_url=None).write_pdf()


def quotation_banner(status: str, is_expired: bool) -> str | None:
    """Status stamp by the title; sent/accepted/converted quotes have none."""
    if status in ("draft", "cancelled", "rejected"):
        return status.upper()
    return "EXPIRED" if is_expired else None


def order_banner(status: str) -> str | None:
    return status.upper() if status in ("draft", "cancelled") else None


def render_quotation_pdf(db: Session, q: Quotation) -> bytes:
    ctx = _context(db, q, quotations.get_lines(db, q.id), show_gst=q.include_gst)
    expired = quotations.is_expired(q)
    ctx.update(terms=q.terms, valid_until=fmt_date(q.valid_until))
    ctx.update(status=q.status, is_expired=expired)
    ctx["banner"] = quotation_banner(q.status, expired)
    ctx["date"] = fmt_date(q.quote_date)
    return _render("quotation.html", ctx)


def render_order_pdf(db: Session, o: SalesOrder) -> bytes:
    ctx = _context(db, o, orders.get_lines(db, o.id), show_gst=True)
    ctx.update(
        date=fmt_date(o.order_date),
        dispatch=fmt_date(o.expected_dispatch_date),
        status=o.status,
        banner=order_banner(o.status),
    )
    return _render("sales_order.html", ctx)
