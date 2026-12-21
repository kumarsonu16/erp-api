"""Stock in/out report and the product movement history date filter."""

import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.inventory.service import main_warehouse, receive_stock, remove_stock
from tests.test_opening_stock import _product, _user_with
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401
from tests.test_stock_adjustments import _confirm, _draft, _ln

R = "/api/crm/stock-report"
D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    user = _make(db, "sradm@x.com", ["Admin"])
    return SimpleNamespace(user=user, hdr=_hdr(client, "sradm@x.com"))


def _in(db, p, qty, cost, **kw):
    receive_stock(
        db,
        actor=None,
        product=p,
        warehouse=main_warehouse(db),
        qty=D(qty),
        unit_cost=D(cost),
        vendor_id=None,
        purchase_invoice_id=None,
        **kw,
    )
    db.commit()


def _out(db, p, qty, cost, **kw):
    remove_stock(
        db,
        actor=None,
        product=p,
        warehouse=main_warehouse(db),
        qty=D(qty),
        unit_cost=D(cost),
        vendor_id=None,
        purchase_invoice_id=None,
        **kw,
    )
    db.commit()


def _adjust(client, ctx, p, direction, qty, cost=None):
    a = _draft(client, ctx, [_ln(p, direction, qty, cost)])
    assert _confirm(client, ctx, a["id"]).status_code == 200
    return a


def _backdate(db, pid, when):
    # movements are append-only; lift the guard just for this update
    db.execute(text("SET LOCAL session_replication_role = replica"))
    db.execute(
        text(
            "update stock_movements set created_at = cast(:w as timestamptz) where product_id = :p"
        ),
        {"w": when, "p": pid},
    )
    db.commit()


def _row(client, ctx, pid, **params):
    r = client.get(R, headers=ctx.hdr, params=params)
    assert r.status_code == 200, r.text
    return next((i for i in r.json()["items"] if i["product_id"] == str(pid)), None)


def test_report_rows(client, ctx, db):
    p = _product(db, "Widget")
    _in(db, p, "10", "100")
    _out(db, p, "3", "100", movement_type="sales_dispatch")
    _adjust(client, ctx, p, "in", "2", "100")
    _adjust(client, ctx, p, "out", "1")
    row = _row(client, ctx, p.id)
    assert D(row["opening_qty"]) == 0
    assert D(row["in_qty"]) == 12
    assert D(row["out_qty"]) == 4
    assert D(row["closing_qty"]) == 8
    assert D(row["closing_value"]) == 800
    assert D(row["in_by_kind"]["purchase"]) == 10
    assert D(row["in_by_kind"]["adjustment"]) == 2
    assert D(row["out_by_kind"]["sale"]) == 3
    assert D(row["out_by_kind"]["adjustment"]) == 1
    assert D(row["out_by_kind"]["purchase_return"]) == 0


def test_cancel_reversals_net_into_same_kind(client, ctx, db):
    p = _product(db, "Rev")
    _in(db, p, "10", "50")
    _out(db, p, "4", "50", movement_type="sales_dispatch")
    _in(db, p, "4", "50", movement_type="sales_cancel")
    _in(db, p, "5", "50", movement_type="sales_return")
    _out(db, p, "2", "50", movement_type="purchase_return")
    row = _row(client, ctx, p.id)
    assert D(row["out_by_kind"]["sale"]) == 4
    assert D(row["in_by_kind"]["sale"]) == 4
    assert D(row["in_by_kind"]["sale_return"]) == 5
    assert D(row["out_by_kind"]["purchase_return"]) == 2
    assert D(row["closing_qty"]) == 13


def test_opening_and_closing(client, ctx, db):
    p = _product(db, "Old")
    _in(db, p, "10", "100")
    _backdate(db, p.id, "2026-11-01T06:00:00+00:00")
    _in(db, p, "5", "100")
    _out(db, p, "2", "100", movement_type="sales_dispatch")
    row = _row(client, ctx, p.id, **{"from": "2026-12-01"})
    assert D(row["opening_qty"]) == 10
    assert D(row["in_qty"]) == 5
    assert D(row["out_qty"]) == 2
    assert D(row["closing_qty"]) == 13
    # period entirely before the later movements
    row = _row(client, ctx, p.id, to="2026-11-30")
    assert D(row["closing_qty"]) == 10
    assert D(row["in_qty"]) == 10
    # period after everything: all opening
    row = _row(client, ctx, p.id, **{"from": "2027-01-01"})
    assert D(row["opening_qty"]) == 13
    assert D(row["in_qty"]) == 0 and D(row["closing_qty"]) == 13


def test_ist_day_boundary(client, ctx, db):
    p = _product(db, "Edge")
    _in(db, p, "4", "10")
    # 20:00 UTC on 30 Nov is 01:30 IST on 1 Dec
    _backdate(db, p.id, "2026-11-30T20:00:00+00:00")
    row = _row(client, ctx, p.id, **{"from": "2026-12-01", "to": "2026-12-01"})
    assert D(row["in_qty"]) == 4
    assert _row(client, ctx, p.id, to="2026-11-30") is None


