from pathlib import Path
from typing import Any, Protocol

from app.config import get_settings


class Storage(Protocol):
    def put(self, key: str, data: bytes, content_type: str) -> None: ...

    def get(self, key: str) -> bytes: ...

    def presigned_url(self, key: str, expires_s: int = 300) -> str: ...


class LocalStorage:
    """Filesystem storage for development/tests."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if not p.is_relative_to(self.root) or p == self.root:
            raise ValueError("storage key escapes the storage root")
        return p

    def put(self, key: str, data: bytes, content_type: str) -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def presigned_url(self, key: str, expires_s: int = 300) -> str:
        # Local files are not directly addressable; the API route
        # GET /api/crm/files/{id}/content streams them (the router builds that
        # URL since it knows the file id). Not usable standalone.
        raise NotImplementedError("LocalStorage has no presigned URLs")


class S3Storage:
    """S3-compatible storage (DigitalOcean Spaces). Objects are private."""

    def __init__(self, *, client: Any, bucket: str) -> None:
        self.client = client
        self.bucket = bucket

    @classmethod
    def from_settings(cls) -> "S3Storage":
        import boto3

        s = get_settings()
        client = boto3.client(
            "s3",
            endpoint_url=s.s3_endpoint,
            region_name=s.s3_region,
            aws_access_key_id=s.s3_key,
            aws_secret_access_key=s.s3_secret,
        )
        assert s.s3_bucket
        return cls(client=client, bucket=s.s3_bucket)

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
            ACL="private",
        )

    def get(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def presigned_url(self, key: str, expires_s: int = 300) -> str:
        return self.client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=expires_s,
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
    return LocalStorage(Path(s.local_storage_dir))
