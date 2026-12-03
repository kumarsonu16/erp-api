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

    def execute(self, http=None):
        d = self.drive
        d.executed.append(self.op)
        d.http_used.append(http)
        if d.fail_queue:
            err = d.fail_queue.pop(0)
            if err is not None:
                raise err
        before = d.fail_before.get(self.op)
        if before:
            raise before.pop(0)
        result = self.fn()
        after = d.fail_after.get(self.op)
        if after:  # the call succeeded server-side but the response was lost
            raise after.pop(0)
        return result


class _Files:
    def __init__(self, d: "FakeDrive") -> None:
        self.d = d

    def generateIds(self, count, space):
        return _Req(
            self.d,
            lambda: {"ids": [self.d.new_id() for _ in range(count)]},
            "files.generateIds",
        )

    def create(self, body, media_body=None, fields=None):
        def run():
            fid = body.get("id") or self.d.new_id()
            if fid in self.d.files:
                raise http_error(409)
            for p in body.get("parents") or []:
                if p != "root":
                    self.d.get(p)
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
            return self.d.resource(fid)

        return _Req(self.d, run, "files.create")

    def get(self, fileId, fields=None):
        return _Req(self.d, lambda: self.d.resource(fileId), "files.get")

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
            return self.d.resource(fileId)

        return _Req(self.d, run, "files.update")

    def copy(self, fileId, body, fields=None):
        def run():
            src = self.d.get(fileId)
            fid = body.get("id") or self.d.new_id()
            if fid in self.d.files:
                raise http_error(409)
            f = dict(src)
            f.update(
                id=fid,
                name=body["name"],
                parents=list(body["parents"]),
                appProperties=dict(body["appProperties"]),
                trashed=False,
                webViewLink=f"https://drive.google.com/file/d/{fid}/view",
            )
            self.d.files[fid] = f
            self.d.copies.append((fileId, fid))
            return self.d.resource(fid)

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
    """Just enough of the Drive v3 resource API for GoogleDriveStorage.

    A file's own ``trashed`` flag means explicitly trashed; like Drive, a file
    inside a trashed folder reports ``trashed: true`` and is hidden from
    ``trashed=false`` queries.
    """

    def __init__(self) -> None:
        self.files: dict[str, dict] = {}
        self.permissions: list[tuple[str, dict]] = []
        self.updates: list[dict] = []
        self.copies: list[tuple[str, str]] = []
        self.executed: list[str] = []
        self.http_used: list[object] = []
        self.fail_queue: list[Exception | None] = []
        self.fail_before: dict[str, list[Exception]] = {}
        self.fail_after: dict[str, list[Exception]] = {}
        self._ids = itertools.count(1)

    def new_id(self) -> str:
        return f"id{next(self._ids)}"

    def get(self, fid: str) -> dict:
        if fid not in self.files:
            raise http_error(404)
        return self.files[fid]

    def is_trashed(self, fid: str) -> bool:
        while fid != "root":
            f = self.files.get(fid)
            if f is None or f["trashed"]:  # deleted ancestor: gone too
                return True
            fid = f["parents"][0]
        return False

    def resource(self, fid: str) -> dict:
        f = self.get(fid)
        return {
            "id": fid,
            "webViewLink": f["webViewLink"],
            "trashed": self.is_trashed(fid),
        }

    def query(self, q: str) -> list[dict]:
        def unq(s: str) -> str:
            return s.replace("\\'", "'").replace("\\\\", "\\")

        live = [f for f in self.files.values() if not self.is_trashed(f["id"])]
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
            if f["mimeType"] == FOLDER_MIME and not self.is_trashed(f["id"])
        )

    def bills(self) -> list[dict]:
        return [f for f in self.files.values() if f["mimeType"] != FOLDER_MIME]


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
    drive.fail_before["permissions.create"] = [http_error(403)]
    with pytest.raises(StorageError):
        gd.put(KEY, b"x", "image/jpeg", filename="a.jpg")
    created = drive.bills()
    assert len(created) == 1 and created[0]["trashed"] is True


def test_put_uses_preallocated_id(gd, drive):
    r = gd.put(KEY, b"x", "image/jpeg", filename="a.jpg")
    # Every create (3 folders + the file) asks for an id first.
    assert drive.executed.count("files.generateIds") == 4
    assert drive.executed.count("files.create") == 4
    assert r.external_id in drive.files