def test_filters_and_totals(client, ctx, db):
    a = _product(db, "Alpha Disk")
    b = _product(db, "Beta Card")
    a.part_code = "AL-1"
    _in(db, a, "10", "10")
    _in(db, b, "5", "20")
    r = client.get(R, headers=ctx.hdr, params={"q": "alpha"})
    assert [i["name"] for i in r.json()["items"]] == ["Alpha Disk"]
    assert r.json()["total"] == 1
    r = client.get(R, headers=ctx.hdr, params={"q": "AL-1"})
    assert r.json()["total"] == 1
    r = client.get(R, headers=ctx.hdr)
    body = r.json()
    assert body["total"] == 2
    assert D(body["totals"]["in_qty"]) == 15
    assert D(body["totals"]["closing_value"]) == 200
    r = client.get(R, headers=ctx.hdr, params={"limit": 1, "offset": 1})
    body = r.json()
    assert len(body["items"]) == 1 and body["total"] == 2
    assert D(body["totals"]["in_qty"]) == 15  # totals cover all matches
    r = client.get(R, headers=ctx.hdr, params={"category_id": str(uuid.uuid4())})
    assert r.json()["total"] == 0


def test_csv(client, ctx, db):
    p = _product(db, "Csv Item")
    _in(db, p, "3", "10")
    r = client.get(R + ".csv", headers=ctx.hdr)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "filename=" in r.headers["content-disposition"]
    lines = r.text.strip().splitlines()
    assert lines[0].startswith("Product,Part code,Opening")
    assert any(ln.startswith("Csv Item,") for ln in lines[1:])


def test_movements_date_filter(client, ctx, db):
    p = _product(db, "Hist")
    _in(db, p, "10", "100")
    _backdate(db, p.id, "2026-11-01T06:00:00+00:00")
    a = _adjust(client, ctx, p, "in", "2", "100")
    url = f"/api/crm/products/{p.id}"
    allm = client.get(url, headers=ctx.hdr).json()["movements"]
    assert len(allm) == 2
    adj = next(m for m in allm if m["type"] == "manual_adjustment")
    assert adj["stock_adjustment_id"] == a["id"]
    assert adj["stock_adjustment_number"].startswith("SA/")
    only_old = client.get(url, headers=ctx.hdr, params={"to": "2026-11-30"}).json()
    assert [m["type"] for m in only_old["movements"]] == ["purchase_receipt"]
    recent = client.get(url, headers=ctx.hdr, params={"from": "2026-12-01"}).json()
    assert [m["type"] for m in recent["movements"]] == ["manual_adjustment"]


def test_permission(client, ctx, db):
    no = _user_with(db, client, "no@x.com", "products.view")
    yes = _user_with(db, client, "yes@x.com", "inventory.view")
    assert client.get(R, headers=no).status_code == 403
    assert client.get(R + ".csv", headers=no).status_code == 403
    assert client.get(R, headers=yes).status_code == 200
    assert client.get(R).status_code == 401


def test_csv_injection_guarded(client, ctx, db):
    p = _product(db, '=HYPERLINK("http://x","y")')
    p.part_code = "@cmd"
    db.commit()
    _in(db, p, "1", "1")
    r = client.get(R + ".csv", headers=ctx.hdr)
    assert "'=HYPERLINK" in r.text
    assert "\n=HYPERLINK" not in r.text and ",'@cmd," in r.text


def test_from_after_to_422(client, ctx):
    p = {"from": "2026-12-10", "to": "2026-12-01"}
    assert client.get(R, headers=ctx.hdr, params=p).status_code == 422
    assert client.get(R + ".csv", headers=ctx.hdr, params=p).status_code == 422


def test_q_wildcards_escaped(client, ctx, db):
    _in(db, _product(db, "Plain"), "1", "1")
    _in(db, _product(db, "100% Cotton"), "1", "1")
    r = client.get(R, headers=ctx.hdr, params={"q": "%"})
    assert [i["name"] for i in r.json()["items"]] == ["100% Cotton"]
    assert client.get(R, headers=ctx.hdr, params={"q": "_"}).json()["total"] == 0


def test_transfer_types_map_to_adjustment(client, ctx, db):
    p = _product(db, "Moved")
    _in(db, p, "5", "1", movement_type="warehouse_transfer")
    assert D(_row(client, ctx, p.id)["in_by_kind"]["adjustment"]) == 5


def test_movements_truncated_flag(client, ctx, db):
    p = _product(db, "Few")
    _in(db, p, "1", "1")
    url = f"/api/crm/products/{p.id}"
    assert client.get(url, headers=ctx.hdr).json()["movements_truncated"] is False
    body = client.get(url, headers=ctx.hdr, params={"from": "2020-01-01"}).json()
    assert body["movements_truncated"] is False


def test_every_movement_type_maps_to_a_kind(client, ctx, db):
    from app.inventory.models import MOVEMENT_TYPES

    for t in MOVEMENT_TYPES:
        p = _product(db, f"Kind {t}")
        _in(db, p, "3", "1", movement_type=t)
        row = _row(client, ctx, p.id)
        assert D(row["in_qty"]) == 3, t
        assert sum(D(v) for v in row["in_by_kind"].values()) == 3, t


def test_movements_truncated_when_range_exceeds_cap(client, ctx, db, monkeypatch):
    from app.inventory import router

    monkeypatch.setattr(router, "MOVEMENTS_RANGE_CAP", 2)
    p = _product(db, "Many")
    for _ in range(3):
        _in(db, p, "1", "1")
    url = f"/api/crm/products/{p.id}"
    body = client.get(url, headers=ctx.hdr, params={"from": "2020-01-01"}).json()
    assert body["movements_truncated"] is True
    assert len(body["movements"]) == 2
    # unfiltered view is a plain "latest 20", never flagged
    assert client.get(url, headers=ctx.hdr).json()["movements_truncated"] is False
