import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text

from app.audit.models import AuditLog
from app.files.models import StoredFile
from app.inventory.models import Product, StockBalance, StockMovement
from app.inventory.service import main_warehouse, remove_stock
from app.purchases.models import PurchaseInvoice, PurchaseInvoiceLine
from app.rbac.models import Permission, Role
from app.serials.models import SerialUnit
from app.vendors.models import Vendor
from tests.purchase_fixtures import URL, upload
from tests.test_purchase_confirm import _second_invoice
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401


def _confirm(client, hdr, inv_id):
    return client.post(f"{URL}/{inv_id}/confirm", headers=hdr)


def _cancel(client, hdr, inv_id, reason=None):
    return client.post(f"{URL}/{inv_id}/cancel", headers=hdr, json={"reason": reason})


def _balance(db, product_id):
    wh = main_warehouse(db)
    return db.scalar(
        select(StockBalance)
        .where(
            StockBalance.product_id == product_id,
            StockBalance.warehouse_id == wh.id,
        )
        .execution_options(populate_existing=True)
    )


def _returns(db):
    return db.scalars(
        select(StockMovement).where(StockMovement.type == "purchase_return")
    ).all()


def _role_with(db, name, *codes):
    perms = list(db.scalars(select(Permission).where(Permission.code.in_(codes))))
    db.add(Role(name=name, permissions=perms))
    db.commit()


# --- Delete draft ----------------------------------------------------------------


def test_delete_draft_removes_row_and_file(pclient, padmin, db, pstorage):
    b = upload(pclient, padmin).json()
    f = db.get(StoredFile, uuid.UUID(b["file_id"]))
    key = f.key
    assert pstorage.get(key)

    r = pclient.delete(f"{URL}/{b['id']}", headers=padmin)
    assert r.status_code == 204, r.text
    assert pclient.get(f"{URL}/{b['id']}", headers=padmin).status_code == 404
    db.expire_all()
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])) is None
    assert db.get(StoredFile, uuid.UUID(b["file_id"])) is None
    with pytest.raises(FileNotFoundError):
        pstorage.get(key)
    audit = db.scalars(
        select(AuditLog).where(AuditLog.action == "purchase_invoice.deleted")
    ).one()
    assert audit.entity_id == uuid.UUID(b["id"])


def test_delete_missing_404(pclient, padmin):
    assert pclient.delete(f"{URL}/{uuid.uuid4()}", headers=padmin).status_code == 404


def test_delete_confirmed_409(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    r = pclient.delete(f"{URL}/{b['id']}", headers=padmin)
    assert r.status_code == 409, r.text
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])) is not None


@pytest.mark.parametrize("op", ["delete", "cancel"])
def test_delete_requires_purchases_delete(pclient, padmin, db, op):
    b = upload(pclient, padmin).json()
    _role_with(db, "Invoice Clerk", "invoice_ai.view", "invoice_ai.create")
    _make(db, "emp@x.com", ["Employee"])
    _make(db, "clerk@x.com", ["Invoice Clerk"])
    for email in ("emp@x.com", "clerk@x.com"):
        hdr = _hdr(pclient, email)
        if op == "delete":
            r = pclient.delete(f"{URL}/{b['id']}", headers=hdr)
        else:
            r = _cancel(pclient, hdr, b["id"])
        assert r.status_code == 403, (email, r.text)
        assert r.json() == {"detail": "Missing permission: purchases.delete"}


# --- Cancel ------------------------------------------------------------------------


