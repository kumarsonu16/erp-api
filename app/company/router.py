import logging
import uuid
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.auth.deps import CurrentUser
from app.auth.models import User
from app.company import bank_accounts as bsvc
from app.company.bank_accounts import BankAccountError
from app.company.models import CompanyBankAccount
from app.company.schemas import BankAccountIn, BankAccountOut, CompanyIn, CompanyOut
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


# --- bank accounts ------------------------------------------------------------

BANK = "/bank-accounts"


def _bank_http_error(e: BankAccountError) -> HTTPException:
    loc = ["body", e.field] if e.field else None
    detail = [{"type": "value_error", "loc": loc, "msg": str(e)}] if loc else str(e)
    return HTTPException(e.status_code, detail)


def _bank_out(db: Session, acc: CompanyBankAccount) -> BankAccountOut:
    used = bool(bsvc.in_use_ids(db, [acc.id]))
    return BankAccountOut.model_validate(bsvc.view(acc, used))


def _bank_write(db: Session, fn: Callable[[], CompanyBankAccount]) -> BankAccountOut:
    try:
        acc = fn()
        db.commit()
    except BankAccountError as e:
        db.rollback()
        raise _bank_http_error(e) from e
    db.refresh(acc)
    return _bank_out(db, acc)


_BANK_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"description": "Bank account not found"},
    409: {"description": "Duplicate account / UPI ID, or a default-account rule"},
}


@router.get(BANK, response_model=list[BankAccountOut])
def list_bank_accounts(
    _: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    include_inactive: bool = True,
) -> list[BankAccountOut]:
    """Default first. Readable by every signed-in user (invoice editors pick
    from it)."""
    rows = bsvc.list_accounts(db, include_inactive=include_inactive)
    used = bsvc.in_use_ids(db, [a.id for a in rows])
    return [BankAccountOut.model_validate(bsvc.view(a, a.id in used)) for a in rows]


@router.post(
    BANK, response_model=BankAccountOut, status_code=201, responses=_BANK_ERRORS
)
def create_bank_account(
    body: BankAccountIn,
    user: Annotated[User, Depends(require("settings.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> BankAccountOut:
    return _bank_write(db, lambda: bsvc.create_account(db, user, body))


@router.get(BANK + "/{aid}", response_model=BankAccountOut, responses=_BANK_ERRORS)
def get_bank_account(
    aid: uuid.UUID, _: CurrentUser, db: Annotated[Session, Depends(get_db)]
) -> BankAccountOut:
    try:
        acc = bsvc.get_account(db, aid)
    except BankAccountError as e:
        raise _bank_http_error(e) from e
    return _bank_out(db, acc)


@router.put(BANK + "/{aid}", response_model=BankAccountOut, responses=_BANK_ERRORS)
def update_bank_account(
    aid: uuid.UUID,
    body: BankAccountIn,
    user: Annotated[User, Depends(require("settings.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> BankAccountOut:
    return _bank_write(db, lambda: bsvc.update_account(db, user, aid, body))


@router.post(
    BANK + "/{aid}/make-default", response_model=BankAccountOut, responses=_BANK_ERRORS
)
def make_default_bank_account(
    aid: uuid.UUID,
    user: Annotated[User, Depends(require("settings.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> BankAccountOut:
    return _bank_write(db, lambda: bsvc.set_default(db, user, aid))


@router.post(
    BANK + "/{aid}/deactivate", response_model=BankAccountOut, responses=_BANK_ERRORS
)
def deactivate_bank_account(
    aid: uuid.UUID,
    user: Annotated[User, Depends(require("settings.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> BankAccountOut:
    return _bank_write(db, lambda: bsvc.set_active(db, user, aid, False))


@router.post(
    BANK + "/{aid}/activate", response_model=BankAccountOut, responses=_BANK_ERRORS
)
def activate_bank_account(
    aid: uuid.UUID,
    user: Annotated[User, Depends(require("settings.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> BankAccountOut:
    return _bank_write(db, lambda: bsvc.set_active(db, user, aid, True))


@router.delete(BANK + "/{aid}", status_code=204, responses=_BANK_ERRORS)
def delete_bank_account(
    aid: uuid.UUID,
    user: Annotated[User, Depends(require("settings.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    try:
        bsvc.delete_account(db, user, aid)
        db.commit()
    except BankAccountError as e:
        db.rollback()
        raise _bank_http_error(e) from e
    return Response(status_code=204)
