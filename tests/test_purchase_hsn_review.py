from datetime import date
from decimal import Decimal

from sqlalchemy import select

from app.masters.models import HsnCode, HsnRate
from app.purchases.models import PurchaseInvoiceLine
from tests.purchase_fixtures import URL, sample1, upload
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401


def _row(db, code="94013900", status="active", rate=None, frm=date(2017, 7, 1)):
    c = HsnCode(
        code=code, kind="hsn", status=status, needs_review=False, source="manual"
    )
    db.add(c)
    db.flush()
    if rate is not None:
        db.add(HsnRate(hsn_code_id=c.id, gst_rate=Decimal(rate), effective_from=frm))
    db.commit()
    return c


def _draft(pclient, padmin, fake, **line):
    data = sample1()
    for k, v in line.items():
        setattr(data.lines[0], k, v)
    fake.result = data
    return upload(pclient, padmin).json()


def _get(pclient, padmin, did):
    return pclient.get(f"{URL}/{did}", headers=padmin).json()


def _msgs(d, code):
    return [w["message"] for w in d["warnings"] if w["code"] == code]


def test_hsn_with_spaces_normalised_and_linked(pclient, padmin, db):
    c = _row(db, "84713010")
    did = upload(pclient, padmin).json()["id"]
    body = {
        "data": _get(pclient, padmin, did)["data"],
        "vendor_id": None,
        "line_product_ids": [None],
    }
    body["data"]["lines"][0]["hsn"] = "8471 30 10"
    r = pclient.put(f"{URL}/{did}", headers=padmin, json=body)
    assert r.status_code == 200, r.text
    d = _get(pclient, padmin, did)
    assert d["data"]["lines"][0]["hsn"] == "84713010"
    assert d["lines"][0]["hsn_in_master"] is True
    assert d["lines"][0]["hsn_code_id"] == str(c.id)
    assert pclient.post(f"{URL}/{did}/confirm", headers=padmin).status_code == 200
    line = db.scalars(select(PurchaseInvoiceLine)).first()
    assert line.hsn == "84713010" and line.hsn_code_id == c.id
    d = _get(pclient, padmin, did)
    assert d["lines"][0]["hsn_code_id"] == str(c.id)


def test_invalid_hsn_warns_and_confirms_unlinked(pclient, padmin, db, fake):
    b = _draft(pclient, padmin, fake, hsn="84713")
    d = _get(pclient, padmin, b["id"])
    assert _msgs(d, "invalid_hsn") == [
        (
            "Line 1: HSN/SAC '84713' is not 4, 6 or 8 digits; it will be kept as "
            "text and not linked to the master"
        )
    ]
    assert not [e for e in d["errors"] if "hsn" in e["code"]]
    assert d["lines"][0]["hsn_in_master"] is None
    assert not _msgs(d, "hsn_not_in_master")
    assert pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin).status_code == 200
    line = db.scalars(select(PurchaseInvoiceLine)).one()
    assert line.hsn == "84713" and line.hsn_code_id is None


def test_not_in_master_warning_and_flag(pclient, padmin, db, fake):
    b = _draft(pclient, padmin, fake)
    d = _get(pclient, padmin, b["id"])
    assert _msgs(d, "hsn_not_in_master") == [
        (
            "Line 1: HSN 94013900 is not in the HSN master; it will be added for "
            "review on confirm"
        )
    ]
    assert d["lines"][0]["hsn_in_master"] is False
    assert d["lines"][0]["hsn_code_id"] is None


def test_rate_mismatch_warning(pclient, padmin, db, fake):
    _row(db, rate="18.00")
    b = _draft(
        pclient, padmin, fake, cgst_pct=None, sgst_pct=None, igst_pct=Decimal(12)
    )
    d = _get(pclient, padmin, b["id"])
    assert _msgs(d, "hsn_rate_mismatch") == [
        "Line 1: GST 12% differs from the HSN master rate 18% on 2026-11-02"
    ]
    assert not _msgs(d, "hsn_not_in_master")


def test_matching_rate_no_warning(pclient, padmin, db, fake):
    _row(db, rate="18.00")
    d = _get(pclient, padmin, _draft(pclient, padmin, fake)["id"])
    assert not _msgs(d, "hsn_rate_mismatch")


def test_unknown_gst_no_mismatch_no_rate(pclient, padmin, db, fake):
    _row(db, rate="18.00")
    b = _draft(pclient, padmin, fake, cgst_pct=None, sgst_pct=None, igst_pct=None)
    d = _get(pclient, padmin, b["id"])
    assert not _msgs(d, "hsn_rate_mismatch")


def test_unknown_gst_new_code_has_no_rate(pclient, padmin, db, fake):
    b = _draft(pclient, padmin, fake, cgst_pct=None, sgst_pct=None, igst_pct=None)
    assert pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin).status_code == 200
    assert db.scalars(select(HsnRate)).all() == []
    assert db.scalars(select(HsnCode)).one().code == "94013900"


def test_zero_gst_is_mismatch_when_master_18(pclient, padmin, db, fake):
    _row(db, rate="18.00")
    b = _draft(pclient, padmin, fake, cgst_pct=None, sgst_pct=None, igst_pct=Decimal(0))
    d = _get(pclient, padmin, b["id"])
    assert _msgs(d, "hsn_rate_mismatch") == [
        "Line 1: GST 0% differs from the HSN master rate 18% on 2026-11-02"
    ]


def test_no_master_rate_on_date_no_mismatch(pclient, padmin, db, fake):
    _row(db, rate="5.00", frm=date(2026, 12, 1))
    d = _get(pclient, padmin, _draft(pclient, padmin, fake)["id"])
    assert not _msgs(d, "hsn_rate_mismatch")


def test_inactive_code_warning(pclient, padmin, db, fake):
    _row(db, status="inactive")
    b = _draft(pclient, padmin, fake)
    d = _get(pclient, padmin, b["id"])
    assert _msgs(d, "hsn_inactive") == [
        "Line 1: HSN 94013900 is inactive in the master"
    ]
    assert d["lines"][0]["hsn_in_master"] is True
    assert pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin).status_code == 200


def test_missing_hsn_still_warning_only(pclient, padmin, db, fake):
    b = _draft(pclient, padmin, fake, hsn=None)
    d = _get(pclient, padmin, b["id"])
    assert _msgs(d, "missing_hsn") == ["Line 1: HSN code is missing"]
    assert not _msgs(d, "invalid_hsn")
    assert d["lines"][0]["hsn_in_master"] is None
    assert pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin).status_code == 200


def test_rate_mismatch_field_falls_back_to_cgst_when_igst_null(
    pclient, padmin, db, fake
):
    _row(db, rate="18.00")
    b = _draft(
        pclient, padmin, fake, igst_pct=None, cgst_pct=Decimal(6), sgst_pct=Decimal(6)
    )
    d = _get(pclient, padmin, b["id"])
    [w] = [w for w in d["warnings"] if w["code"] == "hsn_rate_mismatch"]
    assert w["field"] == "lines[0].cgst_pct"


def test_rate_mismatch_field_is_igst_when_present(pclient, padmin, db, fake):
    _row(db, rate="18.00")
    b = _draft(
        pclient, padmin, fake, cgst_pct=None, sgst_pct=None, igst_pct=Decimal(12)
    )
    d = _get(pclient, padmin, b["id"])
    [w] = [w for w in d["warnings"] if w["code"] == "hsn_rate_mismatch"]
    assert w["field"] == "lines[0].igst_pct"
