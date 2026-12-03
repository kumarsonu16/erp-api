import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.auth.models import User
from app.config import get_settings
from app.db import get_db
from app.files.models import StoredFile
from app.files.service import FileError
from app.files.storage import Storage, get_storage
from app.invoice_ai.provider import InvoiceExtractionProvider, get_provider
from app.purchases.models import PurchaseInvoice
from app.purchases.schemas import DraftOut, DraftUpdate
from app.purchases.service import (
    DraftError,
    build_draft_out,
    create_draft,
    rerun_extraction,
    update_draft,
)
from app.rbac.deps import require

router = APIRouter(prefix="/api/crm/purchase-invoices", tags=["purchases"])


def _get(db: Session, invoice_id: uuid.UUID) -> PurchaseInvoice:
    row = db.get(PurchaseInvoice, invoice_id)
    if row is None:
        raise HTTPException(404, "Purchase invoice not found")
    return row


# Sync handlers: FastAPI runs them in a threadpool, so a slow (up to 60 s)
# extraction call does not block the event loop.
@router.post("", status_code=201, response_model=DraftOut)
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
    except Exception:
        db.rollback()
        raise
    return build_draft_out(db, draft)


@router.get("/{invoice_id}", response_model=DraftOut)
def get_invoice(
    invoice_id: uuid.UUID,
    _: Annotated[User, Depends(require("invoice_ai.view"))],
    db: Annotated[Session, Depends(get_db)],
) -> DraftOut:
    return build_draft_out(db, _get(db, invoice_id))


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


@router.post("/{invoice_id}/extract", response_model=DraftOut)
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
    _: Annotated[User, Depends(require("invoice_ai.view"))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> Response:
    draft = _get(db, invoice_id)
    f = db.get(StoredFile, draft.file_id)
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
