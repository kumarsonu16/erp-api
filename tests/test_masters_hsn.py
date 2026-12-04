import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.audit.models import AuditLog
from app.invoice_ai.schema import InvoiceLine
from app.masters.hsn import (
    current_rate,
    ensure_code,
    find_code,
    infer_kind,
    is_valid_hsn,
    line_gst_rate,
    normalise_hsn,
    rate_on,
)
from app.masters.models import HsnCode, HsnRate
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

H = "/api/crm/hsn"


@pytest.fixture
def admin(client, db, seeded):  # noqa: F811
    _make(db, "hadm@x.com", ["Admin"])
    return _hdr(client, "hadm@x.com")


def _code(client, hdr, code="84713010", **kw):
    r = client.post(H, headers=hdr, json={"code": code, **kw})
    assert r.status_code == 201, r.text
    return r.json()


def _rate(client, hdr, cid, rate, frm, to=None):
    return client.post(
        f"{H}/{cid}/rates",
        headers=hdr,
        json={"gst_rate": rate, "effective_from": frm, "effective_to": to},
    )


def _audit(db, action):
    return db.scalars(select(AuditLog).where(AuditLog.action == action)).all()


def test_normalise_and_validate():
    assert normalise_hsn("8471 30 10") == "84713010"
    assert is_valid_hsn("84713010")
    assert normalise_hsn("8471.30") == "847130"
    assert is_valid_hsn("847130")
    assert normalise_hsn("84-71") == "8471"
    assert normalise_hsn("  ") is None and normalise_hsn(None) is None
    assert normalise_hsn("84713") == "84713" and not is_valid_hsn("84713")
    assert normalise_hsn("ABCD") == "ABCD" and not is_valid_hsn("ABCD")
    assert not is_valid_hsn("847130101")


def test_infer_kind_sac():
    assert infer_kind("998314") == "sac"
    assert infer_kind("9983") == "sac"
    assert infer_kind("84713010") == "hsn"


def test_line_gst_rate_known_unknown_zero():
    D = Decimal
    assert line_gst_rate(InvoiceLine(igst_pct=D(18))) == D(18)
    assert line_gst_rate(InvoiceLine(cgst_pct=D(9), sgst_pct=D(9))) == D(18)
    assert line_gst_rate(InvoiceLine(igst_pct=D(0))) == D(0)
    assert line_gst_rate(InvoiceLine(cgst_pct=D(0), sgst_pct=D(0))) == D(0)
    assert line_gst_rate(InvoiceLine(cgst_pct=D(9))) == D(9)
    assert line_gst_rate(InvoiceLine()) is None


def test_create_code_with_first_rate(client, db, admin):
    c = _code(
        client, admin, "8471 30 10", description="Laptops",
        gst_rate="18", effective_from="2017-07-01",
    )  # fmt: skip
    assert c["code"] == "84713010" and c["kind"] == "hsn"
    assert c["needs_review"] is False and c["status"] == "active"
    assert Decimal(c["current_rate"]) == 18
    assert len(c["rates"]) == 1 and c["rates"][0]["effective_to"] is None
    row = db.scalar(select(HsnCode).where(HsnCode.code == "84713010"))
    assert row.source == "manual"
    assert _audit(db, "hsn_code.created") and _audit(db, "hsn_rate.created")
    assert _code(client, admin, "998314")["kind"] == "sac"
    r = client.post(H, headers=admin, json={"code": "84713"})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", "code"]
    r = client.post(H, headers=admin, json={"code": "8471", "gst_rate": "18"})
    assert r.status_code == 422  # rate needs a start date


def test_code_immutable(client, admin):
    c = _code(client, admin)
    r = client.patch(f"{H}/{c['id']}", headers=admin, json={"code": "8471"})
    assert r.status_code == 422


def test_duplicate_code_409(client, admin):
    _code(client, admin, "8471")
    r = client.post(H, headers=admin, json={"code": "8471"})
    assert r.status_code == 409


def test_add_rate_auto_closes_open_rate(client, admin):
    c = _code(client, admin, gst_rate="18", effective_from="2017-07-01")
    r = _rate(client, admin, c["id"], "12", "2025-10-01")
    assert r.status_code == 201, r.text
    d = client.get(f"{H}/{c['id']}", headers=admin).json()
    assert [(x["effective_from"], x["effective_to"]) for x in d["rates"]] == [
        ("2017-07-01", "2025-09-30"),
        ("2025-10-01", None),
    ]
    assert Decimal(d["current_rate"]) == 12


