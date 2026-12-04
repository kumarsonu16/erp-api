"""Cancel & correct: cancel a confirmed invoice and open a pre-filled draft."""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.audit.models import AuditLog
from app.files.models import StoredFile
from app.files.storage import PutResult, StorageDisconnected, StorageError, get_storage
from app.inventory.models import Product, StockBalance, StockMovement
from app.inventory.service import main_warehouse, remove_stock
from app.invoice_ai.schema import to_invoice_data
from app.purchases.models import PurchaseInvoice, PurchaseInvoiceLine
from app.rbac.models import Permission, Role
from app.serials.models import SerialUnit
from tests.purchase_fixtures import URL, sample1, upload
from tests.test_purchase_manual import RecordingDrive
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401


class CopyDrive(RecordingDrive):
    """RecordingDrive whose copies return a Drive id + link and can fail."""

    def __init__(self, root) -> None:
        super().__init__(root)
        self.copies: list[tuple[str, str, str | None]] = []
        self.copy_error: Exception | None = None

    def copy(self, src_key, dst_key, filename=None):
        if self.copy_error is not None:
            raise self.copy_error
        super().copy(src_key, dst_key, filename)
        self.copies.append((src_key, dst_key, filename))
        return PutResult(f"drive-{dst_key}", "https://drive/copy")


@pytest.fixture
def drive(pclient, tmp_path):
    d = CopyDrive(tmp_path / "drive")
    pclient.app.dependency_overrides[get_storage] = lambda: d
    return d


def _confirm(client, hdr, inv_id):
    r = client.post(f"{URL}/{inv_id}/confirm", headers=hdr)
    assert r.status_code == 200, r.text
    return r.json()


def _correct(client, hdr, inv_id, reason=None):
    return client.post(
        f"{URL}/{inv_id}/cancel-and-correct", headers=hdr, json={"reason": reason}
    )


def _on_hand(db, product_id):
    return db.scalar(
        select(StockBalance.on_hand)
        .where(
            StockBalance.product_id == product_id,
            StockBalance.warehouse_id == main_warehouse(db).id,
        )
        .execution_options(populate_existing=True)
    )


def _count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def _role_with(db, name, *codes):
    perms = list(db.scalars(select(Permission).where(Permission.code.in_(codes))))
    db.add(Role(name=name, permissions=perms))
    db.commit()


def test_cancel_and_correct_creates_prefilled_draft(pclient, padmin, db, drive):
    b = upload(pclient, padmin).json()
    orig = _confirm(pclient, padmin, b["id"])
    assert orig["number"] == "PI/26-27/00001"
    p = db.scalars(select(Product)).one()
    assert _on_hand(db, p.id) == Decimal(1)
    orig_file = db.get(StoredFile, uuid.UUID(b["file_id"]))
    orig_key = orig_file.key

    r = _correct(pclient, padmin, b["id"], "Wrong rate")
    assert r.status_code == 200, r.text
    out = r.json()
    cancelled, draft = out["cancelled"], out["draft"]

    # The original is cancelled exactly like a plain cancel.
    assert cancelled["id"] == b["id"]
    assert cancelled["status"] == "cancelled"
    assert cancelled["number"] == "PI/26-27/00001"
    assert cancelled["cancel_reason"] == "Wrong rate"
    assert cancelled["corrected_by_number"] == "Draft"
    assert cancelled["corrects_number"] is None
    assert cancelled["corrected_by_id"] == draft["id"]
    assert cancelled["corrects_id"] is None
    assert _on_hand(db, p.id) == Decimal(0)
    assert _count(db, StockMovement) == 2  # receipt + return, nothing for the draft

    # The new draft is pre-filled with the original's final data and choices.
    assert draft["status"] == "draft"
    assert draft["number"] is None
    assert draft["corrects_number"] == "PI/26-27/00001"
    assert draft["corrected_by_number"] is None
    assert draft["corrects_id"] == b["id"]
    assert draft["corrected_by_id"] is None
    assert draft["data"] == orig["data"]
    assert draft["extracted"] == orig["extracted"]
    assert draft["has_corrections"] is True
    assert draft["new_vendor"] is False
    assert draft["line_new_product"] == [False]
    assert draft["vendor"]["matched_by"] == "chosen"
    assert draft["vendor"]["vendor_id"] == orig["vendor"]["vendor_id"]
    assert draft["lines"][0]["matched_by"] == "chosen"
    assert draft["lines"][0]["product_id"] == str(p.id)
    assert draft["errors"] == []
    assert draft["duplicate_of"] is None

    row = db.get(PurchaseInvoice, uuid.UUID(draft["id"]))
    assert row.corrects_id == uuid.UUID(b["id"])
    assert row.corrected == {
        "data": orig["data"],
        "vendor_id": orig["vendor"]["vendor_id"],
        "line_product_ids": [str(p.id)],
        "new_vendor": False,
        "line_new_product": [False],
    }

    # A new file row pointing at a copy of the bill.
    assert draft["has_file"] is True
    assert draft["file_id"] != b["file_id"]
    new_file = db.get(StoredFile, uuid.UUID(draft["file_id"]))
    assert new_file.key != orig_key
    assert new_file.original_name == orig_file.original_name
    assert new_file.content_type == orig_file.content_type
    assert new_file.sha256 == orig_file.sha256
    assert new_file.external_id == f"drive-{new_file.key}"
    assert draft["file_url"] == "https://drive/copy"
    assert drive.copies == [(orig_key, new_file.key, orig_file.original_name)]
    assert drive.get(new_file.key) == drive.get(orig_key)
    assert drive.deleted == []

    audit = db.scalars(
        select(AuditLog).where(AuditLog.action == "purchase_invoice.correction_created")
    ).one()
    assert audit.entity_id == uuid.UUID(draft["id"])

    # GET shows the same links.
    g = pclient.get(f"{URL}/{b['id']}", headers=padmin).json()
    assert g["corrected_by_number"] == "Draft"

    # Confirming the draft books it under a new number.
    new = _confirm(pclient, padmin, draft["id"])
    assert new["number"] == "PI/26-27/00002"
    assert new["corrects_number"] == "PI/26-27/00001"
    assert _on_hand(db, p.id) == Decimal(1)
    g = pclient.get(f"{URL}/{b['id']}", headers=padmin).json()
    assert g["corrected_by_number"] == "PI/26-27/00002"
    assert g["corrected_by_id"] == draft["id"]


def test_cancel_and_correct_without_file(pclient, padmin, db, drive):
    m = pclient.post(f"{URL}/manual", headers=padmin).json()
    data = to_invoice_data(sample1()).model_dump(mode="json")
    r = pclient.put(
        f"{URL}/{m['id']}",
        headers=padmin,
        json={"data": data, "vendor_id": None, "line_product_ids": [None]},
    )
    assert r.status_code == 200, r.text
    orig = _confirm(pclient, padmin, m["id"])

    r = _correct(pclient, padmin, m["id"])
    assert r.status_code == 200, r.text
    draft = r.json()["draft"]
    assert draft["file_id"] is None
    assert draft["has_file"] is False
    assert draft["extracted"] is None
    assert draft["data"] == orig["data"]
    assert draft["corrects_number"] == orig["number"]
    assert drive.copies == []
    assert r.json()["cancelled"]["cancel_reason"] is None


def test_cancel_and_correct_blocked_cleans_up_copy(pclient, padmin, db, drive):
    b = upload(pclient, padmin).json()
    _confirm(pclient, padmin, b["id"])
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
    invoices, files = _count(db, PurchaseInvoice), _count(db, StoredFile)
    moves = _count(db, StockMovement)

    r = _correct(pclient, padmin, b["id"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        "Cannot cancel: stock for CORSAIR TC100 RELAXED FAB BLK/GREY CHAIR "
        "is lower than this invoice added"
    )
    db.expire_all()
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).status == "confirmed"
    assert _count(db, PurchaseInvoice) == invoices
    assert _count(db, StoredFile) == files
    assert _count(db, StockMovement) == moves
    assert len(drive.copies) == 1
    copy_key = drive.copies[0][1]
    assert drive.deleted == [copy_key]
    with pytest.raises(FileNotFoundError):
        drive.get(copy_key)
    orig_key = db.get(StoredFile, uuid.UUID(b["file_id"])).key
    assert drive.get(orig_key)  # the original bill is untouched


@pytest.mark.parametrize(
    ("err", "status"),
    [(StorageError("boom"), 502), (StorageDisconnected("revoked"), 503)],
)
def test_cancel_and_correct_copy_failure_502(pclient, padmin, db, drive, err, status):
    b = upload(pclient, padmin).json()
    _confirm(pclient, padmin, b["id"])
    p = db.scalars(select(Product)).one()
    invoices, files = _count(db, PurchaseInvoice), _count(db, StoredFile)
    drive.copy_error = err

    r = _correct(pclient, padmin, b["id"])
    assert r.status_code == status, r.text
    if status == 502:
        assert r.json()["detail"] == (
            "Couldn't save the bill to Google Drive, please try again"
        )
    db.expire_all()
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).status == "confirmed"
    assert _count(db, PurchaseInvoice) == invoices
    assert _count(db, StoredFile) == files
    assert _on_hand(db, p.id) == Decimal(1)
    assert drive.deleted == []


def test_cancel_and_correct_non_confirmed_409(pclient, padmin, db, drive):
    b = upload(pclient, padmin).json()
    r = _correct(pclient, padmin, b["id"])
    assert r.status_code == 409, r.text
    assert drive.copies == []
    # Already cancelled: no second correction.
    _confirm(pclient, padmin, b["id"])
    assert _correct(pclient, padmin, b["id"]).status_code == 200
    n = _count(db, PurchaseInvoice)
    r = _correct(pclient, padmin, b["id"])
    assert r.status_code == 409, r.text
    assert _count(db, PurchaseInvoice) == n
    assert len(drive.copies) == 1


def test_cancel_and_correct_unknown_404(pclient, padmin):
    assert _correct(pclient, padmin, uuid.uuid4()).status_code == 404


def test_cancel_and_correct_requires_both_permissions(pclient, padmin, db, drive):
    b = upload(pclient, padmin).json()
    _confirm(pclient, padmin, b["id"])
    _role_with(db, "Invoice Clerk", "invoice_ai.view", "invoice_ai.create")
    _role_with(db, "Purchase Remover", "purchases.view", "purchases.delete")
    _make(db, "clerk@x.com", ["Invoice Clerk"])
    _make(db, "remover@x.com", ["Purchase Remover"])
    for email, missing in (
        ("clerk@x.com", "purchases.delete"),
        ("remover@x.com", "invoice_ai.create"),
    ):
        r = _correct(pclient, _hdr(pclient, email), b["id"])
        assert r.status_code == 403, (email, r.text)
        assert r.json() == {"detail": f"Missing permission: {missing}"}
    db.expire_all()
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).status == "confirmed"
    assert drive.copies == []


def test_deleting_correction_draft_clears_corrected_by(pclient, padmin, db, drive):
    b = upload(pclient, padmin).json()
    _confirm(pclient, padmin, b["id"])
    draft = _correct(pclient, padmin, b["id"]).json()["draft"]
    new_key = db.get(StoredFile, uuid.UUID(draft["file_id"])).key
    orig_key = db.get(StoredFile, uuid.UUID(b["file_id"])).key

    r = pclient.delete(f"{URL}/{draft['id']}", headers=padmin)
    assert r.status_code == 204, r.text
    g = pclient.get(f"{URL}/{b['id']}", headers=padmin).json()
    assert g["status"] == "cancelled"
    assert g["corrected_by_number"] is None
    assert g["has_file"] is True
    assert drive.deleted == [new_key]
    assert drive.get(orig_key)  # the cancelled invoice keeps its bill
    db.expire_all()
    assert (
        db.scalar(
            select(func.count())
            .select_from(PurchaseInvoiceLine)
            .where(PurchaseInvoiceLine.purchase_invoice_id == uuid.UUID(b["id"]))
        )
        == 1
    )


def test_cancel_and_correct_missing_source_blob(pclient, padmin, db, drive, caplog):
    b = upload(pclient, padmin).json()
    _confirm(pclient, padmin, b["id"])
    p = db.scalars(select(Product)).one()
    assert _on_hand(db, p.id) == Decimal(1)
    src_key = db.get(StoredFile, uuid.UUID(b["file_id"])).key
    drive.delete(src_key)  # the bill's blob is gone (e.g. backend switched)
    drive.deleted.clear()
    files = _count(db, StoredFile)

    with caplog.at_level("WARNING"):
        r = _correct(pclient, padmin, b["id"])
    assert r.status_code == 200, r.text
    assert r.json()["cancelled"]["status"] == "cancelled"
    draft = r.json()["draft"]
    assert draft["status"] == "draft"
    assert draft["file_id"] is None
    assert draft["has_file"] is False
    assert draft["corrects_id"] == b["id"]
    assert _on_hand(db, p.id) == Decimal(0)
    assert _count(db, StoredFile) == files
    assert drive.copies == []
    assert drive.deleted == []
    assert b["id"] in caplog.text
    assert src_key in caplog.text


def test_cancel_and_correct_deletes_units(pclient, padmin, db, drive, fake):
    from tests.test_purchase_cancel import _with_serials

    b, _ = _with_serials(pclient, padmin, db, fake)
    r = _correct(pclient, padmin, b["id"], "Fix qty")
    assert r.status_code == 200, r.text
    assert db.scalar(select(func.count()).select_from(SerialUnit)) == 0
    audits = db.scalars(
        select(AuditLog).where(AuditLog.action == "serial_unit.deleted")
    ).all()
    assert len(audits) == 2
    assert {a.after["reason"] for a in audits} == {"invoice cancelled"}
    # Not carried to the correction draft.
    assert r.json()["draft"]["status"] == "draft"


def test_cancel_and_correct_blocked_by_sold_unit(pclient, padmin, db, drive, fake):
    from sqlalchemy import text

    from tests.test_purchase_cancel import _with_serials

    b, _ = _with_serials(pclient, padmin, db, fake)
    db.execute(text("UPDATE serial_units SET status = 'sold' WHERE serial = 'XYZ9'"))
    db.commit()
    r = _correct(pclient, padmin, b["id"])
    assert r.status_code == 409, r.text
    assert r.json() == {"detail": "Cannot cancel: serial XYZ9 has been sold"}
    assert _count(db, PurchaseInvoice) == 1
