import uuid
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select

from app.audit.models import AuditLog
from app.inventory.models import Product, StockBalance, StockMovement
from app.inventory.service import create_product, main_warehouse
from app.invoice_ai.schema import ExtractedLine
from app.purchases.models import PurchaseInvoice, PurchaseInvoiceLine
from app.rbac.models import Permission, Role
from app.vendors.models import Vendor
from tests.purchase_fixtures import URL, sample1, upload
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401


def _count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def _confirm(client, hdr, draft_id):
    return client.post(f"{URL}/{draft_id}/confirm", headers=hdr)


def _put(client, hdr, draft_id, data, **kw):
    body = {"data": data, "vendor_id": None, "line_product_ids": [None]}
    body.update(kw)
    return client.put(f"{URL}/{draft_id}", headers=hdr, json=body)


def _balance(db, product_id):
    wh = main_warehouse(db)
    return db.scalar(
        select(StockBalance).where(
            StockBalance.product_id == product_id,
            StockBalance.warehouse_id == wh.id,
        )
    )


def _product(db, name, part_code):
    p = create_product(
        db,
        actor=None,
        name=name,
        part_code=part_code,
        hsn_code_id=None,
        unit="Nos",
        gst_rate=Decimal("18.00"),
    )
    db.commit()
    return p


def _second_invoice():
    """Same vendor and part code as sample1; qty 2 @ 12,000."""
    return sample1().model_copy(
        update={
            "invoice_number": "DCPL/10001/26-27",
            "total_taxable": "24,000.00",
            "total_cgst": "2,160.00",
            "total_sgst": "2,160.00",
            "grand_total": "28,320.00",
            "lines": [
                ExtractedLine(
                    description="CORSAIR TC100 RELAXED FAB BLK/GREY CHAIR",
                    part_code="CF-9010052-WW",
                    hsn="94013900",
                    quantity="2",
                    unit="Nos",
                    rate="12,000.00",
                    taxable_value="24,000.00",
                    cgst_pct="9",
                    cgst_amount="2,160.00",
                    sgst_pct="9",
                    sgst_amount="2,160.00",
                    total="28,320.00",
                )
            ],
        }
    )


def test_confirm_creates_vendor_product_stock(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "confirmed"
    assert out["number"] == "PI/26-27/00001"
    assert out["errors"] == []

    vendors = db.scalars(select(Vendor)).all()
    assert len(vendors) == 1
    assert vendors[0].gstin == "07AADCD9156G1ZJ"
    assert vendors[0].pan == "AADCD9156G"
    assert vendors[0].name == "Digit Computers Pvt Ltd"

    products = db.scalars(select(Product)).all()
    assert len(products) == 1
    p = products[0]
    assert p.part_code == "CF-9010052-WW"
    assert p.gst_rate == Decimal("18.00")
    assert p.name == "CORSAIR TC100 RELAXED FAB BLK/GREY CHAIR"

    bal = _balance(db, p.id)
    assert bal.on_hand == Decimal(1)
    assert bal.avg_cost == Decimal("12800.0000")

    inv = db.get(PurchaseInvoice, uuid.UUID(b["id"]))
    assert inv.vendor_id == vendors[0].id
    assert inv.vendor_invoice_no == "DCPL/09858/26-27"
    assert inv.vendor_invoice_no_norm == "DCPL/09858/26-27"
    assert inv.grand_total == Decimal("15104.00")
    assert inv.taxable == Decimal("12800.00")
    assert inv.cgst == Decimal("1152.00")
    assert inv.confirmed_by is not None
    assert inv.confirmed_at is not None

    mv = db.scalars(select(StockMovement)).one()
    assert mv.purchase_invoice_id == inv.id
    assert mv.vendor_id == vendors[0].id
    assert mv.qty == Decimal(1)
    assert mv.unit_cost == Decimal("12800.0000")

    line = db.scalars(select(PurchaseInvoiceLine)).one()
    assert line.purchase_invoice_id == inv.id
    assert line.product_id == p.id
    assert line.line_no == 1
    assert line.taxable == Decimal("12800.00")

    # Confirmed view shows the linked vendor and product.
    assert out["vendor"]["vendor_id"] == str(vendors[0].id)
    assert out["lines"][0]["product_id"] == str(p.id)


def test_second_invoice_reuses_vendor_and_product(pclient, padmin, db, fake):
    first = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, first["id"]).status_code == 200
    fake.result = _second_invoice()
    second = upload(pclient, padmin).json()
    r = _confirm(pclient, padmin, second["id"])
    assert r.status_code == 200, r.text
    assert r.json()["number"] == "PI/26-27/00002"
    assert _count(db, Vendor) == 1
    assert _count(db, Product) == 1
    p = db.scalars(select(Product)).one()
    bal = _balance(db, p.id)
    assert bal.on_hand == Decimal(3)
    assert bal.avg_cost == Decimal("12266.6667")


