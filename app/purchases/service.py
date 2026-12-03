import logging
import re
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.files.models import StoredFile
from app.files.service import save_upload
from app.files.storage import Storage, get_storage
from app.inventory.models import Product
from app.inventory.service import find_product_by_part_code
from app.invoice_ai.provider import ExtractionError, InvoiceExtractionProvider
from app.invoice_ai.schema import ExtractedInvoice, InvoiceData, to_invoice_data
from app.purchases.models import PurchaseInvoice
from app.purchases.schemas import (
    DraftOut,
    DraftUpdate,
    LineSuggestion,
    NameMatch,
    VendorSuggestion,
)
from app.purchases.validation import validate
from app.vendors.gstin import normalise_gstin
from app.vendors.models import Vendor
from app.vendors.service import match_vendor

log = logging.getLogger(__name__)

UNEXPECTED_ERROR = "Extraction failed unexpectedly; retry or enter the invoice manually"


class DraftError(Exception):
    status_code = 400

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class DraftConfirmed(DraftError):
    status_code = 409

    def __init__(self) -> None:
        super().__init__("Invoice is already confirmed")


def normalise_invoice_no(s: str | None) -> str | None:
    if s is None:
        return None
    return re.sub(r"\s+", "", s).upper() or None


def _extract(
    provider: InvoiceExtractionProvider, data: bytes, content_type: str
) -> tuple[dict | None, str | None]:
    """Call the provider; returns (extracted JSON, error message). Never raises."""
    try:
        x = provider.extract(data, content_type)
    except ExtractionError as e:
        return None, str(e) or "Extraction failed"
    except Exception:
        log.exception("invoice extraction provider crashed")
        return None, UNEXPECTED_ERROR
    return x.model_dump(mode="json"), None


def create_draft(
    db: Session,
    *,
    actor: User,
    data: bytes,
    filename: str,
    provider: InvoiceExtractionProvider,
    storage: Storage,
    ip: str | None = None,
) -> PurchaseInvoice:
    """Store the file, commit a draft, then run extraction and commit its result.

    The draft is committed before the (slow) provider call so no transaction is
    held open while waiting, and the draft survives an extraction failure.
    Raises FileError subclasses for rejected uploads (caller rolls back).
    """
    f = save_upload(
        db,
        data=data,
        original_name=filename,
        purpose="invoice_upload",
        actor=actor,
        storage=storage,
        ip=ip,
    )
    draft = PurchaseInvoice(file_id=f.id, status="draft", created_by=actor.id)
    db.add(draft)
    db.flush()
    record(
        db,
        actor=actor,
        action="purchase_invoice.uploaded",
        entity_type="purchase_invoice",
        entity_id=draft.id,
        after={"file_id": str(f.id)},
        ip=ip,
    )
    key, content_type = f.key, f.content_type
    try:
        db.commit()
    except Exception:
        db.rollback()
        try:
            storage.delete(key)
        except Exception:
            log.exception("failed to delete orphan blob %s", key)
        raise

    extracted, error = _extract(provider, data, content_type)
    draft.extracted = extracted
    draft.extraction_error = error
    db.commit()
    return draft


def rerun_extraction(
    db: Session,
    draft: PurchaseInvoice,
    provider: InvoiceExtractionProvider,
    *,
    actor: User | None = None,
    storage: Storage | None = None,
    discard_corrections: bool = False,
) -> PurchaseInvoice:
    """Re-read the stored file. A successful run always replaces `extracted`;
    admin corrections are kept unless `discard_corrections` is true."""
    if draft.status != "draft":
        raise DraftConfirmed()
    f = db.get(StoredFile, draft.file_id)
    if f is None:
        raise DraftError("Invoice file not found", 404)
    try:
        content = (storage or get_storage()).get(f.key)
    except FileNotFoundError as e:
        raise DraftError("Invoice file content not found", 404) from e
    content_type = f.content_type
    db.commit()  # end the read transaction before the slow provider call

    extracted, error = _extract(provider, content, content_type)
    db.refresh(draft, with_for_update=True)
    if draft.status != "draft":
        db.rollback()
        raise DraftConfirmed()
    if extracted is not None:
        draft.extracted = extracted
        if discard_corrections:
            draft.corrected = None
    draft.extraction_error = error
    record(
        db,
        actor=actor,
        action="purchase_invoice.extracted",
        entity_type="purchase_invoice",
        entity_id=draft.id,
        after={
            "ok": error is None,
            "error": error,
            "discarded_corrections": discard_corrections and extracted is not None,
        },
    )
    db.commit()
    return draft


