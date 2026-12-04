from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.inventory.models import StockBalance, StockMovement
from app.inventory.service import (
    create_product,
    find_product_by_part_code,
    main_warehouse,
    normalise_part_code,
    receive_stock,
)
from app.vendors.models import Vendor
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401


def _product(db, part_code="P-1"):
    p = create_product(
        db,
        actor=None,
        name="Widget",
        part_code=part_code,
        hsn_code_id=None,
        unit="nos",
        gst_rate=Decimal("18.00"),
    )
    db.commit()
    return p


def _recv(db, p, qty, cost, vendor_id=None):
    m = receive_stock(
        db,
        actor=None,
        product=p,
        warehouse=main_warehouse(db),
        qty=Decimal(qty),
        unit_cost=Decimal(cost),
        vendor_id=vendor_id,
        purchase_invoice_id=None,
    )
    db.commit()
    return m


def _balance(db, p):
    return db.scalar(
        select(StockBalance).where(
            StockBalance.product_id == p.id,
            StockBalance.warehouse_id == main_warehouse(db).id,
        )
    )


def test_receive_creates_movement_and_balance(db):
    p = _product(db)
    _recv(db, p, "2", "100")
    b = _balance(db, p)
    assert b.on_hand == Decimal(2)
    assert b.avg_cost == Decimal("100.0000")
    moves = list(
        db.scalars(select(StockMovement).where(StockMovement.product_id == p.id))
    )
    assert len(moves) == 1
    assert moves[0].type == "purchase_receipt"


def test_weighted_average(db):
    p = _product(db)
    _recv(db, p, "2", "100")
    _recv(db, p, "1", "130")
    b = _balance(db, p)
    assert b.on_hand == Decimal(3)
    assert b.avg_cost == Decimal("110.0000")


def test_movements_append_only(db):
    p = _product(db)
    _recv(db, p, "2", "100")
    with pytest.raises(DBAPIError), db.begin_nested():
        db.execute(text("UPDATE stock_movements SET qty=5"))


@pytest.mark.parametrize("qty", ["0", "-1"])
def test_receive_rejects_nonpositive(db, qty):
    p = _product(db)
    with pytest.raises(ValueError):
        _recv(db, p, qty, "100")
    assert db.scalar(select(func.count()).select_from(StockMovement)) == 0
    assert _balance(db, p) is None


def test_part_code_match(db):
    p = _product(db, "CF-9010052-WW")
    assert find_product_by_part_code(db, " cf-9010052-ww ").id == p.id
    assert find_product_by_part_code(db, "nope") is None
    assert find_product_by_part_code(db, "  ") is None
    assert normalise_part_code("  a   b ") == "A B"
    assert normalise_part_code("") is None


def test_stock_list(client, db, seeded):  # noqa: F811
    v = Vendor(name="Acme")
    db.add(v)
    db.commit()
    p = _product(db)
    _recv(db, p, "2", "100", vendor_id=v.id)
    _make(db, "a@x.com", ["Admin"])
    _make(db, "e@x.com", ["Employee"])
    r = client.get("/api/crm/stock", headers=_hdr(client, "a@x.com"))
    assert r.status_code == 200
    row = next(x for x in r.json() if x["product_id"] == str(p.id))
    assert row["last_vendor_name"] == "Acme"
    assert row["part_code"] == "P-1"
    assert Decimal(row["on_hand"]) == 2
    assert Decimal(row["avg_cost"]) == 100
    assert (
        client.get("/api/crm/stock", headers=_hdr(client, "e@x.com")).status_code == 200
    )
    assert client.get("/api/crm/stock").status_code == 401


def test_stock_list_includes_zero_stock_product(client, db, seeded):  # noqa: F811
    p = _product(db, part_code="NOSTOCK")
    _make(db, "a@x.com", ["Admin"])
    r = client.get("/api/crm/stock", headers=_hdr(client, "a@x.com"))
    row = next(x for x in r.json() if x["product_id"] == str(p.id))
    assert Decimal(row["on_hand"]) == 0 and Decimal(row["avg_cost"]) == 0


def test_product_search(client, db, seeded):  # noqa: F811
    from sqlalchemy import select as _select

    from app.rbac.models import Permission, Role

    a = _product(db, part_code="AB-1")
    b = _product(db, part_code="100%_X")
    a.name, b.name = "Alpha SSD", "Beta cable"
    db.commit()
    _make(db, "a@x.com", ["Admin"])
    _make(db, "e@x.com", ["Employee"])
    role = Role(name="only-create")
    role.permissions = list(
        db.scalars(_select(Permission).where(Permission.code == "inventory.create"))
    )
    db.add(role)
    db.commit()
    _make(db, "c@x.com", ["only-create"])
    _make(db, "n@x.com", [])
    ha = _hdr(client, "a@x.com")
    url = "/api/crm/products"

    rows = client.get(url, headers=ha).json()  # zero-stock products are found
    assert {r["name"] for r in rows} >= {"Alpha SSD", "Beta cable"}
    assert rows == sorted(rows, key=lambda r: r["name"])
    assert set(rows[0]) == {"id", "name", "part_code", "tracking_type", "status"}
    names = [r["name"] for r in client.get(url, headers=ha, params={"q": "ssd"}).json()]
    assert names == ["Alpha SSD"]
    assert [
        r["name"] for r in client.get(url, headers=ha, params={"q": "ab-"}).json()
    ] == ["Alpha SSD"]
    assert (
        client.get(url, headers=ha, params={"q": "%"}).json()[0]["name"] == "Beta cable"
    )
    assert len(client.get(url, headers=ha, params={"q": "%"}).json()) == 1
    assert len(client.get(url, headers=ha, params={"q": "_"}).json()) == 1
    assert client.get(url, headers=ha, params={"limit": 1}).json().__len__() == 1
    assert client.get(url, headers=ha, params={"limit": 101}).status_code == 422
    b.status = "inactive"
    db.commit()
    assert "Beta cable" not in [r["name"] for r in client.get(url, headers=ha).json()]
    assert "Beta cable" in [
        r["name"] for r in client.get(url, headers=ha, params={"status": "all"}).json()
    ]

    assert client.get(url, headers=_hdr(client, "e@x.com")).status_code == 200
    assert client.get(url, headers=_hdr(client, "c@x.com")).status_code == 200
    assert client.get(url, headers=_hdr(client, "n@x.com")).status_code == 403
    assert client.get(url).status_code == 401
