import pytest

from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

GSTIN = "07AADCD9156G1ZJ"
MSG = "Online GST lookup is not configured — enter these details manually"


def _url(g):
    return f"/api/crm/gstin/{g}/lookup"


@pytest.fixture
def admin(client, db, seeded):  # noqa: F811
    _make(db, "ladm@x.com", ["Admin"])
    return _hdr(client, "ladm@x.com")


def test_lookup_valid_local(client, admin):
    r = client.get(_url(GSTIN), headers=admin)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "gstin": GSTIN,
        "valid": True,
        "pan": "AADCD9156G",
        "state_code": "07",
        "state_name": "Delhi",
        "place_of_supply": "07",
        "suggested_registration_type": "regular",
        "legal_name": None,
        "trade_name": None,
        "gst_status": None,
        "fetched": False,
        "message": MSG,
        "existing_customer": None,
    }


def test_lookup_normalises_spaces_lowercase(client, admin):
    r = client.get(_url("07aadcd9156g1zj"), headers=admin)
    assert r.status_code == 200 and r.json()["gstin"] == GSTIN
    r = client.get(_url("07AADCD%209156G%201ZJ"), headers=admin)
    assert r.status_code == 200 and r.json()["gstin"] == GSTIN


def test_lookup_invalid_422(client, admin):
    assert client.get(_url("NOTAGSTIN"), headers=admin).status_code == 422
    assert client.get(_url("99AADCD9156G1ZJ"), headers=admin).status_code == 422


def test_lookup_existing_customer(client, admin):
    r = client.post(
        "/api/crm/customers",
        headers=admin,
        json={"customer_type": "company", "company_name": "Acme", "gstin": GSTIN},
    )
    assert r.status_code == 201
    c = r.json()
    r = client.get(_url(GSTIN), headers=admin)
    assert r.json()["existing_customer"] == {
        "id": c["id"],
        "client_id": c["client_id"],
        "name": "Acme",
    }


def test_lookup_permission(client, db, seeded):  # noqa: F811
    _make(db, "lemp@x.com", ["Employee"])
    _make(db, "lpm@x.com", ["Purchase Manager"])
    assert (
        client.get(_url(GSTIN), headers=_hdr(client, "lemp@x.com")).status_code == 403
    )
    assert client.get(_url(GSTIN), headers=_hdr(client, "lpm@x.com")).status_code == 200
    assert client.get(_url(GSTIN)).status_code == 401
