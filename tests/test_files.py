import hashlib
import re
from pathlib import Path

import pytest
from sqlalchemy import select

from app.audit.models import AuditLog
from app.config import Settings
from app.files.models import StoredFile
from app.files.storage import (
    LocalStorage,
    S3Storage,
    StorageDisconnected,
    StorageError,
    get_storage,
)
from app.main import create_app
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

FIX = Path(__file__).parent / "fixtures"
URL = "/api/crm/files"


@pytest.fixture
def storage(tmp_path):
    return LocalStorage(tmp_path / "uploads")


@pytest.fixture
def fclient(client, storage):
    client.app.dependency_overrides[get_storage] = lambda: storage
    return client


@pytest.fixture
def admin(fclient, db, seeded):  # noqa: F811
    _make(db, "adm@x.com", ["Admin"])
    return _hdr(fclient, "adm@x.com")


def _up(client, hdr, name, data, purpose="invoice_upload", mime="application/pdf"):
    return client.post(
        URL,
        headers=hdr,
        files={"file": (name, data, mime)},
        data={"purpose": purpose},
    )


@pytest.mark.parametrize(
    "fname,ctype,ext",
    [
        ("sample.pdf", "application/pdf", ".pdf"),
        ("sample.png", "image/png", ".png"),
        ("sample.jpg", "image/jpeg", ".jpg"),
    ],
)
def test_upload_pdf_png_jpg_ok(fclient, admin, db, storage, fname, ctype, ext):
    data = (FIX / fname).read_bytes()
    # lie about the client MIME and extension: content decides
    r = _up(fclient, admin, "whatever.bin", data, mime="text/plain")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["content_type"] == ctype
    assert body["size_bytes"] == len(data)
    row = db.get(StoredFile, body["id"])
    assert re.fullmatch(
        rf"invoice_upload/\d{{4}}/\d{{2}}/[0-9a-f-]{{36}}\{ext}", row.key
    )
    assert row.sha256 == hashlib.sha256(data).hexdigest()
    assert storage.get(row.key) == data
    log = db.scalar(select(AuditLog).where(AuditLog.action == "file.upload"))
    assert log.after == {
        "original_name": "whatever.bin",
        "content_type": ctype,
        "size_bytes": len(data),
        "sha256": row.sha256,
        "purpose": "invoice_upload",
    }


def test_exe_renamed_pdf_rejected_415(fclient, admin, db):
    r = _up(fclient, admin, "invoice.pdf", (FIX / "fake.pdf").read_bytes())
    assert r.status_code == 415
    assert db.scalar(select(StoredFile)) is None


def test_oversize_rejected_413(fclient, admin, monkeypatch):
    import app.files.service as svc

    monkeypatch.setattr(svc, "get_settings", lambda: Settings(max_upload_mb=1))
    data = b"%PDF-1.4\n" + b"0" * int(1.1 * 1024 * 1024)
    assert _up(fclient, admin, "big.pdf", data).status_code == 413


def test_empty_rejected_400(fclient, admin):
    assert _up(fclient, admin, "e.pdf", b"").status_code == 400


def test_invalid_purpose_422(fclient, admin):
    data = (FIX / "sample.pdf").read_bytes()
    assert _up(fclient, admin, "a.pdf", data, purpose="nope").status_code == 422


def test_path_traversal_name_sanitised(fclient, admin, db):
    data = (FIX / "sample.pdf").read_bytes()
    r = _up(fclient, admin, "../../etc/passwd.pdf", data)
    assert r.status_code == 201
    row = db.get(StoredFile, r.json()["id"])
    assert ".." not in row.key and "passwd" not in row.key
    assert row.original_name == "passwd.pdf"


def test_name_control_chars_and_length(fclient, admin, db):
    data = (FIX / "sample.pdf").read_bytes()
    r = _up(fclient, admin, "a\x00b\x1f" + "x" * 400 + ".pdf", data)
    row = db.get(StoredFile, r.json()["id"])
    assert len(row.original_name) <= 255
    assert all(ord(c) >= 32 for c in row.original_name)


