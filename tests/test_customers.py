import re

import pytest
from sqlalchemy import select

from app.audit.models import AuditLog
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

C = "/api/crm/customers"
GSTIN = "07AADCD9156G1ZJ"
GSTIN_MH = "27AAPFU0939F1ZV"


@pytest.fixture
def admin(client, db, seeded):  # noqa: F811
    _make(db, "cadm@x.com", ["Admin"])
    return _hdr(client, "cadm@x.com")


def _ind(**kw):
    return {
        "customer_type": "individual",
        "contact_name": "Ravi Kumar",
        "contact_numbers": ["9876543210"],
        **kw,
    }


def _co(**kw):
    return {"customer_type": "company", "company_name": "Acme Pvt Ltd", **kw}


def _create(client, hdr, body):
    r = client.post(C, headers=hdr, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _num(client_id):
    assert re.fullmatch(r"CL-\d{5,}", client_id), client_id
    return int(client_id[3:])


def _msgs(r):
    d = r.json()["detail"]
    if isinstance(d, str):
        return d
    return " | ".join(f"{e['loc'][-1]}: {e['msg']}" for e in d)


def test_client_id_sequence(client, admin):
    a = _create(client, admin, _ind())
    b = _create(client, admin, _co())
    assert _num(b["client_id"]) == _num(a["client_id"]) + 1
    assert len(a["client_id"]) >= 8  # CL- + at least 5 digits


def test_individual_requires_name_and_number(client, admin):
    r = client.post(C, headers=admin, json=_ind(contact_name="  "))
    assert r.status_code == 422 and "Contact Name" in _msgs(r)
    r = client.post(C, headers=admin, json=_ind(contact_numbers=[]))
    assert r.status_code == 422 and "Contact Number" in _msgs(r)
    r = client.post(C, headers=admin, json={"customer_type": "individual"})
    assert r.status_code == 422


def test_company_requires_company_name(client, admin):
    r = client.post(C, headers=admin, json={"customer_type": "company"})
    assert r.status_code == 422 and "Company Name" in _msgs(r)
    # a company needs no contact number
    d = _create(client, admin, _co())
    assert d["company_name"] == "Acme Pvt Ltd" and d["contact_numbers"] == []


def test_patch_cannot_break_mandatory_rules(client, admin):
    d = _create(client, admin, _co())
    r = client.patch(f"{C}/{d['id']}", headers=admin, json={"company_name": ""})
    assert r.status_code == 422 and "Company Name" in _msgs(r)
    # switching to individual requires contact name + number
    r = client.patch(
        f"{C}/{d['id']}", headers=admin, json={"customer_type": "individual"}
    )
    assert r.status_code == 422
    r = client.patch(
        f"{C}/{d['id']}",
        headers=admin,
        json={
            "customer_type": "individual",
            "contact_name": "Asha",
            "contact_numbers": ["9876543210"],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["customer_type"] == "individual"
    assert r.json()["gst_registration_type"] == "consumer"


def test_individual_with_gstin_is_regular(client, admin):
    d = _create(client, admin, _ind(gstin=GSTIN))
    assert d["gst_registration_type"] == "regular"
    assert d["registration_type_manual"] is False


def test_individual_without_gstin_is_consumer(client, admin):
    d = _create(client, admin, _ind())
    assert d["gst_registration_type"] == "consumer"


def test_company_without_gstin_is_unregistered(client, admin):
    d = _create(client, admin, _co())
    assert d["gst_registration_type"] == "unregistered"


def test_registration_type_follows_gstin_until_explicit(client, admin):
    d = _create(client, admin, _co())
    r = client.patch(f"{C}/{d['id']}", headers=admin, json={"gstin": GSTIN})
    assert r.json()["gst_registration_type"] == "regular"
    r = client.patch(
        f"{C}/{d['id']}", headers=admin, json={"gst_registration_type": "sez"}
    )
    assert r.json()["gst_registration_type"] == "sez"
    assert r.json()["registration_type_manual"] is True
    r = client.patch(f"{C}/{d['id']}", headers=admin, json={"gstin": None})
    assert r.json()["gst_registration_type"] == "sez"
    # explicit null returns to the suggestion
    r = client.patch(
        f"{C}/{d['id']}", headers=admin, json={"gst_registration_type": None}
    )
    assert r.json()["gst_registration_type"] == "unregistered"
    assert r.json()["registration_type_manual"] is False
    r = client.post(C, headers=admin, json=_co(gst_registration_type="bogus"))
    assert r.status_code == 422


def test_gstin_derives_pan_state_pos(client, admin):
    d = _create(client, admin, _co(gstin=" 07aadcd9156g1zj "))
    assert d["gstin"] == GSTIN
    assert d["pan"] == "AADCD9156G"
    assert d["registered_state_code"] == "07"
    assert d["place_of_supply"] == "07"
    assert d["place_of_supply_manual"] is False


def test_gstin_with_unlisted_state_code_not_stored_as_state(client, admin):
    g = "25AADCD9156G1Z0"
    d = _create(
        client,
        admin,
        _co(gstin=g, billing_address={"line1": "1 MG Road", "state_code": "29"}),
    )
    assert d["gstin"] == g
    assert d["pan"] == "AADCD9156G"
    assert d["registered_state_code"] is None
    assert d["place_of_supply"] == "29"
    d2 = _create(client, admin, _co(gstin="28AADCD9156G1Z0"))
    assert d2["registered_state_code"] is None
    assert d2["place_of_supply"] is None


def test_invalid_gstin_and_pan_422(client, admin):
    r = client.post(C, headers=admin, json=_co(gstin="07AADCD9156G1Z"))
    assert r.status_code == 422 and "gstin" in _msgs(r)
    r = client.post(C, headers=admin, json=_co(pan="ABC"))
    assert r.status_code == 422 and "pan" in _msgs(r)
    d = _create(client, admin, _co(pan="aapfu0939f"))
    assert d["pan"] == "AAPFU0939F"


def test_pan_mismatch_422(client, admin):
    r = client.post(C, headers=admin, json=_co(gstin=GSTIN, pan="AAPFU0939F"))
    assert r.status_code == 422
    assert "PAN does not match GSTIN" in _msgs(r)
    # matching explicit PAN is fine
    _create(client, admin, _co(gstin=GSTIN, pan="AADCD9156G"))


def test_place_of_supply_from_billing_state_when_no_gstin(client, admin):
    d = _create(
        client,
        admin,
        _ind(billing_address={"line1": "1 MG Road", "state_code": "29"}),
    )
    assert d["place_of_supply"] == "29"
    assert d["billing_address"]["state_code"] == "29"
    # billing change re-derives while not overridden
    r = client.patch(
        f"{C}/{d['id']}",
        headers=admin,
        json={"billing_address": {"state_code": "33"}},
    )
    assert r.json()["place_of_supply"] == "33"


def test_place_of_supply_overseas_97(client, admin):
    d = _create(client, admin, _co(gst_registration_type="overseas"))
    assert d["place_of_supply"] == "97"
    d = _create(client, admin, _co())
    assert d["place_of_supply"] is None


def test_place_of_supply_override_kept(client, admin):
    # The override (29) differs from both GSTIN state codes (07, then 27).
    d = _create(client, admin, _co(gstin=GSTIN, place_of_supply="29"))
    assert d["place_of_supply"] == "29" and d["place_of_supply_manual"] is True
    r = client.patch(f"{C}/{d['id']}", headers=admin, json={"other_details": "VIP"})
    assert r.status_code == 200
    assert r.json()["place_of_supply"] == "29"
    r = client.patch(f"{C}/{d['id']}", headers=admin, json={"gstin": GSTIN_MH})
    assert r.status_code == 200
    assert r.json()["registered_state_code"] == "27"
    assert r.json()["place_of_supply"] == "29"
    assert r.json()["place_of_supply_manual"] is True
    r = client.patch(f"{C}/{d['id']}", headers=admin, json={"place_of_supply": None})
    assert r.json()["place_of_supply"] == "27"  # derived from the new GSTIN
    assert r.json()["place_of_supply_manual"] is False
    r = client.post(C, headers=admin, json=_co(place_of_supply="25"))
    assert r.status_code == 422


def test_address_validation(client, admin):
    r = client.post(C, headers=admin, json=_co(billing_address={"state_code": "99"}))
    assert r.status_code == 422 and "state_code" in _msgs(r)
    r = client.post(C, headers=admin, json=_co(billing_address={"pincode": "1234"}))
    assert r.status_code == 422 and "pincode" in _msgs(r)
    r = client.post(C, headers=admin, json=_co(billing_address={"foo": "x"}))
    assert r.status_code == 422
    r = client.post(C, headers=admin, json=_co(billing_address={"city": "x" * 101}))
    assert r.status_code == 422


def test_same_as_billing_copies(client, admin):
    billing = {
        "line1": "1 MG Road",
        "line2": None,
        "city": "Bengaluru",
        "state_code": "29",
        "pincode": "560001",
    }
    d = _create(
        client,
        admin,
        _ind(
            billing_address=billing,
            shipping_address={"city": "Elsewhere"},
            shipping_same_as_billing=True,
        ),
    )
    assert d["shipping_address"] == billing
    r = client.patch(
        f"{C}/{d['id']}",
        headers=admin,
        json={"billing_address": {**billing, "city": "Mysuru"}},
    )
    assert r.json()["shipping_address"]["city"] == "Mysuru"
    r = client.patch(
        f"{C}/{d['id']}",
        headers=admin,
        json={"shipping_same_as_billing": False, "shipping_address": {"city": "Goa"}},
    )
    assert r.json()["shipping_address"]["city"] == "Goa"
    assert r.json()["billing_address"]["city"] == "Mysuru"


def test_phone_normalisation(client, admin):
    d = _create(
        client,
        admin,
        _ind(contact_numbers=["98765 43210", "+91-98765-43210", "9876543210"]),
    )
    assert d["contact_numbers"] == ["9876543210", "+919876543210"]
    d = _create(client, admin, _co(company_numbers=["080-4123 4567"]))
    assert d["company_numbers"] == ["08041234567"]


def test_phone_invalid_422(client, admin):
    for bad in ["12345", "98765x43210", "+" + "1" * 16, "++9876543210"]:
        r = client.post(C, headers=admin, json=_ind(contact_numbers=[bad]))
        assert r.status_code == 422, bad
        assert "contact_numbers" in _msgs(r)
    r = client.post(
        C,
        headers=admin,
        json=_ind(contact_numbers=[f"98765432{i:02d}" for i in range(6)]),
    )
    assert r.status_code == 422 and "contact_numbers" in _msgs(r)
    r = client.post(C, headers=admin, json=_co(company_numbers=["1"]))
    assert r.status_code == 422 and "company_numbers" in _msgs(r)


def test_phone_input_caps(client, admin):
    long = "9" * 40
    r = client.post(C, headers=admin, json=_ind(contact_numbers=[long]))
    assert r.status_code == 422
    [err] = r.json()["detail"]
    assert err["loc"] == ["body", "contact_numbers"]
    assert "Contact Number" in err["msg"] and "30" in err["msg"]
    assert long not in err["msg"]
    r = client.post(C, headers=admin, json=_co(company_numbers=["1" * 31]))
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "company_numbers"]
    # 30 raw characters is still accepted when it normalises to a valid number
    d = _create(
        client, admin, _co(company_numbers=["+91 - 98765 - 43210 - " + " " * 8])
    )
    assert d["company_numbers"] == ["+919876543210"]
    # more than 20 raw entries is rejected before de-duplication
    r = client.post(C, headers=admin, json=_ind(contact_numbers=["9876543210"] * 21))
    assert r.status_code == 422
    [err] = r.json()["detail"]
    assert err["loc"] == ["body", "contact_numbers"] and "20" in err["msg"]
    # 20 duplicates are fine: they collapse to one number
    d = _create(client, admin, _ind(contact_numbers=["9876543210"] * 20))
    assert d["contact_numbers"] == ["9876543210"]


def test_email_and_length_validation(client, admin):
    r = client.post(C, headers=admin, json=_co(company_email="not-an-email"))
    assert r.status_code == 422 and "company_email" in _msgs(r)
    d = _create(client, admin, _co(contact_email=" A@B.co "))
    assert d["contact_email"] == "A@B.co"
    r = client.post(C, headers=admin, json=_co(company_name="x" * 201))
    assert r.status_code == 422
    r = client.post(C, headers=admin, json=_co(gst_status="x" * 51))
    assert r.status_code == 422
    r = client.post(C, headers=admin, json=_co(unknown_field=1))
    assert r.status_code == 422


def test_gstin_clash_409_names_client_id(client, admin):
    a = _create(client, admin, _co(gstin=GSTIN))
    r = client.post(C, headers=admin, json=_ind(gstin=GSTIN))
    assert r.status_code == 409
    assert r.json()["detail"] == (
        f"A customer with this GSTIN already exists ({a['client_id']})"
    )
    b = _create(client, admin, _co(company_name="Other"))
    r = client.patch(f"{C}/{b['id']}", headers=admin, json={"gstin": GSTIN})
    assert r.status_code == 409 and a["client_id"] in r.json()["detail"]
    # re-saving one's own GSTIN is not a clash
    r = client.patch(f"{C}/{a['id']}", headers=admin, json={"gstin": GSTIN})
    assert r.status_code == 200


def test_get_and_404(client, admin):
    d = _create(client, admin, _co())
    r = client.get(f"{C}/{d['id']}", headers=admin)
    assert r.status_code == 200 and r.json()["client_id"] == d["client_id"]
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"{C}/{missing}", headers=admin).status_code == 404
    assert client.patch(f"{C}/{missing}", headers=admin, json={}).status_code == 404
    assert client.delete(f"{C}/{missing}", headers=admin).status_code == 404


def test_list_filters_search_paging(client, admin):
    a = _create(client, admin, _co(gstin=GSTIN, company_email="ac@acme.in"))
    b = _create(
        client, admin, _ind(contact_name="Zoya 100%", contact_numbers=["9123456789"])
    )
    c = _create(client, admin, _co(company_name="Beta Traders", legal_name="Beta LLP"))

    def ids(**params):
        r = client.get(C, headers=admin, params=params)
        assert r.status_code == 200, r.text
        return [i["id"] for i in r.json()["items"]], r.json()["total"]

    assert ids(q=GSTIN.lower()) == ([a["id"]], 1)
    assert ids(q="91234") == ([b["id"]], 1)
    assert ids(q="91234 56789") == ([b["id"]], 1)
    assert ids(q=c["client_id"]) == ([c["id"]], 1)
    assert ids(q="beta llp") == ([c["id"]], 1)
    assert ids(q="acme.in") == ([a["id"]], 1)
    assert ids(q="100%") == ([b["id"]], 1)
    assert ids(q="1%") == ([], 0)  # LIKE wildcards are escaped
    items, total = ids(type="company")
    assert set(items) == {a["id"], c["id"]} and total == 2
    items, total = ids(type="individual")
    assert items == [b["id"]] and total == 1
    items, total = ids(limit=2, offset=0)
    assert len(items) == 2 and total == 3
    items2, total = ids(limit=2, offset=2)
    assert len(items2) == 1 and total == 3
    assert set(items + items2) == {a["id"], b["id"], c["id"]}
    # status filter
    client.patch(f"{C}/{c['id']}", headers=admin, json={"status": "inactive"})
    assert ids()[1] == 2  # default: active
    assert ids(status="inactive") == ([c["id"]], 1)
    assert ids(status="all")[1] == 3
    assert client.get(C, headers=admin, params={"type": "x"}).status_code == 422
    assert client.get(C, headers=admin, params={"limit": 0}).status_code == 422


def test_delete_customer(client, admin):
    d = _create(client, admin, _co())
    r = client.delete(f"{C}/{d['id']}", headers=admin)
    assert r.status_code == 200 and r.json() == {"result": "deleted"}
    assert client.get(f"{C}/{d['id']}", headers=admin).status_code == 404


def test_audit_rows(client, admin, db):
    d = _create(client, admin, _co(gstin=GSTIN))
    client.patch(f"{C}/{d['id']}", headers=admin, json={"other_details": "note"})
    client.patch(f"{C}/{d['id']}", headers=admin, json={"other_details": "note"})
    client.delete(f"{C}/{d['id']}", headers=admin)
    rows = list(
        db.scalars(
            select(AuditLog)
            .where(AuditLog.entity_type == "customer")
            .order_by(AuditLog.created_at, AuditLog.action)
        )
    )
    actions = sorted(r.action for r in rows)
    assert actions == ["customer.created", "customer.deleted", "customer.updated"]
    upd = next(r for r in rows if r.action == "customer.updated")
    assert upd.before == {"other_details": None}
    assert upd.after == {"other_details": "note"}
    created = next(r for r in rows if r.action == "customer.created")
    assert created.after["client_id"] == d["client_id"]
    assert created.after["gstin"] == GSTIN


def test_permissions(client, db, seeded):  # noqa: F811
    _make(db, "emp@x.com", ["Employee"])
    _make(db, "se@x.com", ["Sales Executive"])
    emp = _hdr(client, "emp@x.com")
    se = _hdr(client, "se@x.com")
    assert client.get(C, headers=emp).status_code == 403
    assert client.post(C, headers=emp, json=_co()).status_code == 403
    d = _create(client, se, _co())
    assert client.get(C, headers=se).status_code == 200
    r = client.patch(f"{C}/{d['id']}", headers=se, json={"trade_name": "Acme"})
    assert r.status_code == 200
    assert client.get(f"{C}/{d['id']}", headers=emp).status_code == 403
    assert client.patch(f"{C}/{d['id']}", headers=emp, json={}).status_code == 403
    assert client.delete(f"{C}/{d['id']}", headers=se).status_code == 403
    assert client.get(C).status_code == 401


def test_states_endpoint(client, db, seeded):  # noqa: F811
    _make(db, "emp2@x.com", ["Employee"])
    r = client.get("/api/crm/meta/states", headers=_hdr(client, "emp2@x.com"))
    assert r.status_code == 200
    states = r.json()
    codes = [s["code"] for s in states]
    assert len(states) == 37
    assert codes[0] == "01" and codes[-1] == "97"
    assert "25" not in codes and "28" not in codes
    by = {s["code"]: s["name"] for s in states}
    assert by["07"] == "Delhi"
    assert by["26"] == "Dadra & Nagar Haveli and Daman & Diu"
    assert by["97"] == "Other Territory"
    assert client.get("/api/crm/meta/states").status_code == 401


def test_gst_helpers():
    from app.customers.gst import derive_place_of_supply, suggest_registration_type

    assert suggest_registration_type("individual", GSTIN) == "regular"
    assert suggest_registration_type("individual", None) == "consumer"
    assert suggest_registration_type("company", None) == "unregistered"
    assert derive_place_of_supply(GSTIN, "29", "regular") == "07"
    assert derive_place_of_supply(None, "29", "consumer") == "29"
    assert derive_place_of_supply(None, None, "overseas") == "97"
    assert derive_place_of_supply(None, None, "consumer") is None
