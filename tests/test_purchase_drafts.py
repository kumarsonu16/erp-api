import uuid
from decimal import Decimal

from sqlalchemy import func, select

from app.inventory.models import Product, StockMovement
from app.inventory.service import create_product
from app.invoice_ai.provider import ExtractionError
from app.invoice_ai.schema import ExtractedInvoice, ExtractedLine
from app.purchases.models import PurchaseInvoice, PurchaseInvoiceLine
from app.vendors.models import Vendor
from tests.purchase_fixtures import JPEG, URL, upload
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401


def _count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def _vendor(db, name="Digit Computers", gstin="07AADCD9156G1ZJ", pan="AADCD9156G"):
    v = Vendor(name=name, gstin=gstin, pan=pan)
    db.add(v)
    db.commit()
    return v


def _chair(db):
    p = create_product(
        db,
        actor=None,
        name="Corsair TC100",
        part_code="CF-9010052-WW",
        hsn="94013900",
        unit="nos",
        gst_rate=Decimal("18.00"),
    )
    db.commit()
    return p


def test_upload_creates_draft_with_suggestions(pclient, padmin, db, fake):
    r = upload(pclient, padmin)
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["status"] == "draft"
    assert b["number"] is None
    assert b["extraction_error"] is None
    assert b["vendor"]["matched_by"] is None
    assert b["vendor"]["vendor_id"] is None
    assert b["lines"][0]["matched_by"] is None
    assert b["lines"][0]["product_id"] is None
    assert b["errors"] == []
    assert b["warnings"] == []
    assert b["duplicate_of"] is None
    assert b["data"]["invoice_number"] == "DCPL/09858/26-27"
    assert Decimal(b["data"]["grand_total"]) == Decimal("15104.00")
    assert b["extracted"]["grand_total"] == "15,104.00"
    assert fake.calls == ["image/jpeg"]
    assert _count(db, Vendor) == 0
    assert _count(db, Product) == 0
    assert _count(db, StockMovement) == 0
    assert _count(db, PurchaseInvoiceLine) == 0
    row = db.get(PurchaseInvoice, uuid.UUID(b["id"]))
    assert row.status == "draft"
    assert row.extracted["invoice_number"] == "DCPL/09858/26-27"
    assert row.corrected is None


def test_upload_suggests_existing_vendor_and_product(pclient, padmin, db):
    v = _vendor(db)
    p = _chair(db)
    b = upload(pclient, padmin).json()
    assert b["vendor"]["matched_by"] == "gstin"
    assert b["vendor"]["vendor_id"] == str(v.id)
    assert b["vendor"]["name"] == "Digit Computers"
    assert b["vendor"]["gstin_differs"] is False
    assert b["lines"][0]["matched_by"] == "part_code"
    assert b["lines"][0]["product_id"] == str(p.id)
    assert b["lines"][0]["product_name"] == "Corsair TC100"


def test_upload_saves_draft_when_provider_fails(pclient, padmin, db, fake):
    fake.error = ExtractionError("busy")
    r = upload(pclient, padmin)
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["extraction_error"] == "busy"
    assert b["extracted"] is None
    assert b["data"]["lines"] == []
    assert "no_lines" in {e["code"] for e in b["errors"]}
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])) is not None


def test_upload_unexpected_provider_crash_still_saves_draft(pclient, padmin, fake):
    fake.error = RuntimeError("boom")
    r = upload(pclient, padmin)
    assert r.status_code == 201, r.text
    assert r.json()["extraction_error"]


def test_upload_rejects_unsupported_file(pclient, padmin, db):
    r = upload(pclient, padmin, data=b"MZ\x90\x00 not an invoice", name="x.exe")
    assert r.status_code == 415
    assert _count(db, PurchaseInvoice) == 0