def test_cancel_reverses_stock(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200

    r = _cancel(pclient, padmin, b["id"], "Wrong bill")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "cancelled"
    assert out["number"] == "PI/26-27/00001"
    assert out["cancel_reason"] == "Wrong bill"
    assert out["cancelled_at"] is not None
    assert out["cancelled_by_name"] == "padm"

    p = db.scalars(select(Product)).one()
    vendor = db.scalars(select(Vendor)).one()
    bal = _balance(db, p.id)
    assert bal.on_hand == Decimal(0)
    assert bal.avg_cost == Decimal(0)

    (mv,) = _returns(db)
    assert mv.qty == Decimal(-1)
    assert mv.unit_cost == Decimal("12800.0000")
    assert mv.purchase_invoice_id == uuid.UUID(b["id"])
    assert mv.vendor_id == vendor.id
    assert mv.product_id == p.id

    inv = db.get(PurchaseInvoice, uuid.UUID(b["id"]))
    assert inv.status == "cancelled"
    assert inv.cancelled_by is not None
    assert inv.cancel_reason == "Wrong bill"

    audit = db.scalars(
        select(AuditLog).where(AuditLog.action == "purchase_invoice.cancelled")
    ).one()
    assert audit.entity_id == inv.id
    assert audit.after["reason"] == "Wrong bill"

    rows = pclient.get(URL, headers=padmin, params={"status": "all"}).json()["items"]
    assert rows[0]["status"] == "cancelled"
    assert rows[0]["number"] == "PI/26-27/00001"


def test_draft_out_cancel_fields_null_unless_cancelled(pclient, padmin):
    b = upload(pclient, padmin).json()
    assert b["cancelled_at"] is None
    assert b["cancelled_by_name"] is None
    assert b["cancel_reason"] is None
    c = _confirm(pclient, padmin, b["id"]).json()
    assert (c["cancelled_at"], c["cancelled_by_name"], c["cancel_reason"]) == (
        None,
        None,
        None,
    )


def test_cancel_with_later_receipt_keeps_correct_avg(pclient, padmin, db, fake):
    a = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, a["id"]).status_code == 200
    fake.result = _second_invoice()
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    p = db.scalars(select(Product)).one()
    bal = _balance(db, p.id)
    assert bal.on_hand == Decimal(3)
    assert bal.avg_cost == Decimal("12266.6667")

    assert _cancel(pclient, padmin, a["id"]).status_code == 200
    bal = _balance(db, p.id)
    assert bal.on_hand == Decimal(2)
    assert abs(bal.avg_cost - Decimal(12000)) <= Decimal("0.0001")


def test_cancel_is_idempotent(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    assert _cancel(pclient, padmin, b["id"], "first").status_code == 200
    r = _cancel(pclient, padmin, b["id"], "second")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    assert r.json()["cancel_reason"] == "first"
    assert len(_returns(db)) == 1
    n = db.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.action == "purchase_invoice.cancelled")
    )
    assert n == 1


def test_cancel_blocked_when_stock_too_low(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    p = db.scalars(select(Product)).one()
    remove_stock(
        db,
        actor=None,
        product=p,
        warehouse=main_warehouse(db),
        qty=Decimal(1),
        unit_cost=Decimal(12800),
        vendor_id=None,
        purchase_invoice_id=None,
        movement_type="manual_adjustment",
    )
    db.commit()
    before = db.scalar(select(func.count()).select_from(StockMovement))

    r = _cancel(pclient, padmin, b["id"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        "Cannot cancel: stock for CORSAIR TC100 RELAXED FAB BLK/GREY CHAIR "
        "is lower than this invoice added"
    )
    assert db.scalar(select(func.count()).select_from(StockMovement)) == before
    db.expire_all()
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).status == "confirmed"
    assert _balance(db, p.id).on_hand == Decimal(0)


def test_remove_stock_rejects_more_than_on_hand(pclient, padmin, db):
    from app.inventory.service import InsufficientStock

    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    p = db.scalars(select(Product)).one()
    with pytest.raises(InsufficientStock) as e:
        remove_stock(
            db,
            actor=None,
            product=p,
            warehouse=main_warehouse(db),
            qty=Decimal(2),
            unit_cost=Decimal(12800),
            vendor_id=None,
            purchase_invoice_id=None,
        )
    assert e.value.product_name == p.name


def test_cancelled_invoice_can_be_reentered(pclient, padmin, db):
    a = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, a["id"]).status_code == 200
    assert _cancel(pclient, padmin, a["id"]).status_code == 200

    b = upload(pclient, padmin).json()
    assert b["duplicate_of"] is None
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 200, r.text
    assert r.json()["number"] == "PI/26-27/00002"
    # The cancelled one does not point at its replacement.
    assert (
        pclient.get(f"{URL}/{a['id']}", headers=padmin).json()["duplicate_of"] is None
    )