def test_pan_match_reuses_vendor(pclient, padmin, db, fake):
    v = Vendor(name="Digit Computers", gstin="07AADCD9156G1ZJ", pan="AADCD9156G")
    db.add(v)
    db.commit()
    fake.result = sample1().model_copy(update={"vendor_gstin": "29AADCD9156G1ZK"})
    b = upload(pclient, padmin).json()
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 200, r.text
    assert _count(db, Vendor) == 1
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).vendor_id == v.id


def test_admin_choice_overrides_match(pclient, padmin, db):
    _product(db, "Corsair TC100", "CF-9010052-WW")
    other = _product(db, "Other Chair", "OTHER-1")
    b = upload(pclient, padmin).json()
    r = _put(pclient, padmin, b["id"], b["data"], line_product_ids=[str(other.id)])
    assert r.status_code == 200, r.text
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 200, r.text
    mv = db.scalars(select(StockMovement)).one()
    assert mv.product_id == other.id
    assert _balance(db, other.id).on_hand == Decimal(1)
    assert _count(db, Product) == 2


def test_admin_chosen_vendor_used(pclient, padmin, db):
    v = Vendor(name="Chosen Vendor", gstin=None, pan=None)
    db.add(v)
    db.commit()
    b = upload(pclient, padmin).json()
    assert (
        _put(pclient, padmin, b["id"], b["data"], vendor_id=str(v.id)).status_code
        == 200
    )
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    assert _count(db, Vendor) == 1
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).vendor_id == v.id


def test_double_confirm_is_idempotent(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    r1 = _confirm(pclient, padmin, b["id"])
    r2 = _confirm(pclient, padmin, b["id"])
    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    assert r1.json()["number"] == r2.json()["number"] == "PI/26-27/00001"
    p = db.scalars(select(Product)).one()
    assert _balance(db, p.id).on_hand == Decimal(1)
    assert _count(db, StockMovement) == 1
    assert _count(db, PurchaseInvoiceLine) == 1


def test_duplicate_invoice_blocked(pclient, padmin, db):
    first = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, first["id"]).status_code == 200
    second = upload(pclient, padmin).json()
    assert second["duplicate_of"] == "PI/26-27/00001"
    moves = _count(db, StockMovement)
    lines = _count(db, PurchaseInvoiceLine)
    r = _confirm(pclient, padmin, second["id"])
    assert r.status_code == 409, r.text
    assert r.json() == {"detail": "Duplicate of PI/26-27/00001"}
    assert _count(db, StockMovement) == moves
    assert _count(db, PurchaseInvoiceLine) == lines
    row = db.get(PurchaseInvoice, uuid.UUID(second["id"]))
    db.refresh(row)
    assert row.status == "draft"
    assert row.number is None


def test_duplicate_check_normalises_invoice_number(pclient, padmin, db, fake):
    first = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, first["id"]).status_code == 200
    fake.result = sample1().model_copy(update={"invoice_number": "dcpl/09858/26-27 "})
    second = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, second["id"]).status_code == 409


