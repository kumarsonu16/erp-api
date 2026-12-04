"""Review-time checks on an invoice draft: blocking errors and soft warnings."""

import re
from decimal import Decimal

from pydantic import BaseModel

from app.invoice_ai.schema import InvoiceData, InvoiceLine
from app.masters.hsn import is_valid_hsn, normalise_hsn
from app.vendors.gstin import (
    is_valid_gstin,
    is_valid_pan,
    normalise_gstin,
    normalise_pan,
    pan_from_gstin,
)

TOLERANCE = Decimal("1.00")
MAX_PCT = Decimal(100)
_PCT_FIELDS = (("cgst_pct", "CGST"), ("sgst_pct", "SGST"), ("igst_pct", "IGST"))
_STATE_CODE = re.compile(r"(?<!\d)(\d{2})(?!\d)")


class Issue(BaseModel):
    code: str
    field: str
    message: str


def _blank(s: str | None) -> bool:
    return s is None or not s.strip()


def _sum(values: list[Decimal | None]) -> Decimal:
    return sum((v for v in values if v is not None), Decimal(0))


def _positive(v: Decimal | None) -> bool:
    return v is not None and v > 0


def line_taxable(ln: InvoiceLine) -> Decimal | None:
    if ln.taxable_value is not None:
        return ln.taxable_value
    if ln.quantity is not None and ln.rate is not None:
        return ln.quantity * ln.rate - (ln.discount or Decimal(0))
    return None


def _state_of(place_of_supply: str | None) -> str | None:
    if place_of_supply is None:
        return None
    m = _STATE_CODE.search(place_of_supply)
    return m.group(1) if m else None


def _errors(data: InvoiceData) -> list[Issue]:
    out: list[Issue] = []
    if _blank(data.vendor_name):
        out.append(
            Issue(
                code="missing_vendor_name",
                field="vendor_name",
                message="Vendor name is required",
            )
        )
    if _blank(data.invoice_number):
        out.append(
            Issue(
                code="missing_invoice_number",
                field="invoice_number",
                message="Invoice number is required",
            )
        )
    if data.invoice_date is None:
        out.append(
            Issue(
                code="missing_invoice_date",
                field="invoice_date",
                message="Invoice date is required",
            )
        )
    if not data.lines:
        out.append(
            Issue(
                code="no_lines", field="lines", message="At least one line is required"
            )
        )
    for i, ln in enumerate(data.lines):
        if not _positive(ln.quantity):
            out.append(
                Issue(
                    code="bad_quantity",
                    field=f"lines[{i}].quantity",
                    message=f"Line {i + 1}: quantity must be greater than 0",
                )
            )
        if ln.rate is None or ln.rate < 0:
            out.append(
                Issue(
                    code="bad_rate",
                    field=f"lines[{i}].rate",
                    message=f"Line {i + 1}: rate must be 0 or more",
                )
            )
        for attr, label in _PCT_FIELDS:
            pct = getattr(ln, attr)
            if pct is not None and not (0 <= pct <= MAX_PCT):
                out.append(
                    Issue(
                        code="bad_gst_pct",
                        field=f"lines[{i}].{attr}",
                        message=f"Line {i + 1}: {label} % must be between 0 and 100",
                    )
                )
        if ln.cess is not None and ln.cess < 0:
            out.append(
                Issue(
                    code="bad_cess",
                    field=f"lines[{i}].cess",
                    message=f"Line {i + 1}: cess cannot be negative",
                )
            )
    g = normalise_gstin(data.vendor_gstin)
    if g and not is_valid_gstin(g):
        out.append(
            Issue(
                code="invalid_gstin",
                field="vendor_gstin",
                message=f"GSTIN {g} is not valid",
            )
        )
    p = normalise_pan(data.vendor_pan)
    if p and not is_valid_pan(p):
        out.append(
            Issue(
                code="invalid_pan",
                field="vendor_pan",
                message=f"PAN {p} is not valid (expected 5 letters, 4 digits, 1 letter)",
            )
        )
    return out


