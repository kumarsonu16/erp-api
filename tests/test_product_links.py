from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from app.audit.models import AuditLog
from app.inventory.models import Product
from app.inventory.service import main_warehouse, receive_stock
from app.masters.models import Brand, Category, HsnCode, HsnRate
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

P = "/api/crm/products"
STOCK = "/api/crm/stock"


@pytest.fixture
def admin(client, db, seeded):  # noqa: F811
    _make(db, "ladm@x.com", ["Admin"])
    return _hdr(client, "ladm@x.com")


def _product(db, **kw):
    p = Product(**{"name": "Widget", "part_code": "W-1", "unit": "nos", **kw})
    db.add(p)
    db.commit()
    return p


def _brand(db, name="Zz Brand", status="active"):
    b = Brand(name=name, status=status)
    db.add(b)
    db.commit()
    return b


def _cat(db, name, parent=None, status="active"):
    c = Category(name=name, parent_id=parent.id if parent else None, status=status)
    db.add(c)
    db.commit()
    return c


def _hsn(db, code="84713010", status="active", rate=None):
    h = HsnCode(code=code, kind="hsn", status=status, needs_review=False)
    db.add(h)
    db.flush()
    if rate is not None:
        db.add(
            HsnRate(
                hsn_code_id=h.id,
                gst_rate=Decimal(rate),
                effective_from=date(2017, 7, 1),
            )
        )
    db.commit()
    return h


def _patch(client, hdr, pid, body):
    return client.patch(f"{P}/{pid}", headers=hdr, json=body)


def _err_field(r):
    return r.json()["detail"][0]["loc"][-1]


def test_patch_brand_category_subcategory_hsn(client, admin, db):
    p = _product(db)
    b = _brand(db)
    c = _cat(db, "Zz Cat")
    s = _cat(db, "Zz Sub", c)
    h = _hsn(db)
    r = _patch(
        client,
        admin,
        p.id,
        {
            "brand_id": str(b.id),
            "category_id": str(c.id),
            "subcategory_id": str(s.id),
            "hsn_code_id": str(h.id),
        },
    )
    assert r.status_code == 200, r.text
    db.expire_all()
    p = db.get(Product, p.id)
    assert (p.brand_id, p.category_id, p.subcategory_id, p.hsn_code_id) == (
        b.id,
        c.id,
        s.id,
        h.id,
    )
    log = db.scalars(select(AuditLog).where(AuditLog.action == "product.updated")).one()
    assert log.after["brand_id"] == str(b.id)
    # clearing
    r = _patch(client, admin, p.id, {"brand_id": None, "hsn_code_id": None})
    assert r.status_code == 200, r.text
    assert r.json()["brand"] is None and r.json()["hsn"] is None


def test_subcategory_must_match_category(client, admin, db):
    p = _product(db)
    c1 = _cat(db, "Zz One")
    c2 = _cat(db, "Zz Two")
    s2 = _cat(db, "Zz Two Sub", c2)
    r = _patch(
        client,
        admin,
        p.id,
        {"category_id": str(c1.id), "subcategory_id": str(s2.id)},
    )
    assert r.status_code == 422, r.text
    assert _err_field(r) == "subcategory_id"
    # a top-level category is not a subcategory, and vice versa
    r = _patch(client, admin, p.id, {"subcategory_id": str(c1.id)})
    assert r.status_code == 422 and _err_field(r) == "subcategory_id"
    r = _patch(client, admin, p.id, {"category_id": str(s2.id)})
    assert r.status_code == 422 and _err_field(r) == "category_id"
    db.expire_all()
    assert db.get(Product, p.id).category_id is None


