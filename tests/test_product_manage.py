import uuid
from decimal import Decimal

from sqlalchemy import select

from app.audit.models import AuditLog
from app.inventory.models import Product, StockMovement
from app.inventory.service import main_warehouse
from app.purchases.models import PurchaseInvoice
from tests.purchase_fixtures import URL, upload
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401
from tests.test_vendor_manage import _booked

P = "/api/crm/products"
STOCK = "/api/crm/stock"


def _product(db, **kw):
    p = Product(**{"name": "Widget", "part_code": "W-1", **kw})
    db.add(p)
    db.commit()
    return p


def _movement(db, p):
    db.add(
        StockMovement(
            product_id=p.id,
            warehouse_id=main_warehouse(db).id,
            type="purchase_receipt",
            qty=1,
            unit_cost=1,
        )
    )
    db.commit()


def test_product_detail_with_movements(pclient, padmin, db):
    _booked(pclient, padmin, cancel=True)
    p = db.scalars(select(Product)).one()
    r = pclient.get(f"{P}/{p.id}", headers=padmin)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["part_code"] == "CF-9010052-WW" and d["status"] == "active"
    assert Decimal(d["on_hand"]) == 0
    assert d["can_delete"] is False
    # The test session is one outer transaction, so both rows share now();
    # ordering is asserted with explicit timestamps in the next test.
    by_type = {m["type"]: m for m in d["movements"]}
    assert set(by_type) == {"purchase_return", "purchase_receipt"}
    ret, rec = by_type["purchase_return"], by_type["purchase_receipt"]
    assert Decimal(ret["qty"]) == -1 and Decimal(rec["qty"]) == 1
    assert rec["vendor_name"] == "Digit Computers Pvt Ltd"
    assert rec["invoice_number"] == "PI/26-27/00001"
    assert rec["invoice_id"] == ret["invoice_id"] is not None


def test_product_movements_newest_first_capped_at_20(pclient, padmin, db):
    from datetime import UTC, datetime, timedelta

    p = _product(db)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(25):
        db.add(
            StockMovement(
                product_id=p.id,
                warehouse_id=main_warehouse(db).id,
                type="purchase_receipt",
                qty=i + 1,
                unit_cost=1,
                created_at=base + timedelta(hours=i),
            )
        )
    db.commit()
    ms = pclient.get(f"{P}/{p.id}", headers=padmin).json()["movements"]
    assert [Decimal(m["qty"]) for m in ms] == [Decimal(n) for n in range(25, 5, -1)]


def test_product_detail_unused_and_404(pclient, padmin, db):
    p = _product(db)
    d = pclient.get(f"{P}/{p.id}", headers=padmin).json()
    assert d["can_delete"] is True and d["movements"] == []
    assert Decimal(d["on_hand"]) == 0 and Decimal(d["avg_cost"]) == 0
    assert pclient.get(f"{P}/{uuid.uuid4()}", headers=padmin).status_code == 404


