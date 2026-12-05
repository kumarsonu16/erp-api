import pytest

from app.company.service import CompanyNotReady, get_profile, require_profile_ready
from app.rbac.permissions import IN_USE_MODULES
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

URL = "/api/crm/company"
GSTIN = "27AAPFU0939F1ZV"


def test_get_company_any_user(client, db, seeded):  # noqa: F811
    _make(db, "se@x.com", ["Sales Executive"])
    r = client.get(URL, headers=_hdr(client, "se@x.com"))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["legal_name"] is None and d["quotation_validity_days"] == 15
    assert client.get(URL).status_code == 401


def test_put_company_requires_settings_edit(client, db, seeded):  # noqa: F811
    _make(db, "se@x.com", ["Sales Executive"])
    r = client.put(URL, headers=_hdr(client, "se@x.com"), json={"legal_name": "Acme"})
    assert r.status_code == 403


def test_put_company_gstin_sets_state_and_validates(client, db, seeded):  # noqa: F811
    _make(db, "a@x.com", ["Admin"])
    h = _hdr(client, "a@x.com")
    bad = client.put(URL, headers=h, json={"legal_name": "Acme", "gstin": "BAD"})
    assert bad.status_code == 422
    r = client.put(
        URL,
        headers=h,
        json={
            "legal_name": "Acme Pvt Ltd",
            "gstin": GSTIN.lower(),
            "city": "Pune",
            "quotation_terms": "Net 30",
            "quotation_validity_days": 10,
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["gstin"] == GSTIN and d["state_code"] == "27" and d["city"] == "Pune"
    assert d["quotation_validity_days"] == 10
    assert client.get(URL, headers=h).json()["legal_name"] == "Acme Pvt Ltd"
    # explicit state code wins and must be a known state
    r = client.put(
        URL, headers=h, json={"legal_name": "Acme", "gstin": GSTIN, "state_code": "29"}
    )
    assert r.json()["state_code"] == "29"
    r = client.put(URL, headers=h, json={"legal_name": "Acme", "state_code": "99"})
    assert r.status_code == 422
    r = client.put(URL, headers=h, json={"legal_name": "Acme", "logo_file_id": None})
    assert r.status_code == 200
    r = client.put(
        URL,
        headers=h,
        json={
            "legal_name": "Acme",
            "logo_file_id": "00000000-0000-0000-0000-000000000001",
        },
    )
    assert r.status_code == 422


def test_require_profile_ready_422_copy(client, db, seeded):  # noqa: F811
    with pytest.raises(CompanyNotReady) as e:
        require_profile_ready(db)
    assert e.value.status_code == 422
    assert str(e.value) == (
        "Set up the company profile first (legal name, GSTIN/state)"
    )
    p = get_profile(db)
    p.legal_name, p.state_code = "Acme", "27"
    db.flush()
    assert require_profile_ready(db) is p


def test_in_use_modules_include_sales():
    assert {"settings", "quotations", "sales"} <= IN_USE_MODULES