def test_duplicate_blocked_before_new_products_written(pclient, padmin, db, fake):
    """409 rolls back everything: a new product on the duplicate is not kept."""
    first = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, first["id"]).status_code == 200
    dup = sample1()
    dup.lines[0].part_code = "BRAND-NEW-1"
    fake.result = dup
    second = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, second["id"]).status_code == 409
    assert _count(db, Product) == 1


def test_confirm_blocked_by_errors(pclient, padmin, db, fake):
    fake.result = sample1().model_copy(update={"invoice_number": None})
    b = upload(pclient, padmin).json()
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 422, r.text
    codes = {e["code"] for e in r.json()["detail"]["errors"]}
    assert "missing_invoice_number" in codes
    assert _count(db, Vendor) == 0
    assert _count(db, Product) == 0
    assert _count(db, StockMovement) == 0
    assert _count(db, PurchaseInvoiceLine) == 0
    row = db.get(PurchaseInvoice, uuid.UUID(b["id"]))
    db.refresh(row)
    assert row.status == "draft"


def test_new_vendor_with_existing_gstin_blocked(pclient, padmin, db):
    v = Vendor(name="Digit Computers", gstin="07AADCD9156G1ZJ", pan="AADCD9156G")
    db.add(v)
    db.commit()
    b = upload(pclient, padmin).json()
    r = _put(pclient, padmin, b["id"], b["data"], new_vendor=True)
    assert r.status_code == 200, r.text
    issue = next(e for e in r.json()["errors"] if e["code"] == "vendor_gstin_exists")
    assert issue["field"] == "vendor_gstin"
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 422, r.text
    assert "vendor_gstin_exists" in {e["code"] for e in r.json()["detail"]["errors"]}
    assert _count(db, Vendor) == 1
    assert _count(db, StockMovement) == 0


def test_new_product_with_existing_part_code_blocked(pclient, padmin, db):
    _product(db, "Corsair TC100", "CF-9010052-WW")
    b = upload(pclient, padmin).json()
    r = _put(pclient, padmin, b["id"], b["data"], line_new_product=[True])
    assert r.status_code == 200, r.text
    issue = next(e for e in r.json()["errors"] if e["code"] == "part_code_exists")
    assert issue["field"] == "lines[0].part_code"
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 422, r.text
    assert "part_code_exists" in {e["code"] for e in r.json()["detail"]["errors"]}
    assert _count(db, Product) == 1
    assert _count(db, Vendor) == 0


def test_new_vendor_and_product_forced_create(pclient, padmin, db, fake):
    """Forced "create new" with no conflicting keys creates fresh rows."""
    v = Vendor(name="Digit Computers", gstin=None, pan="AADCD9156G")
    db.add(v)
    db.commit()
    _product(db, "Corsair TC100", "CF-9010052-WW")
    x = sample1()
    x.lines[0].part_code = None
    fake.result = x
    b = upload(pclient, padmin).json()
    assert b["vendor"]["matched_by"] == "pan"
    r = _put(
        pclient, padmin, b["id"], b["data"], new_vendor=True, line_new_product=[True]
    )
    assert r.status_code == 200, r.text
    assert r.json()["errors"] == []
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    assert _count(db, Vendor) == 2
    assert _count(db, Product) == 2


def test_unit_cost_without_taxable_value(pclient, padmin, db, fake):
    x = sample1()
    x.lines[0].quantity = "3"
    x.lines[0].rate = "100.00"
    x.lines[0].discount = "10.00"
    x.lines[0].taxable_value = None
    fake.result = x
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    mv = db.scalars(select(StockMovement)).one()
    assert mv.unit_cost == Decimal("96.6667")  # (3 × 100 − 10) / 3
    line = db.scalars(select(PurchaseInvoiceLine)).one()
    assert line.taxable == Decimal("290.00")