def test_put_lost_response_retry_is_idempotent(gd, drive, sleeps):
    # The first file create succeeds server-side but times out; the retry
    # gets 409 and the existing file is used: exactly one file.
    gd.put("invoice_upload/2026/12/warm.jpg", b"w", "image/jpeg", filename="w.jpg")
    drive.fail_after["files.create"] = [TimeoutError("timed out")]
    r = gd.put(KEY, b"x", "image/jpeg", filename="a.jpg")
    mine = [f for f in drive.bills() if f["appProperties"]["erpKey"] == KEY]
    assert len(mine) == 1
    assert r.external_id == mine[0]["id"]
    assert r.web_url == mine[0]["webViewLink"]
    assert "files.get" in drive.executed
    assert len(sleeps) == 1


def test_folder_create_lost_response_retry_is_idempotent(gd, drive, sleeps):
    drive.fail_after["files.create"] = [http_error(503)]  # first folder ("ERP")
    gd.put(KEY, b"x", "image/jpeg", filename="a.jpg")
    assert drive.folders() == [
        "ERP",
        "ERP/Purchase Invoices",
        "ERP/Purchase Invoices/Drafts",
    ]
    assert len(sleeps) == 1


def test_first_attempt_409_is_an_error(gd, drive):
    drive.fail_before["files.create"] = [http_error(409)]
    with pytest.raises(StorageError):
        gd.put(KEY, b"x", "image/jpeg", filename="a.jpg")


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


def test_put_recovers_from_trashed_cached_folder_same_instance(gd, drive):
    gd.put(KEY, b"x", "image/jpeg", filename="a.jpg")  # cache warm
    drafts = next(f for f in drive.files.values() if f["name"] == "Drafts")
    drafts["trashed"] = True  # owner trashes Drafts; cache still points at it
    k2 = "invoice_upload/2026/12/two.jpg"
    r2 = gd.put(k2, b"y", "image/jpeg", filename="two.jpg")
    parent = drive.files[r2.external_id]["parents"]
    assert len(parent) == 1 and parent[0] != drafts["id"]
    assert drive.files[parent[0]]["name"] == "Drafts"
    assert not drive.is_trashed(r2.external_id)
    assert drive.path_of(r2.external_id) == (
        "ERP/Purchase Invoices/Drafts/2026-12-03_two.jpg"
    )
    assert gd.get(k2) == b"y"  # findable (not trashed)


def test_relocate_recovers_from_trashed_cached_folder_same_instance(gd, drive):
    gd.put(KEY, b"x", "image/jpeg", filename="bill.jpg")
    path = ["Purchase Invoices", "2026-27", "11-November", "V"]
    gd.relocate(KEY, path, "a.jpg")  # cache warm
    old_v = next(f for f in drive.files.values() if f["name"] == "V")
    old_v["trashed"] = True
    k2 = "invoice_upload/2026/12/two.jpg"
    r2 = gd.put(k2, b"y", "image/jpeg", filename="two.jpg")
    gd.relocate(k2, path, "b.jpg")  # same instance, stale cache
    parent = drive.files[r2.external_id]["parents"]
    assert len(parent) == 1 and parent[0] != old_v["id"]
    assert not drive.is_trashed(r2.external_id)
    assert drive.path_of(r2.external_id) == (
        "ERP/Purchase Invoices/2026-27/11-November/V/b.jpg"
    )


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
    c = gd.copy(KEY, dst, filename="bill.jpg")
    assert c.external_id != r.external_id
    assert c.web_url == drive.files[c.external_id]["webViewLink"]
    f = drive.files[c.external_id]
    assert f["appProperties"] == {"erpKey": dst}
    assert drive.path_of(c.external_id) == (
        "ERP/Purchase Invoices/Drafts/2026-12-03_bill.jpg"
    )
    assert (c.external_id, {"type": "anyone", "role": "reader"}) in drive.permissions
    assert gd.get(dst) == b"orig"
    assert gd.get(KEY) == b"orig"  # original untouched


def test_copy_without_filename_falls_back_to_source_name(gd, drive):
    gd.put(KEY, b"orig", "image/jpeg", filename="bill.jpg")
    gd.relocate(KEY, ["Purchase Invoices", "2026-27"], "PI-1 (X).jpg")
    c = gd.copy(KEY, "invoice_upload/2026/12/copy.jpg")
    assert drive.files[c.external_id]["name"] == "2026-12-03_PI-1 (X).jpg"


