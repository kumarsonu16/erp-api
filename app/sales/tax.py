"""GST computation shared by quotations and sales orders (Decimal only)."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

PAISE = Decimal("0.01")
_ZERO = Decimal("0.00")
NO_POS = "Set the customer's place of supply"


class TaxError(Exception):
    status_code = 422


def round2(d: Decimal) -> Decimal:
    return d.quantize(PAISE, rounding=ROUND_HALF_UP)


def round_rupee(d: Decimal) -> Decimal:
    return d.quantize(Decimal(1), rounding=ROUND_HALF_UP).quantize(PAISE)


@dataclass(frozen=True)
class LineIn:
    qty: Decimal
    unit_price: Decimal
    discount_pct: Decimal
    gst_rate: Decimal


@dataclass(frozen=True)
class LineTax:
    taxable: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    line_total: Decimal


@dataclass(frozen=True)
class Totals:
    taxable_total: Decimal
    cgst_total: Decimal
    sgst_total: Decimal
    igst_total: Decimal
    round_off: Decimal
    grand_total: Decimal


def compute(
    lines: list[LineIn], intra_state: bool, include_gst: bool
) -> tuple[list[LineTax], Totals]:
    """Per-line and total GST. Tax is always computed; `include_gst=False`
    only keeps it out of the grand total."""
    out: list[LineTax] = []
    for ln in lines:
        taxable = round2(
            ln.qty * ln.unit_price * (Decimal(100) - ln.discount_pct) / 100
        )
        if intra_state:
            half = round2(taxable * ln.gst_rate / 200)
            cgst, sgst, igst = half, half, _ZERO
        else:
            cgst, sgst, igst = _ZERO, _ZERO, round2(taxable * ln.gst_rate / 100)
        out.append(LineTax(taxable, cgst, sgst, igst, taxable + cgst + sgst + igst))
    taxable_total = sum((x.taxable for x in out), _ZERO)
    cgst_total = sum((x.cgst for x in out), _ZERO)
    sgst_total = sum((x.sgst for x in out), _ZERO)
    igst_total = sum((x.igst for x in out), _ZERO)
    raw = taxable_total + (cgst_total + sgst_total + igst_total if include_gst else 0)
    grand = round_rupee(raw)
    return out, Totals(
        taxable_total, cgst_total, sgst_total, igst_total, grand - raw, grand
    )


def place_of_supply_for(customer: Any) -> str:
    """Customer's place of supply, then registered state, then billing state."""
    if customer.place_of_supply:
        return customer.place_of_supply
    if customer.registered_state_code:
        return customer.registered_state_code
    billing = customer.billing_address or {}
    code = billing.get("state_code")
    if code:
        return code
    raise TaxError(NO_POS)
