"""Opening stock documents: draft CRUD, confirm, cancel, serials, permissions."""

import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text

from app.audit.models import AuditLog
from app.inventory.models import Product, StockBalance, StockMovement
from app.inventory.service import main_warehouse, receive_stock, remove_stock
from app.opening_stock.models import OpeningStockEntry
from app.rbac.models import Permission, Role
from app.serials.models import SerialUnit
from app.vendors.models import Vendor
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

OS = "/api/crm/opening-stock"
D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    user = _make(db, "osadm@x.com", ["Admin"])
    return SimpleNamespace(user=user, hdr=_hdr(client, "osadm@x.com"))


def _product(db, name="SSD 1TB", tracking="quantity", status="active"):
    p = Product(
        name=name,
        unit="nos",
        gst_rate=D(18),
        tracking_type=tracking,
        status=status,
    )
    db.add(p)
    db.commit()
    return p


def _vendor(db, name="Digit Computers"):
    v = Vendor(name=name)
    db.add(v)
    db.commit()
    return v


def _line(p, qty="10", cost="100", **kw):
    return {"product_id": str(p.id), "qty": qty, "unit_cost": cost, **kw}


def _draft(client, ctx, lines, **kw):
    r = client.post(OS, headers=ctx.hdr, json={"lines": lines, **kw})
    assert r.status_code == 201, r.text
    return r.json()


def _confirm(client, ctx, eid):
    return client.post(f"{OS}/{eid}/confirm", headers=ctx.hdr)


def _cancel(client, ctx, eid, reason=None):
    return client.post(f"{OS}/{eid}/cancel", headers=ctx.hdr, json={"reason": reason})


def _bal(db, pid):
    return db.scalar(
        select(StockBalance)
        .where(StockBalance.product_id == pid)
        .execution_options(populate_existing=True)
    )


def _receipt(db, p, qty, cost):
    receive_stock(
        db,
        actor=None,
        product=p,
        warehouse=main_warehouse(db),
        qty=D(qty),
        unit_cost=D(cost),
        vendor_id=None,
        purchase_invoice_id=None,
    )
    db.commit()


def test_create_and_update_draft_lines(client, ctx, db):
    a, b = _product(db, "A"), _product(db, "B")
    v = _vendor(db)
    d = _draft(
        client,
        ctx,
        [_line(a, "2", "10.5"), _line(b, "3.5", "4", vendor_id=str(v.id), notes=" x ")],
        entry_date="2026-11-03",
        notes="shelf",
    )
    assert d["status"] == "draft" and d["number"] is None
    assert d["entry_date"] == "2026-11-03" and d["notes"] == "shelf"
    assert [ln["line_no"] for ln in d["lines"]] == [1, 2]
    assert d["lines"][0]["product"] == {
        "id": str(a.id),
        "name": "A",
        "tracking_type": "quantity",
    }
    assert d["lines"][1]["vendor"] == {"id": str(v.id), "name": v.name}
    assert d["lines"][1]["notes"] == "x" and d["lines"][0]["vendor"] is None
    assert d["lines"][0]["serials_entered"] is None
    assert d["value"] == "35.0000" and d["line_count"] == 2

    r = client.put(
        f"{OS}/{d['id']}",
        headers=ctx.hdr,
        json={"entry_date": "2026-11-04", "lines": [_line(b, "1", "9")]},
    )
    assert r.status_code == 200, r.text
    assert [(x["product"]["name"], x["line_no"]) for x in r.json()["lines"]] == [
        ("B", 1)
    ]
    assert r.json()["entry_date"] == "2026-11-04" and r.json()["notes"] is None
    g = client.get(f"{OS}/{d['id']}", headers=ctx.hdr).json()
    assert g["line_count"] == 1
    actions = set(db.scalars(select(AuditLog.action)))
    assert {"opening_stock.created", "opening_stock.updated"} <= actions
    assert client.get(f"{OS}/{uuid.uuid4()}", headers=ctx.hdr).status_code == 404


def test_default_entry_date_is_today(client, ctx, db):
    from app.common.time import today_ist

    d = _draft(client, ctx, [])
    assert d["entry_date"] == today_ist().isoformat()