def test_copy_lost_response_retry_is_idempotent(gd, drive, sleeps):
    gd.put(KEY, b"orig", "image/jpeg", filename="bill.jpg")
    drive.fail_after["files.copy"] = [http_error(500)]
    dst = "invoice_upload/2026/12/copy.jpg"
    c = gd.copy(KEY, dst, filename="bill.jpg")
    copies = [f for f in drive.bills() if f["appProperties"]["erpKey"] == dst]
    assert [f["id"] for f in copies] == [c.external_id]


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


def test_retryable_refresh_error_is_retried_not_disconnected(gd, drive, sleeps):
    drive.fail_queue = [RefreshError("temporarily_unavailable", retryable=True)]
    r = gd.put(KEY, b"x", "image/jpeg", filename="a.jpg")
    assert r.external_id in drive.files
    assert len(sleeps) == 1
    drive.fail_queue = [RefreshError("temporarily_unavailable", retryable=True)] * 3
    with pytest.raises(StorageError) as e:
        gd.put("invoice_upload/2026/12/b.jpg", b"x", "image/jpeg", filename="b.jpg")
    assert not isinstance(e.value, StorageDisconnected)
    assert len(sleeps) == 3


def test_check_ok(gd, drive):
    gd.check()
    assert drive.executed == ["about.get"]


def test_check_is_bounded_no_retries_short_timeout_transport(drive, sleeps):
    marker = object()
    gd = GoogleDriveStorage(
        FakeService(drive), "ERP", sleep=sleeps.append, check_http=marker
    )
    drive.fail_queue = [http_error(503)]
    with pytest.raises(StorageError):
        gd.check()
    assert drive.executed == ["about.get"] and sleeps == []
    gd.check()
    assert drive.http_used == [marker, marker]


def test_from_settings_check_transport_has_short_timeout():
    cfg = Settings(
        _env_file=None,
        storage_backend="gdrive",
        gdrive_client_id="cid",
        gdrive_client_secret="sec",
        gdrive_refresh_token="tok",
    )
    s = GoogleDriveStorage.from_settings(cfg)
    assert s._check_http.http.timeout == 3
    assert s.service._http.http.timeout == 30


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


@pytest.fixture
def clock(monkeypatch):
    from app import main

    t = {"now": 1000.0}
    monkeypatch.setattr(main, "_now", lambda: t["now"])
    main.reset_storage_status_cache()
    yield t
    main.reset_storage_status_cache()


def test_health_reports_drive_disconnected(client, drive, clock):
    gd = GoogleDriveStorage(FakeService(drive), "ERP", sleep=lambda s: None)
    client.app.dependency_overrides[get_storage] = lambda: gd
    assert client.get("/api/health").json() == {"status": "ok", "storage": "ok"}
    clock["now"] += 61
    drive.fail_queue = [RefreshError("invalid_grant")]
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "storage": "drive_disconnected"}


def test_health_caches_storage_status_for_60s(client, drive, clock):
    gd = GoogleDriveStorage(FakeService(drive), "ERP", sleep=lambda s: None)
    client.app.dependency_overrides[get_storage] = lambda: gd
    assert client.get("/api/health").json()["storage"] == "ok"
    clock["now"] += 59
    drive.fail_queue = [RefreshError("invalid_grant")]
    assert client.get("/api/health").json()["storage"] == "ok"
    assert drive.executed == ["about.get"]  # Drive hit once
    clock["now"] += 2
    assert client.get("/api/health").json()["storage"] == "drive_disconnected"
    assert drive.executed == ["about.get", "about.get"]


def test_health_failing_check_is_not_retried(client, drive, clock, sleeps):
    gd = GoogleDriveStorage(FakeService(drive), "ERP", sleep=sleeps.append)
    client.app.dependency_overrides[get_storage] = lambda: gd
    drive.fail_queue = [TimeoutError("slow"), http_error(503)]
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "storage": "drive_disconnected"}
    assert drive.executed == ["about.get"] and sleeps == []


def test_health_never_fails_on_unexpected_error(client, clock):
    class Weird:
        def check(self):
            raise RuntimeError("bug")

    client.app.dependency_overrides[get_storage] = lambda: Weird()
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["storage"] == "drive_disconnected"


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
    bills = drive.bills()
    assert len(bills) == 1
    assert bills[0]["trashed"] is True
    assert _drafts(db) == 0
