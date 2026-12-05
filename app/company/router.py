import logging
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.auth.deps import CurrentUser
from app.auth.models import User
from app.company.schemas import CompanyIn, CompanyOut
from app.company.service import (
    LOGO_MAX_BYTES,
    CompanyError,
    get_profile,
    logo_file,
    remove_logo,
    update_profile,
    upload_logo,
)
from app.db import get_db
from app.files.errors import (
    STORAGE_ERROR_RESPONSES,
    STORAGE_READ_ERROR_RESPONSES,
    storage_http_error,
)
from app.files.service import FileError
from app.files.storage import Storage, StorageError, get_storage
from app.rbac.deps import require

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/crm/company", tags=["company"])


def _company_http_error(e: CompanyError) -> HTTPException:
    loc = ["body", e.field] if e.field else None
    detail = [{"type": "value_error", "loc": loc, "msg": str(e)}] if loc else str(e)
    return HTTPException(e.status_code, detail)


@router.get("", response_model=CompanyOut)
def get_company(_: CurrentUser, db: Annotated[Session, Depends(get_db)]) -> CompanyOut:
    return CompanyOut.model_validate(get_profile(db), from_attributes=True)


@router.put(
    "",
    response_model=CompanyOut,
    responses={422: {"description": "Invalid GSTIN, state code or logo"}},
)
def put_company(
    body: CompanyIn,
    user: Annotated[User, Depends(require("settings.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> CompanyOut:
    try:
        row = update_profile(db, user, body)
        db.commit()
    except CompanyError as e:
        db.rollback()
        raise _company_http_error(e) from e
    return CompanyOut.model_validate(row, from_attributes=True)


@router.put(
    "/logo",
    response_model=CompanyOut,
    responses={
        422: {"description": "Not a PNG/JPEG image, or larger than 1 MB"},
        **STORAGE_ERROR_RESPONSES,
    },
)
def put_logo(
    request: Request,
    file: Annotated[UploadFile, File()],
    user: Annotated[User, Depends(require("settings.edit"))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> CompanyOut:
    data = file.file.read(LOGO_MAX_BYTES + 1)  # never read past the limit
    try:
        row = upload_logo(
            db,
            user,
            data,
            file.filename or "logo",
            storage,
            ip=request.client.host if request.client else None,
        )
        key = logo_file(db).key  # type: ignore[union-attr]
    except CompanyError as e:
        db.rollback()
        raise _company_http_error(e) from e
    except FileError as e:
        db.rollback()
        raise HTTPException(422, str(e)) from e
    except StorageError as e:
        db.rollback()
        raise storage_http_error(e) from e
    except Exception:
        db.rollback()
        raise
    try:
        db.commit()
    except Exception:
        db.rollback()
        try:
            storage.delete(key)
        except Exception:
            log.exception("failed to delete orphan blob %s", key)
        raise
    return CompanyOut.model_validate(row, from_attributes=True)


@router.delete("/logo", response_model=CompanyOut)
def delete_logo(
    user: Annotated[User, Depends(require("settings.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> CompanyOut:
    row = remove_logo(db, user)
    db.commit()
    return CompanyOut.model_validate(row, from_attributes=True)


@router.get(
    "/logo",
    response_class=Response,
    responses={
        200: {"content": {"image/png": {}, "image/jpeg": {}}},
        404: {"description": "No logo set"},
        **STORAGE_READ_ERROR_RESPONSES,
    },
)
def get_logo(
    _: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> Response:
    f = logo_file(db)
    if f is None:
        raise HTTPException(404, "No logo set")
    try:
        content = storage.get(f.key)
    except FileNotFoundError as e:
        raise HTTPException(404, "Logo file not found") from e
    except StorageError as e:
        raise storage_http_error(e) from e
    return Response(
        content=content,
        media_type=f.content_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )
