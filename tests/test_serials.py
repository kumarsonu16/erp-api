"""Serial units: batch entry against a source line, edit/delete, lookup, pending."""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, text

from app.audit.models import AuditLog
from app.common.time import today_ist
from app.customers.models import Customer
from app.inventory.models import Product
from app.inventory.service import main_warehouse, receive_stock
from app.opening_stock.models import OpeningStockEntry, OpeningStockLine
from app.purchases.models import PurchaseInvoice, PurchaseInvoiceLine
from app.serials.models import SerialUnit
from app.serials.service import normalise_serial, product_serials_pending
from app.vendors.models import Vendor
from tests.purchase_fixtures import URL as PI_URL
from tests.purchase_fixtures import upload
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

S = "/api/crm/serials"


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    user = _make(db, "sadm@x.com", ["Admin"])
    return SimpleNamespace(user=user, hdr=_hdr(client, "sadm@x.com"))


def _product(db, name="SSD 1TB", tracking="serialized", warranty=None):
    p = Product(
        name=name,
        unit="nos",
        gst_rate=Decimal(18),
        tracking_type=tracking,
        warranty_months=warranty,
    )
    db.add(p)
    db.commit()
    return p


def _vendor(db, name="Digit Computers"):
    v = Vendor(name=name)
    db.add(v)
    db.commit()
    return v


_seq = iter(range(1, 10_000))


def _invoice_line(
    db,
    user,
    product,
    qty,
    *,
    status="confirmed",
    vendor=None,
    invoice_date=date(2026, 11, 2),
    line_no=1,
):
    n = next(_seq)
    inv = PurchaseInvoice(
        status=status,
        number=f"PI/26-27/9{n:04d}" if status != "draft" else None,
        vendor_id=vendor.id if vendor else None,
        invoice_date=invoice_date,
        created_by=user.id,
    )
    db.add(inv)
    db.flush()
    ln = PurchaseInvoiceLine(
        purchase_invoice_id=inv.id,
        line_no=line_no,
        product_id=product.id,
        description=product.name,
        qty=Decimal(qty),
        rate=Decimal(10),
        taxable=Decimal(10) * Decimal(qty),
    )
    db.add(ln)
    db.commit()
    return ln


def _opening_line(
    db, product, qty, *, status="confirmed", vendor=None, entry_date=date(2026, 4, 1)
):
    e = OpeningStockEntry(
        status=status,
        entry_date=entry_date,
        number=f"OS/26-27/9{next(_seq):04d}" if status != "draft" else None,
    )
    db.add(e)
    db.flush()
    ln = OpeningStockLine(
        entry_id=e.id,
        line_no=1,
        product_id=product.id,
        qty=Decimal(qty),
        unit_cost=Decimal(5),
        vendor_id=vendor.id if vendor else None,
    )
    db.add(ln)
    db.commit()
    return ln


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


def _batch(client, hdr, line, units, key="purchase_invoice_line_id"):
    return client.post(
        f"{S}/batch",
        headers=hdr,
        json={"source": {key: str(line.id)}, "units": units},
    )


def _units(db, product=None):
    q = select(SerialUnit).execution_options(populate_existing=True)
    if product is not None:
        q = q.where(SerialUnit.product_id == product.id)
    return db.scalars(q.order_by(SerialUnit.serial)).all()


# --- Normalisation / validation -----------------------------------------------


def test_normalise_serial():
    assert normalise_serial("  abc 123\t") == "ABC123"
    assert normalise_serial("a b\nc") == "ABC"
    assert normalise_serial("   ") is None
    assert normalise_serial("") is None


def test_imei_validation_422(client, ctx, db):
    p = _product(db)
    ln = _invoice_line(db, ctx.user, p, 5)
    for bad in ("12345", "1234567890123456", "12345678901234X"):
        r = _batch(client, ctx.hdr, ln, [{"serial": "A1", "imei": bad}])
        assert r.status_code == 422, (bad, r.text)
    r = _batch(client, ctx.hdr, ln, [{"serial": "x" * 101}])
    assert r.status_code == 422, r.text
    assert _units(db) == []
    r = _batch(client, ctx.hdr, ln, [{"serial": "A1", "imei": " 356938035643809 "}])
    assert r.status_code == 201, r.text
    assert r.json()[0]["imei"] == "356938035643809"


# --- Batch create -----------------------------------------------------------------


