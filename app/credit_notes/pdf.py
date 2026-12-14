"""Credit note PDF: Jinja2 HTML -> WeasyPrint, mirroring the tax invoice."""

from pathlib import Path
from typing import Any

from jinja2 import ChoiceLoader, Environment, FileSystemLoader
from markupsafe import Markup
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.company.service import get_profile
from app.credit_notes import service as svc
from app.credit_notes.models import REASON_LABELS, CreditNote, CreditNoteLineSerial
from app.invoices.models import SalesInvoice, SalesInvoiceLine
from app.invoices.pdf import _seller
from app.sales import pdf as base
from app.sales.words import amount_in_words
from app.serials.models import SerialUnit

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


def filename(note: CreditNote) -> str:
    return base.filename(f"Credit-Note-{note.number}")


def credit_note_html(db: Session, note: CreditNote) -> str:
    profile = get_profile(db)
    inv = db.get(SalesInvoice, note.invoice_id)
    assert inv is not None
    seller = _seller(db, inv, profile)
    lines = svc._lines(db, note.id)
    inv_lines = {
        x.id: x
        for x in db.scalars(
            select(SalesInvoiceLine).where(SalesInvoiceLine.invoice_id == inv.id)
        )
    }
    serials: dict[Any, list[str]] = {}
    if lines:
        for ls, serial in db.execute(
            select(CreditNoteLineSerial.credit_note_line_id, SerialUnit.serial)
            .join(SerialUnit, SerialUnit.id == CreditNoteLineSerial.serial_unit_id)
            .where(CreditNoteLineSerial.credit_note_line_id.in_([x.id for x in lines]))
            .order_by(SerialUnit.serial)
        ):
            serials.setdefault(ls, []).append(serial)
    rows = []
    for ln in lines:
        il = inv_lines[ln.invoice_line_id]
        rows.append(
            {
                "description": il.description,
                "hsn": il.hsn_code,
                "qty": ln.qty,
                "unit": il.unit,
                "rate": ln.unit_taxable,
                "taxable": ln.taxable,
                "gst_rate": ln.gst_rate,
                "cgst": ln.cgst,
                "sgst": ln.sgst,
                "igst": ln.igst,
                "cess": ln.cess,
                "total": ln.total,
                "serials": serials.get(ln.id, []),
            }
        )
    summary = base._tax_summary(
        [
            type("L", (), {**r, "taxable_value": r["taxable"]})()  # type: ignore[misc]
            for r in rows
        ],
        True,
    )
    snap = inv.customer_snapshot or {}
    ctx: dict[str, Any] = {
        "company": base._company(seller, base._logo_uri(db, profile)),
        "title": "Credit Note",
        "party_label": "Credit to",
        "party": {
            "name": snap.get("name"),
            "gstin": snap.get("gstin"),
            "address": base._address_lines(snap.get("billing_address")),
            "state": base._pos(inv.place_of_supply),
        },
        "number": note.number,
        "date": base.fmt_date(note.note_date),
        "reason": REASON_LABELS.get(note.reason, note.reason),
        "against": (
            f"Against invoice {inv.number} dated {base.fmt_date(inv.invoice_date)}"
        ),
        "rows": rows,
        "has_cess": note.cess > 0,
        "intra": inv.seller_state_code == inv.place_of_supply,
        "summary": summary,
        "note": note,
        "words": amount_in_words(note.total),
        "banner": "CANCELLED" if note.status == "cancelled" else None,
        "issuer": base._company(seller, None)["name"],
    }
    css = Markup((base._TEMPLATES / "styles.css").read_text())
    return _env.get_template("credit_note.html").render(css=css, **ctx)


def render_credit_note_pdf(db: Session, note: CreditNote) -> bytes:
    html = credit_note_html(db, note)
    return base._html_cls()(string=html, base_url=None).write_pdf()
