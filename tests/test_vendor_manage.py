import uuid

from sqlalchemy import select

from app.audit.models import AuditLog
from app.inventory.models import Product, StockMovement
from app.inventory.service import main_warehouse
from app.purchases.models import PurchaseInvoice
from app.rbac.models import Permission, Role
from app.vendors.models import Vendor
from tests.purchase_fixtures import URL, upload
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

V = "/api/crm/vendors"
GSTIN = "07AADCD9156G1ZJ"


def _vendor(db, **kw):
    v = Vendor(**{"name": "Acme", **kw})
    db.add(v)
    db.commit()
    return v


def _booked(pclient, padmin, cancel=False):
    b = upload(pclient, padmin).json()
    assert pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin).status_code == 200
    if cancel:
        r = pclient.post(f"{URL}/{b['id']}/cancel", headers=padmin, json={})
        assert r.status_code == 200, r.text
    return b["id"]


def _role_with(db, name, *codes):
    perms = list(db.scalars(select(Permission).where(Permission.code.in_(codes))))
    db.add(Role(name=name, permissions=perms))
    db.commit()


def test_vendor_detail_with_recent_invoices(pclient, padmin, db):
    inv_id = _booked(pclient, padmin)
    v = db.scalars(select(Vendor)).one()
    r = pclient.get(f"{V}/{v.id}", headers=padmin)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["name"] == "Digit Computers Pvt Ltd" and d["gstin"] == GSTIN
    assert d["confirmed_invoice_count"] == 1
    assert d["can_delete"] is False
    [ri] = d["recent_invoices"]
    assert ri["id"] == inv_id and ri["status"] == "confirmed"
    assert ri["number"] == "PI/26-27/00001"
    assert ri["vendor_invoice_no"] == "DCPL/09858/26-27"
    assert ri["invoice_date"] == "2026-11-02"
    assert ri["grand_total"] == "15104.00"


def test_vendor_detail_unused_can_delete_and_404(pclient, padmin, db):
    v = _vendor(db)
    d = pclient.get(f"{V}/{v.id}", headers=padmin).json()
    assert d["can_delete"] is True and d["recent_invoices"] == []
    assert d["confirmed_invoice_count"] == 0
    assert pclient.get(f"{V}/{uuid.uuid4()}", headers=padmin).status_code == 404