def test_overlap_422_message(client, admin):
    c = _code(client, admin, gst_rate="18", effective_from="2024-04-01")
    # starts at/before the open rate's start: overlap
    r = _rate(client, admin, c["id"], "12", "2024-04-01")
    assert r.status_code == 422
    assert r.json()["detail"] == "Overlaps the 18% rate from 2024-04-01"
    r = _rate(client, admin, c["id"], "5", "2020-01-01")
    assert r.status_code == 422  # open-ended new rate runs into existing
    # closed rate before is fine; one ending inside an existing period is not
    r = _rate(client, admin, c["id"], "5", "2020-01-01", "2024-03-31")
    assert r.status_code == 201
    r = _rate(client, admin, c["id"], "5", "2021-01-01", "2021-02-01")
    assert r.status_code == 422
    assert "Overlaps the 5% rate from 2020-01-01" == r.json()["detail"]
    r = _rate(client, admin, c["id"], "101", "2030-01-01")
    assert r.status_code == 422
    r = _rate(client, admin, c["id"], "5", "2030-02-01", "2030-01-01")
    assert r.status_code == 422


def test_rate_on_boundaries(client, db, admin):
    c = _code(client, admin, gst_rate="18", effective_from="2017-07-01")
    _rate(client, admin, c["id"], "12", "2025-10-01")
    cid = uuid.UUID(c["id"])
    assert rate_on(db, cid, date(2017, 6, 30)) is None
    assert rate_on(db, cid, date(2017, 7, 1)).gst_rate == 18
    assert rate_on(db, cid, date(2025, 9, 30)).gst_rate == 18
    assert rate_on(db, cid, date(2025, 10, 1)).gst_rate == 12
    assert rate_on(db, cid, date(2099, 1, 1)).gst_rate == 12
    assert current_rate(db, cid) == 12
    assert find_code(db, "9999") is None and find_code(db, " ") is None
    assert find_code(db, "8471 30 10").id == cid


def test_patch_and_delete_rate(client, admin):
    c = _code(client, admin, gst_rate="18", effective_from="2017-07-01")
    _rate(client, admin, c["id"], "12", "2025-10-01")
    rates = client.get(f"{H}/{c['id']}", headers=admin).json()["rates"]
    first, second = rates
    r = client.patch(
        f"{H}/{c['id']}/rates/{first['id']}", headers=admin, json={"gst_rate": "28"}
    )
    assert r.status_code == 200 and Decimal(r.json()["gst_rate"]) == 28
    r = client.patch(
        f"{H}/{c['id']}/rates/{first['id']}",
        headers=admin,
        json={"effective_to": "2026-01-01"},
    )
    assert r.status_code == 422 and "Overlaps" in r.json()["detail"]
    r = client.delete(f"{H}/{c['id']}/rates/{second['id']}", headers=admin)
    assert r.status_code == 204
    r = client.delete(f"{H}/{c['id']}/rates/{uuid.uuid4()}", headers=admin)
    assert r.status_code == 404
    # rate of another code is not reachable through this one
    o = _code(client, admin, "8472")
    r = client.delete(f"{H}/{o['id']}/rates/{first['id']}", headers=admin)
    assert r.status_code == 404


def test_list_filters_needs_review_and_current_rate(client, db, admin):
    a = _code(client, admin, "84713010", description="Laptop computers",
              gst_rate="18", effective_from="2017-07-01")  # fmt: skip
    _code(client, admin, "998314")
    b = _code(client, admin, "8517", description="Phones")
    row = db.get(HsnCode, uuid.UUID(b["id"]))
    row.needs_review = True
    db.commit()

    def ids(**p):
        r = client.get(H, headers=admin, params=p)
        assert r.status_code == 200
        return {i["code"] for i in r.json()["items"]}, r.json()["total"]

    assert ids()[1] == 3
    assert ids(q="8471")[0] == {"84713010"}
    assert ids(q="laptop")[0] == {"84713010"}
    assert ids(kind="sac")[0] == {"998314"}
    assert ids(needs_review="true")[0] == {"8517"}
    assert ids(needs_review="false")[1] == 2
    assert ids(limit=1)[1] == 3
    items = client.get(H, headers=admin, params={"q": "84713010"}).json()["items"]
    assert Decimal(items[0]["current_rate"]) == 18 and items[0]["id"] == a["id"]
    items = client.get(H, headers=admin, params={"q": "8517"}).json()["items"]
    assert items[0]["current_rate"] is None
    client.patch(f"{H}/{a['id']}", headers=admin, json={"status": "inactive"})
    assert ids()[1] == 2 and ids(status="all")[1] == 3


