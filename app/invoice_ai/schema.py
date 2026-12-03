"""Extraction (all-string) and API (typed) invoice schemas."""

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel


class ExtractedLine(BaseModel):
    description: str | None = None
    part_code: str | None = None
    hsn: str | None = None
    quantity: str | None = None
    unit: str | None = None
    rate: str | None = None
    discount: str | None = None
    taxable_value: str | None = None
    cgst_pct: str | None = None
    cgst_amount: str | None = None
    sgst_pct: str | None = None
    sgst_amount: str | None = None
    igst_pct: str | None = None
    igst_amount: str | None = None
    cess: str | None = None
    total: str | None = None


class ExtractedInvoice(BaseModel):
    vendor_name: str | None = None
    vendor_gstin: str | None = None
    vendor_pan: str | None = None
    vendor_address: str | None = None
    vendor_state: str | None = None
    vendor_state_code: str | None = None
    vendor_phone: str | None = None
    vendor_email: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    due_date: str | None = None
    place_of_supply: str | None = None
    po_number: str | None = None
    irn: str | None = None
    ack_number: str | None = None
    ack_date: str | None = None
    total_taxable: str | None = None
    total_cgst: str | None = None
    total_sgst: str | None = None
    total_igst: str | None = None
    other_charges: str | None = None
    freight: str | None = None
    round_off: str | None = None
    grand_total: str | None = None
    amount_in_words: str | None = None
    lines: list[ExtractedLine] = []


class InvoiceLine(BaseModel):
    description: str | None = None
    part_code: str | None = None
    hsn: str | None = None
    quantity: Decimal | None = None
    unit: str | None = None
    rate: Decimal | None = None
    discount: Decimal | None = None
    taxable_value: Decimal | None = None
    cgst_pct: Decimal | None = None
    cgst_amount: Decimal | None = None
    sgst_pct: Decimal | None = None
    sgst_amount: Decimal | None = None
    igst_pct: Decimal | None = None
    igst_amount: Decimal | None = None
    cess: Decimal | None = None
    total: Decimal | None = None


class InvoiceData(BaseModel):
    vendor_name: str | None = None
    vendor_gstin: str | None = None
    vendor_pan: str | None = None
    vendor_address: str | None = None
    vendor_state: str | None = None
    vendor_state_code: str | None = None
    vendor_phone: str | None = None
    vendor_email: str | None = None
    invoice_number: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    place_of_supply: str | None = None
    po_number: str | None = None
    irn: str | None = None
    ack_number: str | None = None
    ack_date: date | None = None
    total_taxable: Decimal | None = None
    total_cgst: Decimal | None = None
    total_sgst: Decimal | None = None
    total_igst: Decimal | None = None
    other_charges: Decimal | None = None
    freight: Decimal | None = None
    round_off: Decimal | None = None
    grand_total: Decimal | None = None
    amount_in_words: str | None = None
    lines: list[InvoiceLine] = []


DEC_INV = [
    "freight",
    "grand_total",
    "other_charges",
    "round_off",
    "total_cgst",
    "total_igst",
    "total_sgst",
    "total_taxable",
]
DEC_LINE = [
    "cess",
    "cgst_amount",
    "cgst_pct",
    "discount",
    "igst_amount",
    "igst_pct",
    "quantity",
    "rate",
    "sgst_amount",
    "sgst_pct",
    "taxable_value",
    "total",
]
DATE_INV = ["ack_date", "due_date", "invoice_date"]
_STRIP = re.compile(r"[₹%,\s]")
_CURRENCY_PREFIX = re.compile(r"^(?:rs\.?|inr)", re.IGNORECASE)
_NUMBER = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))(?:/-)?[A-Za-z.]*$")


def parse_decimal(v: str | None) -> Decimal | None:
    """Parse a printed amount/quantity; anything unparseable gives None.

    Accepts commas, rupee markers, a trailing "/-", unicode minus,
    parenthesised negatives and trailing unit words ("2 Nos").
    """
    if v is None:
        return None
    t = _STRIP.sub("", v.replace("\u2212", "-"))
    t = _CURRENCY_PREFIX.sub("", t)
    negative = t.startswith("(") and t.endswith(")")
    if negative:
        t = t[1:-1]
    m = _NUMBER.match(t)
    if not m:
        return None
    try:
        d = Decimal(m.group(1))
    except InvalidOperation:
        return None
    return -d if negative else d


def parse_date(v: str | None) -> date | None:
    if v is None:
        return None
    try:
        return date.fromisoformat(v.strip())
    except ValueError:
        return None


def to_invoice_data(x: ExtractedInvoice) -> InvoiceData:
    def line(ln: ExtractedLine) -> InvoiceLine:
        d = {f: getattr(ln, f) for f in ExtractedLine.model_fields}
        for f in DEC_LINE:
            d[f] = parse_decimal(d[f])
        return InvoiceLine(**d)

    d = {f: getattr(x, f) for f in ExtractedInvoice.model_fields if f != "lines"}
    for f in DEC_INV:
        d[f] = parse_decimal(d[f])
    for f in DATE_INV:
        d[f] = parse_date(d[f])
    return InvoiceData(**d, lines=[line(ln) for ln in x.lines])