def test_validation_qty_cost_whole_for_serialized_422(client, ctx, db):
    p = _product(db)
    s = _product(db, "Phone", "serialized")
    for bad in (_line(p, "0"), _line(p, "-1"), _line(p, "1", "-0.01")):
        r = client.post(OS, headers=ctx.hdr, json={"lines": [bad]})
        assert r.status_code == 422, bad
    r = client.post(OS, headers=ctx.hdr, json={"lines": [_line(s, "2.5")]})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "lines", 0, "qty"]
    assert "whole number" in r.json()["detail"][0]["msg"]
    # A fractional quantity is fine for a quantity-tracked product.
    assert (
        client.post(OS, headers=ctx.hdr, json={"lines": [_line(p, "2.5")]}).status_code
        == 201
    )
    assert db.scalar(select(func.count()).select_from(OpeningStockEntry)) == 1


def test_inactive_product_422(client, ctx, db):
    p = _product(db, "Old", status="inactive")
    r = client.post(OS, headers=ctx.hdr, json={"lines": [_line(p)]})
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"] == "Old is inactive"
    r = client.post(
        OS, headers=ctx.hdr, json={"lines": [_line(SimpleNamespace(id=uuid.uuid4()))]}
    )
    assert r.status_code == 422


def test_existing_stock_warning(client, ctx, db):
    p = _product(db)
    q = _product(db, "Fresh")
    _receipt(db, p, 5, 50)
    d = _draft(client, ctx, [_line(q, "1"), _line(p, "10")])
    assert d["warnings"] == [
        {
            "code": "existing_stock",
            "line_no": 2,
            "message": "SSD 1TB already has stock (5); this adds 10 more",
        }
    ]
    g = client.get(f"{OS}/{d['id']}", headers=ctx.hdr).json()
    assert g["warnings"] == d["warnings"]
    # Warnings are a draft concern only.
    assert _confirm(client, ctx, d["id"]).json()["warnings"] == []


def test_confirm_posts_opening_stock_movements_and_avg_cost(client, ctx, db):
    p = _product(db)
    _receipt(db, p, 10, 100)
    v = _vendor(db)
    d = _draft(client, ctx, [_line(p, "10", "200", vendor_id=str(v.id))])
    r = _confirm(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "confirmed"
    bal = _bal(db, p.id)
    assert bal.on_hand == D(20) and bal.avg_cost == D(150)
    mv = db.scalars(
        select(StockMovement).where(StockMovement.type == "opening_stock")
    ).one()
    assert (mv.qty, mv.unit_cost, mv.vendor_id) == (D(10), D(200), v.id)
    assert str(mv.opening_stock_entry_id) == d["id"]
    assert mv.purchase_invoice_id is None
    ln = r.json()["lines"][0]
    assert (ln["serials_entered"], ln["serials_pending"]) == (0, 0)
    assert db.scalars(
        select(AuditLog).where(AuditLog.action == "opening_stock.confirmed")
    ).one()
    # A confirmed entry is read-only.
    assert (
        client.put(f"{OS}/{d['id']}", headers=ctx.hdr, json={"lines": []}).status_code
        == 409
    )


def test_confirm_empty_draft_422(client, ctx, db):
    d = _draft(client, ctx, [])
    assert _confirm(client, ctx, d["id"]).status_code == 422


def test_confirm_revalidates_product(client, ctx, db):
    p = _product(db)
    d = _draft(client, ctx, [_line(p, "2.5")])
    p.status = "inactive"
    db.commit()
    r = _confirm(client, ctx, d["id"])
    assert r.status_code == 422
    db.expire_all()
    assert db.get(OpeningStockEntry, uuid.UUID(d["id"])).status == "draft"
    assert db.scalar(select(func.count()).select_from(StockMovement)) == 0


def test_confirm_allocates_os_number(client, ctx, db):
    p = _product(db)
    a = _draft(client, ctx, [_line(p)], entry_date="2026-11-03")
    b = _draft(client, ctx, [_line(p)], entry_date="2026-11-04")
    na = _confirm(client, ctx, a["id"]).json()["number"]
    nb = _confirm(client, ctx, b["id"]).json()["number"]
    assert na == "OS/26-27/00001" and nb == "OS/26-27/00002"


def test_confirm_twice_409(client, ctx, db):
    p = _product(db)
    d = _draft(client, ctx, [_line(p)])
    assert _confirm(client, ctx, d["id"]).status_code == 200
    r = _confirm(client, ctx, d["id"])
    assert r.status_code == 409
    assert db.scalar(select(func.count()).select_from(StockMovement)) == 1
    assert _confirm(client, ctx, str(uuid.uuid4())).status_code == 404


def test_delete_draft_only(client, ctx, db):
    p = _product(db)
    d = _draft(client, ctx, [_line(p)])
    c = _draft(client, ctx, [_line(p)])
    _confirm(client, ctx, c["id"])
    assert client.delete(f"{OS}/{c['id']}", headers=ctx.hdr).status_code == 409
    assert client.delete(f"{OS}/{d['id']}", headers=ctx.hdr).status_code == 204
    assert client.get(f"{OS}/{d['id']}", headers=ctx.hdr).status_code == 404
    assert client.delete(f"{OS}/{d['id']}", headers=ctx.hdr).status_code == 404
    assert db.scalar(select(func.count()).select_from(OpeningStockEntry)) == 1
    assert (
        db.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "opening_stock.deleted")
        )
        == 1
    )


