from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, func, select, text
from testcontainers.community.postgres import PostgresContainer

from alembic import command
from app.audit.models import AuditLog
from app.masters.models import Brand, Category
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

B = "/api/crm/brands"
C = "/api/crm/categories"
API_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture
def admin(client, db, seeded):  # noqa: F811
    _make(db, "madm@x.com", ["Admin"])
    return _hdr(client, "madm@x.com")


def _brand(client, hdr, name="Acme"):
    r = client.post(B, headers=hdr, json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()


def _cat(client, hdr, name, parent_id=None):
    body = {"name": name}
    if parent_id:
        body["parent_id"] = parent_id
    r = client.post(C, headers=hdr, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _audit(db, action):
    return db.scalars(select(AuditLog).where(AuditLog.action == action)).all()


def test_seed_categories_and_brands(client, admin):
    tree = client.get(C, headers=admin).json()
    top = {n["name"]: n for n in tree}
    assert {
        "Computer Components", "Peripherals", "Computers", "Networking", "Furniture",
    } <= set(top)  # fmt: skip
    kids = {c["name"] for c in top["Computer Components"]["children"]}
    assert "Processor" in kids and "CPU Cooler" in kids and len(kids) == 10
    assert len(top["Furniture"]["children"]) == 3
    brands = {b["name"] for b in client.get(B, headers=admin).json()["items"]}
    assert "Cooler Master" in brands and "HP" in brands


def test_brand_crud_and_audit(client, db, admin):
    b = _brand(client, admin, "  Zebra ")
    assert b["name"] == "Zebra" and b["status"] == "active"
    assert _audit(db, "brand.created")
    r = client.patch(
        f"{B}/{b['id']}", headers=admin, json={"name": "Zebra X", "status": "inactive"}
    )
    assert r.status_code == 200 and r.json()["status"] == "inactive"
    assert _audit(db, "brand.updated")
    assert client.get(f"{B}/{b['id']}", headers=admin).json()["name"] == "Zebra X"
    assert client.get(f"{B}/{b['id']}/x", headers=admin).status_code == 404
    r = client.delete(f"{B}/{b['id']}", headers=admin)
    assert r.json() == {"result": "deleted"}
    assert _audit(db, "brand.deleted")
    assert client.get(f"{B}/{b['id']}", headers=admin).status_code == 404


def test_brand_blank_or_long_name_422(client, admin):
    assert client.post(B, headers=admin, json={"name": "  "}).status_code == 422
    assert client.post(B, headers=admin, json={"name": "x" * 101}).status_code == 422
    assert client.post(B, headers=admin, json={"name": "a", "zz": 1}).status_code == 422


def test_brand_duplicate_case_insensitive_409(client, admin):
    _brand(client, admin, "Zed")
    r = client.post(B, headers=admin, json={"name": "ZED"})
    assert r.status_code == 409
    other = _brand(client, admin, "Zee")
    r = client.patch(f"{B}/{other['id']}", headers=admin, json={"name": "zed"})
    assert r.status_code == 409
    # seeded "HP": renaming to "hp" differently-cased is a clash too
    r = client.post(B, headers=admin, json={"name": "hp"})
    assert r.status_code == 409


def test_brand_list_q_status_paging(client, db, admin):
    for n in ("Qa One", "Qa Two", "Qa Three"):
        _brand(client, admin, n)
    off = _brand(client, admin, "Qa Off")
    client.patch(f"{B}/{off['id']}", headers=admin, json={"status": "inactive"})
    r = client.get(B, headers=admin, params={"q": "qa"}).json()
    assert r["total"] == 3 and len(r["items"]) == 3  # default status=active
    r = client.get(B, headers=admin, params={"q": "qa", "status": "all"}).json()
    assert r["total"] == 4
    r = client.get(B, headers=admin, params={"q": "qa", "status": "inactive"}).json()
    assert [i["name"] for i in r["items"]] == ["Qa Off"]
    r = client.get(
        B, headers=admin, params={"q": "qa", "status": "all", "limit": 2, "offset": 2}
    ).json()
    assert r["total"] == 4 and len(r["items"]) == 2
    assert r["items"][0]["product_count"] == 0


def test_brand_delete_unused_hard_deletes(client, db, admin):
    b = _brand(client, admin, "Gone")
    assert client.delete(f"{B}/{b['id']}", headers=admin).json()["result"] == "deleted"
    assert (
        db.scalar(select(func.count()).select_from(Brand).where(Brand.name == "Gone"))
        == 0
    )


def test_brand_in_use_deactivates(client, db, admin, monkeypatch):
    from app.masters import service

    monkeypatch.setattr(service, "brand_in_use", lambda db, i: True)
    b = _brand(client, admin, "Kept")
    r = client.delete(f"{B}/{b['id']}", headers=admin)
    assert r.json() == {"result": "deactivated"}
    assert _audit(db, "brand.deactivated")
    assert client.get(f"{B}/{b['id']}", headers=admin).json()["status"] == "inactive"


def test_category_tree_shape(client, admin):
    p = _cat(client, admin, "Zz Parent")
    _cat(client, admin, "Zz Kid B", p["id"])
    _cat(client, admin, "Zz Kid A", p["id"])
    tree = client.get(C, headers=admin).json()
    node = next(n for n in tree if n["name"] == "Zz Parent")
    assert set(node) == {"id", "name", "status", "product_count", "children"}
    assert [c["name"] for c in node["children"]] == ["Zz Kid A", "Zz Kid B"]
    assert node["children"][0]["children"] == []
    assert node["product_count"] == 0
    # status filter
    client.patch(
        f"{C}/{node['children'][0]['id']}", headers=admin, json={"status": "inactive"}
    )
    t = client.get(C, headers=admin, params={"status": "active"}).json()
    n = next(n for n in t if n["name"] == "Zz Parent")
    assert [c["name"] for c in n["children"]] == ["Zz Kid B"]
    t = client.get(C, headers=admin, params={"status": "all"}).json()
    n = next(n for n in t if n["name"] == "Zz Parent")
    assert len(n["children"]) == 2


def test_subcategory_create_under_category(client, db, admin):
    p = _cat(client, admin, "Zz P")
    k = _cat(client, admin, "Zz K", p["id"])
    assert k["parent_id"] == p["id"]
    assert _audit(db, "category.created")
    r = client.post(
        C,
        headers=admin,
        json={"name": "x", "parent_id": "00000000-0000-0000-0000-000000000001"},
    )
    assert r.status_code == 422


def test_third_level_rejected_422(client, admin):
    p = _cat(client, admin, "Zz P")
    k = _cat(client, admin, "Zz K", p["id"])
    r = client.post(C, headers=admin, json={"name": "Deep", "parent_id": k["id"]})
    assert r.status_code == 422
    assert "parent_id" in str(r.json()["detail"])


def test_category_with_children_cannot_become_child_422(client, admin):
    p = _cat(client, admin, "Zz P")
    _cat(client, admin, "Zz K", p["id"])
    q = _cat(client, admin, "Zz Q")
    r = client.patch(f"{C}/{p['id']}", headers=admin, json={"parent_id": q["id"]})
    assert r.status_code == 422
    # a childless one can move; and cannot be its own parent
    r = client.patch(f"{C}/{q['id']}", headers=admin, json={"parent_id": p["id"]})
    assert r.status_code == 200 and r.json()["parent_id"] == p["id"]
    r = client.patch(f"{C}/{p['id']}", headers=admin, json={"parent_id": p["id"]})
    assert r.status_code == 422


def test_category_duplicate_name_same_parent_409(client, admin):
    p1 = _cat(client, admin, "Zz P1")
    p2 = _cat(client, admin, "Zz P2")
    _cat(client, admin, "Same", p1["id"])
    r = client.post(C, headers=admin, json={"name": "SAME", "parent_id": p1["id"]})
    assert r.status_code == 409
    _cat(client, admin, "Same", p2["id"])  # different parent is fine
    r = client.post(C, headers=admin, json={"name": "zz p1"})
    assert r.status_code == 409  # top level clash, case-insensitive
    k = _cat(client, admin, "Other", p1["id"])
    r = client.patch(f"{C}/{k['id']}", headers=admin, json={"name": "same"})
    assert r.status_code == 409


def test_delete_category_with_children_409(client, db, admin):
    p = _cat(client, admin, "Zz P")
    k = _cat(client, admin, "Zz K", p["id"])
    r = client.delete(f"{C}/{p['id']}", headers=admin)
    assert r.status_code == 409
    assert r.json()["detail"] == "Delete or move its subcategories first"
    assert client.delete(f"{C}/{k['id']}", headers=admin).json() == {
        "result": "deleted"
    }
    assert client.delete(f"{C}/{p['id']}", headers=admin).json() == {
        "result": "deleted"
    }
    assert _audit(db, "category.deleted")
    assert (
        db.scalar(
            select(func.count()).select_from(Category).where(Category.name == "Zz P")
        )
        == 0
    )


def test_category_in_use_deactivates(client, db, admin, monkeypatch):
    from app.masters import service

    monkeypatch.setattr(service, "category_in_use", lambda db, i: True)
    p = _cat(client, admin, "Zz P")
    assert client.delete(f"{C}/{p['id']}", headers=admin).json() == {
        "result": "deactivated"
    }
    assert _audit(db, "category.deactivated")


def test_in_use_helpers_false_when_unreferenced(db):
    import uuid

    from app.masters.service import brand_in_use, category_in_use, hsn_in_use

    i = uuid.uuid4()
    assert (
        not brand_in_use(db, i) and not category_in_use(db, i) and not hsn_in_use(db, i)
    )


def test_permissions(client, db, seeded):  # noqa: F811
    _make(db, "emp@x.com", ["Employee"])
    emp = _hdr(client, "emp@x.com")
    assert client.post(B, headers=emp, json={"name": "N"}).status_code == 403
    assert client.post(C, headers=emp, json={"name": "N"}).status_code == 403
    assert client.get(B, headers=emp).status_code == 403
    assert client.get(C, headers=emp).status_code == 403
    # only products.edit: can read pickers, not write
    from app.rbac.models import Role

    role = Role(name="Picker", is_system=False)
    db.add(role)
    db.flush()
    from app.rbac.models import Permission

    perm = db.scalar(select(Permission).where(Permission.code == "products.edit"))
    role.permissions.append(perm)
    db.commit()
    from app.rbac.service import set_user_roles

    u = _make(db, "pick@x.com")
    set_user_roles(db, u, [role.id])
    db.commit()
    pk = _hdr(client, "pick@x.com")
    assert client.get(B, headers=pk).status_code == 200
    assert client.get(C, headers=pk).status_code == 200
    assert client.post(B, headers=pk, json={"name": "N"}).status_code == 403
    assert (
        client.delete(f"{B}/{__import__('uuid').uuid4()}", headers=pk).status_code
        == 403
    )


def test_migration_0015_up_down_up() -> None:
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "head")
        eng = create_engine(url)
        try:
            with eng.connect() as c:
                n = c.scalar(text("select count(*) from brands"))
                assert n >= 10
        finally:
            eng.dispose()
        command.downgrade(cfg, "0014")
        eng = create_engine(url)
        try:
            with eng.connect() as c:
                gone = c.scalar(text("select to_regclass('public.brands')"))
                assert gone is None
        finally:
            eng.dispose()
        command.upgrade(cfg, "head")
        eng = create_engine(url)
        try:
            with eng.connect() as c:
                assert c.scalar(text("select count(*) from categories")) >= 30
                assert c.scalar(text("select count(*) from hsn_rates")) == 0
        finally:
            eng.dispose()


def _prod(db, **kw):
    from app.inventory.models import Product

    p = Product(name="Pw", unit="nos", **kw)
    db.add(p)
    db.commit()
    return p


def _pair(db, p):
    db.expire_all()
    from app.inventory.models import Product

    p = db.get(Product, p.id)
    return (
        str(p.category_id) if p.category_id else None,
        str(p.subcategory_id) if p.subcategory_id else None,
    )


def _prod_audits(db, p):
    return [a for a in _audit(db, "product.updated") if a.entity_id == p.id]


def test_move_subcategory_to_other_parent_cascades_products(client, db, admin):
    a = _cat(client, admin, "Zz A")
    b = _cat(client, admin, "Zz B")
    k = _cat(client, admin, "Zz K", a["id"])
    p = _prod(db, category_id=a["id"], subcategory_id=k["id"], part_code="M1")
    r = client.patch(f"{C}/{k['id']}", headers=admin, json={"parent_id": b["id"]})
    assert r.status_code == 200, r.text
    assert _pair(db, p) == (b["id"], k["id"])
    [log] = _prod_audits(db, p)
    assert log.after == {"category_id": b["id"]}


def test_promote_subcategory_to_top_level_cascades_products(client, db, admin):
    a = _cat(client, admin, "Zz A")
    k = _cat(client, admin, "Zz K", a["id"])
    p = _prod(db, category_id=a["id"], subcategory_id=k["id"], part_code="M2")
    r = client.patch(f"{C}/{k['id']}", headers=admin, json={"parent_id": None})
    assert r.status_code == 200, r.text
    assert _pair(db, p) == (k["id"], None)
    [log] = _prod_audits(db, p)
    assert log.after == {"category_id": k["id"], "subcategory_id": None}


def test_demote_leaf_category_under_parent_cascades_products(client, db, admin):
    a = _cat(client, admin, "Zz A")
    q = _cat(client, admin, "Zz Q")
    p = _prod(db, category_id=q["id"], part_code="M3")
    other = _prod(db, category_id=a["id"], part_code="M4")
    r = client.patch(f"{C}/{q['id']}", headers=admin, json={"parent_id": a["id"]})
    assert r.status_code == 200, r.text
    assert _pair(db, p) == (a["id"], q["id"])
    assert _pair(db, other) == (a["id"], None)
    [log] = _prod_audits(db, p)
    assert log.after == {"category_id": a["id"], "subcategory_id": q["id"]}
    assert _prod_audits(db, other) == []
