import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.auth.models import User
from app.config import get_settings
from app.db import get_db
from app.files.models import StoredFile
from app.files.service import FileError
from app.files.storage import Storage, StorageDisconnected, StorageError, get_storage
from app.invoice_ai.provider import InvoiceExtractionProvider, get_provider
from app.purchases.models import PurchaseInvoice
from app.purchases.schemas import (
    CancelRequest,
    CorrectOut,
    CorrectRequest,
    DraftOut,
    DraftUpdate,
    PurchaseInvoicePage,
)
from app.purchases.service import (
    CancelBlocked,
    ConfirmBlocked,
    ConfirmConflict,
    DraftError,
    DuplicateInvoice,
    attach_file,
    build_draft_out,
    cancel_and_correct,
    cancel_invoice,
    confirm_draft,
    create_draft,
    create_manual_draft,
    delete_draft,
    list_invoices,
    relocate_confirmed_file,
    rerun_extraction,
    update_draft,
)
from app.rbac.deps import require, require_any

router = APIRouter(prefix="/api/crm/purchase-invoices", tags=["purchases"])

# Viewing an invoice (and its file) is allowed for invoice-intake users and for
# anyone who can see purchases (e.g. accountants following a list row).
can_view = require_any("invoice_ai.view", "purchases.view")


DRIVE_DISCONNECTED = (
    "Google Drive is disconnected — ask an admin to run scripts/gdrive_connect.py"
)
DRIVE_SAVE_FAILED = "Couldn't save the bill to Google Drive, please try again"
STORAGE_ERROR_RESPONSES: dict[int | str, dict[str, str]] = {
    502: {"description": DRIVE_SAVE_FAILED},
    503: {"description": DRIVE_DISCONNECTED},
}


def storage_http_error(e: StorageError) -> HTTPException:
    """503 when Drive needs reconnecting, 502 for any other storage failure."""
    if isinstance(e, StorageDisconnected):
        return HTTPException(503, DRIVE_DISCONNECTED)
    return HTTPException(502, DRIVE_SAVE_FAILED)


def _get(db: Session, invoice_id: uuid.UUID) -> PurchaseInvoice:
    row = db.get(PurchaseInvoice, invoice_id)
    if row is None:
        raise HTTPException(404, "Purchase invoice not found")
    return row