def test_cancel_reverses_with_negative_opening_stock_movements(client, ctx, db):
    p = _product(db)
    _receipt(db, p, 4, 100)
    d = _draft(client, ctx, [_line(p, "6", "200")])
    _confirm(client, ctx, d["id"])
    assert _bal(db, p.id).on_hand == D(10)
    r = _cancel(client, ctx, d["id"], "Counted wrong")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled" and r.json()["number"]
    assert r.json()["cancel_reason"] == "Counted wrong"
    bal = _bal(db, p.id)
    assert bal.on_hand == D(4) and bal.avg_cost == D(100)
    qtys = db.scalars(
        select(StockMovement.qty)
        .where(StockMovement.type == "opening_stock")
        .order_by(StockMovement.created_at)
    ).all()
    assert qtys == [D(6), D(-6)]
    assert (
        db.scalar(
            select(func.count())
            .select_from(StockMovement)
            .where(StockMovement.opening_stock_entry_id == uuid.UUID(d["id"]))
        )
        == 2
    )
    # Not cancellable twice; drafts are not cancellable.
    assert _cancel(client, ctx, d["id"]).status_code == 409
    e = _draft(client, ctx, [_line(p)])
    assert _cancel(client, ctx, e["id"]).status_code == 409
    assert _cancel(client, ctx, str(uuid.uuid4())).status_code == 404
    # Body is optional.
    f = _draft(client, ctx, [_line(p)])
    _confirm(client, ctx, f["id"])
    assert client.post(f"{OS}/{f['id']}/cancel", headers=ctx.hdr).status_code == 200


