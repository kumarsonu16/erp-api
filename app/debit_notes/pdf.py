"""Debit note PDF (sent to the supplier): Jinja2 HTML -> WeasyPrint."""

from pathlib import Path
from typing import Any

from jinja2 import ChoiceLoader, Environment, FileSystemLoader
from markupsafe import Markup
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.company.service import get_profile
from app.debit_notes import service as svc
from app.debit_notes.models import REASON_LABELS, DebitNote, DebitNoteLineSerial
from app.purchases.models import PurchaseInvoice, PurchaseInvoiceLine
from app.sales import pdf as base
from app.sales.words import amount_in_words
from app.serials.models import SerialUnit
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
_env.filters["qty"] = base.fmt_qty


def filename(note: DebitNote) -> str:
    return base.filename(f"Debit-Note-{note.number}")


def debit_note_html(db: Session, note: DebitNote) -> str:
    profile = get_profile(db)
    bill = db.get(PurchaseInvoice, note.bill_id)
    assert bill is not None
    vendor = db.get(Vendor, note.vendor_id)
    lines = svc._lines(db, note.id)
    bill_lines = {
        x.id: x
        for x in db.scalars(
            select(PurchaseInvoiceLine).where(
                PurchaseInvoiceLine.purchase_invoice_id == bill.id
            )
        )
    }
    serials: dict[Any, list[str]] = {}
    if lines:
        for ls, serial in db.execute(
            select(DebitNoteLineSerial.debit_note_line_id, SerialUnit.serial)
            .join(SerialUnit, SerialUnit.id == DebitNoteLineSerial.serial_unit_id)
            .where(DebitNoteLineSerial.debit_note_line_id.in_([x.id for x in lines]))
            .order_by(SerialUnit.serial)
        ):
            serials.setdefault(ls, []).append(serial)
    rows = []
    for ln in lines:
        bl = bill_lines[ln.bill_line_id]
        rows.append(
            {
                "description": bl.description,
                "hsn": bl.hsn,
                "qty": ln.qty,
                "unit": bl.unit,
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
    state = None
    if vendor is not None and (vendor.state_code or vendor.state):
        state = base._pos(vendor.state_code) if vendor.state_code else vendor.state
    ref = f"Against bill {bill.vendor_invoice_no or bill.number}"
    if bill.vendor_invoice_no and bill.number:
        ref += f" (our ref {bill.number})"
    ref += f" dated {base.fmt_date(bill.invoice_date)}"
    company = base._company(profile, base._logo_uri(db, profile))
    ctx: dict[str, Any] = {
        "company": company,
        "title": "Debit Note",
        "party_label": "Debit to (supplier)",
        "party": {
            "name": vendor.name if vendor else "",
            "gstin": vendor.gstin if vendor else None,
            "address": [
                x
                for x in (
                    *[
                        ln.strip()
                        for ln in (
                            (vendor.address if vendor else None) or ""
                        ).splitlines()
                        if ln.strip()
                    ],
                    " ".join(
                        x for x in ((vendor.city, vendor.pin) if vendor else ()) if x
                    ),
                )
                if x
            ],
            "state": state,
        },
        "number": note.number,
        "date": base.fmt_date(note.note_date),
        "reason": REASON_LABELS.get(note.reason, note.reason),
        "against": ref,
        "rows": rows,
        "has_cess": note.cess > 0,
        "intra": not (
            (bill.igst or 0) > 0
            or any(
                (b.igst_pct is not None and b.cgst_pct is None)
                or (b.igst_amount or 0) > 0
                for b in bill_lines.values()
            )
        ),
        "summary": summary,
        "note": note,
        "words": amount_in_words(note.total),
        "banner": "CANCELLED" if note.status == "cancelled" else None,
        "issuer": company["name"],
    }
    css = Markup((base._TEMPLATES / "styles.css").read_text())
    return _env.get_template("debit_note.html").render(css=css, **ctx)


def render_debit_note_pdf(db: Session, note: DebitNote) -> bytes:
    html = debit_note_html(db, note)
    return base._html_cls()(string=html, base_url=None).write_pdf()