# Sync handlers: FastAPI runs them in a threadpool, so a slow (up to 60 s)
# extraction call does not block the event loop.
@router.post(
    "", status_code=201, response_model=DraftOut, responses=STORAGE_ERROR_RESPONSES
)
def upload_invoice(
    request: Request,
    file: Annotated[UploadFile, File()],
    user: Annotated[User, Depends(require("invoice_ai.create"))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
    provider: Annotated[InvoiceExtractionProvider, Depends(get_provider)],
) -> DraftOut:
    limit = get_settings().max_upload_mb * 1024 * 1024
    data = file.file.read(limit + 1)  # never read more than limit + 1 bytes
    try:
        draft = create_draft(
            db,
            actor=user,
            data=data,
            filename=file.filename or "upload",
            provider=provider,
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
    return build_draft_out(db, draft)


@router.post("/manual", status_code=201, response_model=DraftOut)
def create_manual_invoice(
    user: Annotated[User, Depends(require("invoice_ai.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> DraftOut:
    """Start a draft with no bill, to type the invoice in by hand."""
    return build_draft_out(db, create_manual_draft(db, user))


@router.post(
    "/{invoice_id}/file",
    response_model=DraftOut,
    responses={
        404: {"description": "Not found"},
        409: {"description": "Not a draft"},
        **STORAGE_ERROR_RESPONSES,
    },
)
def attach_invoice_file(
    request: Request,
    invoice_id: uuid.UUID,
    file: Annotated[UploadFile, File()],
    user: Annotated[User, Depends(require("invoice_ai.create"))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> DraftOut:
    """Attach or replace the bill on a draft. Does not run extraction."""
    limit = get_settings().max_upload_mb * 1024 * 1024
    data = file.file.read(limit + 1)  # never read more than limit + 1 bytes
    try:
        draft = attach_file(
            db,
            invoice_id,
            user,
            data,
            file.filename or "upload",
            storage,
            ip=request.client.host if request.client else None,
        )
    except DraftError as e:
        db.rollback()
        raise HTTPException(e.status_code, str(e)) from e
    except FileError as e:
        db.rollback()
        raise HTTPException(e.status_code, str(e)) from e
    except StorageError as e:
        db.rollback()
        raise storage_http_error(e) from e
    except Exception:
        db.rollback()
        raise
    return build_draft_out(db, draft)


@router.get("", response_model=PurchaseInvoicePage)
def list_purchase_invoices(
    _: Annotated[User, Depends(require("purchases.view"))],
    db: Annotated[Session, Depends(get_db)],
    status: Annotated[
        Literal["active", "draft", "confirmed", "cancelled", "all"], Query()
    ] = "active",
    q: Annotated[str | None, Query(max_length=200)] = None,
    date_from: Annotated[date | None, Query()] = None,
    date_to: Annotated[date | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PurchaseInvoicePage:
    """Purchase invoices, newest first. `active` = draft + confirmed."""
    if date_from is not None and date_to is not None and date_from > date_to:
        raise HTTPException(422, "date_from must not be after date_to")
    return list_invoices(
        db,
        status=status,
        q=q,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/{invoice_id}/confirm",
    response_model=DraftOut,
    responses={
        409: {"description": "Duplicate invoice, or a concurrent confirmation"},
        422: {"description": "Blocking errors: {detail: {errors: [Issue]}}"},
    },
)
def confirm_invoice(
    invoice_id: uuid.UUID,
    user: Annotated[User, Depends(require("purchases.create"))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> DraftOut:
    """Book the invoice into vendors, products and stock. Idempotent."""
    try:
        draft = confirm_draft(db, invoice_id, user, storage)
    except DraftError as e:
        raise HTTPException(e.status_code, str(e)) from e
    except ConfirmBlocked as e:
        raise HTTPException(422, {"errors": [i.model_dump() for i in e.issues]}) from e
    except (DuplicateInvoice, ConfirmConflict) as e:
        raise HTTPException(409, str(e)) from e
    return build_draft_out(db, draft)


@router.post(
    "/{invoice_id}/cancel",
    response_model=DraftOut,
    responses={
        404: {"description": "Not found"},
        409: {"description": "Not confirmed, or stock is lower than it added"},
    },
)
def cancel_purchase_invoice(
    invoice_id: uuid.UUID,
    user: Annotated[User, Depends(require("purchases.delete"))],
    db: Annotated[Session, Depends(get_db)],
    body: Annotated[CancelRequest | None, Body()] = None,
) -> DraftOut:
    """Reverse a confirmed invoice's stock and mark it cancelled. Idempotent."""
    try:
        inv = cancel_invoice(db, invoice_id, user, body.reason if body else None)
    except DraftError as e:
        raise HTTPException(e.status_code, str(e)) from e
    except CancelBlocked as e:
        raise HTTPException(409, str(e)) from e
    return build_draft_out(db, inv)


@router.post(
    "/{invoice_id}/cancel-and-correct",
    response_model=CorrectOut,
    responses={
        404: {"description": "Not found"},
        409: {"description": "Not confirmed, or stock is lower than it added"},
        **STORAGE_ERROR_RESPONSES,
    },
)
def cancel_and_correct_invoice(
    invoice_id: uuid.UUID,
    user: Annotated[User, Depends(require("purchases.delete"))],
    _: Annotated[User, Depends(require("invoice_ai.create"))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
    body: Annotated[CorrectRequest | None, Body()] = None,
) -> CorrectOut:
    """Cancel a confirmed invoice and open a pre-filled draft (with a copy of
    its bill) to fix and confirm again."""
    try:
        cancelled, draft = cancel_and_correct(
            db, invoice_id, user, body.reason if body else None, storage
        )
    except DraftError as e:
        raise HTTPException(e.status_code, str(e)) from e
    except CancelBlocked as e:
        raise HTTPException(409, str(e)) from e
    except StorageError as e:
        raise storage_http_error(e) from e
    return CorrectOut(
        cancelled=build_draft_out(db, cancelled),
        draft=build_draft_out(db, draft),
    )


@router.delete(
    "/{invoice_id}",
    status_code=204,
    responses={
        404: {"description": "Not found"},
        409: {"description": "Not a draft (cancel it instead)"},
    },
)
def delete_purchase_invoice(
    invoice_id: uuid.UUID,
    user: Annotated[User, Depends(require("purchases.delete"))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> Response:
    """Delete a draft and its uploaded file."""
    try:
        delete_draft(db, invoice_id, user, storage)
    except DraftError as e:
        raise HTTPException(e.status_code, str(e)) from e
    return Response(status_code=204)


@router.get("/{invoice_id}", response_model=DraftOut)
def get_invoice(
    invoice_id: uuid.UUID,
    _: Annotated[User, Depends(can_view)],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> DraftOut:
    inv = _get(db, invoice_id)
    # Best-effort retry of a Drive move that failed after confirm; never fails.
    relocate_confirmed_file(db, inv, storage)
    return build_draft_out(db, inv)


@router.put("/{invoice_id}", response_model=DraftOut)
def put_invoice(
    invoice_id: uuid.UUID,
    body: DraftUpdate,
    user: Annotated[User, Depends(require("invoice_ai.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> DraftOut:
    draft = _get(db, invoice_id)
    try:
        update_draft(db, draft, body, user)
    except DraftError as e:
        raise HTTPException(e.status_code, str(e)) from e
    return build_draft_out(db, draft)


@router.post(
    "/{invoice_id}/extract",
    response_model=DraftOut,
    responses={409: {"description": "Not a draft, or no bill attached"}},
)
def extract_invoice(
    invoice_id: uuid.UUID,
    user: Annotated[User, Depends(require("invoice_ai.create"))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
    provider: Annotated[InvoiceExtractionProvider, Depends(get_provider)],
    discard_corrections: bool = False,
) -> DraftOut:
    """Retry extraction. Corrections are kept unless discard_corrections=true."""
    draft = _get(db, invoice_id)
    try:
        rerun_extraction(
            db,
            draft,
            provider,
            actor=user,
            storage=storage,
            discard_corrections=discard_corrections,
        )
    except DraftError as e:
        raise HTTPException(e.status_code, str(e)) from e
    return build_draft_out(db, draft)


@router.get("/{invoice_id}/file")
def get_invoice_file(
    invoice_id: uuid.UUID,
    _: Annotated[User, Depends(can_view)],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> Response:
    draft = _get(db, invoice_id)
    f = db.get(StoredFile, draft.file_id) if draft.file_id is not None else None
    if f is None:
        raise HTTPException(404, "File not found")
    try:
        content = storage.get(f.key)
    except FileNotFoundError as e:
        raise HTTPException(404, "File content not found") from e
    return Response(
        content=content,
        media_type=f.content_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "inline",
            "Cache-Control": "private, no-store",
        },
    )