def test_confirm_requires_purchases_create(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    perms = db.scalars(
        select(Permission).where(
            Permission.code.in_(["invoice_ai.view", "invoice_ai.create"])
        )
    ).all()
    db.add(Role(name="Invoice Clerk", permissions=list(perms)))
    db.commit()
    _make(db, "clerk@x.com", ["Invoice Clerk"])
    hdr = _hdr(pclient, "clerk@x.com")
    r = _confirm(pclient, hdr, b["id"])
    assert r.status_code == 403
    assert _count(db, StockMovement) == 0


def test_confirm_missing_404(pclient, padmin):
    assert _confirm(pclient, padmin, uuid.uuid4()).status_code == 404


def test_confirm_writes_audit(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    data = b["data"]
    data["vendor_name"] = "Digit Computers Private Limited"
    assert _put(pclient, padmin, b["id"], data).status_code == 200
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    a = db.scalars(
        select(AuditLog).where(
            AuditLog.action == "purchase_invoice.confirmed",
            AuditLog.entity_id == uuid.UUID(b["id"]),
        )
    ).one()
    assert a.before["vendor_name"] == "Digit Computers Pvt Ltd"
    assert a.after["data"]["vendor_name"] == "Digit Computers Private Limited"
    actions = set(db.scalars(select(AuditLog.action)))
    assert {"vendor.created", "product.created"} <= actions
    assert db.get(
        Vendor, db.get(PurchaseInvoice, uuid.UUID(b["id"])).vendor_id
    ).name == ("Digit Computers Private Limited")


def test_list_purchase_invoices(pclient, padmin, db, fake):
    first = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, first["id"]).status_code == 200
    # now() is the transaction start in tests; make the order unambiguous.
    row = db.get(PurchaseInvoice, uuid.UUID(first["id"]))
    row.created_at = row.created_at - timedelta(minutes=5)
    db.commit()
    fake.result = _second_invoice()
    second = upload(pclient, padmin).json()
    r = pclient.get(URL, headers=padmin)
    assert r.status_code == 200, r.text
    rows = r.json()["items"]
    assert [row["id"] for row in rows] == [second["id"], first["id"]]
    c = rows[1]
    assert c["number"] == "PI/26-27/00001"
    assert c["status"] == "confirmed"
    assert c["vendor_name"] == "Digit Computers Pvt Ltd"
    assert c["vendor_invoice_no"] == "DCPL/09858/26-27"
    assert c["invoice_date"] == "2026-11-02"
    assert Decimal(c["grand_total"]) == Decimal("15104.00")
    assert c["created_at"]
    d = rows[0]
    assert d["status"] == "draft"
    assert d["number"] is None
    assert d["vendor_name"] == "Digit Computers Pvt Ltd"
    assert d["vendor_invoice_no"] == "DCPL/10001/26-27"
    assert Decimal(d["grand_total"]) == Decimal("28320.00")


def test_list_requires_purchases_view(pclient, db, seeded):  # noqa: F811
    perm = db.scalar(select(Permission).where(Permission.code == "invoice_ai.view"))
    db.add(Role(name="Invoice Viewer Only", permissions=[perm]))
    db.commit()
    _make(db, "iv@x.com", ["Invoice Viewer Only"])
    assert pclient.get(URL, headers=_hdr(pclient, "iv@x.com")).status_code == 403


def test_unique_race_returns_retry_409(pclient, padmin, db, monkeypatch):
    """A lost unique-key race (e.g. two first receipts of one product) is a
    retryable 409, never a 500, and nothing is kept."""
    from sqlalchemy.exc import IntegrityError

    import app.purchases.service as svc

    def boom(*a, **kw):
        raise IntegrityError("INSERT", {}, Exception('violates "uq_stock_balance"'))

    monkeypatch.setattr(svc, "receive_stock", boom)
    b = upload(pclient, padmin).json()
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 409, r.text
    assert r.json() == {"detail": "Another confirmation is in progress, please retry"}
    assert _count(db, Vendor) == 0
    assert _count(db, Product) == 0
    assert _count(db, PurchaseInvoiceLine) == 0


def test_value_too_long_for_column_blocks(pclient, padmin, db, fake):
    fake.result = sample1().model_copy(update={"vendor_state_code": "Delhi (07)"})
    b = upload(pclient, padmin).json()
    assert any(
        e["code"] == "too_long" and e["field"] == "vendor_state_code"
        for e in b["errors"]
    )
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 422, r.text
    assert _count(db, Vendor) == 0


def _no_gstin_invoice():
    """An unregistered vendor: no GSTIN, no PAN."""
    return sample1().model_copy(
        update={
            "vendor_name": "Shri Infotech",
            "vendor_gstin": None,
            "vendor_pan": None,
            "invoice_number": "SI/42",
        }
    )


def test_unregistered_vendor_reupload_is_possible_duplicate(pclient, padmin, db, fake):
    fake.result = _no_gstin_invoice()
    first = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, first["id"]).status_code == 200
    moves, lines, vendors = (
        _count(db, StockMovement),
        _count(db, PurchaseInvoiceLine),
        _count(db, Vendor),
    )
    second = upload(pclient, padmin).json()
    assert second["vendor"]["vendor_id"] is None
    assert second["duplicate_of"] == "PI/26-27/00001"
    dup = [e for e in second["errors"] if e["code"] == "possible_duplicate"]
    assert len(dup) == 1
    assert dup[0]["field"] == "invoice_number"
    assert "PI/26-27/00001" in dup[0]["message"]
    r = _confirm(pclient, padmin, second["id"])
    assert r.status_code == 422, r.text
    codes = {e["code"] for e in r.json()["detail"]["errors"]}
    assert "possible_duplicate" in codes
    assert _count(db, StockMovement) == moves
    assert _count(db, PurchaseInvoiceLine) == lines
    assert _count(db, Vendor) == vendors


