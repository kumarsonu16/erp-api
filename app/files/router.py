import logging
import uuid
from enum import Enum
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.auth.models import User
from app.config import get_settings
from app.db import get_db
from app.files.errors import STORAGE_ERROR_RESPONSES, storage_http_error
from app.files.models import StoredFile
from app.files.service import FileError, save_upload
from app.files.storage import LocalStorage, Storage, StorageError, get_storage
from app.rbac.deps import require

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/crm/files", tags=["files"])


class Purpose(str, Enum):
    invoice_upload = "invoice_upload"
    document = "document"
    product_image = "product_image"
    pdf_output = "pdf_output"


class FileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    original_name: str
    content_type: str
    size_bytes: int
    sha256: str
    purpose: str


def _get_file(db: Session, file_id: uuid.UUID) -> StoredFile:
    row = db.get(StoredFile, file_id)
    if row is None:
        raise HTTPException(404, "File not found")
    return row


@router.post(
    "", status_code=201, response_model=FileOut, responses=STORAGE_ERROR_RESPONSES
)
def upload(
    request: Request,
    file: Annotated[UploadFile, File()],
    purpose: Annotated[Purpose, Form()],
    user: Annotated[User, Depends(require("files.create"))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> StoredFile:
    limit = get_settings().max_upload_mb * 1024 * 1024
    data = file.file.read(limit + 1)  # never read more than limit + 1 bytes
    try:
        row = save_upload(
            db,
            data=data,
            original_name=file.filename or "upload",
            purpose=purpose.value,
            actor=user,
            storage=storage,
            ip=request.client.host if request.client else None,
        )
    except FileError as e:
        db.rollback()
        raise HTTPException(e.status_code, str(e)) from e
    except StorageError as e:
        db.rollback()
        raise storage_http_error(e) from e
    except Exception:
        db.rollback()
        raise
    key = row.key
    try:
        db.commit()
    except Exception:
        db.rollback()
        try:
            storage.delete(key)
        except Exception:
            log.exception("failed to delete orphan blob %s", key)
        raise
    return row


@router.get("/{file_id}/url")
def download_url(
    file_id: uuid.UUID,
    _: Annotated[User, Depends(require("files.download"))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> dict[str, str]:
    row = _get_file(db, file_id)
    if not isinstance(storage, LocalStorage):
        try:
            return {
                "url": storage.presigned_url(row.key, content_type=row.content_type)
            }
        except NotImplementedError:
            pass  # e.g. Google Drive: stream through the API instead
    return {"url": f"/api/crm/files/{row.id}/content"}


@router.get("/{file_id}/content")
def download_content(
    file_id: uuid.UUID,
    _: Annotated[User, Depends(require("files.download"))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> Response:
    row = _get_file(db, file_id)
    try:
        content = storage.get(row.key)
    except FileNotFoundError as e:
        raise HTTPException(404, "File content not found") from e
    return Response(
        content=content,
        media_type=row.content_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "attachment",
            "Cache-Control": "private, no-store",
        },
    )
