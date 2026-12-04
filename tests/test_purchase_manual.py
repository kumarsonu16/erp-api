"""Manual purchase drafts, attaching a bill later, and Drive relocation on confirm."""

import uuid
from datetime import date

import pytest
from sqlalchemy import func, select

from app.audit.models import AuditLog
from app.files.models import StoredFile
from app.files.storage import (
    LocalStorage,
    PutResult,
    StorageDisconnected,
    StorageError,
    get_storage,
)
from app.inventory.models import StockMovement
from app.invoice_ai.schema import to_invoice_data
from app.purchases import service as purchase_service
from app.purchases.models import PurchaseInvoice
from app.purchases.service import confirmed_location
from tests.purchase_fixtures import JPEG, URL, sample1, upload
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class RecordingDrive(LocalStorage):
    """LocalStorage that behaves like Drive: puts return an id + link, and
    relocate/delete calls are recorded."""

    def __init__(self, root) -> None:
        super().__init__(root)
        self.relocations: list[tuple[str, list[str], str]] = []
        self.deleted: list[str] = []
        self.fail_relocate = False
        self.put_error: Exception | None = None
        self.get_error: Exception | None = None

    def get(self, key):
        if self.get_error is not None:
            raise self.get_error
        return super().get(key)

    def put(self, key, data, content_type, filename=None):
        if self.put_error is not None:
            raise self.put_error
        super().put(key, data, content_type, filename)
        return PutResult(f"drive-{key}", "https://drive/x")

    def relocate(self, key, folder_path, name):
        if self.fail_relocate:
            raise StorageError("drive down")
        self.relocations.append((key, list(folder_path), name))

    def delete(self, key):
        self.deleted.append(key)
        super().delete(key)


@pytest.fixture
def drive(pclient, tmp_path):
    d = RecordingDrive(tmp_path / "drive")
    pclient.app.dependency_overrides[get_storage] = lambda: d
    return d


def _manual(client, hdr):
    return client.post(f"{URL}/manual", headers=hdr)


def _attach(client, hdr, inv_id, data=JPEG, name="bill.jpg", ctype="image/jpeg"):
    return client.post(
        f"{URL}/{inv_id}/file", headers=hdr, files={"file": (name, data, ctype)}
    )


def _type_sample1(client, hdr, inv_id):
    data = to_invoice_data(sample1()).model_dump(mode="json")
    r = client.put(
        f"{URL}/{inv_id}",
        headers=hdr,
        json={"data": data, "vendor_id": None, "line_product_ids": [None]},
    )
    assert r.status_code == 200, r.text
    return r


def test_manual_draft_has_no_file_and_confirms(pclient, padmin, db, fake):
    r = _manual(pclient, padmin)
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["status"] == "draft"
    assert b["file_id"] is None
    assert b["has_file"] is False
    assert b["file_url"] is None
    assert b["extracted"] is None
    assert fake.calls == []
    _type_sample1(pclient, padmin, b["id"])
    c = pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin)
    assert c.status_code == 200, c.text
    out = c.json()
    assert out["status"] == "confirmed"
    assert out["number"].startswith("PI")
    assert out["has_file"] is False
    n = db.scalar(
        select(func.count())
        .select_from(StockMovement)
        .where(StockMovement.purchase_invoice_id == uuid.UUID(b["id"]))
    )
    assert n == 1
    rows = pclient.get(URL, headers=padmin).json()["items"]
    row = next(x for x in rows if x["id"] == b["id"])
    assert row["has_file"] is False
    assert row["file_url"] is None


def test_attach_file_to_manual_draft(pclient, padmin, db, fake, drive):
    b = _manual(pclient, padmin).json()
    r = _attach(pclient, padmin, b["id"])
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["has_file"] is True
    assert out["file_id"] is not None
    assert out["file_url"] == "https://drive/x"
    assert fake.calls == []  # attach never runs extraction
    f = db.get(StoredFile, uuid.UUID(out["file_id"]))
    assert f.external_id is not None
    assert f.original_name == "bill.jpg"
    g = pclient.get(f"{URL}/{b['id']}/file", headers=padmin)
    assert g.status_code == 200
    assert g.content == JPEG
    rows = pclient.get(URL, headers=padmin).json()["items"]
    row = next(x for x in rows if x["id"] == b["id"])
    assert row["has_file"] is True
    assert row["file_url"] == "https://drive/x"
    # Now "Read with AI" works.
    e = pclient.post(f"{URL}/{b['id']}/extract", headers=padmin)
    assert e.status_code == 200, e.text
    assert fake.calls == ["image/jpeg"]


def test_attach_replaces_and_trashes_old(pclient, padmin, db, drive):
    b = upload(pclient, padmin).json()
    old = db.get(StoredFile, uuid.UUID(b["file_id"]))
    old_id, old_key = old.id, old.key
    r = _attach(pclient, padmin, b["id"], data=PNG, name="scan.png", ctype="image/png")
    assert r.status_code == 200, r.text
    new_id = uuid.UUID(r.json()["file_id"])
    assert new_id != old_id
    db.expire_all()
    assert db.get(StoredFile, old_id) is None
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).file_id == new_id
    assert drive.deleted == [old_key]
    g = pclient.get(f"{URL}/{b['id']}/file", headers=padmin)
    assert g.content == PNG


def test_attach_old_trash_failure_is_ignored(pclient, padmin, db, drive):
    b = upload(pclient, padmin).json()

    def boom(key):
        raise StorageError("nope")

    drive.delete = boom
    old_id = uuid.UUID(b["file_id"])
    r = _attach(pclient, padmin, b["id"], data=PNG, name="scan.png", ctype="image/png")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["has_file"] is True
    new_id = uuid.UUID(out["file_id"])
    assert new_id != old_id
    db.expire_all()
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).file_id == new_id
    assert db.get(StoredFile, old_id) is None


def test_attach_db_failure_trashes_new_file(pclient, padmin, db, drive, monkeypatch):
    b = upload(pclient, padmin).json()
    inv_id, old_id = uuid.UUID(b["id"]), uuid.UUID(b["file_id"])
    old_key = db.get(StoredFile, old_id).key
    real_record = purchase_service.record

    def failing_record(*args, **kwargs):
        if kwargs.get("action") == "purchase_invoice.file_attached":
            raise RuntimeError("db write failed")
        return real_record(*args, **kwargs)

    # Fails after save_upload has stored the new blob, before the commit.
    monkeypatch.setattr(purchase_service, "record", failing_record)
    with pytest.raises(RuntimeError, match="db write failed"):
        _attach(pclient, padmin, inv_id, data=PNG, name="scan.png", ctype="image/png")
    assert len(drive.deleted) == 1
    new_key = drive.deleted[0]
    assert new_key != old_key
    assert new_key.endswith(".png")
    db.expire_all()
    assert db.get(PurchaseInvoice, inv_id).file_id == old_id
    assert db.get(StoredFile, old_id) is not None
    assert db.scalar(select(func.count()).select_from(StoredFile)) == 1


def test_confirmed_location_vendor_with_slash():
    folders, name = confirmed_location(
        date(2027, 2, 15), "A/B Traders", "PI/26-27/00007", "INV/9", ".pdf"
    )
    assert folders == ["Purchase Invoices", "2026-27", "02-February", "A/B Traders"]
    assert name == "PI-26-27-00007 (INV-9).pdf"


def test_confirmed_location_without_vendor_invoice_no():
    folders, name = confirmed_location(
        date(2026, 4, 1), "Digit", "PI/26-27/00001", None, ".jpg"
    )
    assert folders == ["Purchase Invoices", "2026-27", "04-April", "Digit"]
    assert name == "PI-26-27-00001.jpg"


def test_attach_on_confirmed_409(pclient, padmin, db, drive):
    b = upload(pclient, padmin).json()
    assert pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin).status_code == 200
    n_files = db.scalar(select(func.count()).select_from(StoredFile))
    r = _attach(pclient, padmin, b["id"])
    assert r.status_code == 409
    assert db.scalar(select(func.count()).select_from(StoredFile)) == n_files


def test_attach_unknown_invoice_404(pclient, padmin):
    assert _attach(pclient, padmin, uuid.uuid4()).status_code == 404


def test_attach_rejects_unsupported_file(pclient, padmin, db):
    b = _manual(pclient, padmin).json()
    r = _attach(pclient, padmin, b["id"], data=b"MZ junk", name="x.exe")
    assert r.status_code == 415
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).file_id is None


@pytest.mark.parametrize(
    ("err", "status", "msg"),
    [
        (
            StorageDisconnected("invalid_grant"),
            503,
            (
                "Google Drive is disconnected — ask an admin to run "
                "scripts/gdrive_connect.py"
            ),
        ),
        (
            StorageError("500"),
            502,
            "Couldn't save the bill to Google Drive, please try again",
        ),
    ],
)
def test_attach_storage_errors(pclient, padmin, db, drive, err, status, msg):
    b = _manual(pclient, padmin).json()
    drive.put_error = err
    r = _attach(pclient, padmin, b["id"])
    assert r.status_code == status
    assert r.json()["detail"] == msg
    db.expire_all()
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).file_id is None
    assert db.scalar(select(func.count()).select_from(StoredFile)) == 0


def test_extract_without_file_409(pclient, padmin, fake):
    b = _manual(pclient, padmin).json()
    r = pclient.post(f"{URL}/{b['id']}/extract", headers=padmin)
    assert r.status_code == 409
    assert r.json()["detail"] == "Attach the bill first"
    assert fake.calls == []


def test_get_file_without_file_404(pclient, padmin):
    b = _manual(pclient, padmin).json()
    assert pclient.get(f"{URL}/{b['id']}/file", headers=padmin).status_code == 404


def test_delete_manual_draft_without_file(pclient, padmin, db):
    b = _manual(pclient, padmin).json()
    r = pclient.delete(f"{URL}/{b['id']}", headers=padmin)
    assert r.status_code == 204, r.text
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])) is None
    log = db.scalar(
        select(AuditLog).where(
            AuditLog.action == "purchase_invoice.deleted",
            AuditLog.entity_id == uuid.UUID(b["id"]),
        )
    )
    assert log.before["file_id"] is None


def test_confirm_relocates_drive_file(pclient, padmin, db, drive):
    b = upload(pclient, padmin).json()
    f = db.get(StoredFile, uuid.UUID(b["file_id"]))
    key = f.key
    c = pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin)
    assert c.status_code == 200, c.text
    number = c.json()["number"]
    assert drive.relocations == [
        (
            key,
            ["Purchase Invoices", "2026-27", "11-November", "Digit Computers Pvt Ltd"],
            f"{number.replace('/', '-')} (DCPL-09858-26-27).jpg",
        )
    ]
    db.expire_all()
    assert db.get(StoredFile, f.id).relocate_pending is False
    # Already relocated: viewing doesn't move it again.
    pclient.get(f"{URL}/{b['id']}", headers=padmin)
    assert len(drive.relocations) == 1


def test_confirm_does_not_relocate_non_drive_file(pclient, padmin, db, pstorage):
    b = upload(pclient, padmin).json()
    assert pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin).status_code == 200
    db.expire_all()
    assert db.get(StoredFile, uuid.UUID(b["file_id"])).relocate_pending is False


def test_relocate_failure_does_not_block_confirm_and_retries_on_get(
    pclient, padmin, db, drive
):
    b = upload(pclient, padmin).json()
    fid = uuid.UUID(b["file_id"])
    drive.fail_relocate = True
    c = pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin)
    assert c.status_code == 200, c.text
    assert c.json()["status"] == "confirmed"
    db.expire_all()
    assert db.get(StoredFile, fid).relocate_pending is True
    # Still failing: the GET succeeds anyway.
    g = pclient.get(f"{URL}/{b['id']}", headers=padmin)
    assert g.status_code == 200
    db.expire_all()
    assert db.get(StoredFile, fid).relocate_pending is True
    # Drive back: the next GET relocates and clears the flag.
    drive.fail_relocate = False
    g = pclient.get(f"{URL}/{b['id']}", headers=padmin)
    assert g.status_code == 200
    assert len(drive.relocations) == 1
    db.expire_all()
    assert db.get(StoredFile, fid).relocate_pending is False


def test_employee_cannot_create_manual_or_attach(pclient, padmin, db, seeded):  # noqa: F811
    b = _manual(pclient, padmin).json()
    _make(db, "emp@x.com", ["Employee"])
    emp = _hdr(pclient, "emp@x.com")
    assert _manual(pclient, emp).status_code == 403
    assert _attach(pclient, emp, b["id"]).status_code == 403


DRIVE_DOWN_MSG = (
    "Google Drive is disconnected — ask an admin to run scripts/gdrive_connect.py"
)
LOAD_FAILED_MSG = "Couldn't load the bill from Google Drive, please try again"
READ_ERRORS = [
    (StorageDisconnected("invalid_grant"), 503, DRIVE_DOWN_MSG),
    (StorageError("HttpError 500 from drive"), 502, LOAD_FAILED_MSG),
]


@pytest.mark.parametrize(("err", "status", "msg"), READ_ERRORS)
def test_get_file_storage_errors(pclient, padmin, drive, err, status, msg):
    b = upload(pclient, padmin).json()
    drive.get_error = err
    r = pclient.get(f"{URL}/{b['id']}/file", headers=padmin)
    assert r.status_code == status, r.text
    assert r.json()["detail"] == msg


@pytest.mark.parametrize(("err", "status", "msg"), READ_ERRORS)
def test_extract_storage_errors(pclient, padmin, db, drive, err, status, msg):
    b = upload(pclient, padmin).json()
    drive.get_error = err
    r = pclient.post(f"{URL}/{b['id']}/extract", headers=padmin)
    assert r.status_code == status, r.text
    assert r.json()["detail"] == msg
    db.expire_all()
    assert db.get(PurchaseInvoice, uuid.UUID(b["id"])).status == "draft"


def test_storage_http_error_logs_cause(caplog):
    from app.purchases.router import storage_http_error

    with caplog.at_level("WARNING"):
        exc = storage_http_error(StorageError("HttpError 500 quota exceeded"))
    assert exc.status_code == 502
    assert "HttpError 500 quota exceeded" in caplog.text
    assert any(r.exc_info for r in caplog.records)


def test_attach_storage_error_is_logged(pclient, padmin, drive, caplog):
    b = _manual(pclient, padmin).json()
    drive.put_error = StorageError("HttpError 503 backendError")
    with caplog.at_level("WARNING"):
        r = _attach(pclient, padmin, b["id"])
    assert r.status_code == 502
    assert "HttpError 503 backendError" in caplog.text


def test_upload_db_failure_trashes_stored_file(pclient, padmin, db, drive, monkeypatch):
    real_record = purchase_service.record

    def failing_record(*args, **kwargs):
        if kwargs.get("action") == "purchase_invoice.uploaded":
            raise RuntimeError("db write failed")
        return real_record(*args, **kwargs)

    # Fails after save_upload stored the blob, before the commit.
    monkeypatch.setattr(purchase_service, "record", failing_record)
    with pytest.raises(RuntimeError, match="db write failed"):
        upload(pclient, padmin)
    assert len(drive.deleted) == 1
    with pytest.raises(FileNotFoundError):
        drive.get(drive.deleted[0])
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(StoredFile)) == 0
    assert db.scalar(select(func.count()).select_from(PurchaseInvoice)) == 0