def test_identical_uploads_not_deduped(fclient, admin, db):
    data = (FIX / "sample.png").read_bytes()
    a = _up(fclient, admin, "a.png", data).json()["id"]
    b = _up(fclient, admin, "a.png", data).json()["id"]
    assert a != b
    assert len(db.scalars(select(StoredFile)).all()) == 2


def test_upload_requires_permission(fclient, db, seeded):  # noqa: F811
    _make(db, "emp@x.com", ["Employee"])
    r = _up(
        fclient, _hdr(fclient, "emp@x.com"), "a.pdf", (FIX / "sample.pdf").read_bytes()
    )
    assert r.status_code == 403


def test_download_url_requires_permission(fclient, admin, db):
    fid = _up(fclient, admin, "a.pdf", (FIX / "sample.pdf").read_bytes()).json()["id"]
    _make(db, "emp@x.com", ["Employee"])
    emp = _hdr(fclient, "emp@x.com")
    assert fclient.get(f"{URL}/{fid}/url", headers=emp).status_code == 403
    assert fclient.get(f"{URL}/{fid}/content", headers=emp).status_code == 403
    assert fclient.get(f"{URL}/{fid}/url").status_code == 401


def test_url_and_content_local(fclient, admin):
    data = (FIX / "sample.pdf").read_bytes()
    fid = _up(fclient, admin, "a.pdf", data).json()["id"]
    r = fclient.get(f"{URL}/{fid}/url", headers=admin)
    assert r.json() == {"url": f"/api/crm/files/{fid}/content"}
    c = fclient.get(r.json()["url"], headers=admin)
    assert c.content == data
    assert c.headers["content-type"] == "application/pdf"
    assert c.headers["x-content-type-options"] == "nosniff"
    assert c.headers["cache-control"] == "private, no-store"
    assert fclient.get(f"{URL}/{fid}/url", headers=admin).status_code == 200


def test_unknown_file_404(fclient, admin):
    r = fclient.get(f"{URL}/00000000-0000-0000-0000-000000000000/url", headers=admin)
    assert r.status_code == 404


def test_local_storage_roundtrip(tmp_path):
    s = LocalStorage(tmp_path)
    s.put("document/2026/11/x.pdf", b"abc", "application/pdf")
    assert s.get("document/2026/11/x.pdf") == b"abc"


def test_local_storage_rejects_escape(tmp_path):
    s = LocalStorage(tmp_path / "root")
    with pytest.raises(ValueError):
        s.put("../evil", b"x", "text/plain")
    with pytest.raises(ValueError):
        s.get("/etc/passwd")


class FakeS3:
    def __init__(self):
        self.calls = []

    def put_object(self, **kw):
        self.calls.append(("put", kw))

    def get_object(self, **kw):
        self.calls.append(("get", kw))
        import io

        return {"Body": io.BytesIO(b"data")}

    def delete_object(self, **kw):
        self.calls.append(("delete", kw))

    def generate_presigned_url(self, op, Params, ExpiresIn):
        self.calls.append(("url", op, Params, ExpiresIn))
        return "https://signed.example/x"


def test_s3_storage_with_fake_client():
    fake = FakeS3()
    s = S3Storage(client=fake, bucket="b")
    s.put("k.pdf", b"data", "application/pdf")
    assert fake.calls[0] == (
        "put",
        {
            "Bucket": "b",
            "Key": "k.pdf",
            "Body": b"data",
            "ContentType": "application/pdf",
            "ACL": "private",
        },
    )
    assert s.get("k.pdf") == b"data"
    assert (
        s.presigned_url("k.pdf", 60, content_type="application/pdf")
        == "https://signed.example/x"
    )
    assert fake.calls[-1] == (
        "url",
        "get_object",
        {
            "Bucket": "b",
            "Key": "k.pdf",
            "ResponseContentDisposition": "attachment",
            "ResponseContentType": "application/pdf",
        },
        60,
    )


