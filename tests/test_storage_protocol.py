from pathlib import Path

import pytest

from app.files.service import save_upload
from app.files.storage import (
    LocalStorage,
    PutResult,
    S3Storage,
    StorageDisconnected,
    StorageError,
)
from tests.test_rbac import _make, seeded  # noqa: F401

FIX = Path(__file__).parent / "fixtures"


def test_local_put_returns_empty_result(tmp_path):
    r = LocalStorage(tmp_path).put("a/b.pdf", b"x", "application/pdf")
    assert r == PutResult()
    assert r.external_id is None and r.web_url is None


def test_local_copy_duplicates_bytes(tmp_path):
    s = LocalStorage(tmp_path)
    s.put("a.pdf", b"hello", "application/pdf")
    r = s.copy("a.pdf", "x/b.pdf")
    assert r == PutResult()
    assert s.get("x/b.pdf") == b"hello" and s.get("a.pdf") == b"hello"


def test_local_relocate_noop(tmp_path):
    s = LocalStorage(tmp_path)
    s.put("a.pdf", b"hello", "application/pdf")
    assert s.relocate("a.pdf", ["ERP", "x"], "n.pdf") is None
    assert s.get("a.pdf") == b"hello"


def test_s3_copy_uses_copy_object():
    calls = []

    class C:
        def copy_object(self, **kw):
            calls.append(kw)

    r = S3Storage(client=C(), bucket="b").copy("src", "dst")
    assert r == PutResult()
    assert calls == [
        {
            "Bucket": "b",
            "Key": "dst",
            "CopySource": {"Bucket": "b", "Key": "src"},
            "ACL": "private",
        }
    ]


def test_error_hierarchy():
    assert issubclass(StorageDisconnected, StorageError)


class LinkStorage(LocalStorage):
    def put(self, key, data, content_type):
        super().put(key, data, content_type)
        return PutResult("abc", "https://drive/x")


def test_save_upload_records_external_link(db, seeded, tmp_path):  # noqa: F811
    user = _make(db, "u@x.com", ["Admin"])
    row = save_upload(
        db,
        data=(FIX / "sample.pdf").read_bytes(),
        original_name="a.pdf",
        purpose="invoice_upload",
        actor=user,
        storage=LinkStorage(tmp_path),
    )
    db.commit()
    db.refresh(row)
    assert row.external_id == "abc"
    assert row.web_url == "https://drive/x"
    assert row.relocate_pending is False


@pytest.mark.parametrize("name", ["gdrive"])
def test_gdrive_backend_not_wired(monkeypatch, name):
    import app.files.storage as st

    class S:
        storage_backend = name

    monkeypatch.setattr(st, "get_settings", lambda: S())
    with pytest.raises(NotImplementedError):
        st.get_storage()