def test_cancelled_is_read_only(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    assert _cancel(pclient, padmin, b["id"]).status_code == 200
    body = {"data": b["data"], "vendor_id": None, "line_product_ids": [None]}
    r = pclient.put(f"{URL}/{b['id']}", headers=padmin, json=body)
    assert r.status_code == 409, r.text
    r = pclient.post(f"{URL}/{b['id']}/extract", headers=padmin)
    assert r.status_code == 409, r.text
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 409, r.text
    assert len(_returns(db)) == 1
    assert db.scalar(select(func.count()).select_from(StockMovement)) == 2


def test_cancel_draft_409(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    r = _cancel(pclient, padmin, b["id"])
    assert r.status_code == 409, r.text
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).status == "draft"


def test_cancel_missing_404(pclient, padmin):
    assert _cancel(pclient, padmin, uuid.uuid4()).status_code == 404


def test_cancel_without_body(pclient, padmin):
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    r = pclient.post(f"{URL}/{b['id']}/cancel", headers=padmin)
    assert r.status_code == 200, r.text
    assert r.json()["cancel_reason"] is None


# --- Serial units ------------------------------------------------------------------


def _with_serials(pclient, padmin, db, fake, serials=("ABC123", "XYZ9")):
    """A confirmed qty-2 invoice whose product is serialized, with units."""
    fake.result = _second_invoice()
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    p = db.scalars(select(Product)).one()
    p.tracking_type = "serialized"
    db.commit()
    line = db.scalars(select(PurchaseInvoiceLine)).one()
    r = pclient.post(
        "/api/crm/serials/batch",
        headers=padmin,
        json={
            "source": {"purchase_invoice_line_id": str(line.id)},
            "units": [{"serial": s} for s in serials],
        },
    )
    assert r.status_code == 201, r.text
    return b, p


def test_cancel_deletes_units(pclient, padmin, db, fake):
    b, p = _with_serials(pclient, padmin, db, fake)
    d = pclient.get(f"{URL}/{b['id']}", headers=padmin).json()
    assert d["lines"][0]["serials_entered"] == 2
    r = _cancel(pclient, padmin, b["id"], "Wrong bill")
    assert r.status_code == 200, r.text
    assert db.scalar(select(func.count()).select_from(SerialUnit)) == 0
    audits = db.scalars(
        select(AuditLog).where(AuditLog.action == "serial_unit.deleted")
    ).all()
    assert sorted(a.before["serial"] for a in audits) == ["ABC123", "XYZ9"]
    assert {a.after["reason"] for a in audits} == {"invoice cancelled"}
    assert _balance(db, p.id).on_hand == Decimal(0)
    line = r.json()["lines"][0]
    assert (line["serials_entered"], line["serials_pending"]) == (0, 0)


def test_cancel_blocked_by_sold_unit(pclient, padmin, db, fake):
    b, p = _with_serials(pclient, padmin, db, fake)
    db.execute(text("UPDATE serial_units SET status = 'sold' WHERE serial = 'ABC123'"))
    db.commit()
    r = _cancel(pclient, padmin, b["id"])
    assert r.status_code == 409, r.text
    assert r.json() == {"detail": "Cannot cancel: serial ABC123 has been sold"}
    db.expire_all()
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).status == "confirmed"
    assert db.scalar(select(func.count()).select_from(SerialUnit)) == 2
    assert _balance(db, p.id).on_hand == Decimal(2)
    assert _returns(db) == []