def test_unregistered_vendor_reupload_new_vendor_allowed(pclient, padmin, db, fake):
    fake.result = _no_gstin_invoice()
    first = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, first["id"]).status_code == 200
    second = upload(pclient, padmin).json()
    r = _put(pclient, padmin, second["id"], second["data"], new_vendor=True)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["duplicate_of"] is None
    assert "possible_duplicate" not in {e["code"] for e in out["errors"]}
    r = _confirm(pclient, padmin, second["id"])
    assert r.status_code == 200, r.text
    assert _count(db, Vendor) == 2


def test_unregistered_vendor_reupload_other_vendor_chosen(pclient, padmin, db, fake):
    fake.result = _no_gstin_invoice()
    first = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, first["id"]).status_code == 200
    other = Vendor(name="Other Infotech")
    db.add(other)
    db.commit()
    second = upload(pclient, padmin).json()
    r = _put(pclient, padmin, second["id"], second["data"], vendor_id=str(other.id))
    assert r.status_code == 200, r.text
    assert "possible_duplicate" not in {e["code"] for e in r.json()["errors"]}
    assert r.json()["duplicate_of"] is None
    assert _confirm(pclient, padmin, second["id"]).status_code == 200


def test_bad_gst_pct_blocks_confirm_not_500(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    data = b["data"]
    data["lines"][0]["cgst_pct"] = "1000"
    data["lines"][0]["cess"] = "-5"
    r = _put(pclient, padmin, b["id"], data)
    assert r.status_code == 200, r.text
    codes = {e["code"]: e["field"] for e in r.json()["errors"]}
    assert codes["bad_gst_pct"] == "lines[0].cgst_pct"
    assert codes["bad_cess"] == "lines[0].cess"
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 422, r.text
    assert _count(db, Product) == 0
    assert _count(db, StockMovement) == 0


def test_invalid_pan_blocks_confirm(pclient, padmin, db, fake):
    fake.result = _no_gstin_invoice().model_copy(update={"vendor_pan": "9711246944"})
    b = upload(pclient, padmin).json()
    assert "invalid_pan" in {e["code"] for e in b["errors"]}
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 422, r.text
    assert "invalid_pan" in {e["code"] for e in r.json()["detail"]["errors"]}
    assert _count(db, Vendor) == 0
    assert db.scalar(select(Vendor).where(Vendor.pan == "9711246944")) is None


# --- HSN master linking ------------------------------------------------------


def _hsn_row(db, code):
    from app.masters.models import HsnCode

    return db.scalar(select(HsnCode).where(HsnCode.code == code))


def test_confirm_creates_code_with_rate_and_review_flag(pclient, padmin, db):
    from datetime import date

    from app.masters.hsn import rate_on

    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    code = _hsn_row(db, "94013900")
    assert code is not None
    assert code.needs_review is True and code.source == "invoice"
    assert code.status == "active" and code.kind == "hsn"
    r = rate_on(db, code.id, date(2026, 11, 2))
    assert r.gst_rate == Decimal("18.00") and r.effective_to is None
    assert r.effective_from == date(2026, 11, 2)
    assert rate_on(db, code.id, date(2026, 11, 1)) is None
    line = db.scalars(select(PurchaseInvoiceLine)).one()
    assert line.hsn_code_id == code.id and line.hsn == "94013900"
    audit = db.scalars(
        select(AuditLog).where(AuditLog.action == "hsn_code.created")
    ).one()
    assert audit.after["source"] == "invoice"


def test_confirm_links_existing_code_untouched(pclient, padmin, db):
    from app.masters.models import HsnCode, HsnRate

    existing = HsnCode(
        code="94013900", kind="hsn", status="inactive", needs_review=False,
        source="manual",
    )  # fmt: skip
    db.add(existing)
    db.commit()
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    db.expire_all()
    row = db.get(HsnCode, existing.id)
    assert row.needs_review is False and row.status == "inactive"
    assert row.source == "manual"
    assert _count(db, HsnRate) == 0
    assert _count(db, HsnCode) == 1
    line = db.scalars(select(PurchaseInvoiceLine)).one()
    assert line.hsn_code_id == existing.id


def test_confirm_new_product_gets_hsn(pclient, padmin, db, fake):
    data = sample1()
    data.lines[0].hsn = "9401 39.00"
    fake.result = data
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    p = db.scalars(select(Product)).one()
    code = _hsn_row(db, "94013900")
    assert p.hsn_code_id == code.id
    assert p.gst_rate == Decimal("18.00")
    line = db.scalars(select(PurchaseInvoiceLine)).one()
    assert line.hsn == "94013900"


def test_confirm_fills_missing_product_hsn_keeps_gst_rate(pclient, padmin, db):
    p = create_product(
        db, actor=None, name="Chair", part_code="CF-9010052-WW",
        hsn_code_id=None, unit="Nos", gst_rate=Decimal("12.00"),
    )  # fmt: skip
    db.commit()
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    db.expire_all()
    p = db.get(Product, p.id)
    assert p.hsn_code_id == _hsn_row(db, "94013900").id
    assert p.gst_rate == Decimal("12.00")
    upd = db.scalars(
        select(AuditLog).where(
            AuditLog.action == "product.updated", AuditLog.entity_id == p.id
        )
    ).one()
    assert upd.after == {"hsn_code_id": str(p.hsn_code_id)}


def test_confirm_does_not_replace_other_product_hsn(pclient, padmin, db):
    from app.masters.models import HsnCode

    other = HsnCode(code="9403", kind="hsn", needs_review=False, source="manual")
    db.add(other)
    db.flush()
    p = create_product(
        db, actor=None, name="Chair", part_code="CF-9010052-WW",
        hsn_code_id=other.id, unit="Nos", gst_rate=Decimal("18.00"),
    )  # fmt: skip
    db.commit()
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    db.expire_all()
    assert db.get(Product, p.id).hsn_code_id == other.id
    line = db.scalars(select(PurchaseInvoiceLine)).one()
    assert line.hsn_code_id == _hsn_row(db, "94013900").id
    assert not db.scalars(
        select(AuditLog).where(
            AuditLog.action == "product.updated", AuditLog.entity_id == p.id
        )
    ).all()


def test_ensure_code_on_conflict_returns_existing(db, seeded):  # noqa: F811
    """A concurrent confirm already inserted the code: ensure_code's insert hits
    ON CONFLICT, and the existing row comes back with no duplicate or audit."""
    from datetime import date

    from app.masters.hsn import ensure_code
    from app.masters.models import HsnCode, HsnRate

    first = ensure_code(
        db, None, "85176290", gst_rate=Decimal(18),
        effective_from=date(2026, 11, 2), source="invoice",
    )  # fmt: skip
    db.commit()
    again = ensure_code(
        db, None, "8517 62 90", gst_rate=Decimal(12),
        effective_from=date(2026, 12, 1), source="invoice",
    )  # fmt: skip
    db.commit()
    assert again.id == first.id
    assert (
        db.scalar(
            select(func.count()).select_from(HsnCode).where(HsnCode.code == "85176290")
        )
        == 1
    )
    assert _count(db, HsnRate) == 1
    assert (
        db.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "hsn_code.created")
        )
        == 1
    )


