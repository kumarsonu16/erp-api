from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.sales.tax import LineIn, TaxError, compute, place_of_supply_for

D = Decimal


def _l(qty, price, disc, rate):
    return LineIn(D(qty), D(price), D(disc), D(rate))


def test_tax_intra_state_18():
    lines, t = compute([_l("2", "1000", "0", "18")], True, True)
    ln = lines[0]
    assert (ln.taxable, ln.cgst, ln.sgst, ln.igst) == (D("2000.00"),) + (
        D("180.00"),
        D("180.00"),
        D("0.00"),
    )
    assert ln.line_total == D("2360.00")
    assert t.taxable_total == D("2000.00")
    assert (t.cgst_total, t.sgst_total, t.igst_total) == (
        D("180.00"),
        D("180.00"),
        D("0.00"),
    )
    assert t.round_off == D("0.00") and t.grand_total == D("2360.00")


def test_tax_inter_state_discount_round_off_half_up():
    # 3 x 333.33 = 999.99; 10% off = 899.991 -> 899.99; 18% = 161.9982 -> 162.00
    lines, t = compute([_l("3", "333.33", "10", "18")], False, True)
    ln = lines[0]
    assert ln.taxable == D("899.99") and ln.igst == D("162.00")
    assert ln.cgst == D("0.00") and ln.sgst == D("0.00")
    assert ln.line_total == D("1061.99")
    # raw 1061.99 -> 1062, round_off +0.01
    assert t.grand_total == D("1062.00") and t.round_off == D("0.01")
    # exactly .50 rounds up
    _, t2 = compute([_l("1", "100.50", "0", "0")], False, True)
    assert t2.grand_total == D("101") and t2.round_off == D("0.50")
    _, t3 = compute([_l("1", "100.49", "0", "0")], False, True)
    assert t3.grand_total == D("100") and t3.round_off == D("-0.49")
    # half-paisa on a line rounds up: 0.125 -> 0.13
    ln = compute([_l("1", "0.125", "0", "0")], True, True)[0][0]
    assert ln.taxable == D("0.13")


def test_tax_zero_rate_and_28():
    lines, t = compute(
        [_l("1", "500", "0", "0"), _l("1", "1000", "0", "28")], True, True
    )
    assert lines[0].cgst == D("0.00") and lines[0].line_total == D("500.00")
    assert lines[1].cgst == D("140.00") and lines[1].sgst == D("140.00")
    assert t.grand_total == D("1780.00")
    # 5% odd amount: 33.33*5/200 = 0.83325 -> 0.83 each
    ln = compute([_l("1", "33.33", "0", "5")], True, True)[0][0]
    assert ln.cgst == ln.sgst == D("0.83")


def test_tax_include_gst_false_grand_excludes_tax():
    lines, t = compute([_l("1", "1000.40", "0", "18")], True, False)
    # tax is still computed per line and in totals
    assert lines[0].cgst == D("90.04") and t.cgst_total == D("90.04")
    assert t.grand_total == D("1000.00") and t.round_off == D("-0.40")


def _cust(pos=None, reg=None, billing=None):
    return SimpleNamespace(
        place_of_supply=pos, registered_state_code=reg, billing_address=billing
    )


def test_place_of_supply_fallbacks_and_422():
    assert place_of_supply_for(_cust(pos="27", reg="29")) == "27"
    assert place_of_supply_for(_cust(reg="29", billing={"state_code": "07"})) == "29"
    assert place_of_supply_for(_cust(billing={"state_code": "07"})) == "07"
    for c in (_cust(), _cust(billing={}), _cust(billing={"state_code": None})):
        with pytest.raises(TaxError, match="Set the customer's place of supply"):
            place_of_supply_for(c)