def test_batch_create_and_audit(client, ctx, db):
    v = _vendor(db)
    p = _product(db, warranty=12)
    ln = _invoice_line(db, ctx.user, p, 3, vendor=v)
    r = _batch(
        client,
        ctx.hdr,
        ln,
        [{"serial": "sn1", "notes": "box 1"}, {"serial": "SN2", "imei": None}],
    )
    assert r.status_code == 201, r.text
    out = r.json()
    assert [u["serial"] for u in out] == ["SN1", "SN2"]
    first = out[0]
    assert first["status"] == "in_stock"
    assert first["product"] == {"id": str(p.id), "name": "SSD 1TB"}
    assert first["vendor_name"] == "Digit Computers"
    assert first["purchase_date"] == "2026-11-02"
    assert first["vendor_warranty_until"] == "2027-11-02"
    assert first["notes"] == "box 1"
    inv = db.get(PurchaseInvoice, ln.purchase_invoice_id)
    assert first["source"] == {
        "type": "purchase_invoice",
        "id": str(inv.id),
        "line_id": str(ln.id),
        "number": inv.number,
        "line_no": 1,
    }
    units = _units(db, p)
    assert len(units) == 2
    assert all(u.vendor_id == v.id and u.created_by == ctx.user.id for u in units)
    (audit,) = db.scalars(
        select(AuditLog).where(AuditLog.action == "serial_unit.created")
    ).all()
    assert audit.after["count"] == 2
    assert audit.after["source"]["line_id"] == str(ln.id)
    assert audit.after["source"]["type"] == "purchase_invoice"


def test_batch_normalises_and_rejects_dupes_in_batch(client, ctx, db):
    p = _product(db)
    ln = _invoice_line(db, ctx.user, p, 5)
    # A scanner paste "abc 123\n\nABC123\n" split into lines by the CRM.
    r = _batch(
        client,
        ctx.hdr,
        ln,
        [{"serial": "abc 123"}, {"serial": ""}, {"serial": "ABC123"}],
    )
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "Already on file: ABC123"
    assert _units(db) == []
    # Blank lines alone are ignored; the rest is stored normalised.
    r = _batch(client, ctx.hdr, ln, [{"serial": "abc 123"}, {"serial": "  "}])
    assert r.status_code == 201, r.text
    assert [u.serial for u in _units(db)] == ["ABC123"]
    r = _batch(client, ctx.hdr, ln, [{"serial": " "}])
    assert r.status_code == 422, r.text


def test_batch_dupes_on_file_409_lists_serials(client, ctx, db):
    p = _product(db)
    ln = _invoice_line(db, ctx.user, p, 10)
    assert _batch(client, ctx.hdr, ln, [{"serial": "ABC123"}]).status_code == 201
    r = _batch(
        client,
        ctx.hdr,
        ln,
        [
            {"serial": "abc123"},
            {"serial": "XYZ9"},
            {"serial": "xyz 9"},
            {"serial": "N1"},
        ],
    )
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "Already on file: ABC123 (SSD 1TB), XYZ9"
    assert len(_units(db)) == 1
    # IMEI clashes too.
    assert (
        _batch(
            client, ctx.hdr, ln, [{"serial": "I1", "imei": "356938035643809"}]
        ).status_code
        == 201
    )
    r = _batch(client, ctx.hdr, ln, [{"serial": "I2", "imei": "356938035643809"}])
    assert r.status_code == 409, r.text
    assert "356938035643809" in r.json()["detail"]


def test_same_serial_other_product_ok(client, ctx, db):
    a, b = _product(db, "SSD 1TB"), _product(db, "GPU")
    la, lb = _invoice_line(db, ctx.user, a, 2), _invoice_line(db, ctx.user, b, 2)
    assert _batch(client, ctx.hdr, la, [{"serial": "S1"}]).status_code == 201
    assert _batch(client, ctx.hdr, lb, [{"serial": "S1"}]).status_code == 201