def test_cancel_keeps_codes(pclient, padmin, db):
    from app.masters.models import HsnCode

    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    r = pclient.post(f"{URL}/{b['id']}/cancel", headers=padmin, json={})
    assert r.status_code == 200, r.text
    db.expire_all()
    row = _hsn_row(db, "94013900")
    assert row is not None and row.status == "active"
    assert _count(db, HsnCode) == 1


def _two_line_invoice(hsn1, hsn2, **pct):
    """sample1 with two chair lines (part codes CH-1, CH-2), each 12,800."""
    line = sample1().lines[0]
    lines = [
        line.model_copy(update={"part_code": "CH-1", "hsn": hsn1, **pct}),
        line.model_copy(update={"part_code": "CH-2", "hsn": hsn2, **pct}),
    ]
    return sample1().model_copy(
        update={
            "total_taxable": "25,600.00",
            "total_cgst": "2,304.00",
            "total_sgst": "2,304.00",
            "grand_total": "30,208.00",
            "lines": lines,
        }
    )


def test_confirm_locks_codes_and_products_in_sorted_order(
    pclient, padmin, db, fake, monkeypatch
):
    """Concurrent confirms must lock hsn_codes and product rows in one global
    order (code, product id), not invoice-line order, or they can deadlock."""
    from app.purchases import service as ps

    prods = [
        create_product(
            db,
            actor=None,
            name=f"Chair {pc}",
            part_code=pc,
            hsn_code_id=None,
            unit="Nos",
            gst_rate=Decimal("18.00"),
        )
        for pc in ("CH-1", "CH-2")
    ]
    db.commit()
    codes_seen: list[str] = []
    filled: list[str] = []
    real_ensure, real_fill = ps.ensure_code, ps.fill_product_hsn

    def spy_ensure(db_, actor, code, **kw):
        codes_seen.append(code)
        return real_ensure(db_, actor, code, **kw)

    def spy_fill(db_, product, hsn_id, actor):
        filled.append(str(product.id))
        return real_fill(db_, product, hsn_id, actor)

    monkeypatch.setattr(ps, "ensure_code", spy_ensure)
    monkeypatch.setattr(ps, "fill_product_hsn", spy_fill)
    fake.result = _two_line_invoice("8473", "8471")
    b = upload(pclient, padmin).json()
    assert _confirm(pclient, padmin, b["id"]).status_code == 200
    assert codes_seen == ["8471", "8473"]
    assert filled == sorted(str(p.id) for p in prods)
    db.expire_all()
    by_pc = {p.part_code: p for p in db.scalars(select(Product)).all()}
    assert by_pc["CH-1"].hsn_code_id == _hsn_row(db, "8473").id
    assert by_pc["CH-2"].hsn_code_id == _hsn_row(db, "8471").id


def test_confirm_gst_sum_over_100_creates_code_without_rate(pclient, padmin, db, fake):
    from app.masters.models import HsnRate

    data = sample1()
    data.lines[0].cgst_pct = "60"
    data.lines[0].sgst_pct = "60"
    fake.result = data
    b = upload(pclient, padmin).json()
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 200, r.text
    code = _hsn_row(db, "94013900")
    assert code is not None and code.needs_review is True
    assert _count(db, HsnRate) == 0
    line = db.scalars(select(PurchaseInvoiceLine)).one()
    assert line.hsn_code_id == code.id