def test_patch_product_fields_and_audit(pclient, padmin, db):
    p = _product(db, hsn="1234")
    r = pclient.patch(
        f"{P}/{p.id}",
        headers=padmin,
        json={
            "name": "Widget 2",
            "part_code": " w  9 ",
            "gst_rate": "18",
            "unit": "nos",
            "status": "inactive",
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["name"] == "Widget 2" and d["part_code"] == "W 9"
    assert Decimal(d["gst_rate"]) == 18 and d["status"] == "inactive"
    assert d["hsn"] == "1234"
    log = db.scalars(select(AuditLog).where(AuditLog.action == "product.updated")).one()
    assert set(log.before) == {"name", "part_code", "gst_rate", "status"}
    assert log.before["name"] == "Widget" and log.after["name"] == "Widget 2"
    assert log.after["part_code"] == "W 9"


def test_patch_product_part_code_clash_409(pclient, padmin, db):
    _product(db, name="Other", part_code="X-1")
    p = _product(db)
    r = pclient.patch(
        f"{P}/{p.id}", headers=padmin, json={"name": "Changed", "part_code": "x-1"}
    )
    assert r.status_code == 409
    db.expire_all()
    assert db.get(Product, p.id).name == "Widget"
    assert db.get(Product, p.id).part_code == "W-1"
    assert not db.scalars(
        select(AuditLog).where(AuditLog.action == "product.updated")
    ).all()


def test_patch_product_gst_rate_out_of_range_422(pclient, padmin, db):
    p = _product(db)
    for bad in ("101", "-1"):
        r = pclient.patch(f"{P}/{p.id}", headers=padmin, json={"gst_rate": bad})
        assert r.status_code == 422, bad


def test_patch_product_rejects_on_hand_422(pclient, padmin, db):
    p = _product(db)
    for body in ({"on_hand": 5}, {"avg_cost": 5}):
        assert (
            pclient.patch(f"{P}/{p.id}", headers=padmin, json=body).status_code == 422
        )


def test_delete_unused_product_deletes(pclient, padmin, db):
    p = _product(db)
    pid = p.id
    r = pclient.delete(f"{P}/{pid}", headers=padmin)
    assert r.status_code == 200 and r.json() == {"result": "deleted"}
    db.expire_all()
    assert db.get(Product, pid) is None
    assert db.scalars(
        select(AuditLog).where(AuditLog.action == "product.deleted")
    ).one()


def test_delete_product_with_movements_deactivates(pclient, padmin, db):
    _booked(pclient, padmin)
    p = db.scalars(select(Product)).one()
    r = pclient.delete(f"{P}/{p.id}", headers=padmin)
    assert r.json() == {"result": "deactivated"}
    db.expire_all()
    assert db.get(Product, p.id).status == "inactive"
    assert db.scalars(
        select(AuditLog).where(AuditLog.action == "product.deactivated")
    ).one()


def test_delete_product_with_movement_only_deactivates(pclient, padmin, db):
    p = _product(db)
    _movement(db, p)
    assert pclient.delete(f"{P}/{p.id}", headers=padmin).json() == {
        "result": "deactivated"
    }


def test_delete_race_falls_back_to_deactivate(pclient, padmin, db, monkeypatch):
    import app.inventory.service as svc

    _booked(pclient, padmin)
    p = db.scalars(select(Product)).one()
    monkeypatch.setattr(svc, "product_in_use", lambda db, pid: False)
    r = pclient.delete(f"{P}/{p.id}", headers=padmin)
    assert r.status_code == 200, r.text
    assert r.json() == {"result": "deactivated"}
    db.expire_all()
    assert db.get(Product, p.id).status == "inactive"


def test_stock_list_hides_inactive_by_default(pclient, padmin, db):
    _booked(pclient, padmin)
    p = db.scalars(select(Product)).one()
    rows = pclient.get(STOCK, headers=padmin).json()
    assert [r["status"] for r in rows] == ["active"]
    pclient.delete(f"{P}/{p.id}", headers=padmin)
    assert pclient.get(STOCK, headers=padmin).json() == []
    rows = pclient.get(f"{STOCK}?include_inactive=true", headers=padmin).json()
    assert len(rows) == 1 and rows[0]["status"] == "inactive"


def test_inactive_product_still_matches_and_flagged(pclient, padmin, db):
    _product(db, name="Chair", part_code="CF-9010052-WW", status="inactive")
    b = upload(pclient, padmin).json()
    [ln] = b["lines"]
    assert ln["matched_by"] == "part_code" and ln["inactive"] is True
    r = pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin)
    assert r.status_code == 200, r.text
    assert len(db.scalars(select(Product)).all()) == 1


def test_active_product_not_flagged_inactive(pclient, padmin, db):
    _product(db, name="Chair", part_code="CF-9010052-WW")
    b = upload(pclient, padmin).json()
    assert b["lines"][0]["inactive"] is False


def test_saved_choice_of_deleted_product_is_auto(pclient, padmin, db):
    p = _product(db, name="Chosen", part_code="ZZ-9")
    b = upload(pclient, padmin).json()
    r = pclient.put(
        f"{URL}/{b['id']}",
        headers=padmin,
        json={
            "data": b["data"],
            "vendor_id": None,
            "new_vendor": False,
            "line_product_ids": [str(p.id)],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["lines"][0]["matched_by"] == "chosen"
    assert pclient.delete(f"{P}/{p.id}", headers=padmin).json() == {"result": "deleted"}
    g = pclient.get(f"{URL}/{b['id']}", headers=padmin)
    assert g.status_code == 200, g.text
    assert g.json()["lines"][0]["product_id"] is None
    r = pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin)
    assert r.status_code == 200, r.text
    inv = db.get(PurchaseInvoice, uuid.UUID(b["id"]))
    assert inv.status == "confirmed"


def test_permissions(pclient, padmin, db, seeded):  # noqa: F811
    p = _product(db)
    _make(db, "emp@x.com", ["Employee"])
    emp = _hdr(pclient, "emp@x.com")
    assert pclient.get(f"{P}/{p.id}", headers=emp).status_code == 200
    assert pclient.patch(f"{P}/{p.id}", headers=emp, json={}).status_code == 403
    assert pclient.delete(f"{P}/{p.id}", headers=emp).status_code == 403


def test_patch_product_over_long_fields_422(pclient, padmin, db):
    p = _product(db)
    for key, limit in (("name", 300), ("part_code", 100), ("hsn", 20), ("unit", 20)):
        r = pclient.patch(f"{P}/{p.id}", headers=padmin, json={key: "A" * (limit + 1)})
        assert r.status_code == 422, key
        ok = pclient.patch(f"{P}/{p.id}", headers=padmin, json={key: "B" * limit})
        assert ok.status_code == 200, key
    assert (
        len(
            db.scalars(
                select(AuditLog).where(AuditLog.action == "product.updated")
            ).all()
        )
        == 4
    )
