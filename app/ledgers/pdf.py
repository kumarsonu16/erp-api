"""Statement of account PDF: Jinja2 HTML -> WeasyPrint, sharing the sales
styles and company header (mirrors `app/payments/pdf.py`)."""

import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from jinja2 import ChoiceLoader, Environment, FileSystemLoader
from markupsafe import Markup
from sqlalchemy.orm import Session

from app.common.time import today_ist
from app.company.service import get_profile
from app.ledgers import service as svc
from app.sales import pdf as base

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

COLUMNS = {
    "vendor": ("Bill", "Paid"),
    "customer": ("Invoice", "Received"),
}


def filename(name: str, party_type: str) -> str:
    safe = "".join(ch if ch.isalnum() else "-" for ch in name).strip("-") or party_type
    return f"Statement-{safe}.pdf"


def footer(party_type: str, name: str, closing: Decimal) -> str:
    """The closing line: who owes whom."""
    amount = f"₹{base.format_inr(abs(closing))}"
    if closing == 0:
        return f"Nothing owed either way with {name}"
    if party_type == "vendor":
        return (
            f"You owe {name} {amount}" if closing > 0 else f"{name} owes you {amount}"
        )
    return (
        f"{name} owes you {amount}" if closing > 0 else f"You hold {amount} for {name}"
    )


def statement_html(db: Session, data: dict[str, Any]) -> str:
    profile = get_profile(db)
    party = data["party"]
    kind = party["kind"]
    inc, dec = COLUMNS[kind]
    ctx: dict[str, Any] = {
        "company": base._company(profile, base._logo_uri(db, profile)),
        "party": party,
        "party_label": "Vendor" if kind == "vendor" else "Customer",
        "title": "Statement of account",
        "period_from": base.fmt_date(data["period"]["from"]),
        "period_to": base.fmt_date(data["period"]["to"]),
        "inc_label": inc,
        "dec_label": dec,
        "opening": data["opening_balance"],
        "rows": [{**r, "date": base.fmt_date(r["date"])} for r in data["rows"]],
        "closing": data["closing_balance"],
        "footer": footer(kind, party["name"], data["closing_balance"]),
        "open_documents": [
            {
                **d,
                "date": base.fmt_date(d["date"]),
                "due_date": base.fmt_date(d["due_date"]),
            }
            for d in data["open_documents"]
        ],
        "generated": base.fmt_date(today_ist()),
    }
    css = Markup((base._TEMPLATES / "styles.css").read_text())
    return _env.get_template("statement.html").render(css=css, **ctx)


def render_statement_pdf(
    db: Session,
    party_type: str,
    party_id: uuid.UUID,
    date_from: date | None,
    date_to: date | None,
) -> tuple[bytes, str]:
    data = svc.ledger(db, party_type, party_id, date_from, date_to)
    html = statement_html(db, data)
    pdf = base._html_cls()(string=html, base_url=None).write_pdf()
    return pdf, filename(data["party"]["name"], party_type)