def _pan_gstin_warning(data: InvoiceData) -> Issue | None:
    g = normalise_gstin(data.vendor_gstin)
    p = normalise_pan(data.vendor_pan)
    if not g or not p or not is_valid_gstin(g) or not is_valid_pan(p):
        return None
    if p == pan_from_gstin(g):
        return None
    return Issue(
        code="pan_gstin_mismatch",
        field="vendor_pan",
        message=f"PAN {p} does not match the PAN inside GSTIN {g} "
        f"({pan_from_gstin(g)})",
    )


def _gst_type_warning(data: InvoiceData, buyer_state_code: str) -> Issue | None:
    g = normalise_gstin(data.vendor_gstin)
    if not g or not is_valid_gstin(g):
        return None
    supply_state = _state_of(data.place_of_supply) or buyer_state_code
    intra = g[:2] == supply_state
    igst = _positive(data.total_igst) or any(
        _positive(ln.igst_amount) for ln in data.lines
    )
    split = (
        _positive(data.total_cgst)
        or _positive(data.total_sgst)
        or any(
            _positive(ln.cgst_amount) or _positive(ln.sgst_amount) for ln in data.lines
        )
    )
    if intra and igst:
        return Issue(
            code="gst_type_mismatch",
            field="place_of_supply",
            message="Vendor and place of supply are in the same state, "
            "but IGST is charged (expected CGST + SGST)",
        )
    if not intra and split:
        return Issue(
            code="gst_type_mismatch",
            field="place_of_supply",
            message="Vendor and place of supply are in different states, "
            "but CGST/SGST is charged (expected IGST)",
        )
    return None


def _computed_total(data: InvoiceData) -> Decimal | None:
    taxable = [line_taxable(ln) for ln in data.lines]
    if any(t is None for t in taxable):
        return None

    def tax(header: Decimal | None, attr: str) -> Decimal:
        if header is not None:
            return header
        return _sum([getattr(ln, attr) for ln in data.lines])

    return (
        _sum(list(taxable))
        + tax(data.total_cgst, "cgst_amount")
        + tax(data.total_sgst, "sgst_amount")
        + tax(data.total_igst, "igst_amount")
        + _sum([ln.cess for ln in data.lines])
        + _sum([data.other_charges, data.freight, data.round_off])
    )


def _warnings(data: InvoiceData, buyer_state_code: str) -> list[Issue]:
    out: list[Issue] = []
    for i, ln in enumerate(data.lines):
        if (
            ln.quantity is not None
            and ln.rate is not None
            and ln.taxable_value is not None
        ):
            expected = ln.quantity * ln.rate - (ln.discount or Decimal(0))
            if abs(expected - ln.taxable_value) > TOLERANCE:
                out.append(
                    Issue(
                        code="line_taxable_mismatch",
                        field=f"lines[{i}].taxable_value",
                        message=f"Line {i + 1}: taxable value {ln.taxable_value} "
                        f"differs from qty × rate − discount ({expected})",
                    )
                )
    w = _gst_type_warning(data, buyer_state_code)
    if w:
        out.append(w)
    w = _pan_gstin_warning(data)
    if w:
        out.append(w)
    if data.grand_total is not None and data.lines:
        computed = _computed_total(data)
        if computed is not None and abs(computed - data.grand_total) > TOLERANCE:
            out.append(
                Issue(
                    code="total_mismatch",
                    field="grand_total",
                    message=f"Grand total {data.grand_total} differs from lines + taxes "
                    f"+ charges + round-off ({computed})",
                )
            )
    for i, ln in enumerate(data.lines):
        if _blank(ln.hsn):
            out.append(
                Issue(
                    code="missing_hsn",
                    field=f"lines[{i}].hsn",
                    message=f"Line {i + 1}: HSN code is missing",
                )
            )
        else:
            code = normalise_hsn(ln.hsn)
            if code is None or not is_valid_hsn(code):
                out.append(
                    Issue(
                        code="invalid_hsn",
                        field=f"lines[{i}].hsn",
                        message=f"Line {i + 1}: HSN/SAC '{(ln.hsn or '').strip()}' "
                        "is not 4, 6 or 8 digits; it will be kept as text and "
                        "not linked to the master",
                    )
                )
    return out


def validate(
    data: InvoiceData, *, buyer_state_code: str = "07"
) -> tuple[list[Issue], list[Issue]]:
    """Return (errors, warnings). Errors block Confirm; warnings do not."""
    return _errors(data), _warnings(data, buyer_state_code)
