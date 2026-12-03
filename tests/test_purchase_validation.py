from datetime import date
from decimal import Decimal

import pytest

from app.invoice_ai.schema import InvoiceData, InvoiceLine, to_invoice_data
from app.purchases.validation import Issue, validate
from tests.purchase_fixtures import sample1


def _ok() -> InvoiceData:
    return to_invoice_data(sample1())


def _codes(issues: list[Issue]) -> set[str]:
    return {i.code for i in issues}


def test_sample1_shape_valid():
    errors, warnings = validate(_ok())
    assert errors == []
    assert warnings == []


def test_sample2_shape_valid():
    d = InvoiceData(
        vendor_name="Shri Infotech",
        invoice_number="SI/123",
        invoice_date=date(2026, 11, 20),
        total_taxable=Decimal("2966.10"),
        total_cgst=Decimal("266.95"),
        total_sgst=Decimal("266.95"),
        grand_total=Decimal("3500.00"),
        lines=[
            InvoiceLine(
                description="Monitor",
                hsn="8528",
                quantity=Decimal(1),
                rate=Decimal("2966.10"),
                taxable_value=Decimal("2966.10"),
                cgst_pct=Decimal(9),
                cgst_amount=Decimal("266.95"),
                sgst_pct=Decimal(9),
                sgst_amount=Decimal("266.95"),
            )
        ],
    )
    errors, warnings = validate(d)
    assert errors == []
    assert warnings == []


def test_missing_vendor_name():
    d = _ok()
    d.vendor_name = "  "
    errors, _ = validate(d)
    assert (
        Issue(
            code="missing_vendor_name", field="vendor_name", message=errors[0].message
        )
        in errors
    )


def test_missing_invoice_number():
    d = _ok()
    d.invoice_number = None
    errors, _ = validate(d)
    assert "missing_invoice_number" in _codes(errors)


def test_missing_invoice_date():
    d = _ok()
    d.invoice_date = None
    errors, _ = validate(d)
    assert "missing_invoice_date" in _codes(errors)


def test_no_lines():
    d = _ok()
    d.lines = []
    errors, _ = validate(d)
    assert "no_lines" in _codes(errors)


def test_bad_quantity():
    d = _ok()
    d.lines.append(d.lines[0].model_copy(update={"quantity": Decimal(0)}))
    errors, _ = validate(d)
    bad = [e for e in errors if e.code == "bad_quantity"]
    assert [e.field for e in bad] == ["lines[1].quantity"]


def test_bad_quantity_missing():
    d = _ok()
    d.lines[0].quantity = None
    errors, _ = validate(d)
    assert "bad_quantity" in _codes(errors)


def test_bad_rate():
    d = _ok()
    d.lines[0].rate = Decimal(-1)
    errors, _ = validate(d)
    assert [e.field for e in errors if e.code == "bad_rate"] == ["lines[0].rate"]


def test_zero_rate_is_allowed():
    d = _ok()
    d.lines[0].rate = Decimal(0)
    errors, _ = validate(d)
    assert "bad_rate" not in _codes(errors)


def test_invalid_gstin():
    d = _ok()
    d.vendor_gstin = "99AADCD9156G1ZJ"
    errors, _ = validate(d)
    assert "invalid_gstin" in _codes(errors)


def test_gstin_absent_is_fine():
    d = _ok()
    d.vendor_gstin = None
    errors, warnings = validate(d)
    assert errors == []
    assert warnings == []


def test_line_taxable_mismatch():
    d = _ok()
    d.lines[0].taxable_value = Decimal("12000.00")
    _, warnings = validate(d)
    assert [w.field for w in warnings if w.code == "line_taxable_mismatch"] == [
        "lines[0].taxable_value"
    ]


def test_line_taxable_with_discount_ok():
    d = _ok()
    d.lines[0].rate = Decimal("13000.00")
    d.lines[0].discount = Decimal("200.00")
    _, warnings = validate(d)
    assert "line_taxable_mismatch" not in _codes(warnings)


def test_gst_type_mismatch_intra_state_igst():
    d = _ok()
    ln = d.lines[0]
    ln.cgst_amount = ln.sgst_amount = None
    ln.cgst_pct = ln.sgst_pct = None
    ln.igst_pct, ln.igst_amount = Decimal(18), Decimal("2304.00")
    d.total_cgst = d.total_sgst = None
    d.total_igst = Decimal("2304.00")
    _, warnings = validate(d)
    assert "gst_type_mismatch" in _codes(warnings)


