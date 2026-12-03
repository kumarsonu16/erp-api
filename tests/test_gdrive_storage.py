"""GoogleDriveStorage against an in-memory fake Drive `service` (no network)."""

import itertools
import re
from datetime import date

import httplib2
import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
from pydantic import ValidationError
from sqlalchemy import func, select

from app.config import Settings
from app.files.gdrive import FOLDER_MIME, GoogleDriveStorage
from app.files.models import StoredFile
from app.files.storage import (
    LocalStorage,
    PutResult,
    StorageDisconnected,
    StorageError,
    get_storage,
)
from app.purchases.models import PurchaseInvoice
from tests.purchase_fixtures import JPEG, upload


def http_error(status: int, body: bytes = b"{}") -> HttpError:
    return HttpError(httplib2.Response({"status": status}), body)


class _Req:
    def __init__(self, drive: "FakeDrive", fn, op: str) -> None:
        self.drive, self.fn, self.op = drive, fn, op

    def execute(self):
        self.drive.executed.append(self.op)
        if self.drive.fail_queue:
            err = self.drive.fail_queue.pop(0)
            if err is not None:
                raise err
        return self.fn()


class _Files:
    def __init__(self, d: "FakeDrive") -> None:
        self.d = d

    def create(self, body, media_body=None, fields=None):
        def run():
            fid = self.d.new_id()
            f = {
                "id": fid,
                "name": body["name"],
                "mimeType": body.get("mimeType"),
                "parents": list(body.get("parents") or ["root"]),
                "appProperties": dict(body.get("appProperties") or {}),
                "trashed": False,
                "webViewLink": f"https://drive.google.com/file/d/{fid}/view",
            }
            if media_body is not None:
                f["content"] = media_body.getbytes(0, media_body.size())
            self.d.files[fid] = f
            return {"id": fid, "webViewLink": f["webViewLink"]}

        return _Req(self.d, run, "files.create")

    def list(self, q, fields=None, pageSize=None, spaces=None):
        def run():
            return {"files": [dict(f) for f in self.d.query(q)]}

        return _Req(self.d, run, "files.list")

    def get_media(self, fileId):
        return _Req(self.d, lambda: self.d.get(fileId)["content"], "files.get_media")

    def update(
        self, fileId, body=None, addParents=None, removeParents=None, fields=None
    ):
        def run():
            f = self.d.get(fileId)
            for p in (addParents or "").split(","):
                if p:
                    self.d.get(p)  # 404 for an unknown parent
            self.d.updates.append(
                {
                    "fileId": fileId,
                    "body": body,
                    "addParents": addParents,
                    "removeParents": removeParents,
                }
            )
            f.update(body or {})
            if addParents or removeParents:
                rm = set((removeParents or "").split(","))
                f["parents"] = [p for p in f["parents"] if p not in rm]
                f["parents"] += [p for p in (addParents or "").split(",") if p]
            return {"id": fileId}

        return _Req(self.d, run, "files.update")

    def copy(self, fileId, body, fields=None):
        def run():
            src = self.d.get(fileId)
            fid = self.d.new_id()
            f = dict(src)
            f.update(
                id=fid,
                name=body["name"],
                parents=list(body["parents"]),
                appProperties=dict(body["appProperties"]),
                webViewLink=f"https://drive.google.com/file/d/{fid}/view",
            )
            self.d.files[fid] = f
            self.d.copies.append((fileId, fid))
            return {"id": fid, "webViewLink": f["webViewLink"]}

        return _Req(self.d, run, "files.copy")


class _Perms:
    def __init__(self, d: "FakeDrive") -> None:
        self.d = d

    def create(self, fileId, body, fields=None):
        def run():
            self.d.get(fileId)
            self.d.permissions.append((fileId, body))
            return {"id": "perm"}

        return _Req(self.d, run, "permissions.create")


class _About:
    def __init__(self, d: "FakeDrive") -> None:
        self.d = d

    def get(self, fields):
        return _Req(self.d, lambda: {"user": {"displayName": "Owner"}}, "about.get")


