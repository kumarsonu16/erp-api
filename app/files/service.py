import hashlib
import re
import uuid
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.config import get_settings
from app.files.models import PURPOSES, StoredFile
from app.files.storage import Storage, get_storage

ALLOWED_TYPES = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png"}

_SIGNATURES = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
)


class FileError(Exception):
    status_code = 400


class UnsupportedFileType(FileError):
    status_code = 415


class FileTooLarge(FileError):
    status_code = 413


class EmptyFile(FileError):
    status_code = 400


class InvalidPurpose(FileError):
    status_code = 422


def detect_content_type(data: bytes) -> str | None:
    """Decide from the leading bytes only; extension and client MIME are ignored."""
    head = data[:16]
    for sig, ctype in _SIGNATURES:
        if head.startswith(sig):
            return ctype
    return None


def sanitise_name(name: str) -> str:
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    name = name[:255]
    return name or "upload"


def scan(data: bytes) -> None:
    # TODO: malware scanning via ClamAV (spec §21 "malware scanning strategy").
    return None


def new_file_key(purpose: str, content_type: str) -> tuple[uuid.UUID, str]:
    """A fresh (file id, storage key) pair for a stored file."""
    now = datetime.now(UTC)
    file_id = uuid.uuid4()
    ext = ALLOWED_TYPES.get(content_type, "")
    return file_id, f"{purpose}/{now:%Y}/{now:%m}/{file_id}{ext}"


def save_upload(
    db: Session,
    *,
    data: bytes,
    original_name: str,
    purpose: str,
    actor: User,
    storage: Storage | None = None,
    ip: str | None = None,
) -> StoredFile:
    if purpose not in PURPOSES:
        raise InvalidPurpose(f"Invalid purpose: {purpose}")
    if not data:
        raise EmptyFile("Empty file")
    if len(data) > get_settings().max_upload_mb * 1024 * 1024:
        raise FileTooLarge("File too large")
    content_type = detect_content_type(data)
    if content_type not in ALLOWED_TYPES:
        raise UnsupportedFileType("Unsupported file type")
    scan(data)

    file_id, key = new_file_key(purpose, content_type)
    row = StoredFile(
        id=file_id,
        key=key,
        original_name=sanitise_name(original_name),
        content_type=content_type,
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        purpose=purpose,
        uploaded_by_id=actor.id,
    )
    db.add(row)
    db.flush()
    record(
        db,
        actor=actor,
        action="file.upload",
        entity_type="stored_file",
        entity_id=row.id,
        after={
            "original_name": row.original_name,
            "content_type": content_type,
            "size_bytes": row.size_bytes,
            "sha256": row.sha256,
            "purpose": purpose,
        },
        ip=ip,
    )
    # Blob goes last: if the put fails the exception propagates and the caller
    # rolls back, leaving no row (and no orphan blob).
    result = (storage or get_storage()).put(
        key, data, content_type, filename=row.original_name
    )
    row.external_id = result.external_id
    row.web_url = result.web_url
    return row
