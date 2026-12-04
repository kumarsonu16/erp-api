import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.audit.models import AuditLog
from app.inventory.models import Product
from app.inventory.service import main_warehouse, receive_stock
from app.numbering.service import DOC_PREFIXES
from app.rbac.models import Role
from tests.test_product_links import _brand, _cat, _hsn, _product
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

P = "/api/crm/products"
STOCK = "/api/crm/stock"


@pytest.fixture
def admin(client, db, seeded):  # noqa: F811
    _make(db, "tadm@x.com", ["Admin"])
    return _hdr(client, "tadm@x.com")


def _stock(db, p, qty):
    receive_stock(
        db,
        actor=None,
        product=p,
        warehouse=main_warehouse(db),
        qty=Decimal(qty),
        unit_cost=Decimal(10),
        vendor_id=None,
        purchase_invoice_id=None,
    )
    db.commit()


def _unit(db, p):
    """A serial unit row inserted directly (needs an opening stock line)."""
    eid, lid = uuid.uuid4(), uuid.uuid4()
    db.execute(
        text(
            "INSERT INTO opening_stock_entries (id, status, entry_date) "
            "VALUES (:e, 'confirmed', :d)"
        ),
        {"e": eid, "d": date(2026, 4, 1)},
    )
    db.execute(
        text(
            "INSERT INTO opening_stock_lines "
            "(id, entry_id, line_no, product_id, qty, unit_cost) "
            "VALUES (:l, :e, 1, :p, 5, 1)"
        ),
        {"l": lid, "e": eid, "p": p.id},
    )
    db.execute(
        text(
            "INSERT INTO serial_units (id, product_id, serial, status, "
            "opening_stock_line_id) VALUES (:i, :p, 'ABC1', 'in_stock', :l)"
        ),
        {"i": uuid.uuid4(), "p": p.id, "l": lid},
    )
    db.commit()


def test_post_product_minimal_and_full(client, admin, db):
    r = client.post(
        P,
        headers=admin,
        json={"name": "SSD 1TB", "unit": "nos", "gst_rate": "18"},
    )
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["tracking_type"] == "quantity"
    assert d["warranty_months"] is None
    assert d["serials_pending"] == 0 and d["serial_count"] == 0
    b = _brand(db)
    c = _cat(db, "Zz Cat")
    s = _cat(db, "Zz Sub", c)
    h = _hsn(db)
    r = client.post(
        P,
        headers=admin,
        json={
            "name": "Laptop",
            "part_code": " lap  1 ",
            "unit": "nos",
            "gst_rate": "18",
            "hsn_code_id": str(h.id),
            "brand_id": str(b.id),
            "category_id": str(c.id),
            "subcategory_id": str(s.id),
            "tracking_type": "serialized",
            "warranty_months": 36,
        },
    )
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["part_code"] == "LAP 1"
    assert d["tracking_type"] == "serialized" and d["warranty_months"] == 36
    assert d["brand"]["id"] == str(b.id) and d["hsn"]["id"] == str(h.id)
    assert d["category"]["id"] == str(c.id) and d["subcategory"]["id"] == str(s.id)
    log = db.scalar(
        select(AuditLog).where(
            AuditLog.action == "product.created",
            AuditLog.entity_id == uuid.UUID(d["id"]),
        )
    )
    assert log is not None


def test_post_product_part_code_409(client, admin, db):
    _product(db, part_code="DUP-1")
    r = client.post(
        P,
        headers=admin,
        json={"name": "X", "part_code": "dup-1", "unit": "nos", "gst_rate": "18"},
    )
    assert r.status_code == 409


def test_post_product_validation_422(client, admin, db):
    r = client.post(
        P, headers=admin, json={"name": "  ", "unit": "nos", "gst_rate": "18"}
    )
    assert r.status_code == 422
    r = client.post(
        P,
        headers=admin,
        json={
            "name": "X",
            "unit": "nos",
            "gst_rate": "18",
            "brand_id": str(uuid.uuid4()),
        },
    )
    assert r.status_code == 422
    r = client.post(
        P, headers=admin, json={"name": "x" * 301, "unit": "nos", "gst_rate": "18"}
    )
    assert r.status_code == 422