class FakeDrive:
    """Just enough of the Drive v3 resource API for GoogleDriveStorage."""

    def __init__(self) -> None:
        self.files: dict[str, dict] = {}
        self.permissions: list[tuple[str, dict]] = []
        self.updates: list[dict] = []
        self.copies: list[tuple[str, str]] = []
        self.executed: list[str] = []
        self.fail_queue: list[Exception | None] = []
        self._ids = itertools.count(1)

    def new_id(self) -> str:
        return f"id{next(self._ids)}"

    def get(self, fid: str) -> dict:
        if fid not in self.files:
            raise http_error(404)
        return self.files[fid]

    def query(self, q: str) -> list[dict]:
        def unq(s: str) -> str:
            return s.replace("\\'", "'").replace("\\\\", "\\")

        live = [f for f in self.files.values() if not f["trashed"]]
        assert "trashed=false" in q
        m = re.search(
            r"appProperties has \{ key='erpKey' and value='((?:\\.|[^'])*)' \}", q
        )
        if m:
            return [f for f in live if f["appProperties"].get("erpKey") == unq(m[1])]
        m = re.search(
            r"name='((?:\\.|[^'])*)' and '([^']+)' in parents and mimeType='([^']+)'", q
        )
        assert m, q
        return [
            f
            for f in live
            if f["name"] == unq(m[1]) and m[2] in f["parents"] and f["mimeType"] == m[3]
        ]

    def path_of(self, fid: str) -> str:
        parts = []
        while fid != "root":
            f = self.files[fid]
            parts.append(f["name"])
            fid = f["parents"][0]
        return "/".join(reversed(parts))

    def folders(self) -> list[str]:
        return sorted(
            self.path_of(f["id"])
            for f in self.files.values()
            if f["mimeType"] == FOLDER_MIME and not f["trashed"]
        )


class FakeService:
    """Looks like the discovery-built Drive service (resource accessors)."""

    def __init__(self, drive: FakeDrive) -> None:
        self.d = drive

    def files(self):
        return _Files(self.d)

    def permissions(self):
        return _Perms(self.d)

    def about(self):
        return _About(self.d)


@pytest.fixture
def drive():
    return FakeDrive()


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def gd(drive, sleeps):
    return GoogleDriveStorage(
        FakeService(drive),
        "ERP",
        sleep=sleeps.append,
        today=lambda: date(2026, 12, 3),
    )


KEY = "invoice_upload/2026/12/abc.jpg"


def test_put_creates_in_drafts_shares_and_returns_link(gd, drive):
    r = gd.put(KEY, b"jpegbytes", "image/jpeg", filename="bill 1.jpg")
    assert isinstance(r, PutResult)
    f = drive.files[r.external_id]
    assert r.web_url == f["webViewLink"]
    assert (
        drive.path_of(f["id"]) == "ERP/Purchase Invoices/Drafts/2026-12-03_bill 1.jpg"
    )
    assert f["appProperties"] == {"erpKey": KEY}
    assert f["content"] == b"jpegbytes"
    assert (f["id"], {"type": "anyone", "role": "reader"}) in drive.permissions
    assert gd.get(KEY) == b"jpegbytes"
    # Folders reused (cached) on the next put: no new folder rows.
    gd.put("invoice_upload/2026/12/def.jpg", b"x", "image/jpeg", filename="b.jpg")
    assert drive.folders() == [
        "ERP",
        "ERP/Purchase Invoices",
        "ERP/Purchase Invoices/Drafts",
    ]


def test_put_without_filename_uses_key_basename(gd, drive):
    r = gd.put(KEY, b"x", "image/jpeg")
    assert drive.files[r.external_id]["name"] == "2026-12-03_abc.jpg"


def test_put_share_failure_trashes_new_file(gd, drive):
    # 3 folder lookups + 3 folder creates + file create succeed; the share fails.
    drive.fail_queue = [None] * 7 + [http_error(403)]
    with pytest.raises(StorageError):
        gd.put(KEY, b"x", "image/jpeg", filename="a.jpg")
    created = [f for f in drive.files.values() if f["mimeType"] == "image/jpeg"]
    assert len(created) == 1 and created[0]["trashed"] is True


def test_relocate_builds_folder_path_and_renames(gd, drive):
    r = gd.put(KEY, b"x", "image/jpeg", filename="bill.jpg")
    path = ["Purchase Invoices", "2026-27", "11-November", "DIGIT COMPUTERS PVT. LTD"]
    gd.relocate(KEY, path, "PI-26-27-00002 (DCPL-09858-26-27).jpg")
    assert drive.path_of(r.external_id) == (
        "ERP/Purchase Invoices/2026-27/11-November/DIGIT COMPUTERS PVT. LTD/"
        "PI-26-27-00002 (DCPL-09858-26-27).jpg"
    )
    assert "ERP/Purchase Invoices/2026-27/11-November/DIGIT COMPUTERS PVT. LTD" in (
        drive.folders()
    )
    assert len(drive.files[r.external_id]["parents"]) == 1
    # The link survives the move.
    assert drive.files[r.external_id]["webViewLink"] == r.web_url