def update_draft(
    db: Session, draft: PurchaseInvoice, upd: DraftUpdate, actor: User
) -> PurchaseInvoice:
    """Save admin corrections into `corrected`; `extracted` is never touched."""
    db.refresh(draft, with_for_update=True)
    if draft.status != "draft":
        db.rollback()
        raise DraftConfirmed()
    if upd.vendor_id is not None and db.get(Vendor, upd.vendor_id) is None:
        db.rollback()
        raise DraftError("Vendor not found", 422)
    chosen = {pid for pid in upd.line_product_ids if pid is not None}
    if chosen:
        found = set(db.scalars(select(Product.id).where(Product.id.in_(chosen))))
        if found != chosen:
            db.rollback()
            raise DraftError("Product not found", 422)
    draft.corrected = upd.model_dump(mode="json")
    record(
        db,
        actor=actor,
        action="purchase_invoice.updated",
        entity_type="purchase_invoice",
        entity_id=draft.id,
    )
    db.commit()
    return draft


def draft_data(draft: PurchaseInvoice) -> InvoiceData:
    if draft.corrected is not None:
        return InvoiceData.model_validate(draft.corrected["data"])
    if draft.extracted is not None:
        return to_invoice_data(ExtractedInvoice.model_validate(draft.extracted))
    return InvoiceData()


def _vendor_suggestion(
    db: Session, draft: PurchaseInvoice, data: InvoiceData
) -> VendorSuggestion:
    corrected = draft.corrected or {}
    if corrected.get("new_vendor"):
        return VendorSuggestion()  # admin chose "create new vendor"
    chosen_id = corrected.get("vendor_id")
    if chosen_id:
        v = db.get(Vendor, uuid.UUID(chosen_id))
        if v is not None:
            g = normalise_gstin(data.vendor_gstin)
            return VendorSuggestion(
                vendor_id=v.id,
                name=v.name,
                matched_by="chosen",
                gstin_differs=bool(g) and v.gstin != g,
            )
    m = match_vendor(db, data.vendor_gstin, data.vendor_pan)
    if m.vendor is not None:
        return VendorSuggestion(
            vendor_id=m.vendor.id,
            name=m.vendor.name,
            matched_by=m.matched_by,
            gstin_differs=m.gstin_differs,
        )
    name = (data.vendor_name or "").strip()
    matches: list[NameMatch] = []
    if name:
        rows = db.scalars(
            select(Vendor)
            .where(func.lower(func.trim(Vendor.name)) == name.lower())
            .order_by(Vendor.name, Vendor.created_at)
        )
        matches = [NameMatch(id=v.id, name=v.name) for v in rows]
    return VendorSuggestion(name_matches=matches)


def _line_suggestions(
    db: Session, draft: PurchaseInvoice, data: InvoiceData
) -> list[LineSuggestion]:
    choices = (draft.corrected or {}).get("line_product_ids") or []
    new_flags = (draft.corrected or {}).get("line_new_product") or []
    out: list[LineSuggestion] = []
    for i, ln in enumerate(data.lines):
        if i < len(new_flags) and new_flags[i]:
            out.append(LineSuggestion())  # admin chose "create new product"
            continue
        pid = choices[i] if i < len(choices) else None
        p = db.get(Product, uuid.UUID(pid)) if pid else None
        if p is not None:
            out.append(
                LineSuggestion(
                    product_id=p.id, product_name=p.name, matched_by="chosen"
                )
            )
            continue
        p = find_product_by_part_code(db, ln.part_code)
        if p is not None:
            out.append(
                LineSuggestion(
                    product_id=p.id, product_name=p.name, matched_by="part_code"
                )
            )
        else:
            out.append(LineSuggestion())
    return out


def find_duplicate(
    db: Session,
    vendor_id: uuid.UUID | None,
    invoice_no: str | None,
    exclude_id: uuid.UUID | None = None,
) -> PurchaseInvoice | None:
    """A confirmed invoice from this vendor with the same normalised number."""
    norm = normalise_invoice_no(invoice_no)
    if vendor_id is None or norm is None:
        return None
    q = select(PurchaseInvoice).where(
        PurchaseInvoice.status == "confirmed",
        PurchaseInvoice.vendor_id == vendor_id,
        PurchaseInvoice.vendor_invoice_no_norm == norm,
    )
    if exclude_id is not None:
        q = q.where(PurchaseInvoice.id != exclude_id)
    return db.scalar(q.limit(1))


def build_draft_out(db: Session, draft: PurchaseInvoice) -> DraftOut:
    data = draft_data(draft)
    vendor = _vendor_suggestion(db, draft, data)
    errors, warnings = validate(data)
    dup = find_duplicate(db, vendor.vendor_id, data.invoice_number, exclude_id=draft.id)
    return DraftOut(
        id=draft.id,
        status=draft.status,
        number=draft.number,
        file_id=draft.file_id,
        data=data,
        extracted=(
            ExtractedInvoice.model_validate(draft.extracted)
            if draft.extracted is not None
            else None
        ),
        extraction_error=draft.extraction_error,
        vendor=vendor,
        lines=_line_suggestions(db, draft, data),
        errors=errors,
        warnings=warnings,
        duplicate_of=dup.number if dup else None,
    )