def test_gst_type_mismatch_inter_state_cgst():
    d = _ok()
    d.place_of_supply = "29-Karnataka"
    _, warnings = validate(d)
    assert "gst_type_mismatch" in _codes(warnings)


def test_gst_type_falls_back_to_buyer_state():
    d = _ok()
    d.place_of_supply = None
    assert "gst_type_mismatch" not in _codes(validate(d)[1])
    assert "gst_type_mismatch" in _codes(validate(d, buyer_state_code="29")[1])


def test_total_mismatch():
    d = _ok()
    d.grand_total = Decimal("15106.00")
    _, warnings = validate(d)
    assert [w.field for w in warnings if w.code == "total_mismatch"] == ["grand_total"]


def test_total_within_one_rupee_ok():
    d = _ok()
    d.grand_total = Decimal("15104.50")
    _, warnings = validate(d)
    assert "total_mismatch" not in _codes(warnings)


def test_total_includes_charges_and_round_off():
    d = _ok()
    d.freight = Decimal("100.00")
    d.other_charges = Decimal("50.00")
    d.round_off = Decimal("-4.00")
    d.grand_total = Decimal("15250.00")
    _, warnings = validate(d)
    assert "total_mismatch" not in _codes(warnings)


def test_missing_hsn():
    d = _ok()
    d.lines[0].hsn = ""
    _, warnings = validate(d)
    assert [w.field for w in warnings if w.code == "missing_hsn"] == ["lines[0].hsn"]


def _with_line(**kw) -> InvoiceData:
    d = _ok()
    d.lines[0] = d.lines[0].model_copy(update=kw)
    return d


@pytest.mark.parametrize("field", ["cgst_pct", "sgst_pct", "igst_pct"])
@pytest.mark.parametrize("value", ["-1", "100.01", "1000", "150"])
def test_bad_gst_pct(field, value):
    errors, _ = validate(_with_line(**{field: Decimal(value)}))
    bad = [e for e in errors if e.code == "bad_gst_pct"]
    assert [e.field for e in bad] == [f"lines[0].{field}"]


@pytest.mark.parametrize("value", ["0", "100", "9", "2.5"])
def test_gst_pct_in_range_ok(value):
    errors, _ = validate(_with_line(cgst_pct=Decimal(value)))
    assert "bad_gst_pct" not in _codes(errors)


def test_bad_cess():
    errors, _ = validate(_with_line(cess=Decimal("-0.01")))
    bad = [e for e in errors if e.code == "bad_cess"]
    assert [e.field for e in bad] == ["lines[0].cess"]
    errors, _ = validate(_with_line(cess=Decimal(0)))
    assert "bad_cess" not in _codes(errors)


def test_invalid_pan():
    d = _ok().model_copy(update={"vendor_pan": "9711246944"})
    errors, _ = validate(d)
    bad = [e for e in errors if e.code == "invalid_pan"]
    assert [e.field for e in bad] == ["vendor_pan"]


def test_pan_normalised_before_check():
    d = _ok().model_copy(update={"vendor_pan": " aadcd 9156g "})
    errors, warnings = validate(d)
    assert "invalid_pan" not in _codes(errors)
    assert "pan_gstin_mismatch" not in _codes(warnings)


def test_blank_pan_is_fine():
    d = _ok().model_copy(update={"vendor_pan": "  "})
    errors, _ = validate(d)
    assert "invalid_pan" not in _codes(errors)


def test_pan_gstin_mismatch_warning():
    d = _ok().model_copy(update={"vendor_pan": "BKGPS6539F"})
    errors, warnings = validate(d)
    assert "invalid_pan" not in _codes(errors)
    bad = [w for w in warnings if w.code == "pan_gstin_mismatch"]
    assert [w.field for w in bad] == ["vendor_pan"]


def test_no_pan_gstin_mismatch_when_gstin_invalid():
    d = _ok().model_copy(
        update={"vendor_pan": "BKGPS6539F", "vendor_gstin": "07AADCD9156G1Z"}
    )
    _, warnings = validate(d)
    assert "pan_gstin_mismatch" not in _codes(warnings)
