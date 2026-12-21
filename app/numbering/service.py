import uuid
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.common.time import fiscal_year, to_ist_date
from app.numbering.models import DocumentSequence

DOC_PREFIXES: dict[str, str] = {
    "purchase_invoice": "PI",
    "grn": "GRN",
    "quotation": "QT",
    "sales_order": "SO",
    "tax_invoice": "INV",
    "payment_received": "RCPT",
    "customer_refund": "RFND",
    "payment_made": "PAY",
    "vendor_payment": "VPAY",
    "opening_balance": "OB",
    "journal": "JV",
    "opening_stock": "OS",
    "stock_adjustment": "SA",
    "credit_note": "CN",
    "debit_note": "DN",
    "gst_payment": "GSTP",
}


class SequenceExhaustedError(Exception):
    """Raised when a sequence would exceed its padded width (GST 16-char limit)."""


def doc_date_for(dt: datetime) -> date:
    """Business (IST) date for a timestamp; naive datetimes are treated as UTC."""
    return to_ist_date(dt)


def next_number(db: Session, doc_type: str, doc_date: date) -> str:
    """Allocate the next gapless number for (doc_type, fiscal year of doc_date).

    Runs in the caller's transaction and never commits: the row lock is held
    until the caller commits/rolls back, so concurrent callers serialise and a
    rolled-back document does not consume a number.
    """
    prefix = DOC_PREFIXES.get(doc_type)
    if prefix is None:
        raise ValueError(f"unknown doc_type: {doc_type!r}")
    fy = fiscal_year(doc_date)

    # Race-safe first use: a concurrent inserter blocks on the unique index
    # until the other transaction ends, then does nothing.
    db.execute(
        insert(DocumentSequence)
        .values(
            id=uuid.uuid4(),
            doc_type=doc_type,
            fiscal_year=fy,
            prefix=prefix,
            next_value=1,
            padding=5,
        )
        .on_conflict_do_nothing(index_elements=["doc_type", "fiscal_year"])
    )
    seq = db.execute(
        select(DocumentSequence)
        .where(
            DocumentSequence.doc_type == doc_type,
            DocumentSequence.fiscal_year == fy,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    n = seq.next_value
    if len(str(n)) > seq.padding:
        raise SequenceExhaustedError(
            f"{doc_type} sequence for {fy} exhausted at {n} (padding {seq.padding})"
        )
    seq.next_value = n + 1
    db.flush()
    # Two-digit year form ("26-27") keeps numbers within the 16-char GST limit
    # (CGST Rule 46(b)); the full "2026-27" is what is stored.
    fy_short = f"{fy[2:4]}-{fy[5:]}"
    return f"{seq.prefix}/{fy_short}/{n:0{seq.padding}d}"