def test_cancel_insufficient_stock_409(client, ctx, db):
    p = _product(db)
    d = _draft(client, ctx, [_line(p, "5")])
    _confirm(client, ctx, d["id"])
    remove_stock(
        db,
        actor=None,
        product=p,
        warehouse=main_warehouse(db),
        qty=D(1),
        unit_cost=D(100),
        vendor_id=None,
        purchase_invoice_id=None,
        movement_type="manual_adjustment",
    )
    db.commit()
    before = db.scalar(select(func.count()).select_from(StockMovement))
    r = _cancel(client, ctx, d["id"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        "Cannot cancel: stock for SSD 1TB is lower than this opening stock added"
    )
    assert db.scalar(select(func.count()).select_from(StockMovement)) == before
    db.expire_all()
    assert db.get(OpeningStockEntry, uuid.UUID(d["id"])).status == "confirmed"
    assert _bal(db, p.id).on_hand == D(4)


def _serialized_entry(client, ctx, db, qty="2"):
    p = _product(db, "Phone", "serialized")
    v = _vendor(db)
    d = _draft(
        client,
        ctx,
        [_line(p, qty, "500", vendor_id=str(v.id))],
        entry_date="2026-10-01",
    )
    c = _confirm(client, ctx, d["id"]).json()
    return p, v, c


def _batch(client, ctx, line_id, serials):
    return client.post(
        "/api/crm/serials/batch",
        headers=ctx.hdr,
        json={
            "source": {"opening_stock_line_id": line_id},
            "units": [{"serial": s} for s in serials],
        },
    )


def test_serials_on_opening_line(client, ctx, db):
    _, v, c = _serialized_entry(client, ctx, db)
    line_id = c["lines"][0]["id"]
    assert _batch(client, ctx, line_id, ["abc 1"]).status_code == 201
    r = _batch(client, ctx, line_id, ["ABC2"])
    assert r.status_code == 201, r.text
    u = r.json()[0]
    assert u["purchase_date"] == "2026-10-01" and u["vendor_name"] == v.name
    assert u["source"]["type"] == "opening_stock"
    assert u["source"]["number"] == c["number"]
    g = client.get(f"{OS}/{c['id']}", headers=ctx.hdr).json()
    assert (g["lines"][0]["serials_entered"], g["lines"][0]["serials_pending"]) == (
        2,
        0,
    )
    r = _batch(client, ctx, line_id, ["X9"])
    assert r.status_code == 422


def test_pending_counts_on_confirmed_line(client, ctx, db):
    _, _, c = _serialized_entry(client, ctx, db, "3")
    _batch(client, ctx, c["lines"][0]["id"], ["A1"])
    g = client.get(f"{OS}/{c['id']}", headers=ctx.hdr).json()
    assert (g["lines"][0]["serials_entered"], g["lines"][0]["serials_pending"]) == (
        1,
        2,
    )


def test_cancel_deletes_units_and_blocked_by_sold_unit(client, ctx, db):
    p, _, c = _serialized_entry(client, ctx, db)
    _batch(client, ctx, c["lines"][0]["id"], ["ABC123", "XYZ9"])
    db.execute(text("UPDATE serial_units SET status = 'sold' WHERE serial = 'ABC123'"))
    db.commit()
    r = _cancel(client, ctx, c["id"])
    assert r.status_code == 409, r.text
    assert r.json() == {"detail": "Cannot cancel: serial ABC123 has been sold"}
    db.expire_all()
    assert db.get(OpeningStockEntry, uuid.UUID(c["id"])).status == "confirmed"
    assert db.scalar(select(func.count()).select_from(SerialUnit)) == 2
    assert _bal(db, p.id).on_hand == D(2)

    db.execute(
        text("UPDATE serial_units SET status = 'defective' WHERE serial = 'ABC123'")
    )
    db.commit()
    r = _cancel(client, ctx, c["id"], "oops")
    assert r.status_code == 200, r.text
    assert db.scalar(select(func.count()).select_from(SerialUnit)) == 0
    audits = db.scalars(
        select(AuditLog).where(AuditLog.action == "serial_unit.deleted")
    ).all()
    assert sorted(a.before["serial"] for a in audits) == ["ABC123", "XYZ9"]
    assert {a.after["reason"] for a in audits} == {"opening stock cancelled"}
    assert _bal(db, p.id).on_hand == D(0)


def test_serials_rejected_on_draft_and_cancelled_lines(client, ctx, db):
    p = _product(db, "Phone", "serialized")
    d = _draft(client, ctx, [_line(p, "2")])
    r = _batch(client, ctx, d["lines"][0]["id"], ["A1"])
    assert r.status_code == 422
    _confirm(client, ctx, d["id"])
    _cancel(client, ctx, d["id"])
    assert _batch(client, ctx, d["lines"][0]["id"], ["A1"]).status_code == 422


def test_list_filters_value_line_count(client, ctx, db):
    p = _product(db)
    a = _draft(client, ctx, [_line(p, "2", "10"), _line(p, "1", "5.5")])
    b = _draft(client, ctx, [_line(p, "1", "1")], entry_date="2026-11-01")
    _confirm(client, ctx, b["id"])
    n = client.get(f"{OS}/{b['id']}", headers=ctx.hdr).json()["number"]
    c = _draft(client, ctx, [])

    r = client.get(OS, headers=ctx.hdr)
    assert r.json()["total"] == 3
    by = {i["id"]: i for i in r.json()["items"]}
    assert (by[a["id"]]["line_count"], by[a["id"]]["value"]) == (2, "25.5000")
    assert (by[c["id"]]["line_count"], by[c["id"]]["value"]) == (0, "0.0000")
    assert by[b["id"]]["number"] == n

    r = client.get(OS, headers=ctx.hdr, params={"status": "confirmed"})
    assert [i["id"] for i in r.json()["items"]] == [b["id"]]
    r = client.get(OS, headers=ctx.hdr, params={"q": "os/26"})
    assert r.json()["total"] == 1
    r = client.get(OS, headers=ctx.hdr, params={"q": "%"})
    assert r.json()["total"] == 0
    r = client.get(OS, headers=ctx.hdr, params={"limit": 1, "offset": 1})
    assert r.json()["total"] == 3 and len(r.json()["items"]) == 1
    assert client.get(OS, headers=ctx.hdr, params={"status": "x"}).status_code == 422


def _user_with(db, client, email, *codes):
    role = Role(name=f"r-{email}")
    role.permissions = list(
        db.scalars(select(Permission).where(Permission.code.in_(codes)))
    )
    db.add(role)
    db.commit()
    _make(db, email, [role.name])
    return _hdr(client, email)


def test_permissions(client, ctx, db):
    p = _product(db)
    view = _user_with(db, client, "v@x.com", "inventory.view")
    create = _user_with(db, client, "c@x.com", "inventory.view", "inventory.create")
    approve = _user_with(db, client, "a@x.com", "inventory.approve")
    delete = _user_with(db, client, "d@x.com", "inventory.delete")
    body = {"lines": [_line(p)]}

    assert client.get(OS, headers=view).status_code == 200
    assert client.post(OS, headers=view, json=body).status_code == 403
    assert client.post(OS, headers=approve, json=body).status_code == 403
    d = client.post(OS, headers=create, json=body).json()
    assert client.put(f"{OS}/{d['id']}", headers=view, json=body).status_code == 403
    assert client.put(f"{OS}/{d['id']}", headers=create, json=body).status_code == 200
    assert client.get(f"{OS}/{d['id']}", headers=approve).status_code == 403

    assert client.post(f"{OS}/{d['id']}/confirm", headers=create).status_code == 403
    assert client.post(f"{OS}/{d['id']}/confirm", headers=delete).status_code == 403
    assert client.post(f"{OS}/{d['id']}/confirm", headers=approve).status_code == 200

    assert client.post(f"{OS}/{d['id']}/cancel", headers=approve).status_code == 403
    assert client.post(f"{OS}/{d['id']}/cancel", headers=create).status_code == 403
    assert client.post(f"{OS}/{d['id']}/cancel", headers=delete).status_code == 200

    e = client.post(OS, headers=create, json=body).json()
    assert client.delete(f"{OS}/{e['id']}", headers=delete).status_code == 403
    assert client.delete(f"{OS}/{e['id']}", headers=create).status_code == 204
    assert client.get(OS).status_code == 401


def test_purchase_manager_can_draft_and_serial(client, db, seeded):  # noqa: F811
    _make(db, "pm@x.com", ["Purchase Manager"])
    h = _hdr(client, "pm@x.com")
    p = _product(db)
    assert client.post(OS, headers=h, json={"lines": [_line(p)]}).status_code == 201
    d = client.post(OS, headers=h, json={"lines": [_line(p)]}).json()
    assert client.post(f"{OS}/{d['id']}/confirm", headers=h).status_code == 403


def test_openapi_has_opening_stock():
    from app.main import create_app

    paths = create_app().openapi()["paths"]
    assert f"{OS}/{{entry_id}}/confirm" in paths


def test_product_with_opening_line_not_deletable(client, ctx, db):
    p = _product(db)
    _draft(client, ctx, [_line(p)])
    d = client.get(f"/api/crm/products/{p.id}", headers=ctx.hdr).json()
    assert d["can_delete"] is False


def test_product_history_references_opening_entry(client, ctx, db):
    p = _product(db)
    d = _draft(client, ctx, [_line(p)])
    number = _confirm(client, ctx, d["id"]).json()["number"]
    mv = client.get(f"/api/crm/products/{p.id}", headers=ctx.hdr).json()["movements"]
    assert mv[0]["type"] == "opening_stock"
    assert mv[0]["opening_stock_entry_id"] == d["id"]
    assert mv[0]["opening_stock_number"] == number
    assert mv[0]["invoice_id"] is None