def test_relocate_escapes_quotes_in_folder_names(gd, drive):
    r = gd.put(KEY, b"x", "image/jpeg", filename="bill.jpg")
    gd.relocate(KEY, ["Purchase Invoices", "O'Brien \\ Sons"], "a.jpg")
    gd2 = GoogleDriveStorage(FakeService(drive), "ERP", sleep=lambda s: None)
    gd2.relocate(KEY, ["Purchase Invoices", "O'Brien \\ Sons"], "b.jpg")
    assert drive.path_of(r.external_id) == "ERP/Purchase Invoices/O'Brien \\ Sons/b.jpg"
    assert drive.folders().count("ERP/Purchase Invoices/O'Brien \\ Sons") == 1


def test_relocate_recreates_trashed_folder(gd, drive):
    gd.put(KEY, b"x", "image/jpeg", filename="bill.jpg")
    path = ["Purchase Invoices", "2026-27", "11-November", "V"]
    gd.relocate(KEY, path, "a.jpg")
    old_v = next(f for f in drive.files.values() if f["name"] == "V")
    # Owner trashes the vendor folder; a fresh process (empty cache) recreates it.
    old_v["trashed"] = True
    k2 = "invoice_upload/2026/12/two.jpg"
    r2 = gd.put(k2, b"y", "image/jpeg", filename="two.jpg")
    fresh = GoogleDriveStorage(FakeService(drive), "ERP", sleep=lambda s: None)
    fresh.relocate(k2, path, "b.jpg")
    parent = drive.files[r2.external_id]["parents"][0]
    assert parent != old_v["id"]
    assert drive.files[parent]["name"] == "V" and not drive.files[parent]["trashed"]


def test_relocate_cached_folder_404_invalidates_cache(gd, drive):
    gd.put(KEY, b"x", "image/jpeg", filename="bill.jpg")
    path = ["Purchase Invoices", "2026-27", "11-November", "V"]
    gd.relocate(KEY, path, "a.jpg")
    old_v = next(f for f in drive.files.values() if f["name"] == "V")
    del drive.files[old_v["id"]]  # permanently deleted: 404 on use
    k2 = "invoice_upload/2026/12/two.jpg"
    r2 = gd.put(k2, b"y", "image/jpeg", filename="two.jpg")
    gd.relocate(k2, path, "b.jpg")  # same instance, stale cache
    assert drive.path_of(r2.external_id) == (
        "ERP/Purchase Invoices/2026-27/11-November/V/b.jpg"
    )


def test_copy_creates_new_shared_file(gd, drive):
    r = gd.put(KEY, b"orig", "image/jpeg", filename="bill.jpg")
    gd.relocate(KEY, ["Purchase Invoices", "2026-27"], "PI-1 (X).jpg")
    dst = "invoice_upload/2026/12/copy.jpg"
    c = gd.copy(KEY, dst)
    assert c.external_id != r.external_id
    assert c.web_url == drive.files[c.external_id]["webViewLink"]
    f = drive.files[c.external_id]
    assert f["appProperties"] == {"erpKey": dst}
    assert drive.path_of(c.external_id) == (
        "ERP/Purchase Invoices/Drafts/2026-12-03_PI-1 (X).jpg"
    )
    assert (c.external_id, {"type": "anyone", "role": "reader"}) in drive.permissions
    assert gd.get(dst) == b"orig"
    assert gd.get(KEY) == b"orig"  # original untouched


def test_delete_trashes(gd, drive):
    r = gd.put(KEY, b"x", "image/jpeg", filename="bill.jpg")
    gd.delete(KEY)
    assert drive.files[r.external_id]["trashed"] is True
    assert {"fileId": r.external_id, "body": {"trashed": True}} == {
        k: drive.updates[-1][k] for k in ("fileId", "body")
    }
    with pytest.raises(FileNotFoundError):
        gd.get(KEY)
    gd.delete(KEY)  # already gone: no error


def test_retry_on_503_then_success(gd, drive, sleeps):
    drive.fail_queue = [http_error(503), http_error(429)]
    r = gd.put(KEY, b"x", "image/jpeg", filename="a.jpg")
    assert r.external_id in drive.files
    assert len(sleeps) == 2 and all(0 < s <= 2 for s in sleeps)


def test_retry_gives_up_after_two_retries(gd, drive, sleeps):
    drive.fail_queue = [http_error(500), http_error(502), http_error(503)]
    with pytest.raises(StorageError) as e:
        gd.put(KEY, b"x", "image/jpeg", filename="a.jpg")
    assert not isinstance(e.value, StorageDisconnected)
    assert len(sleeps) == 2


def test_invalid_grant_raises_disconnected(gd, drive, sleeps):
    drive.fail_queue = [
        RefreshError("invalid_grant: Token has been expired or revoked.")
    ]
    with pytest.raises(StorageDisconnected):
        gd.put(KEY, b"x", "image/jpeg", filename="a.jpg")
    drive.fail_queue = [http_error(401)]
    with pytest.raises(StorageDisconnected):
        gd.check()
    assert sleeps == []


