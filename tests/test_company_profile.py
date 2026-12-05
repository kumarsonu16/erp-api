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


# --- logo upload (settings.edit only; no files.* needed) ----------------------

LOGO = f"{URL}/logo"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


@pytest.fixture
def logo_store(client, tmp_path):
    from app.files.storage import LocalStorage, get_storage

    store = LocalStorage(tmp_path)
    client.app.dependency_overrides[get_storage] = lambda: store
    yield store
    client.app.dependency_overrides.pop(get_storage, None)


def _settings_only(db, email):
    from sqlalchemy import select

    from app.rbac.models import Permission, Role

    perms = list(
        db.scalars(select(Permission).where(Permission.code == "settings.edit"))
    )
    db.add(Role(name="Settings Only", permissions=perms))
    db.commit()
    return _make(db, email, ["Settings Only"])


def test_logo_put_needs_only_settings_edit(client, db, seeded, logo_store):  # noqa: F811
    from app.audit.models import AuditLog

    _settings_only(db, "set@x.com")
    h = _hdr(client, "set@x.com")
    r = client.put(LOGO, headers=h, files={"file": ("logo.png", PNG, "image/png")})
    assert r.status_code == 200, r.text
    fid = r.json()["logo_file_id"]
    assert fid is not None
    got = client.get(LOGO, headers=h)
    assert got.status_code == 200
    assert got.content == PNG and got.headers["content-type"] == "image/png"
    assert db.query(AuditLog).filter_by(action="company_profile.logo_updated").count()
    # replace with a jpeg, then remove
    r = client.put(LOGO, headers=h, files={"file": ("l.jpg", JPG, "image/jpeg")})
    assert r.status_code == 200 and r.json()["logo_file_id"] != fid
    assert client.get(LOGO, headers=h).headers["content-type"] == "image/jpeg"
    # saving the profile without logo_file_id keeps the logo
    r = client.put(URL, headers=h, json={"legal_name": "Acme"})
    assert r.status_code == 200 and r.json()["logo_file_id"] is not None
    r = client.delete(LOGO, headers=h)
    assert r.status_code == 200 and r.json()["logo_file_id"] is None
    assert client.get(LOGO, headers=h).status_code == 404


def test_logo_permissions(client, db, seeded, logo_store):  # noqa: F811
    _make(db, "se@x.com", ["Sales Executive"])
    h = _hdr(client, "se@x.com")
    files = {"file": ("logo.png", PNG, "image/png")}
    assert client.put(LOGO, headers=h, files=files).status_code == 403
    assert client.delete(LOGO, headers=h).status_code == 403
    assert client.get(LOGO, headers=h).status_code == 404  # any user; none set
    assert client.get(LOGO).status_code == 401


def test_logo_rejects_type_and_size(client, db, seeded, logo_store):  # noqa: F811
    _make(db, "a@x.com", ["Admin"])
    h = _hdr(client, "a@x.com")
    pdf = b"%PDF-1.4" + b"\x00" * 32
    r = client.put(LOGO, headers=h, files={"file": ("x.png", pdf, "image/png")})
    assert r.status_code == 422
    assert "PNG or JPEG" in r.text
    big = PNG + b"\x00" * (1024 * 1024)
    r = client.put(LOGO, headers=h, files={"file": ("b.png", big, "image/png")})
    assert r.status_code == 422
    assert "1 MB" in r.text
    r = client.put(LOGO, headers=h, files={"file": ("e.png", b"", "image/png")})
    assert r.status_code == 422
    assert get_profile(db).logo_file_id is None


def test_logo_cannot_point_at_a_non_image_file(client, db, seeded, logo_store):  # noqa: F811
    """A private upload (e.g. a bill PDF) must never be served as the logo."""
    from app.auth.models import User
    from app.company.service import get_profile
    from app.files.models import StoredFile

    _settings_only(db, "set2@x.com")
    h = _hdr(client, "set2@x.com")
    owner = db.query(User).filter_by(email="set2@x.com").one()
    bill = StoredFile(
        key="bills/private.pdf",
        original_name="bill.pdf",
        content_type="application/pdf",
        size_bytes=10,
        sha256="0" * 64,
        purpose="invoice_upload",
        uploaded_by_id=owner.id,
    )
    db.add(bill)
    db.commit()
    r = client.put(
        URL, headers=h, json={"legal_name": "Acme", "logo_file_id": str(bill.id)}
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["msg"] == "Logo must be a PNG or JPEG image"
    # Even if the row is pointed at it directly, GET refuses to serve it.
    get_profile(db).logo_file_id = bill.id
    db.commit()
    assert client.get(LOGO, headers=h).status_code == 404


def test_put_company_bank_details(client, db, seeded):  # noqa: F811
    _make(db, "a@x.com", ["Admin"])
    h = _hdr(client, "a@x.com")
    r = client.put(
        URL,
        headers=h,
        json={
            "legal_name": "Acme",
            "bank_account_name": "Acme Pvt Ltd",
            "bank_name": "HDFC Bank",
            "bank_account_number": "50100012345678",
            "bank_ifsc": " hdfc0001234 ",
            "bank_branch": "Pune",
            "upi_id": "acme.pay@okhdfc",
            "invoice_terms": "Pay in 15 days",
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["bank_ifsc"] == "HDFC0001234" and d["upi_id"] == "acme.pay@okhdfc"
    assert d["invoice_terms"] == "Pay in 15 days" and d["bank_name"] == "HDFC Bank"
    assert client.get(URL, headers=h).json()["bank_branch"] == "Pune"
    # blank clears
    r = client.put(URL, headers=h, json={"legal_name": "Acme", "bank_ifsc": ""})
    assert r.status_code == 200 and r.json()["bank_ifsc"] is None


@pytest.mark.parametrize("field,value", [
    ("bank_ifsc", "ABCD1234567"),
    ("bank_ifsc", "HDFC001234"),
    ("upi_id", "no-at-sign"),
    ("upi_id", "a b@bank"),
])  # fmt: skip
def test_put_company_rejects_bad_bank_fields(client, db, seeded, field, value):  # noqa: F811
    _make(db, "a@x.com", ["Admin"])
    r = client.put(
        URL,
        headers=_hdr(client, "a@x.com"),
        json={"legal_name": "Acme", field: value},
    )
    assert r.status_code == 422


def test_in_use_modules_include_invoices():
    assert "invoices" in IN_USE_MODULES
