import logging
import shutil
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

from app.config import get_settings


class StorageError(Exception):
    """A storage backend failed."""


class StorageDisconnected(StorageError):
    """The backend's credentials are missing, revoked or expired."""


@dataclass
class PutResult:
    external_id: str | None = None
    web_url: str | None = None


class Storage(Protocol):
    def put(
        self, key: str, data: bytes, content_type: str, filename: str | None = None
    ) -> PutResult:
        """Store data under key. ``filename`` (the sanitised original name) is
        only used by backends that show names to people (Google Drive)."""
        ...

    def copy(
        self, src_key: str, dst_key: str, filename: str | None = None
    ) -> PutResult: ...

    def relocate(self, key: str, folder_path: list[str], name: str) -> None: ...

    def get(self, key: str) -> bytes: ...

    def delete(self, key: str) -> None: ...

    def presigned_url(
        self, key: str, expires_s: int = 300, content_type: str | None = None
    ) -> str: ...


class LocalStorage:
    """Filesystem storage for development/tests."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if not p.is_relative_to(self.root) or p == self.root:
            raise ValueError("storage key escapes the storage root")
        return p

    def put(
        self, key: str, data: bytes, content_type: str, filename: str | None = None
    ) -> PutResult:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return PutResult()

    def copy(
        self, src_key: str, dst_key: str, filename: str | None = None
    ) -> PutResult:
        src, dst = self._path(src_key), self._path(dst_key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        return PutResult()

    def relocate(self, key: str, folder_path: list[str], name: str) -> None:
        return None

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def presigned_url(
        self, key: str, expires_s: int = 300, content_type: str | None = None
    ) -> str:
        # Local files are not directly addressable; the API route
        # GET /api/crm/files/{id}/content streams them (the router builds that
        # URL since it knows the file id). Not usable standalone.
        raise NotImplementedError("LocalStorage has no presigned URLs")


log = logging.getLogger(__name__)


@lru_cache
def _s3_client(
    endpoint: str | None, region: str | None, key: str | None, secret: str | None
) -> Any:
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=region,
        aws_access_key_id=key,
        aws_secret_access_key=secret,
    )


class S3Storage:
    """S3-compatible storage (DigitalOcean Spaces). Objects are private."""

    def __init__(self, *, client: Any, bucket: str) -> None:
        self.client = client
        self.bucket = bucket

    @classmethod
    def from_settings(cls) -> "S3Storage":
        s = get_settings()
        if not s.s3_bucket:
            raise RuntimeError("STORAGE_BACKEND=s3 but missing settings: s3_bucket")
        client = _s3_client(s.s3_endpoint, s.s3_region, s.s3_key, s.s3_secret)
        return cls(client=client, bucket=s.s3_bucket)

    def put(
        self, key: str, data: bytes, content_type: str, filename: str | None = None
    ) -> PutResult:
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
            ACL="private",
        )
        return PutResult()

    def copy(
        self, src_key: str, dst_key: str, filename: str | None = None
    ) -> PutResult:
        self.client.copy_object(
            Bucket=self.bucket,
            Key=dst_key,
            CopySource={"Bucket": self.bucket, "Key": src_key},
            ACL="private",
        )
        return PutResult()

    def relocate(self, key: str, folder_path: list[str], name: str) -> None:
        return None

    def get(self, key: str) -> bytes:
        try:
            return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code")
            if code in ("NoSuchKey", "404"):
                raise FileNotFoundError(key) from e
            raise

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)

    def presigned_url(
        self, key: str, expires_s: int = 300, content_type: str | None = None
    ) -> str:
        params: dict[str, str] = {
            "Bucket": self.bucket,
            "Key": key,
            "ResponseContentDisposition": "attachment",
        }
        if content_type:
            params["ResponseContentType"] = content_type
        return self.client.generate_presigned_url(
            "get_object", Params=params, ExpiresIn=expires_s
        )


def get_storage() -> Storage:
    s = get_settings()
    if s.storage_backend == "s3":
        required = ("s3_endpoint", "s3_bucket", "s3_key", "s3_secret", "s3_region")
        missing = [f for f in required if not getattr(s, f)]
        if missing:
            raise RuntimeError(
                "STORAGE_BACKEND=s3 but missing settings: " + ", ".join(missing)
            )
        return S3Storage.from_settings()
    if s.storage_backend == "gdrive":
        from app.files.gdrive import GoogleDriveStorage

        return GoogleDriveStorage.from_settings(s)
    return LocalStorage(Path(s.local_storage_dir))