def test_patch_vendor_fields_and_audit(pclient, padmin, db):
    v = _vendor(db, city="Pune", phone="1")
    r = pclient.patch(
        f"{V}/{v.id}",
        headers=padmin,
        json={"name": "Acme Ltd", "city": "Pune", "status": "inactive"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Acme Ltd" and r.json()["status"] == "inactive"
    assert r.json()["phone"] == "1"
    log = db.scalars(select(AuditLog).where(AuditLog.action == "vendor.updated")).one()
    assert log.before == {"name": "Acme", "status": "active"}
    assert log.after == {"name": "Acme Ltd", "status": "inactive"}


def test_patch_vendor_invalid_gstin_422(pclient, padmin, db):
    v = _vendor(db)
    r = pclient.patch(f"{V}/{v.id}", headers=padmin, json={"gstin": "BAD"})
    assert r.status_code == 422


def test_patch_vendor_invalid_pan_422(pclient, padmin, db):
    v = _vendor(db)
    r = pclient.patch(f"{V}/{v.id}", headers=padmin, json={"pan": "BAD"})
    assert r.status_code == 422


def test_patch_vendor_unknown_field_422(pclient, padmin, db):
    v = _vendor(db)
    r = pclient.patch(f"{V}/{v.id}", headers=padmin, json={"bogus": 1})
    assert r.status_code == 422


def test_patch_vendor_gstin_clash_409(pclient, padmin, db):
    _vendor(db, name="Other", gstin=GSTIN)
    v = _vendor(db, name="Mine")
    r = pclient.patch(
        f"{V}/{v.id}", headers=padmin, json={"name": "Changed", "gstin": GSTIN}
    )
    assert r.status_code == 409
    db.expire_all()
    assert db.get(Vendor, v.id).name == "Mine"
    assert db.get(Vendor, v.id).gstin is None
    assert not db.scalars(
        select(AuditLog).where(AuditLog.action == "vendor.updated")
    ).all()


def test_patch_vendor_normalises_spaced_gstin(pclient, padmin, db):
    v = _vendor(db)
    r = pclient.patch(
        f"{V}/{v.id}",
        headers=padmin,
        json={"gstin": " 07aadcd 9156g1zj", "pan": "aadcd9156g"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["gstin"] == GSTIN and r.json()["pan"] == "AADCD9156G"


def test_delete_unused_vendor_deletes(pclient, padmin, db):
    v = _vendor(db)
    vid = v.id
    r = pclient.delete(f"{V}/{vid}", headers=padmin)
    assert r.status_code == 200 and r.json() == {"result": "deleted"}
    db.expire_all()
    assert db.get(Vendor, vid) is None
    assert db.scalars(select(AuditLog).where(AuditLog.action == "vendor.deleted")).one()


def test_delete_vendor_with_confirmed_invoice_deactivates(pclient, padmin, db):
    _booked(pclient, padmin)
    v = db.scalars(select(Vendor)).one()
    r = pclient.delete(f"{V}/{v.id}", headers=padmin)
    assert r.json() == {"result": "deactivated"}
    db.expire_all()
    assert db.get(Vendor, v.id).status == "inactive"
    assert db.scalars(
        select(AuditLog).where(AuditLog.action == "vendor.deactivated")
    ).one()


def test_delete_vendor_with_cancelled_invoice_deactivates(pclient, padmin, db):
    _booked(pclient, padmin, cancel=True)
    v = db.scalars(select(Vendor)).one()
    d = pclient.get(f"{V}/{v.id}", headers=padmin).json()
    assert d["confirmed_invoice_count"] == 0 and d["can_delete"] is False
    assert pclient.delete(f"{V}/{v.id}", headers=padmin).json() == {
        "result": "deactivated"
    }


def test_delete_vendor_with_movement_only_deactivates(pclient, padmin, db):
    v = _vendor(db)
    p = Product(name="P", part_code="P1")
    db.add(p)
    db.flush()
    db.add(
        StockMovement(
            product_id=p.id,
            warehouse_id=main_warehouse(db).id,
            type="purchase_receipt",
            qty=1,
            unit_cost=1,
            vendor_id=v.id,
        )
    )
    db.commit()
    assert pclient.delete(f"{V}/{v.id}", headers=padmin).json() == {
        "result": "deactivated"
    }


def test_inactive_vendor_still_matches_and_flagged(pclient, padmin, db):
    _vendor(db, name="Digit", gstin=GSTIN, pan="AADCD9156G", status="inactive")
    b = upload(pclient, padmin).json()
    assert b["vendor"]["matched_by"] == "gstin"
    assert b["vendor"]["inactive"] is True
    r = pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin)
    assert r.status_code == 200, r.text
    assert db.scalars(select(Vendor)).all().__len__() == 1


def test_active_vendor_not_flagged_inactive(pclient, padmin, db):
    _vendor(db, name="Digit", gstin=GSTIN, pan="AADCD9156G")
    b = upload(pclient, padmin).json()
    assert b["vendor"]["inactive"] is False


def test_saved_choice_of_deleted_vendor_is_auto(pclient, padmin, db):
    v = _vendor(db, name="Chosen")
    b = upload(pclient, padmin).json()
    r = pclient.put(
        f"{URL}/{b['id']}",
        headers=padmin,
        json={
            "data": b["data"],
            "vendor_id": str(v.id),
            "new_vendor": False,
            "line_product_ids": [None],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["vendor"]["matched_by"] == "chosen"
    assert pclient.delete(f"{V}/{v.id}", headers=padmin).json() == {"result": "deleted"}
    g = pclient.get(f"{URL}/{b['id']}", headers=padmin)
    assert g.status_code == 200, g.text
    assert g.json()["vendor"]["vendor_id"] is None
    r = pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin)
    assert r.status_code == 200, r.text
    inv = db.get(PurchaseInvoice, uuid.UUID(b["id"]))
    assert inv.vendor_id is not None and inv.vendor_id != v.id


def test_permissions(pclient, padmin, db, seeded):  # noqa: F811
    v = _vendor(db)
    _make(db, "emp@x.com", ["Employee"])
    emp = _hdr(pclient, "emp@x.com")
    assert pclient.get(f"{V}/{v.id}", headers=emp).status_code == 403
    assert pclient.patch(f"{V}/{v.id}", headers=emp, json={}).status_code == 403
    assert pclient.delete(f"{V}/{v.id}", headers=emp).status_code == 403

    _role_with(db, "VendorViewer", "vendors.view")
    _make(db, "vv@x.com", ["VendorViewer"])
    vv = _hdr(pclient, "vv@x.com")
    assert pclient.get(f"{V}/{v.id}", headers=vv).status_code == 200
    assert pclient.patch(f"{V}/{v.id}", headers=vv, json={}).status_code == 403
    assert pclient.delete(f"{V}/{v.id}", headers=vv).status_code == 403


def test_gstin_only_edit_rederives_pan(pclient, padmin, db):
    v = _vendor(db, pan="ZZZZZ9999Z")
    r = pclient.patch(f"{V}/{v.id}", headers=padmin, json={"gstin": GSTIN})
    assert r.status_code == 200, r.text
    assert r.json()["pan"] == "AADCD9156G"


def test_clearing_gstin_keeps_pan(pclient, padmin, db):
    v = _vendor(db, gstin=GSTIN, pan="AADCD9156G")
    r = pclient.patch(f"{V}/{v.id}", headers=padmin, json={"gstin": None})
    assert r.status_code == 200, r.text
    assert r.json()["gstin"] is None and r.json()["pan"] == "AADCD9156G"


def test_gstin_pan_mismatch_422_and_match_ok(pclient, padmin, db):
    v = _vendor(db)
    r = pclient.patch(
        f"{V}/{v.id}", headers=padmin, json={"gstin": GSTIN, "pan": "ABCDE1234F"}
    )
    assert r.status_code == 422
    r = pclient.patch(
        f"{V}/{v.id}", headers=padmin, json={"gstin": GSTIN, "pan": "AADCD9156G"}
    )
    assert r.status_code == 200, r.text


def test_delete_race_falls_back_to_deactivate(pclient, padmin, db, monkeypatch):
    import app.vendors.service as svc

    _booked(pclient, padmin)
    v = db.scalars(select(Vendor)).one()
    monkeypatch.setattr(svc, "vendor_usage", lambda db, vid: (0, False))
    r = pclient.delete(f"{V}/{v.id}", headers=padmin)
    assert r.status_code == 200, r.text
    assert r.json() == {"result": "deactivated"}
    db.expire_all()
    assert db.get(Vendor, v.id).status == "inactive"


def test_edit_length_limits_422_at_limit_ok(pclient, padmin, db):
    v = _vendor(db)
    limits = {
        "name": 200, "state": 100, "state_code": 2, "city": 100,
        "pin": 10, "phone": 30, "email": 255,
    }  # fmt: skip
    for field, n in limits.items():
        n_audit = len(list(db.scalars(select(AuditLog))))
        r = pclient.patch(f"{V}/{v.id}", headers=padmin, json={field: "x" * (n + 1)})
        assert r.status_code == 422, (field, r.text)
        assert field in r.json()["detail"]
        db.expire_all()
        assert len(list(db.scalars(select(AuditLog)))) == n_audit
        r = pclient.patch(f"{V}/{v.id}", headers=padmin, json={field: "x" * n})
        assert r.status_code == 200, (field, r.text)


def test_pan_only_edit_validated_against_existing_gstin(pclient, padmin, db):
    v = _vendor(db, gstin=GSTIN, pan="AADCD9156G")
    r = pclient.patch(f"{V}/{v.id}", headers=padmin, json={"pan": "ABCDE1234F"})
    assert r.status_code == 422
    assert "PAN does not match GSTIN" in r.text
    r = pclient.patch(f"{V}/{v.id}", headers=padmin, json={"pan": "AADCD9156G"})
    assert r.status_code == 200, r.text


def test_pan_null_rederived_from_gstin(pclient, padmin, db):
    v = _vendor(db, gstin=GSTIN, pan="AADCD9156G")
    r = pclient.patch(f"{V}/{v.id}", headers=padmin, json={"pan": None})
    assert r.status_code == 200, r.text
    assert r.json()["pan"] == "AADCD9156G"
    w = _vendor(db, name="NoGst", pan="AADCD9156G")
    r = pclient.patch(f"{V}/{w.id}", headers=padmin, json={"pan": None})
    assert r.json()["pan"] is None