def test_check_ok(gd, drive):
    gd.check()
    assert drive.executed == ["about.get"]


# --- settings ---------------------------------------------------------------


def test_settings_gdrive_requires_credentials(monkeypatch):
    for v in ("GDRIVE_CLIENT_ID", "GDRIVE_CLIENT_SECRET", "GDRIVE_REFRESH_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    with pytest.raises(ValidationError) as e:
        Settings(_env_file=None, storage_backend="gdrive", gdrive_client_id="cid")
    msg = str(e.value)
    assert "gdrive_client_secret" in msg and "gdrive_refresh_token" in msg
    assert "gdrive_client_id" not in msg.split("missing settings:")[1]
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            storage_backend="gdrive",
            gdrive_client_id="cid",
            gdrive_client_secret="  ",
            gdrive_refresh_token="tok",
        )
    s = Settings(
        _env_file=None,
        storage_backend="gdrive",
        gdrive_client_id="cid",
        gdrive_client_secret="sec",
        gdrive_refresh_token="tok",
    )
    assert s.gdrive_root_folder_name == "ERP"
    assert Settings(_env_file=None, gdrive_client_id="").gdrive_client_id is None


def test_get_storage_returns_drive_backend(monkeypatch):
    import app.files.storage as st

    cfg = Settings(
        _env_file=None,
        storage_backend="gdrive",
        gdrive_client_id="cid",
        gdrive_client_secret="sec",
        gdrive_refresh_token="tok",
        gdrive_root_folder_name="Books",
    )
    monkeypatch.setattr(st, "get_settings", lambda: cfg)
    s = get_storage()
    assert isinstance(s, GoogleDriveStorage)
    assert s.root_folder_name == "Books"


# --- health -----------------------------------------------------------------


def test_health_reports_drive_disconnected(client, drive):
    gd = GoogleDriveStorage(FakeService(drive), "ERP", sleep=lambda s: None)
    client.app.dependency_overrides[get_storage] = lambda: gd
    assert client.get("/api/health").json() == {"status": "ok", "storage": "ok"}
    drive.fail_queue = [RefreshError("invalid_grant")]
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "storage": "drive_disconnected"}


# --- purchases upload -------------------------------------------------------


class _RaisingStorage(LocalStorage):
    def __init__(self, root, exc):
        super().__init__(root)
        self.exc = exc

    def put(self, key, data, content_type, filename=None):
        raise self.exc


def _drafts(db):
    return db.scalar(select(func.count()).select_from(PurchaseInvoice))


def test_upload_drive_disconnected_returns_503(pclient, padmin, db, tmp_path):
    pclient.app.dependency_overrides[get_storage] = lambda: _RaisingStorage(
        tmp_path, StorageDisconnected("invalid_grant")
    )
    r = upload(pclient, padmin)
    assert r.status_code == 503
    assert r.json()["detail"] == (
        "Google Drive is disconnected — ask an admin to run scripts/gdrive_connect.py"
    )
    assert _drafts(db) == 0
    assert db.scalar(select(func.count()).select_from(StoredFile)) == 0


def test_upload_drive_error_returns_502(pclient, padmin, db, tmp_path):
    pclient.app.dependency_overrides[get_storage] = lambda: _RaisingStorage(
        tmp_path, StorageError("boom")
    )
    r = upload(pclient, padmin)
    assert r.status_code == 502
    assert (
        r.json()["detail"] == "Couldn't save the bill to Google Drive, please try again"
    )
    assert _drafts(db) == 0


def test_upload_creates_drive_file_named_after_original(pclient, padmin, db, drive):
    gd = GoogleDriveStorage(
        FakeService(drive), "ERP", sleep=lambda s: None, today=lambda: date(2026, 12, 3)
    )
    pclient.app.dependency_overrides[get_storage] = lambda: gd
    r = upload(pclient, padmin, name="Digit bill.jpg")
    assert r.status_code == 201, r.text
    row = db.scalar(select(StoredFile))
    f = drive.files[row.external_id]
    assert f["name"] == "2026-12-03_Digit bill.jpg"
    assert row.web_url == f["webViewLink"]
    assert f["content"] == JPEG


def test_upload_db_failure_trashes_drive_file(pclient, padmin, db, drive, monkeypatch):
    gd = GoogleDriveStorage(FakeService(drive), "ERP", sleep=lambda s: None)
    pclient.app.dependency_overrides[get_storage] = lambda: gd

    def boom():
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db, "commit", boom)
    with pytest.raises(RuntimeError):
        upload(pclient, padmin)
    bills = [f for f in drive.files.values() if f["mimeType"] == "image/jpeg"]
    assert len(bills) == 1
    assert bills[0]["trashed"] is True
    assert _drafts(db) == 0
