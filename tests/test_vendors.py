from sqlalchemy import select

from app.audit.models import AuditLog
from app.vendors.gstin import (
    is_valid_gstin,
    is_valid_pan,
    normalise_gstin,
    normalise_pan,
    pan_from_gstin,
)
from app.vendors.models import Vendor
from app.vendors.service import VendorMatch, create_vendor, match_vendor
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401


def test_gstin_rules():
    assert is_valid_gstin("07AADCD9156G1ZJ")
    assert is_valid_gstin("07BKGPS6539F1ZT")
    assert not is_valid_gstin("7AADCD9156G1ZJ")
    assert not is_valid_gstin("00AADCD9156G1ZJ")
    assert not is_valid_gstin("07AADCD9156G1ZJX")
    assert normalise_gstin(" 07aadcd9156g1zj ") == "07AADCD9156G1ZJ"
    assert normalise_gstin(None) is None
    assert pan_from_gstin("07AADCD9156G1ZJ") == "AADCD9156G"


def _vendor(db, **kw):
    v = Vendor(name="Acme", **kw)
    db.add(v)
    db.commit()
    return v


def test_match_by_gstin(db):
    v = _vendor(db, gstin="07AADCD9156G1ZJ", pan="AADCD9156G")
    m = match_vendor(db, "07aadcd9156g1zj", None)
    assert m.vendor.id == v.id and m.matched_by == "gstin" and not m.gstin_differs


def test_match_by_pan_when_gstin_differs(db):
    v = _vendor(db, gstin="07AADCD9156G1ZJ", pan="AADCD9156G")
    m = match_vendor(db, "29AADCD9156G1ZK", None)
    assert m.vendor.id == v.id and m.matched_by == "pan" and m.gstin_differs


def test_match_by_explicit_pan(db):
    v = _vendor(db, pan="AADCD9156G")
    m = match_vendor(db, None, "aadcd9156g")
    assert m.vendor.id == v.id and m.matched_by == "pan"


def test_no_match(db):
    assert match_vendor(db, None, None) == VendorMatch(None, None, False)
    assert match_vendor(db, "07AADCD9156G1ZJ", None) == VendorMatch(None, None, False)


def test_create_vendor_audits(db, seeded):  # noqa: F811
    u = _make(db, "a@x.com", ["Admin"])
    v = create_vendor(
        db,
        actor=u,
        name="Acme",
        gstin="07aadcd9156g1zj",
        pan=None,
        state="Delhi",
        state_code="07",
        address=None,
        phone=None,
        email=None,
    )
    db.commit()
    assert v.gstin == "07AADCD9156G1ZJ" and v.pan == "AADCD9156G"
    row = db.scalar(select(AuditLog).where(AuditLog.action == "vendor.created"))
    assert row is not None and row.entity_id == v.id


def test_list_vendors_requires_permission(client, db, seeded):  # noqa: F811
    _make(db, "e@x.com", ["Employee"])
    _make(db, "adm@x.com", ["Admin"])
    _vendor(db, gstin="07AADCD9156G1ZJ")
    url = "/api/crm/vendors"
    assert client.get(url, headers=_hdr(client, "e@x.com")).status_code == 403
    r = client.get(url, headers=_hdr(client, "adm@x.com"))
    assert r.status_code == 200 and len(r.json()) == 1
    assert r.json()[0]["gstin"] == "07AADCD9156G1ZJ"


def test_pan_rules():
    assert is_valid_pan("AADCD9156G")
    assert is_valid_pan("BKGPS6539F")
    assert not is_valid_pan("9711246944")
    assert not is_valid_pan("AADCD9156")
    assert not is_valid_pan("AADCD9156GX")
    assert not is_valid_pan("aadcd9156g")  # callers normalise first
    assert not is_valid_pan("")


def test_normalisation_strips_all_whitespace():
    assert normalise_gstin("07 AADCD 9156G1ZJ") == "07AADCD9156G1ZJ"
    assert normalise_gstin("07\tAADCD9156G\n1ZJ ") == "07AADCD9156G1ZJ"
    assert normalise_gstin("   ") is None
    assert normalise_pan(" aadcd 9156g ") == "AADCD9156G"
    assert normalise_pan("  ") is None
    assert normalise_pan(None) is None


def test_match_vendor_ignores_invalid_explicit_pan(db):
    v = _vendor(db, gstin="07AADCD9156G1ZJ", pan="AADCD9156G")
    m = match_vendor(db, "29AADCD9156G1ZK", "9711246944")
    assert m.vendor is not None and m.vendor.id == v.id
    assert m.matched_by == "pan" and m.gstin_differs


def test_match_vendor_spaced_gstin(db):
    v = _vendor(db, gstin="07AADCD9156G1ZJ", pan="AADCD9156G")
    m = match_vendor(db, "07 AADCD 9156G1ZJ", None)
    assert m.vendor.id == v.id and m.matched_by == "gstin"


def test_create_vendor_never_stores_invalid_pan(db):
    v = create_vendor(
        db,
        actor=None,
        name="Junk Pan Co",
        gstin="07AADCD9156G1ZJ",
        pan="9711246944",
        state=None,
        state_code=None,
        address=None,
        phone=None,
        email=None,
    )
    assert v.pan == "AADCD9156G"
    w = create_vendor(
        db,
        actor=None,
        name="No Gstin Co",
        gstin=None,
        pan="9711246944",
        state=None,
        state_code=None,
        address=None,
        phone=None,
        email=None,
    )
    assert w.pan is None