def test_subcategory_fills_category(client, admin, db):
    p = _product(db)
    c = _cat(db, "Zz Parent")
    s = _cat(db, "Zz Child", c)
    r = _patch(client, admin, p.id, {"subcategory_id": str(s.id)})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["category"] == {"id": str(c.id), "name": "Zz Parent"}
    assert d["subcategory"] == {"id": str(s.id), "name": "Zz Child"}
    # changing the category drops a subcategory that no longer belongs to it
    c2 = _cat(db, "Zz Other")
    d = _patch(client, admin, p.id, {"category_id": str(c2.id)}).json()
    assert d["category"]["id"] == str(c2.id) and d["subcategory"] is None


def test_inactive_master_rejected_unless_unchanged(client, admin, db):
    b = _brand(db, "Zz Off", status="inactive")
    h = _hsn(db, "8471", status="inactive")
    c = _cat(db, "Zz Off Cat", status="inactive")
    p = _product(db)
    for field, row in (("brand_id", b), ("hsn_code_id", h), ("category_id", c)):
        r = _patch(client, admin, p.id, {field: str(row.id)})
        assert r.status_code == 422, field
        assert _err_field(r) == field
        assert "inactive" in r.json()["detail"][0]["msg"]
    # missing id -> 422 too
    import uuid

    r = _patch(client, admin, p.id, {"brand_id": str(uuid.uuid4())})
    assert r.status_code == 422 and _err_field(r) == "brand_id"
    # already linked to the now-inactive master: resending it is fine
    p2 = _product(db, part_code="W-2", brand_id=b.id, hsn_code_id=h.id)
    r = _patch(
        client,
        admin,
        p2.id,
        {"brand_id": str(b.id), "hsn_code_id": str(h.id), "name": "Renamed"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Renamed"


def test_detail_returns_refs_and_current_rate(client, admin, db):
    b = _brand(db)
    c = _cat(db, "Zz Cat")
    s = _cat(db, "Zz Sub", c)
    h = _hsn(db, rate="18")
    p = _product(
        db, brand_id=b.id, category_id=c.id, subcategory_id=s.id, hsn_code_id=h.id
    )
    d = client.get(f"{P}/{p.id}", headers=admin).json()
    assert d["brand"] == {"id": str(b.id), "name": "Zz Brand"}
    assert d["category"] == {"id": str(c.id), "name": "Zz Cat"}
    assert d["subcategory"] == {"id": str(s.id), "name": "Zz Sub"}
    assert d["hsn"]["id"] == str(h.id) and d["hsn"]["code"] == "84713010"
    assert Decimal(d["hsn"]["current_rate"]) == 18
    bare = _product(db, part_code="W-9")
    d = client.get(f"{P}/{bare.id}", headers=admin).json()
    assert d["brand"] is d["category"] is d["subcategory"] is d["hsn"] is None


def test_stock_list_brand_category_names(client, admin, db):
    b = _brand(db)
    c = _cat(db, "Zz Cat")
    p = _product(db, brand_id=b.id, category_id=c.id)
    bare = _product(db, part_code="W-2", name="Bare")
    for prod in (p, bare):
        receive_stock(
            db,
            actor=None,
            product=prod,
            warehouse=main_warehouse(db),
            qty=Decimal(1),
            unit_cost=Decimal(1),
            vendor_id=None,
            purchase_invoice_id=None,
        )
    db.commit()
    rows = {r["name"]: r for r in client.get(STOCK, headers=admin).json()}
    assert rows["Widget"]["brand_name"] == "Zz Brand"
    assert rows["Widget"]["category_name"] == "Zz Cat"
    assert rows["Bare"]["brand_name"] is None and rows["Bare"]["category_name"] is None


def test_brand_used_deactivates(client, admin, db):
    b = _brand(db, "Zz Used")
    _product(db, brand_id=b.id)
    r = client.delete(f"/api/crm/brands/{b.id}", headers=admin)
    assert r.json() == {"result": "deactivated"}
    listed = client.get(
        "/api/crm/brands", headers=admin, params={"q": "Zz Used", "status": "all"}
    ).json()
    assert listed["items"][0]["product_count"] == 1


def test_category_used_deactivates(client, admin, db):
    c = _cat(db, "Zz Used Cat")
    s = _cat(db, "Zz Used Sub", c)
    leaf = _cat(db, "Zz Leaf")
    _product(db, category_id=c.id, subcategory_id=s.id)
    _product(db, part_code="W-2", subcategory_id=leaf.id)  # via subcategory only
    r = client.delete(f"/api/crm/categories/{s.id}", headers=admin)
    assert r.json() == {"result": "deactivated"}
    r = client.delete(f"/api/crm/categories/{leaf.id}", headers=admin)
    assert r.json() == {"result": "deactivated"}
    tree = client.get("/api/crm/categories", headers=admin, params={"status": "all"})
    node = next(n for n in tree.json() if n["name"] == "Zz Used Cat")
    assert node["product_count"] == 1
    assert node["children"][0]["product_count"] == 1


def test_hsn_used_deactivates(client, admin, db):
    h = _hsn(db, "8517")
    _product(db, hsn_code_id=h.id)
    r = client.delete(f"/api/crm/hsn/{h.id}", headers=admin)
    assert r.json() == {"result": "deactivated"}


def test_category_tree_shows_inactive_child_under_active_parent(client, admin, db):
    c = _cat(db, "Zz Live Parent")
    _cat(db, "Zz Dead Kid", c, status="inactive")
    _cat(db, "Zz Live Kid", c)
    tree = client.get(
        "/api/crm/categories", headers=admin, params={"status": "inactive"}
    ).json()
    node = next(n for n in tree if n["name"] == "Zz Live Parent")
    assert node["status"] == "active"
    assert [k["name"] for k in node["children"]] == ["Zz Dead Kid"]


def test_counts_use_grouped_queries(client, admin, db):
    """Brand list and category tree issue a fixed number of queries."""
    from sqlalchemy import event

    for i in range(3):
        b = _brand(db, f"Zz Count {i}")
        _product(db, part_code=f"C-{i}", brand_id=b.id)
    stmts: list[str] = []

    def _count(conn, cursor, statement, *a):
        stmts.append(statement)

    eng = db.get_bind()
    event.listen(eng, "before_cursor_execute", _count)
    try:
        client.get("/api/crm/brands", headers=admin, params={"limit": 200})
        n_brands = sum("products" in s for s in stmts)
        stmts.clear()
        client.get("/api/crm/categories", headers=admin)
        n_cats = sum("products" in s for s in stmts)
    finally:
        event.remove(eng, "before_cursor_execute", _count)
    assert n_brands == 1 and n_cats == 1


def test_patch_hsn_text_rejected(client, admin, db):
    p = _product(db)
    assert _patch(client, admin, p.id, {"hsn": "8471"}).status_code == 422


def test_update_product_fk_violation_names_field_not_part_code(
    client, admin, db, monkeypatch
):
    """A master deleted between the check and the flush is a 422 on that field."""
    import app.inventory.service as svc

    p = _product(db)
    b = _brand(db)
    real = svc._check_links

    def check_then_delete(db_, product, fields):
        real(db_, product, fields)
        db_.execute(text("delete from brands where id = :i"), {"i": b.id})

    monkeypatch.setattr(svc, "_check_links", check_then_delete)
    r = _patch(client, admin, p.id, {"brand_id": str(b.id)})
    assert r.status_code == 422, r.text
    assert _err_field(r) == "brand_id"
    assert "part code" not in r.text


def test_part_code_clash_race_still_part_code_message(client, admin, db, monkeypatch):
    import app.inventory.service as svc

    _product(db, name="Other", part_code="DUP-1")
    p = _product(db)
    real = svc._check_links

    def check_then_insert_clash(db_, product, fields):
        real(db_, product, fields)
        db_.execute(
            text("update products set part_code = 'RACE-1' where name = 'Other'")
        )

    monkeypatch.setattr(svc, "_check_links", check_then_insert_clash)
    r = _patch(client, admin, p.id, {"part_code": "race-1"})
    assert r.status_code == 409 and "part code" in r.text