def test_put_saves_corrections_keeps_extracted(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    data = b["data"]
    data["grand_total"] = "15105.00"
    r = pclient.put(
        f"{URL}/{b['id']}",
        headers=padmin,
        json={"data": data, "vendor_id": None, "line_product_ids": [None]},
    )
    assert r.status_code == 200, r.text
    g = pclient.get(f"{URL}/{b['id']}", headers=padmin).json()
    assert Decimal(g["data"]["grand_total"]) == Decimal("15105.00")
    assert g["extracted"]["grand_total"] == "15,104.00"
    row = db.get(PurchaseInvoice, uuid.UUID(b["id"]))
    db.refresh(row)
    assert row.extracted["grand_total"] == "15,104.00"
    assert row.corrected["data"]["grand_total"] == "15105.00"
    assert row.corrected["line_product_ids"] == [None]


def test_put_chosen_vendor_and_product(pclient, padmin, db):
    v = _vendor(db, name="Other", gstin=None, pan=None)
    p = _chair(db)
    p.part_code = None
    db.commit()
    b = upload(pclient, padmin).json()
    assert b["lines"][0]["matched_by"] is None
    r = pclient.put(
        f"{URL}/{b['id']}",
        headers=padmin,
        json={
            "data": b["data"],
            "vendor_id": str(v.id),
            "line_product_ids": [str(p.id)],
        },
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["vendor"]["matched_by"] == "chosen"
    assert out["vendor"]["vendor_id"] == str(v.id)
    assert out["lines"][0]["matched_by"] == "chosen"
    assert out["lines"][0]["product_id"] == str(p.id)


def test_put_unknown_vendor_or_product_422(pclient, padmin):
    b = upload(pclient, padmin).json()
    r = pclient.put(
        f"{URL}/{b['id']}",
        headers=padmin,
        json={
            "data": b["data"],
            "vendor_id": str(uuid.uuid4()),
            "line_product_ids": [None],
        },
    )
    assert r.status_code == 422
    r = pclient.put(
        f"{URL}/{b['id']}",
        headers=padmin,
        json={
            "data": b["data"],
            "vendor_id": None,
            "line_product_ids": [str(uuid.uuid4())],
        },
    )
    assert r.status_code == 422


def test_put_rejects_mismatched_line_choices(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    r = pclient.put(
        f"{URL}/{b['id']}",
        headers=padmin,
        json={"data": b["data"], "vendor_id": None, "line_product_ids": [None, None]},
    )
    assert r.status_code == 422
    row = db.get(PurchaseInvoice, uuid.UUID(b["id"]))
    db.refresh(row)
    assert row.corrected is None


def test_put_and_extract_rejected_when_confirmed(pclient, padmin, db):
    b = upload(pclient, padmin).json()
    row = db.get(PurchaseInvoice, uuid.UUID(b["id"]))
    row.status = "confirmed"
    db.commit()
    r = pclient.put(
        f"{URL}/{b['id']}",
        headers=padmin,
        json={"data": b["data"], "vendor_id": None, "line_product_ids": [None]},
    )
    assert r.status_code == 409
    r = pclient.post(f"{URL}/{b['id']}/extract", headers=padmin)
    assert r.status_code == 409


def test_rerun_extraction_after_failure(pclient, padmin, fake):
    fake.error = ExtractionError("busy")
    b = upload(pclient, padmin).json()
    fake.error = None
    r = pclient.post(f"{URL}/{b['id']}/extract", headers=padmin)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["extraction_error"] is None
    assert out["data"]["invoice_number"] == "DCPL/09858/26-27"
    assert out["errors"] == []


def test_unregistered_vendor_name_matches(pclient, padmin, db, fake):
    v = _vendor(db, name="Shri Infotech", gstin=None, pan=None)
    _vendor(db, name="Someone Else", gstin=None, pan=None)
    fake.result = ExtractedInvoice(
        vendor_name="SHRI INFOTECH",
        invoice_number="42",
        invoice_date="2026-11-20",
        grand_total="3,500.00",
        lines=[
            ExtractedLine(description="Thing", hsn="8471", quantity="1", rate="3500")
        ],
    )
    b = upload(pclient, padmin).json()
    assert b["vendor"]["matched_by"] is None
    assert b["vendor"]["vendor_id"] is None
    assert b["vendor"]["name_matches"] == [{"id": str(v.id), "name": "Shri Infotech"}]


def test_duplicate_of_points_at_confirmed_invoice(pclient, padmin, db):
    v = _vendor(db)
    first = upload(pclient, padmin).json()
    row = db.get(PurchaseInvoice, uuid.UUID(first["id"]))
    row.status = "confirmed"
    row.number = "PI/26-27/00001"
    row.vendor_id = v.id
    row.vendor_invoice_no = "DCPL/09858/26-27"
    row.vendor_invoice_no_norm = "DCPL/09858/26-27"
    db.commit()
    b = upload(pclient, padmin).json()
    assert b["duplicate_of"] == "PI/26-27/00001"


def test_get_missing_404(pclient, padmin):
    assert pclient.get(f"{URL}/{uuid.uuid4()}", headers=padmin).status_code == 404


def test_upload_requires_permission(pclient, db, seeded):  # noqa: F811
    _make(db, "emp@x.com", ["Employee"])
    hdr = _hdr(pclient, "emp@x.com")
    assert upload(pclient, hdr).status_code == 403
    assert _count(db, PurchaseInvoice) == 0


def test_get_file_streams_bytes(pclient, padmin):
    b = upload(pclient, padmin).json()
    r = pclient.get(f"{URL}/{b['id']}/file", headers=padmin)
    assert r.status_code == 200
    assert r.content == JPEG
    assert r.headers["content-type"] == "image/jpeg"