def test_s3_storage_botocore_stubber():
    import boto3
    from botocore.stub import Stubber

    client = boto3.client(
        "s3", region_name="us-east-1", aws_access_key_id="a", aws_secret_access_key="b"
    )
    with Stubber(client) as st:
        st.add_response(
            "put_object",
            {},
            {
                "Bucket": "b",
                "Key": "k",
                "Body": b"x",
                "ContentType": "image/png",
                "ACL": "private",
            },
        )
        S3Storage(client=client, bucket="b").put("k", b"x", "image/png")
        st.assert_no_pending_responses()


def test_empty_s3_env_treated_as_unset(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "")
    monkeypatch.setenv("S3_ENDPOINT", "")
    s = Settings()
    assert s.s3_bucket is None and s.s3_endpoint is None


def test_get_storage_s3_missing_config_errors(monkeypatch):
    import app.files.storage as st

    monkeypatch.setattr(
        st, "get_settings", lambda: Settings(storage_backend="s3", s3_bucket="b")
    )
    with pytest.raises(RuntimeError, match="s3_endpoint"):
        get_storage()


def test_get_storage_local(monkeypatch, tmp_path):
    import app.files.storage as st

    monkeypatch.setattr(
        st,
        "get_settings",
        lambda: Settings(storage_backend="local", local_storage_dir=str(tmp_path)),
    )
    assert isinstance(get_storage(), LocalStorage)


def test_app_creates():
    create_app()


class BoomStorage(LocalStorage):
    def put(self, key, data, content_type, filename=None):
        raise RuntimeError("storage down")


def test_put_failure_leaves_no_row_or_audit(fclient, admin, db, tmp_path):
    fclient.app.dependency_overrides[get_storage] = lambda: BoomStorage(tmp_path)
    with pytest.raises(RuntimeError):
        _up(fclient, admin, "a.pdf", (FIX / "sample.pdf").read_bytes())
    assert db.scalar(select(StoredFile)) is None
    assert db.scalar(select(AuditLog).where(AuditLog.action == "file.upload")) is None


def test_commit_failure_deletes_blob(fclient, admin, db, storage, monkeypatch):
    def boom():
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db, "commit", boom)
    with pytest.raises(RuntimeError):
        _up(fclient, admin, "a.pdf", (FIX / "sample.pdf").read_bytes())
    assert not [p for p in storage.root.rglob("*") if p.is_file()]
    assert db.scalar(select(StoredFile)) is None


def test_missing_blob_404(fclient, admin, db, storage):
    fid = _up(fclient, admin, "a.pdf", (FIX / "sample.pdf").read_bytes()).json()["id"]
    storage.delete(db.get(StoredFile, fid).key)
    assert fclient.get(f"{URL}/{fid}/content", headers=admin).status_code == 404


def test_s3_from_settings_requires_bucket_and_caches_client(monkeypatch):
    import app.files.storage as st

    monkeypatch.setattr(st, "get_settings", lambda: Settings())
    with pytest.raises(RuntimeError, match="s3_bucket"):
        S3Storage.from_settings()
    cfg = Settings(
        storage_backend="s3",
        s3_endpoint="https://x.example",
        s3_bucket="b",
        s3_key="k",
        s3_secret="s",
        s3_region="r",
    )
    monkeypatch.setattr(st, "get_settings", lambda: cfg)
    assert S3Storage.from_settings().client is S3Storage.from_settings().client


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
            StorageError("HttpError 500"),
            502,
            "Couldn't save the bill to Google Drive, please try again",
        ),
    ],
)
def test_upload_storage_errors(fclient, admin, db, tmp_path, err, status, msg):
    class FailingStorage(LocalStorage):
        def put(self, key, data, content_type, filename=None):
            raise err

    s = FailingStorage(tmp_path / "failing")
    fclient.app.dependency_overrides[get_storage] = lambda: s
    r = _up(fclient, admin, "sample.pdf", (FIX / "sample.pdf").read_bytes())
    assert r.status_code == status, r.text
    assert r.json()["detail"] == msg
    assert db.scalar(select(StoredFile)) is None