def test_mark_reviewed(client, db, admin):
    c = _code(client, admin)
    row = db.get(HsnCode, uuid.UUID(c["id"]))
    row.needs_review = True
    db.commit()
    r = client.patch(f"{H}/{c['id']}", headers=admin, json={"needs_review": False})
    assert r.status_code == 200 and r.json()["needs_review"] is False
    assert _audit(db, "hsn_code.updated")


def test_delete_unused_code_hard_deletes(client, db, admin):
    c = _code(client, admin, gst_rate="18", effective_from="2017-07-01")
    r = client.delete(f"{H}/{c['id']}", headers=admin)
    assert r.json() == {"result": "deleted"}
    assert client.get(f"{H}/{c['id']}", headers=admin).status_code == 404
    assert db.scalar(select(func.count()).select_from(HsnRate)) == 0
    assert _audit(db, "hsn_code.deleted")


def test_ensure_code_creates_flagged_with_rate(db, seeded):  # noqa: F811
    row = ensure_code(
        db, None, "8471 30 10".replace(" ", ""), gst_rate=Decimal(18),
        effective_from=date(2026, 11, 20), source="invoice",
    )  # fmt: skip
    db.commit()
    assert row.needs_review is True and row.source == "invoice" and row.kind == "hsn"
    assert current_rate(db, row.id) == 18
    assert rate_on(db, row.id, date(2026, 11, 19)) is None
    a = _audit(db, "hsn_code.created")
    assert len(a) == 1 and a[0].after["source"] == "invoice"
    nr = ensure_code(
        db, None, "998314", gst_rate=None, effective_from=date(2026, 1, 1),
        source="invoice",
    )  # fmt: skip
    assert nr.kind == "sac"
    assert db.scalar(select(func.count()).select_from(HsnRate)) == 1


def test_ensure_code_existing_untouched(db, seeded):  # noqa: F811
    code = HsnCode(code="8471", kind="hsn", needs_review=False, source="manual")
    db.add(code)
    db.commit()
    row = ensure_code(
        db, None, "8471", gst_rate=Decimal(12), effective_from=date(2026, 1, 1),
        source="invoice",
    )  # fmt: skip
    db.commit()
    assert row.id == code.id and row.needs_review is False and row.source == "manual"
    assert db.scalar(select(func.count()).select_from(HsnRate)) == 0
    assert not _audit(db, "hsn_code.created")


def test_permissions(client, db, seeded):  # noqa: F811
    _make(db, "emp2@x.com", ["Employee"])
    emp = _hdr(client, "emp2@x.com")
    assert client.get(H, headers=emp).status_code == 403
    assert client.post(H, headers=emp, json={"code": "8471"}).status_code == 403
    from app.rbac.models import Permission, Role
    from app.rbac.service import set_user_roles

    role = Role(name="Picker2", is_system=False)
    db.add(role)
    db.flush()
    role.permissions.append(
        db.scalar(select(Permission).where(Permission.code == "products.edit"))
    )
    db.commit()
    u = _make(db, "pick2@x.com")
    set_user_roles(db, u, [role.id])
    db.commit()
    pk = _hdr(client, "pick2@x.com")
    assert client.get(H, headers=pk).status_code == 200
    assert client.post(H, headers=pk, json={"code": "8471"}).status_code == 403
    # hsn.view only: cannot add rates (hsn.edit)
    _make(db, "pm2@x.com", ["Purchase Manager"])
    pm = _hdr(client, "pm2@x.com")
    assert client.get(H, headers=pm).status_code == 200
    assert (
        client.post(
            f"{H}/{uuid.uuid4()}/rates",
            headers=pm,
            json={"gst_rate": "5", "effective_from": "2026-01-01"},
        ).status_code
        == 403
    )