def test_post_product_permission(client, db, seeded):  # noqa: F811
    _make(db, "emp@x.com", ["Employee"])
    _make(db, "pm@x.com", ["Purchase Manager"])
    body = {"name": "Perm", "unit": "nos", "gst_rate": "18"}
    assert (
        client.post(P, headers=_hdr(client, "emp@x.com"), json=body).status_code == 403
    )
    assert (
        client.post(P, headers=_hdr(client, "pm@x.com"), json=body).status_code == 201
    )


def test_switch_to_serialized_pending_equals_on_hand(client, admin, db):
    p = _product(db)
    _stock(db, p, 5)
    r = client.patch(f"{P}/{p.id}", headers=admin, json={"tracking_type": "serialized"})
    assert r.status_code == 200, r.text
    assert r.json()["serials_pending"] == 5
    assert r.json()["serial_count"] == 0


def test_switch_back_blocked_with_units(client, admin, db):
    p = _product(db, tracking_type="serialized")
    _stock(db, p, 5)
    _unit(db, p)
    r = client.get(f"{P}/{p.id}", headers=admin)
    assert r.json()["serial_count"] == 1 and r.json()["serials_pending"] == 4
    r = client.patch(f"{P}/{p.id}", headers=admin, json={"tracking_type": "quantity"})
    assert r.status_code == 409
    assert r.json()["detail"] == "Remove this product's serial numbers first"


def test_switch_back_allowed_without_units(client, admin, db):
    p = _product(db, tracking_type="serialized")
    r = client.patch(f"{P}/{p.id}", headers=admin, json={"tracking_type": "quantity"})
    assert r.status_code == 200
    assert r.json()["tracking_type"] == "quantity"


def test_warranty_months_bounds_422(client, admin, db):
    p = _product(db)
    for bad in (-1, 121):
        r = client.patch(f"{P}/{p.id}", headers=admin, json={"warranty_months": bad})
        assert r.status_code == 422
    r = client.post(
        P,
        headers=admin,
        json={"name": "W", "unit": "nos", "gst_rate": "1", "warranty_months": 121},
    )
    assert r.status_code == 422
    r = client.patch(f"{P}/{p.id}", headers=admin, json={"warranty_months": 120})
    assert r.status_code == 200 and r.json()["warranty_months"] == 120
    r = client.patch(f"{P}/{p.id}", headers=admin, json={"warranty_months": None})
    assert r.json()["warranty_months"] is None


def test_stock_row_tracking_and_pending(client, admin, db):
    p = _product(db, name="Ser", part_code="S-1", tracking_type="serialized")
    q = _product(db, name="Qty", part_code="Q-1")
    _stock(db, p, 5)
    _stock(db, q, 3)
    rows = {r["name"]: r for r in client.get(STOCK, headers=admin).json()}
    assert rows["Ser"]["tracking_type"] == "serialized"
    assert rows["Ser"]["serials_pending"] == 5
    assert rows["Qty"]["tracking_type"] == "quantity"
    assert rows["Qty"]["serials_pending"] == 0


def test_purchase_manager_has_inventory_create_edit(db, seeded):  # noqa: F811
    role = db.scalar(select(Role).where(Role.name == "Purchase Manager"))
    codes = {p.code for p in role.permissions}
    assert {"inventory.create", "inventory.edit"} <= codes


def test_os_prefix_registered():
    assert DOC_PREFIXES["opening_stock"] == "OS"


def test_product_tracking_check_constraint(db):
    with pytest.raises(IntegrityError):
        db.add(Product(name="Bad", unit="nos", tracking_type="weird"))
        db.flush()