def test_source_must_be_confirmed(client, ctx, db):
    p = _product(db)
    for status in ("draft", "cancelled"):
        ln = _invoice_line(db, ctx.user, p, 2, status=status)
        r = _batch(client, ctx.hdr, ln, [{"serial": "S1"}])
        assert r.status_code == 422, r.text
        assert "confirmed" in r.json()["detail"]
        ol = _opening_line(db, p, 2, status=status)
        r = _batch(client, ctx.hdr, ol, [{"serial": "S1"}], "opening_stock_line_id")
        assert r.status_code == 422, r.text
    r = client.post(
        f"{S}/batch",
        headers=ctx.hdr,
        json={
            "source": {"purchase_invoice_line_id": str(uuid.uuid4())},
            "units": [{"serial": "S1"}],
        },
    )
    assert r.status_code == 404, r.text
    # Exactly one source.
    r = client.post(
        f"{S}/batch", headers=ctx.hdr, json={"source": {}, "units": [{"serial": "S"}]}
    )
    assert r.status_code == 422, r.text
    ol = _opening_line(db, p, 2)
    r = _batch(client, ctx.hdr, ol, [{"serial": "O1"}], "opening_stock_line_id")
    assert r.status_code == 201, r.text
    assert r.json()[0]["source"]["type"] == "opening_stock"
    assert r.json()[0]["purchase_date"] == "2026-04-01"
    assert _units(db)[0].opening_stock_line_id == ol.id


def test_product_must_be_serialized(client, ctx, db):
    p = _product(db, tracking="quantity")
    ln = _invoice_line(db, ctx.user, p, 2)
    r = _batch(client, ctx.hdr, ln, [{"serial": "S1"}])
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == "SSD 1TB is not tracked by serial number"


def test_fractional_line_422(client, ctx, db):
    p = _product(db)
    ln = _invoice_line(db, ctx.user, p, "2.5")
    r = _batch(client, ctx.hdr, ln, [{"serial": "S1"}])
    assert r.status_code == 422, r.text
    assert (
        r.json()["detail"]
        == "Line quantity 2.5 is not a whole number; correct the invoice first"
    )


def test_capacity_422(client, ctx, db):
    p = _product(db)
    ln = _invoice_line(db, ctx.user, p, 20, line_no=2)
    units = [{"serial": f"S{i}"} for i in range(20)]
    assert _batch(client, ctx.hdr, ln, units).status_code == 201
    r = _batch(client, ctx.hdr, ln, [{"serial": "S99"}])
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == "Line 2 has 20 units; 20 serials already entered"


