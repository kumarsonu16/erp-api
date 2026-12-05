from decimal import Decimal

from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

P = "/api/crm/products"
STOCK = "/api/crm/stock"


def _admin(client, db):
    _make(db, "a@x.com", ["Admin"])
    return _hdr(client, "a@x.com")


def test_selling_price_create_update_and_stock_row(client, db, seeded):  # noqa: F811
    h = _admin(client, db)
    r = client.post(
        P,
        headers=h,
        json={"name": "SSD", "unit": "nos", "gst_rate": "18", "selling_price": "999.5"},
    )
    assert r.status_code == 201, r.text
    assert Decimal(r.json()["selling_price"]) == Decimal("999.50")
    pid = r.json()["id"]
    r = client.patch(f"{P}/{pid}", headers=h, json={"selling_price": "1200"})
    assert Decimal(r.json()["selling_price"]) == 1200
    assert Decimal(client.get(f"{P}/{pid}", headers=h).json()["selling_price"]) == 1200
    row = next(x for x in client.get(STOCK, headers=h).json() if x["product_id"] == pid)
    assert Decimal(row["selling_price"]) == 1200
    r = client.patch(f"{P}/{pid}", headers=h, json={"selling_price": None})
    assert r.json()["selling_price"] is None


def test_selling_price_negative_422(client, db, seeded):  # noqa: F811
    h = _admin(client, db)
    r = client.post(
        P,
        headers=h,
        json={"name": "SSD", "unit": "nos", "gst_rate": "18", "selling_price": "-1"},
    )
    assert r.status_code == 422
    ok = client.post(P, headers=h, json={"name": "SSD", "unit": "nos", "gst_rate": "0"})
    assert ok.json()["selling_price"] is None
    r = client.patch(
        f"{P}/{ok.json()['id']}", headers=h, json={"selling_price": "1.234"}
    )
    assert r.status_code == 422
    r = client.patch(f"{P}/{ok.json()['id']}", headers=h, json={"selling_price": "-5"})
    assert r.status_code == 422