def test_capacity_checked_under_lock(client, ctx, db, engine):
    p = _product(db)
    ln = _invoice_line(db, ctx.user, p, 3)
    seen: list[str] = []

    def spy(conn, cursor, statement, params, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", spy)
    try:
        r = _batch(client, ctx.hdr, ln, [{"serial": "A"}, {"serial": "B"}])
    finally:
        event.remove(engine, "before_cursor_execute", spy)
    assert r.status_code == 201, r.text
    lock = next(
        i
        for i, s in enumerate(seen)
        if "FROM purchase_invoices" in s and "FOR UPDATE" in s
    )
    count = next(
        i for i, s in enumerate(seen) if "count(" in s and "FROM serial_units" in s
    )
    assert lock < count
    # A second batch after the first committed sees its units: no room for 2.
    r = _batch(client, ctx.hdr, ln, [{"serial": "C"}, {"serial": "D"}])
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == "Line 1 has 3 units; 2 serials already entered"


def test_switch_after_stock_pending_and_old_line_room(client, ctx, db):
    p = _product(db, tracking="quantity")
    ln = _invoice_line(db, ctx.user, p, 5)
    _stock(db, p, 5)
    assert product_serials_pending(db, p.id) == 0
    p.tracking_type = "serialized"
    db.commit()
    assert product_serials_pending(db, p.id) == 5
    r = client.get(
        f"{S}/source-lines", headers=ctx.hdr, params={"product_id": str(p.id)}
    )
    assert r.status_code == 200, r.text
    assert [(x["line_id"], x["qty"], x["entered"]) for x in r.json()] == [
        (str(ln.id), "5.000", 0)
    ]
    units = [{"serial": f"S{i}"} for i in range(5)]
    assert _batch(client, ctx.hdr, ln, units).status_code == 201
    assert product_serials_pending(db, p.id) == 0


def test_warranty_default_and_override(client, ctx, db):
    p = _product(db, warranty=36)
    ln = _invoice_line(db, ctx.user, p, 3, invoice_date=date(2024, 2, 29))
    r = _batch(
        client,
        ctx.hdr,
        ln,
        [
            {"serial": "D"},
            {"serial": "O", "vendor_warranty_until": "2030-01-31"},
        ],
    )
    assert r.status_code == 201, r.text
    by = {u["serial"]: u for u in r.json()}
    assert by["D"]["vendor_warranty_until"] == "2027-02-28"  # month-end clamp
    assert by["O"]["vendor_warranty_until"] == "2030-01-31"
    assert by["O"]["warranty_active"] is True
    # Changing warranty_months later does not rewrite units.
    p.warranty_months = 1
    db.commit()
    assert _units(db, p)[0].vendor_warranty_until == date(2027, 2, 28)
    # No warranty months -> no default.
    q = _product(db, "GPU")
    lq = _invoice_line(db, ctx.user, q, 1)
    r = _batch(client, ctx.hdr, lq, [{"serial": "G"}])
    assert r.json()[0]["vendor_warranty_until"] is None
    assert r.json()[0]["warranty_active"] is False


def test_vendor_override_in_batch(client, ctx, db):
    v, w = _vendor(db, "Opening Vendor"), _vendor(db, "Other")
    p = _product(db)
    ol = _opening_line(db, p, 3, vendor=v)
    r = _batch(
        client,
        ctx.hdr,
        ol,
        [{"serial": "A"}, {"serial": "B", "vendor_id": str(w.id)}],
        "opening_stock_line_id",
    )
    assert r.status_code == 201, r.text
    assert [u["vendor_name"] for u in r.json()] == ["Opening Vendor", "Other"]
    r = _batch(
        client,
        ctx.hdr,
        ol,
        [{"serial": "C", "vendor_id": str(uuid.uuid4())}],
        "opening_stock_line_id",
    )
    assert r.status_code == 422, r.text


# --- Edit / delete -----------------------------------------------------------------


def _one(client, ctx, db, **kw):
    p = _product(db)
    ln = _invoice_line(db, ctx.user, p, 5)
    r = _batch(client, ctx.hdr, ln, [{"serial": "A1", **kw}, {"serial": "B1"}])
    assert r.status_code == 201, r.text
    return p, r.json()[0]["id"]


def test_update_status_only_in_stock_defective(client, ctx, db):
    _, uid = _one(client, ctx, db)
    r = client.patch(f"{S}/{uid}", headers=ctx.hdr, json={"status": "defective"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "defective"
    r = client.patch(f"{S}/{uid}", headers=ctx.hdr, json={"status": "sold"})
    assert r.status_code == 422, r.text
    r = client.patch(
        f"{S}/{uid}",
        headers=ctx.hdr,
        json={
            "status": "in_stock",
            "serial": " a 2 ",
            "imei": "356938035643809",
            "notes": "dent",
            "vendor_warranty_until": "2028-01-01",
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["status"], d["serial"], d["imei"], d["notes"]) == (
        "in_stock",
        "A2",
        "356938035643809",
        "dent",
    )
    assert d["vendor_warranty_until"] == "2028-01-01"
    r = client.patch(f"{S}/{uid}", headers=ctx.hdr, json={"imei": None})
    assert r.json()["imei"] is None
    # Clash with the other unit.
    r = client.patch(f"{S}/{uid}", headers=ctx.hdr, json={"serial": "b1"})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "Already on file: B1 (SSD 1TB)"
    # A sold unit cannot be changed by hand.
    db.execute(text("UPDATE serial_units SET status='sold' WHERE id=:i"), {"i": uid})
    db.commit()
    r = client.patch(f"{S}/{uid}", headers=ctx.hdr, json={"status": "in_stock"})
    assert r.status_code == 409, r.text
    actions = db.scalars(
        select(AuditLog.action).where(AuditLog.action == "serial_unit.updated")
    ).all()
    assert len(actions) == 3
    assert (
        client.patch(
            f"{S}/{uuid.uuid4()}", headers=ctx.hdr, json={"notes": "x"}
        ).status_code
        == 404
    )


def test_delete_rules(client, ctx, db):
    p, uid = _one(client, ctx, db)
    _stock(db, p, 5)
    assert product_serials_pending(db, p.id) == 3
    r = client.delete(f"{S}/{uid}", headers=ctx.hdr)
    assert r.status_code == 204, r.text
    assert product_serials_pending(db, p.id) == 4
    audit = db.scalars(
        select(AuditLog).where(AuditLog.action == "serial_unit.deleted")
    ).one()
    assert audit.before["serial"] == "A1"
    assert client.get(f"{S}/{uid}", headers=ctx.hdr).status_code == 404
    other = _units(db, p)[0]
    db.execute(
        text("UPDATE serial_units SET status='sold' WHERE id=:i"), {"i": other.id}
    )
    db.commit()
    r = client.delete(f"{S}/{other.id}", headers=ctx.hdr)
    assert r.status_code == 409, r.text
    # Held but linked to a customer: also kept.
    c = Customer(
        client_id="C-SER-1",
        customer_type="company",
        company_name="Acme",
        gst_registration_type="unregistered",
    )
    db.add(c)
    db.flush()
    cid = c.id
    db.execute(
        text("UPDATE serial_units SET status='in_stock', customer_id=:c WHERE id=:i"),
        {"c": cid, "i": other.id},
    )
    db.commit()
    assert client.delete(f"{S}/{other.id}", headers=ctx.hdr).status_code == 409


# --- Lookup -------------------------------------------------------------------------


def test_list_q_prefix_status_filters(client, ctx, db):
    p, q = _product(db, "SSD 1TB"), _product(db, "GPU")
    lp = _invoice_line(db, ctx.user, p, 5)
    oq = _opening_line(db, q, 5)
    assert (
        _batch(
            client,
            ctx.hdr,
            lp,
            [
                {"serial": "ABC1", "imei": "356938035643809"},
                {"serial": "ABD2"},
                {"serial": "ZZ_ABC"},
            ],
        ).status_code
        == 201
    )
    assert (
        _batch(
            client, ctx.hdr, oq, [{"serial": "ABC9"}], "opening_stock_line_id"
        ).status_code
        == 201
    )
    abd = next(u for u in _units(db) if u.serial == "ABD2")
    client.patch(f"{S}/{abd.id}", headers=ctx.hdr, json={"status": "defective"})

    def serials(**params):
        r = client.get(S, headers=ctx.hdr, params=params)
        assert r.status_code == 200, r.text
        return r.json()["total"], [i["serial"] for i in r.json()["items"]]

    assert serials()[0] == 4
    assert serials(q="abc")[1] == ["ABC1", "ABC9"]
    assert serials(q="ab")[0] == 3
    assert serials(q="3569")[1] == ["ABC1"]
    assert serials(q="_")[0] == 0  # LIKE wildcards are literal
    assert serials(q="ab", status="defective")[1] == ["ABD2"]
    assert serials(product_id=str(q.id))[1] == ["ABC9"]
    assert serials(source_type="opening_stock")[1] == ["ABC9"]
    assert serials(source_type="purchase_invoice")[0] == 3
    total, page = serials(limit=2, offset=1)
    assert total == 4 and len(page) == 2
    one = client.get(f"{S}/{abd.id}", headers=ctx.hdr)
    assert one.status_code == 200 and one.json()["serial"] == "ABD2"
    assert client.get(S, headers=ctx.hdr, params={"status": "lost"}).status_code == 422


def test_source_lines_with_room(client, ctx, db):
    v = _vendor(db)
    p = _product(db)
    full = _invoice_line(db, ctx.user, p, 1, vendor=v)
    roomy = _invoice_line(db, ctx.user, p, 3, vendor=v, invoice_date=date(2026, 11, 5))
    _invoice_line(db, ctx.user, p, 3, status="draft")
    ol = _opening_line(db, p, 2, vendor=v)
    _opening_line(db, p, 2, status="draft")
    assert _batch(client, ctx.hdr, full, [{"serial": "F"}]).status_code == 201
    assert _batch(client, ctx.hdr, roomy, [{"serial": "R"}]).status_code == 201
    r = client.get(
        f"{S}/source-lines", headers=ctx.hdr, params={"product_id": str(p.id)}
    )
    assert r.status_code == 200, r.text
    rows = r.json()
    entry = db.get(OpeningStockEntry, ol.entry_id)
    inv = db.get(PurchaseInvoice, roomy.purchase_invoice_id)
    assert rows == [
        {
            "type": "opening_stock",
            "id": str(entry.id),
            "line_id": str(ol.id),
            "line_no": 1,
            "number": entry.number,
            "date": "2026-04-01",
            "vendor": "Digit Computers",
            "qty": "2.000",
            "entered": 0,
        },
        {
            "type": "purchase_invoice",
            "id": str(inv.id),
            "line_id": str(roomy.id),
            "line_no": 1,
            "number": inv.number,
            "date": "2026-11-05",
            "vendor": "Digit Computers",
            "qty": "3.000",
            "entered": 1,
        },
    ]
    q = _product(db, "Chair", tracking="quantity")
    _invoice_line(db, ctx.user, q, 3)
    r = client.get(
        f"{S}/source-lines", headers=ctx.hdr, params={"product_id": str(q.id)}
    )
    assert r.json() == []


def test_cancelled_invoice_lines_excluded(client, ctx, db):
    p = _product(db)
    ln = _invoice_line(db, ctx.user, p, 3)
    inv = db.get(PurchaseInvoice, ln.purchase_invoice_id)
    inv.status = "cancelled"
    db.commit()
    r = client.get(
        f"{S}/source-lines", headers=ctx.hdr, params={"product_id": str(p.id)}
    )
    assert r.json() == []
    assert _batch(client, ctx.hdr, ln, [{"serial": "S"}]).status_code == 422


def test_draft_out_line_serial_counts(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    assert b["lines"][0]["serialized"] is False
    assert (
        pclient.post(f"{PI_URL}/{b['id']}/confirm", headers=padmin).status_code == 200
    )
    p = db.scalars(select(Product)).one()
    d = pclient.get(f"{PI_URL}/{b['id']}", headers=padmin).json()
    assert (
        d["lines"][0]["serialized"],
        d["lines"][0]["serials_entered"],
        d["lines"][0]["serials_pending"],
    ) == (False, 0, 0)
    p.tracking_type = "serialized"
    db.commit()
    d = pclient.get(f"{PI_URL}/{b['id']}", headers=padmin).json()
    line = d["lines"][0]
    assert (line["serialized"], line["serials_entered"], line["serials_pending"]) == (
        True,
        0,
        1,
    )
    pil = db.scalars(select(PurchaseInvoiceLine)).one()
    assert _batch(pclient, padmin, pil, [{"serial": "X"}]).status_code == 201
    line = pclient.get(f"{PI_URL}/{b['id']}", headers=padmin).json()["lines"][0]
    assert (line["serials_entered"], line["serials_pending"]) == (1, 0)


# --- Permissions --------------------------------------------------------------------


def test_permissions(client, ctx, db):
    p = _product(db)
    ln = _invoice_line(db, ctx.user, p, 3)
    r = _batch(client, ctx.hdr, ln, [{"serial": "A"}])
    uid = r.json()[0]["id"]
    _make(db, "emp@x.com", ["Employee"])  # inventory.view only
    _make(db, "none@x.com", [])
    emp, none = _hdr(client, "emp@x.com"), _hdr(client, "none@x.com")
    assert client.get(S, headers=emp).status_code == 200
    assert client.get(f"{S}/{uid}", headers=emp).status_code == 200
    assert (
        client.get(
            f"{S}/source-lines", headers=emp, params={"product_id": str(p.id)}
        ).status_code
        == 200
    )
    for hdr, code in ((emp, "inventory.edit"), (none, "inventory.edit")):
        r = _batch(client, hdr, ln, [{"serial": "B"}])
        assert r.status_code == 403
        assert r.json() == {"detail": f"Missing permission: {code}"}
        assert client.patch(f"{S}/{uid}", headers=hdr, json={}).status_code == 403
        assert client.delete(f"{S}/{uid}", headers=hdr).status_code == 403
    r = client.get(S, headers=none)
    assert r.json() == {"detail": "Missing permission: inventory.view"}
    _make(db, "pm@x.com", ["Purchase Manager"])
    pm = _hdr(client, "pm@x.com")
    assert _batch(client, pm, ln, [{"serial": "B"}]).status_code == 201
    assert db.scalar(select(func.count()).select_from(SerialUnit)) == 2


def test_warranty_active_today(client, ctx, db):
    p = _product(db)
    ln = _invoice_line(db, ctx.user, p, 2)
    today = today_ist()
    r = _batch(
        client,
        ctx.hdr,
        ln,
        [
            {"serial": "T", "vendor_warranty_until": today.isoformat()},
            {
                "serial": "Y",
                "vendor_warranty_until": (today - timedelta(days=1)).isoformat(),
            },
        ],
    )
    assert [u["warranty_active"] for u in r.json()] == [True, False]
