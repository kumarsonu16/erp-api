import logging
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import PurePath

from sqlalchemy import Column, Date, and_, case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.accounting.posting import post_purchase_invoice, reverse_source
from app.audit.service import record
from app.auth.models import User
from app.common.time import fiscal_year, today_ist
from app.debit_notes.models import DebitNote
from app.files.models import StoredFile
from app.files.service import ALLOWED_TYPES, new_file_key, save_upload
from app.files.storage import Storage, get_storage
from app.inventory.models import Product, StockMovement, Warehouse
from app.inventory.service import (
    InsufficientStock,
    create_product,
    fill_product_hsn,
    find_product_by_part_code,
    main_warehouse,
    normalise_part_code,
    receive_stock,
    remove_stock,
)
from app.invoice_ai.provider import ExtractionError, InvoiceExtractionProvider
from app.invoice_ai.schema import (
    ExtractedInvoice,
    InvoiceData,
    InvoiceLine,
    to_invoice_data,
)
from app.masters.hsn import (
    ensure_code,
    find_code,
    is_valid_hsn,
    line_gst_rate,
    normalise_hsn,
    rate_on,
)
from app.numbering.service import next_number
from app.purchases.models import PurchaseInvoice, PurchaseInvoiceLine
from app.purchases.schemas import (
    DraftOut,
    DraftUpdate,
    LineSuggestion,
    NameMatch,
    PurchaseInvoicePage,
    PurchaseInvoiceRow,
    VendorSuggestion,
)
from app.purchases.validation import Issue, line_taxable, validate
from app.serials.service import delete_units_for_invoice, line_serial_counts
from app.settlements.models import DocumentSettlement
from app.settlements.service import active_settlements, undo_all_for
from app.vendor_payments import allocations as vp_alloc
from app.vendor_payments.hooks import (
    lock_bill_advance,
    on_bill_cancelled,
    on_bill_confirmed,
)
from app.vendor_payments.models import VendorPaymentAllocation
from app.vendors.gstin import normalise_gstin
from app.vendors.models import Vendor
from app.vendors.service import create_vendor, match_vendor

log = logging.getLogger(__name__)

UNEXPECTED_ERROR = "Extraction failed unexpectedly; retry or enter the invoice manually"
NO_FILE_MESSAGE = "Attach the bill first"


class DraftError(Exception):
    status_code = 400

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class DraftLocked(DraftError):
    """The invoice is no longer a draft, so it cannot be edited (HTTP 409)."""

    status_code = 409

    def __init__(self, status: str) -> None:
        super().__init__(
            "Invoice is cancelled"
            if status == "cancelled"
            else "Invoice is already confirmed"
        )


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
    key, content_type = f.key, f.content_type
    try:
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


def create_manual_draft(db: Session, actor: User) -> PurchaseInvoice:
    """An empty draft with no bill; the admin types the invoice in."""
    draft = PurchaseInvoice(file_id=None, status="draft", created_by=actor.id)
    db.add(draft)
    db.flush()
    record(
        db,
        actor=actor,
        action="purchase_invoice.created_manual",
        entity_type="purchase_invoice",
        entity_id=draft.id,
    )
    db.commit()
    return draft


def attach_file(
    db: Session,
    draft_id: uuid.UUID,
    actor: User,
    data: bytes,
    filename: str,
    storage: Storage,
    ip: str | None = None,
) -> PurchaseInvoice:
    """Attach (or replace) the bill on a draft. Never runs extraction.

    The replaced file's row is deleted in the same transaction and its blob is
    removed after commit (failures logged and ignored). Raises DraftError
    (404/409), FileError and StorageError; the caller rolls back on those.
    """
    draft = _lock_invoice(db, draft_id)
    if (status := draft.status) != "draft":
        db.rollback()
        raise DraftLocked(status)
    old = db.get(StoredFile, draft.file_id) if draft.file_id is not None else None
    old_key = old.key if old is not None else None
    f = save_upload(
        db,
        data=data,
        original_name=filename,
        purpose="invoice_upload",
        actor=actor,
        storage=storage,
        ip=ip,
    )
    new_key = f.key
    try:
        draft.file_id = f.id
        db.flush()  # repoint the invoice before deleting the old file row
        if old is not None:
            db.delete(old)
        record(
            db,
            actor=actor,
            action="purchase_invoice.file_attached",
            entity_type="purchase_invoice",
            entity_id=draft.id,
            before={"file_id": str(old.id) if old is not None else None},
            after={"file_id": str(f.id), "original_name": f.original_name},
            ip=ip,
        )
        db.commit()
    except BaseException:
        db.rollback()
        try:
            storage.delete(new_key)
        except Exception:
            log.exception("failed to delete orphan blob %s", new_key)
        raise
    if old_key is not None:
        try:
            storage.delete(old_key)
        except Exception:
            log.exception("failed to delete replaced blob %s", old_key)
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
        raise DraftLocked(draft.status)
    if draft.file_id is None:
        raise DraftError(NO_FILE_MESSAGE, 409)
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
    if (status := draft.status) != "draft":
        db.rollback()
        raise DraftLocked(status)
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
    if (status := draft.status) != "draft":
        db.rollback()
        raise DraftLocked(status)
    if upd.vendor_id is not None and db.get(Vendor, upd.vendor_id) is None:
        db.rollback()
        raise DraftError("Vendor not found", 422)
    for ln in upd.data.lines:
        ln.hsn = _line_hsn(ln)[0]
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
                inactive=v.status == "inactive",
            )
    m = match_vendor(db, data.vendor_gstin, data.vendor_pan)
    if m.vendor is not None:
        return VendorSuggestion(
            vendor_id=m.vendor.id,
            name=m.vendor.name,
            matched_by=m.matched_by,
            gstin_differs=m.gstin_differs,
            inactive=m.vendor.status == "inactive",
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
    out = _product_suggestions(db, draft, data)
    for ln, sug in zip(data.lines, out, strict=True):
        code = _line_hsn(ln)[1]
        if code is not None:
            row = find_code(db, code)
            sug.hsn_in_master = row is not None
            sug.hsn_code_id = row.id if row is not None else None
    return out


def _product_suggestions(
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
                    product_id=p.id,
                    product_name=p.name,
                    matched_by="chosen",
                    inactive=p.status == "inactive",
                )
            )
            continue
        p = find_product_by_part_code(db, ln.part_code)
        if p is not None:
            out.append(
                LineSuggestion(
                    product_id=p.id,
                    product_name=p.name,
                    matched_by="part_code",
                    inactive=p.status == "inactive",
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


def find_name_duplicate(
    db: Session,
    draft: PurchaseInvoice,
    data: InvoiceData,
    vendor: VendorSuggestion,
) -> PurchaseInvoice | None:
    """A confirmed invoice with the same number from a vendor whose name matches,
    when no vendor was matched by GSTIN/PAN or chosen. Catches re-uploads of an
    unregistered vendor's bill. An explicit "create new vendor" opts out."""
    if vendor.vendor_id is not None or (draft.corrected or {}).get("new_vendor"):
        return None
    for m in vendor.name_matches:
        dup = find_duplicate(db, m.id, data.invoice_number, exclude_id=draft.id)
        if dup is not None:
            return dup
    return None


def _confirmed_links(
    db: Session, draft: PurchaseInvoice
) -> tuple[VendorSuggestion, list[LineSuggestion]]:
    """The vendor and products a confirmed invoice was actually booked against."""
    v = db.get(Vendor, draft.vendor_id) if draft.vendor_id else None
    vendor = (
        VendorSuggestion(vendor_id=v.id, name=v.name, matched_by="chosen")
        if v is not None
        else VendorSuggestion()
    )
    rows = db.execute(
        select(
            PurchaseInvoiceLine.product_id,
            Product.name,
            PurchaseInvoiceLine.hsn_code_id,
            PurchaseInvoiceLine.id,
            PurchaseInvoiceLine.qty,
            Product.tracking_type,
        )
        .join(Product, Product.id == PurchaseInvoiceLine.product_id)
        .where(PurchaseInvoiceLine.purchase_invoice_id == draft.id)
        .order_by(PurchaseInvoiceLine.line_no)
    ).all()
    confirmed = draft.status == "confirmed"
    entered = line_serial_counts(db, [r[3] for r in rows]) if confirmed else {}
    lines = []
    for pid, name, hid, line_id, qty, tracking in rows:
        serialized = confirmed and tracking == "serialized"
        n = entered.get(line_id, 0)
        lines.append(
            LineSuggestion(
                product_id=pid,
                product_name=name,
                matched_by="chosen",
                hsn_in_master=True if hid is not None else None,
                hsn_code_id=hid,
                serialized=serialized,
                serials_entered=n if confirmed else 0,
                # A fractional qty takes no more than its whole part.
                serials_pending=max(0, int(qty) - n) if serialized else 0,
            )
        )
    return vendor, lines


def build_draft_out(
    db: Session, draft: PurchaseInvoice, *, payments: bool = False
) -> DraftOut:
    """`payments`: also list the vendor payments with money on the bill (the
    router passes it for callers holding vendor_payments.view)."""
    data = draft_data(draft)
    errors, warnings = validate(data)
    if draft.status == "draft":
        vendor = _vendor_suggestion(db, draft, data)
        lines = _line_suggestions(db, draft, data)
        errors += _confirm_issues(db, draft, data, vendor, lines)
        warnings += _hsn_issues(db, data)
    else:
        vendor, lines = _confirmed_links(db, draft)
    dup = None
    # A cancelled invoice is history: it never points at its re-entered bill.
    if draft.status != "cancelled":
        dup = find_duplicate(
            db, vendor.vendor_id, data.invoice_number, exclude_id=draft.id
        )
    if dup is None and draft.status == "draft":
        dup = find_name_duplicate(db, draft, data, vendor)
    cancelled = draft.status == "cancelled"
    cancelled_by = (
        db.get(User, draft.cancelled_by) if cancelled and draft.cancelled_by else None
    )
    f = db.get(StoredFile, draft.file_id) if draft.file_id is not None else None
    return DraftOut(
        id=draft.id,
        status=draft.status,
        number=draft.number,
        file_id=draft.file_id,
        has_file=f is not None,
        file_url=f.web_url if f is not None else None,
        due_date=draft.due_date,
        data=data,
        extracted=(
            ExtractedInvoice.model_validate(draft.extracted)
            if draft.extracted is not None
            else None
        ),
        extraction_error=draft.extraction_error,
        vendor=vendor,
        lines=lines,
        errors=errors,
        warnings=warnings,
        duplicate_of=dup.number if dup else None,
        has_corrections=draft.corrected is not None,
        new_vendor=bool((draft.corrected or {}).get("new_vendor")),
        line_new_product=_saved_new_product_flags(draft, len(data.lines)),
        cancelled_at=draft.cancelled_at if cancelled else None,
        cancelled_by_name=cancelled_by.full_name if cancelled_by else None,
        cancel_reason=draft.cancel_reason if cancelled else None,
        corrects_number=_corrects_number(db, draft),
        corrected_by_number=_corrected_by_number(db, draft),
        corrects_id=draft.corrects_id,
        corrected_by_id=_corrected_by_id(db, draft),
        debit_notes=debit_note_refs(db, draft.id) if draft.status != "draft" else [],
        **_payment_fields(db, draft, payments),
    )


def debit_note_refs(
    db: Session, bill_id: uuid.UUID, *, status: str | None = None
) -> list[dict[str, object]]:
    """The bill's debit notes (any status unless given), oldest first:
    {id, number, date, total, status}."""
    q = select(DebitNote).where(DebitNote.bill_id == bill_id)
    if status is not None:
        q = q.where(DebitNote.status == status)
    return [
        {
            "id": n.id,
            "number": n.number,
            "date": n.note_date,
            "total": n.total,
            "status": n.status,
        }
        for n in db.scalars(
            q.order_by(DebitNote.created_at, DebitNote.id).execution_options(
                populate_existing=True
            )
        )
    ]


def _payment_fields(
    db: Session, inv: PurchaseInvoice, with_payments: bool
) -> dict[str, object]:
    if inv.status == "draft":
        return {}
    paid = vp_alloc.bill_paid(db, inv.id)
    settled = vp_alloc.bill_settled(db, inv.id)
    due = vp_alloc.bill_due(db, inv, paid, settled)
    return {
        "paid": paid,
        "settled": settled,
        "settlements": active_settlements(db, "purchase_invoice", inv.id),
        "due": due,
        "payment_status": vp_alloc.bill_payment_status(inv, paid, settled),
        "overdue": due > 0 and inv.due_date is not None and inv.due_date < today_ist(),
        "vendor_advance": (
            vp_alloc.vendor_advance(db, inv.vendor_id) if inv.vendor_id else None
        ),
        "payments": (vp_alloc.bill_payments(db, inv.id) if with_payments else None),
    }


def _corrects_number(db: Session, inv: PurchaseInvoice) -> str | None:
    if inv.corrects_id is None:
        return None
    return db.scalar(
        select(PurchaseInvoice.number).where(PurchaseInvoice.id == inv.corrects_id)
    )


def _newest_correcting(db: Session, inv: PurchaseInvoice):
    """Row (id, number) of the newest invoice correcting this one, or None."""
    return db.execute(
        select(PurchaseInvoice.id, PurchaseInvoice.number)
        .where(PurchaseInvoice.corrects_id == inv.id)
        .order_by(PurchaseInvoice.created_at.desc(), PurchaseInvoice.id.desc())
        .limit(1)
    ).first()


def _corrected_by_number(db: Session, inv: PurchaseInvoice) -> str | None:
    """The newest invoice correcting this one: its number, or "Draft"."""
    row = _newest_correcting(db, inv)
    if row is None:
        return None
    return row.number or "Draft"


def _corrected_by_id(db: Session, inv: PurchaseInvoice) -> uuid.UUID | None:
    row = _newest_correcting(db, inv)
    return row.id if row else None


def _saved_new_product_flags(draft: PurchaseInvoice, n: int) -> list[bool]:
    """Saved "create new product" flags; all false unless one was saved per line."""
    flags = (draft.corrected or {}).get("line_new_product") or []
    if len(flags) != n:
        return [False] * n
    return [bool(f) for f in flags]


# --- Confirm -----------------------------------------------------------------

DUPLICATE_INDEX = "uq_purchase_invoices_vendor_invoice_no"
RETRY_MESSAGE = "Another confirmation is in progress, please retry"
_COST_Q = Decimal("0.0001")
_MONEY_Q = Decimal("0.01")
_QTY_Q = Decimal("0.001")


class ConfirmBlocked(Exception):
    """Blocking issues prevent confirmation (HTTP 422)."""

    def __init__(self, issues: list[Issue]) -> None:
        super().__init__("Invoice has blocking errors")
        self.issues = issues


class DuplicateInvoice(Exception):
    """Same vendor + invoice number is already confirmed (HTTP 409)."""

    def __init__(self, existing_number: str) -> None:
        super().__init__(f"Duplicate of {existing_number}")
        self.existing_number = existing_number


class ConfirmConflict(Exception):
    """A concurrent transaction won a unique-key race; safe to retry (HTTP 409)."""

    def __init__(self) -> None:
        super().__init__(RETRY_MESSAGE)


def _s(v: str | None) -> str | None:
    """Stripped string, or None when blank."""
    return (v or "").strip() or None


def _qty(ln: InvoiceLine) -> Decimal:
    return (ln.quantity or Decimal(0)).quantize(_QTY_Q)


def _taxable(ln: InvoiceLine) -> Decimal:
    t = line_taxable(ln)
    return (t if t is not None else Decimal(0)).quantize(_MONEY_Q)


def _gst_rate(ln: InvoiceLine) -> Decimal:
    split = (ln.cgst_pct or Decimal(0)) + (ln.sgst_pct or Decimal(0))
    return (split or ln.igst_pct or Decimal(0)).quantize(_MONEY_Q)


def _line_hsn(ln: InvoiceLine) -> tuple[str | None, str | None]:
    """(text to store on the line, valid master code or None). A valid code is
    stored normalised; anything else keeps the printed text, stripped."""
    raw = _s(ln.hsn)
    code = normalise_hsn(raw)
    if code is not None and is_valid_hsn(code):
        return code, code
    return raw, None


def _product_name(ln: InvoiceLine, i: int) -> str:
    return _s(ln.description) or normalise_part_code(ln.part_code) or f"Item {i + 1}"


def _new_product_flags(draft: PurchaseInvoice, n: int) -> list[bool]:
    flags = (draft.corrected or {}).get("line_new_product") or []
    return [bool(flags[i]) if i < len(flags) else False for i in range(n)]


def _too_long(field: str, value: str | None, column: Column) -> Issue | None:
    limit = column.type.length
    if value is None or limit is None or len(value) <= limit:
        return None
    return Issue(
        code="too_long",
        field=field,
        message=f"{field} is longer than {limit} characters",
    )


def _confirm_issues(
    db: Session,
    draft: PurchaseInvoice,
    data: InvoiceData,
    vendor: VendorSuggestion,
    lines: list[LineSuggestion],
) -> list[Issue]:
    """Blocking issues that need the database or the column limits: a forced new
    vendor/product clashing with an existing key, or values that would not fit.
    Shown on the review screen and enforced by confirm, so confirm never fails
    with a raw IntegrityError/DataError for these."""
    out: list[Issue] = []

    def check(issue: Issue | None) -> None:
        if issue is not None:
            out.append(issue)

    inv, line_t, vt, pt = (
        PurchaseInvoice.__table__.c,
        PurchaseInvoiceLine.__table__.c,
        Vendor.__table__.c,
        Product.__table__.c,
    )
    check(_too_long("invoice_number", _s(data.invoice_number), inv.vendor_invoice_no))
    check(_too_long("place_of_supply", _s(data.place_of_supply), inv.place_of_supply))
    check(_too_long("irn", _s(data.irn), inv.irn))

    if vendor.vendor_id is None:  # confirm will create the vendor
        dup = find_name_duplicate(db, draft, data, vendor)
        if dup is not None:
            out.append(
                Issue(
                    code="possible_duplicate",
                    field="invoice_number",
                    message=f"Invoice {_s(data.invoice_number)} from a vendor named "
                    f"{_s(data.vendor_name)} is already booked as "
                    f"{dup.number or 'a confirmed invoice'}; choose a different "
                    "vendor or create a new one if this really is a different bill",
                )
            )
        g = normalise_gstin(data.vendor_gstin)
        if g and db.scalar(select(Vendor.id).where(Vendor.gstin == g)) is not None:
            out.append(
                Issue(
                    code="vendor_gstin_exists",
                    field="vendor_gstin",
                    message=f"A vendor with GSTIN {g} already exists; "
                    "choose it instead of creating a new vendor",
                )
            )
        check(_too_long("vendor_name", _s(data.vendor_name), vt.name))
        check(_too_long("vendor_pan", _s(data.vendor_pan), vt.pan))
        check(_too_long("vendor_state", _s(data.vendor_state), vt.state))
        check(_too_long("vendor_state_code", _s(data.vendor_state_code), vt.state_code))
        check(_too_long("vendor_phone", _s(data.vendor_phone), vt.phone))
        check(_too_long("vendor_email", _s(data.vendor_email), vt.email))

    forced = _new_product_flags(draft, len(data.lines))
    pending: set[str] = set()  # part codes this confirm will create
    for i, (ln, sug) in enumerate(zip(data.lines, lines, strict=True)):
        if ln.quantity is not None and ln.quantity > 0 and _qty(ln) == 0:
            out.append(
                Issue(
                    code="bad_quantity",
                    field=f"lines[{i}].quantity",
                    message=f"Line {i + 1}: quantity must be at least 0.001",
                )
            )
        t = line_taxable(ln)
        if t is not None and t < 0:
            out.append(
                Issue(
                    code="bad_taxable",
                    field=f"lines[{i}].taxable_value",
                    message=f"Line {i + 1}: taxable value cannot be negative",
                )
            )
        check(_too_long(f"lines[{i}].hsn", _line_hsn(ln)[0], line_t.hsn))
        check(_too_long(f"lines[{i}].unit", _s(ln.unit), line_t.unit))
        if sug.product_id is not None:
            continue
        code = normalise_part_code(ln.part_code)
        if code and (
            (forced[i] and code in pending)
            or find_product_by_part_code(db, code) is not None
        ):
            out.append(
                Issue(
                    code="part_code_exists",
                    field=f"lines[{i}].part_code",
                    message=f"Line {i + 1}: a product with part code {code} "
                    "already exists; choose it instead of creating a new product",
                )
            )
        elif code:
            pending.add(code)
        check(_too_long(f"lines[{i}].part_code", code, pt.part_code))
        check(_too_long(f"lines[{i}].description", _product_name(ln, i), pt.name))
    return out


def _hsn_issues(db: Session, data: InvoiceData) -> list[Issue]:
    """Soft HSN master warnings (never block confirm): code missing from the
    master, inactive, or a line GST % that differs from the master rate on the
    invoice date. Invalid-format HSNs are warned by validation (no DB)."""
    out: list[Issue] = []
    for i, ln in enumerate(data.lines):
        code = _line_hsn(ln)[1]
        if code is None:
            continue
        n = i + 1
        row = find_code(db, code)
        field = f"lines[{i}].hsn"
        if row is None:
            out.append(
                Issue(
                    code="hsn_not_in_master",
                    field=field,
                    message=f"Line {n}: HSN {code} is not in the HSN master; "
                    "it will be added for review on confirm",
                )
            )
            continue
        if row.status == "inactive":
            out.append(
                Issue(
                    code="hsn_inactive",
                    field=field,
                    message=f"Line {n}: HSN {code} is inactive in the master",
                )
            )
        rate = _usable_rate(ln)
        if rate is None or data.invoice_date is None:
            continue
        master = rate_on(db, row.id, data.invoice_date)
        if master is not None and master.gst_rate != rate:
            pct = "igst_pct" if ln.igst_pct is not None else "cgst_pct"
            out.append(
                Issue(
                    code="hsn_rate_mismatch",
                    field=f"lines[{i}].{pct}",
                    message=f"Line {n}: GST {rate.normalize():f}% differs from the "
                    f"HSN master rate {master.gst_rate.normalize():f}% on "
                    f"{data.invoice_date.isoformat()}",
                )
            )
    return out


def _sum_or(header: Decimal | None, values: list[Decimal | None]) -> Decimal | None:
    if header is not None:
        return header
    present = [v for v in values if v is not None]
    return sum(present, Decimal(0)) if present else None


def _usable_rate(ln: InvoiceLine) -> Decimal | None:
    """The line's GST % for a new master rate, or None when unknown or outside
    0-100 (each % is validated, but CGST + SGST can still exceed 100)."""
    r = line_gst_rate(ln)
    return r if r is not None and 0 <= r <= 100 else None


def _ensure_line_codes(
    db: Session, actor: User, data: InvoiceData
) -> dict[str, uuid.UUID]:
    """Find or create the master code of every valid line HSN, in code order so
    concurrent confirms take the hsn_codes unique-index locks in the same order.
    A new code takes the first usable line rate for it; an existing code is
    never modified."""
    assert data.invoice_date is not None
    rates: dict[str, Decimal | None] = {}
    for ln in data.lines:
        code = _line_hsn(ln)[1]
        if code is not None and rates.get(code) is None:
            rates[code] = _usable_rate(ln)
    return {
        code: ensure_code(
            db,
            actor,
            code,
            gst_rate=rates[code],
            effective_from=data.invoice_date,
            source="invoice",
        ).id
        for code in sorted(rates)
    }


def _apply_confirm(
    db: Session,
    draft: PurchaseInvoice,
    data: InvoiceData,
    vendor_s: VendorSuggestion,
    line_s: list[LineSuggestion],
    actor: User,
) -> None:
    """All confirm writes, flushed but not committed."""
    if vendor_s.vendor_id is not None:
        vendor = db.get(Vendor, vendor_s.vendor_id)
        assert vendor is not None
    else:
        vendor = create_vendor(
            db,
            actor=actor,
            name=_s(data.vendor_name) or "",
            gstin=data.vendor_gstin,
            pan=_s(data.vendor_pan),
            state=_s(data.vendor_state),
            state_code=_s(data.vendor_state_code),
            address=_s(data.vendor_address),
            phone=_s(data.vendor_phone),
            email=_s(data.vendor_email),
        )

    # Duplicate check before any product/line/stock write.
    dup = find_duplicate(db, vendor.id, data.invoice_number, exclude_id=draft.id)
    if dup is not None:
        raise DuplicateInvoice(dup.number or "a confirmed invoice")

    assert data.invoice_date is not None  # guaranteed by validate()
    warehouse = main_warehouse(db)
    forced = _new_product_flags(draft, len(data.lines))
    receipts: list[tuple[Product, Decimal, Decimal]] = []
    hsn_ids = _ensure_line_codes(db, actor, data)
    fills: dict[uuid.UUID, tuple[Product, uuid.UUID]] = {}
    for i, (ln, sug) in enumerate(zip(data.lines, line_s, strict=True)):
        hsn_text, hsn_code = _line_hsn(ln)
        hsn_id = hsn_ids[hsn_code] if hsn_code is not None else None
        product = db.get(Product, sug.product_id) if sug.product_id else None
        if product is None and not forced[i]:
            # Picks up a product created by an earlier line of this invoice.
            product = find_product_by_part_code(db, ln.part_code)
        if product is None:
            product = create_product(
                db,
                actor=actor,
                name=_product_name(ln, i),
                part_code=ln.part_code,
                hsn_code_id=hsn_id,
                unit=_s(ln.unit) or "Nos",
                gst_rate=_gst_rate(ln),
            )
        elif hsn_id is not None and product.hsn_code_id is None:
            fills.setdefault(product.id, (product, hsn_id))  # first line wins
        qty = _qty(ln)
        taxable = _taxable(ln)
        db.add(
            PurchaseInvoiceLine(
                purchase_invoice_id=draft.id,
                line_no=i + 1,
                product_id=product.id,
                description=_s(ln.description) or product.name,
                hsn=hsn_text,
                hsn_code_id=hsn_id,
                qty=qty,
                unit=_s(ln.unit),
                rate=ln.rate if ln.rate is not None else Decimal(0),
                discount=ln.discount,
                taxable=taxable,
                cgst_pct=ln.cgst_pct,
                cgst_amount=ln.cgst_amount,
                sgst_pct=ln.sgst_pct,
                sgst_amount=ln.sgst_amount,
                igst_pct=ln.igst_pct,
                igst_amount=ln.igst_amount,
                cess=ln.cess,
                total=ln.total,
            )
        )
        receipts.append((product, qty, (taxable / qty).quantize(_COST_Q)))

    # Receive in fixed (product, warehouse) order so balance row locks are taken
    # in the same order as cancel's, and concurrent confirms/cancels cannot
    # deadlock. Line rows above keep their original order.
    # Existing products get a missing HSN filled in product-id order, the same
    # lock order as the receipts below.
    for pid in sorted(fills, key=str):
        product, hsn_id = fills[pid]
        fill_product_hsn(db, product, hsn_id, actor)
    for product, qty, unit_cost in sorted(receipts, key=lambda r: str(r[0].id)):
        receive_stock(
            db,
            actor=actor,
            product=product,
            warehouse=warehouse,
            qty=qty,
            unit_cost=unit_cost,
            vendor_id=vendor.id,
            purchase_invoice_id=draft.id,
        )

    taxable_total = _sum_or(data.total_taxable, [_taxable(ln) for ln in data.lines])
    cgst = _sum_or(data.total_cgst, [ln.cgst_amount for ln in data.lines])
    sgst = _sum_or(data.total_sgst, [ln.sgst_amount for ln in data.lines])
    igst = _sum_or(data.total_igst, [ln.igst_amount for ln in data.lines])
    cess = _sum_or(None, [ln.cess for ln in data.lines])
    other = _sum_or(None, [data.other_charges, data.freight])
    grand_total = data.grand_total
    if grand_total is None:
        grand_total = sum(
            (
                v
                for v in (taxable_total, cgst, sgst, igst, cess, other, data.round_off)
                if v is not None
            ),
            Decimal(0),
        )

    draft.number = next_number(db, "purchase_invoice", data.invoice_date)
    draft.vendor_id = vendor.id
    draft.vendor_invoice_no = _s(data.invoice_number)
    draft.vendor_invoice_no_norm = normalise_invoice_no(data.invoice_number)
    draft.invoice_date = data.invoice_date
    # the bill's own due date wins; else the vendor's terms; else none
    if data.due_date is not None:
        draft.due_date = data.due_date
    elif vendor.payment_terms_days is not None:
        draft.due_date = data.invoice_date + timedelta(days=vendor.payment_terms_days)
    else:
        draft.due_date = None
    draft.place_of_supply = _s(data.place_of_supply)
    draft.irn = _s(data.irn)
    draft.taxable = taxable_total
    draft.cgst = cgst
    draft.sgst = sgst
    draft.igst = igst
    draft.other_charges = other
    draft.round_off = data.round_off
    draft.grand_total = grand_total
    draft.status = "confirmed"
    draft.confirmed_by = actor.id
    draft.confirmed_at = datetime.now(UTC)
    if draft.file_id is not None:
        f = db.get(StoredFile, draft.file_id)
        if f is not None and f.external_id:
            f.relocate_pending = True  # moved into its folder after commit
    record(
        db,
        actor=actor,
        action="purchase_invoice.confirmed",
        entity_type="purchase_invoice",
        entity_id=draft.id,
        before=draft.extracted,
        after=draft.corrected or {"data": data.model_dump(mode="json")},
    )
    db.flush()
    _post_and_auto_pay(db, draft, actor)


def _post_and_auto_pay(db: Session, bill: PurchaseInvoice, actor: User) -> None:
    """Post the purchase journal and let the vendor's advance pay the bill.
    Lock order: the vendor's payment rows first (payment-side code locks them
    and then takes the journal counter), then the purchase journal (the
    counter), then the auto-pay moves, after the payable they reduce exists."""
    advance = lock_bill_advance(db, bill)
    post_purchase_invoice(db, bill, actor)
    on_bill_confirmed(db, actor, bill, advance)


def confirm_draft(
    db: Session,
    draft_id: uuid.UUID,
    actor: User,
    storage: Storage | None = None,
) -> PurchaseInvoice:
    """Book a draft: vendor, products, lines, stock, number — one transaction.

    Idempotent: an already confirmed invoice is returned unchanged. After the
    commit a Drive-backed bill is moved into its confirmed folder (best effort,
    never fails the confirm; retried on GET while pending).
    Raises DraftError(404), ConfirmBlocked, DuplicateInvoice, ConfirmConflict;
    on any failure the transaction is rolled back and nothing is written.
    """
    draft = db.scalar(
        select(PurchaseInvoice)
        .where(PurchaseInvoice.id == draft_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if draft is None:
        db.rollback()
        raise DraftError("Purchase invoice not found", 404)
    if draft.status == "confirmed":
        db.commit()  # release the row lock
        return draft
    if draft.status != "draft":
        db.rollback()
        raise DraftLocked("cancelled")

    data = draft_data(draft)
    vendor_s = _vendor_suggestion(db, draft, data)
    line_s = _line_suggestions(db, draft, data)
    errors, _ = validate(data)
    errors += _confirm_issues(db, draft, data, vendor_s, line_s)
    if errors:
        db.rollback()
        raise ConfirmBlocked(errors)

    try:
        _apply_confirm(db, draft, data, vendor_s, line_s, actor)
        db.commit()
    except IntegrityError as e:
        db.rollback()
        diag = getattr(e.orig, "diag", None)
        constraint = getattr(diag, "constraint_name", None) or str(e.orig)
        if DUPLICATE_INDEX in constraint:
            dup = find_duplicate(
                db, vendor_s.vendor_id, data.invoice_number, exclude_id=draft_id
            )
            raise DuplicateInvoice(
                dup.number if dup and dup.number else "a confirmed invoice"
            ) from e
        log.warning("confirm %s lost a unique-key race: %s", draft_id, constraint)
        raise ConfirmConflict() from e
    except BaseException:
        db.rollback()
        raise
    if storage is not None:
        relocate_confirmed_file(db, draft, storage)
    return draft


# --- Drive relocation ------------------------------------------------------------

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
CONFIRMED_ROOT = "Purchase Invoices"


def confirmed_location(
    invoice_date: date,
    vendor_name: str,
    number: str,
    vendor_invoice_no: str | None,
    ext: str,
) -> tuple[list[str], str]:
    """(folder path relative to the storage root, file name) for a confirmed
    bill, e.g. (["Purchase Invoices", "2026-27", "11-November", "Digit"],
    "PI-26-27-00001 (DCPL-09858-26-27).jpg")."""
    month = f"{invoice_date.month:02d}-{_MONTHS[invoice_date.month - 1]}"
    folders = [CONFIRMED_ROOT, fiscal_year(invoice_date), month, vendor_name]
    name = number.replace("/", "-")
    if vendor_invoice_no:
        name += f" ({vendor_invoice_no.replace('/', '-')})"
    return folders, name + ext


def _file_ext(f: StoredFile) -> str:
    return ALLOWED_TYPES.get(f.content_type) or PurePath(f.original_name).suffix


def relocate_confirmed_file(
    db: Session, invoice: PurchaseInvoice, storage: Storage
) -> None:
    """Move a confirmed invoice's pending Drive file into its folder and clear
    `relocate_pending`. Best effort: never raises; failures are logged and the
    flag stays set so a later call retries."""
    invoice_id = invoice.id
    try:
        if invoice.file_id is None:
            return
        f = db.get(StoredFile, invoice.file_id)
        if f is None or not f.relocate_pending:
            return
        vendor = db.get(Vendor, invoice.vendor_id) if invoice.vendor_id else None
        if vendor is None or invoice.number is None or invoice.invoice_date is None:
            log.warning("cannot relocate file of unbooked invoice %s", invoice.id)
            return
        folders, name = confirmed_location(
            invoice.invoice_date,
            vendor.name.strip() or "Unknown vendor",
            invoice.number,
            invoice.vendor_invoice_no,
            _file_ext(f),
        )
        key = f.key
        db.commit()  # don't hold a transaction open across the Drive call
        storage.relocate(key, folders, name)
        f.relocate_pending = False
        db.commit()
    except Exception:
        db.rollback()
        log.exception("failed to relocate file of purchase invoice %s", invoice_id)


# --- List ----------------------------------------------------------------------


def _current_text(key: str):
    # corrected wins wholesale when present (even if the key is null in it).
    return case(
        (
            PurchaseInvoice.corrected.is_not(None),
            PurchaseInvoice.corrected["data"][key].astext,
        ),
        else_=PurchaseInvoice.extracted[key].astext,
    )


def list_invoices(
    db: Session,
    *,
    status: str = "active",
    q: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    payment_status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> PurchaseInvoicePage:
    """Newest first. Drafts show the (corrected or extracted) values under review.
    `payment_status` (unpaid | partly_paid | paid | overdue) keeps confirmed
    bills only."""
    conds = []
    paid_q = (
        select(
            VendorPaymentAllocation.purchase_invoice_id.label("bid"),
            func.sum(VendorPaymentAllocation.amount).label("paid"),
        )
        .where(VendorPaymentAllocation.target == "bill")
        .group_by(VendorPaymentAllocation.purchase_invoice_id)
        .subquery()
    )
    settled_q = (
        select(
            DocumentSettlement.doc_id.label("bid"),
            func.sum(DocumentSettlement.amount).label("settled"),
        )
        .where(
            DocumentSettlement.doc_type == "purchase_invoice",
            DocumentSettlement.status == "active",
        )
        .group_by(DocumentSettlement.doc_id)
        .subquery()
    )
    got = func.coalesce(paid_q.c.paid, 0) + func.coalesce(settled_q.c.settled, 0)
    due_sql = func.coalesce(PurchaseInvoice.grand_total, 0) - got
    today = today_ist()
    late = (
        (due_sql > 0)
        & PurchaseInvoice.due_date.is_not(None)
        & (PurchaseInvoice.due_date < today)
    )
    if payment_status is not None:
        conds.append(PurchaseInvoice.status == "confirmed")
        if payment_status == "unpaid":
            conds.append((got <= 0) & (due_sql > 0) & ~late)
        elif payment_status == "partly_paid":
            conds.append((got > 0) & (due_sql > 0) & ~late)
        elif payment_status == "paid":
            conds.append(due_sql <= 0)
        else:  # overdue
            conds.append(late)
    if status == "active":
        conds.append(PurchaseInvoice.status.in_(("draft", "confirmed")))
    elif status != "all":
        conds.append(PurchaseInvoice.status == status)
    term = (q or "").strip()
    if term:
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        conds.append(
            or_(
                PurchaseInvoice.number.ilike(like, escape="\\"),
                PurchaseInvoice.vendor_invoice_no.ilike(like, escape="\\"),
                Vendor.name.ilike(like, escape="\\"),
                Vendor.gstin.ilike(like, escape="\\"),
                and_(
                    PurchaseInvoice.vendor_id.is_(None),
                    or_(
                        _current_text("vendor_name").ilike(like, escape="\\"),
                        _current_text("vendor_gstin").ilike(like, escape="\\"),
                        _current_text("invoice_number").ilike(like, escape="\\"),
                    ),
                ),
            )
        )
    if date_from is not None or date_to is not None:
        eff = func.coalesce(
            PurchaseInvoice.invoice_date,
            func.timezone("Asia/Kolkata", PurchaseInvoice.created_at).cast(Date),
        )
        if date_from is not None:
            conds.append(eff >= date_from)
        if date_to is not None:
            conds.append(eff <= date_to)

    base = (
        select(
            PurchaseInvoice,
            Vendor.name,
            StoredFile.id,
            StoredFile.web_url,
            due_sql,
            got,
            late,
        )
        .outerjoin(Vendor, Vendor.id == PurchaseInvoice.vendor_id)
        .outerjoin(StoredFile, StoredFile.id == PurchaseInvoice.file_id)
        .outerjoin(paid_q, paid_q.c.bid == PurchaseInvoice.id)
        .outerjoin(settled_q, settled_q.c.bid == PurchaseInvoice.id)
        .where(*conds)
    )
    total = db.scalar(select(func.count()).select_from(base.order_by(None).subquery()))
    rows = db.execute(
        base.order_by(PurchaseInvoice.created_at.desc(), PurchaseInvoice.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    out: list[PurchaseInvoiceRow] = []
    for inv, vendor_name, file_id, web_url, due_now, got_now, is_late in rows:
        has_file = file_id is not None
        due_v, status_v = None, None
        if inv.status == "confirmed":
            due_v = Decimal(due_now).quantize(Decimal("0.01"))
            if due_v <= 0:
                status_v = "paid"
            elif is_late:
                status_v = "overdue"
            else:
                status_v = "partly_paid" if got_now > 0 else "unpaid"
        if inv.status != "draft":  # confirmed or cancelled: the booked values
            out.append(
                PurchaseInvoiceRow(
                    id=inv.id,
                    number=inv.number,
                    status=inv.status,
                    vendor_name=vendor_name,
                    vendor_invoice_no=inv.vendor_invoice_no,
                    invoice_date=inv.invoice_date,
                    due_date=inv.due_date,
                    grand_total=inv.grand_total,
                    due=due_v,
                    payment_status=status_v,
                    created_at=inv.created_at,
                    has_file=has_file,
                    file_url=web_url,
                )
            )
            continue
        d = draft_data(inv)
        out.append(
            PurchaseInvoiceRow(
                id=inv.id,
                number=None,
                status="draft",
                vendor_name=d.vendor_name or vendor_name,
                vendor_invoice_no=d.invoice_number,
                invoice_date=d.invoice_date,
                grand_total=d.grand_total,
                created_at=inv.created_at,
                has_file=has_file,
                file_url=web_url,
            )
        )
    return PurchaseInvoicePage(items=out, total=total or 0)


# --- Due date ---------------------------------------------------------------------


def set_due_date(
    db: Session, invoice_id: uuid.UUID, actor: User, due_date: date | None
) -> PurchaseInvoice:
    """Change a confirmed bill's due date (null clears it); audited."""
    inv = _lock_invoice(db, invoice_id)
    if inv.status != "confirmed":
        db.rollback()
        raise DraftError("Only a confirmed bill's due date can be changed", 422)
    if due_date is not None and inv.invoice_date and due_date < inv.invoice_date:
        db.rollback()
        raise DraftError("Due date can't be before the bill date", 422)
    before = inv.due_date
    inv.due_date = due_date
    record(
        db,
        actor=actor,
        action="purchase_invoice.due_date",
        entity_type="purchase_invoice",
        entity_id=inv.id,
        before={"due_date": before.isoformat() if before else None},
        after={"due_date": due_date.isoformat() if due_date else None},
    )
    db.commit()
    return inv


# --- Delete / cancel ------------------------------------------------------------


class DraftNotDeletable(DraftError):
    """Only drafts can be deleted; confirmed invoices are cancelled (HTTP 409)."""

    status_code = 409

    def __init__(self) -> None:
        super().__init__("Only draft invoices can be deleted; cancel it instead")


class CancelBlocked(Exception):
    """Reversing the stock would take a balance below zero, or a serial unit
    has left the shelf (HTTP 409)."""


SERIALS_CANCEL_REASON = "invoice cancelled"


def _lock_invoice(db: Session, invoice_id: uuid.UUID) -> PurchaseInvoice:
    inv = db.scalar(
        select(PurchaseInvoice)
        .where(PurchaseInvoice.id == invoice_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if inv is None:
        db.rollback()
        raise DraftError("Purchase invoice not found", 404)
    return inv


def delete_draft(
    db: Session, draft_id: uuid.UUID, actor: User, storage: Storage
) -> None:
    """Delete a draft with its stored file row; the blob goes after the commit."""
    draft = _lock_invoice(db, draft_id)
    if draft.status != "draft":
        db.rollback()
        raise DraftNotDeletable()
    f = db.get(StoredFile, draft.file_id) if draft.file_id is not None else None
    key = f.key if f is not None else None
    record(
        db,
        actor=actor,
        action="purchase_invoice.deleted",
        entity_type="purchase_invoice",
        entity_id=draft.id,
        before={
            "file_id": str(draft.file_id) if draft.file_id is not None else None,
            "original_name": f.original_name if f is not None else None,
            "corrected": draft.corrected,
        },
    )
    try:
        db.delete(draft)
        db.flush()  # the invoice references the file; delete it first
        if f is not None:
            db.delete(f)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    if key is not None:
        try:
            storage.delete(key)
        except Exception:
            log.exception("failed to delete blob %s of deleted draft", key)


def _apply_cancel(
    db: Session, inv: PurchaseInvoice, actor: User, reason: str | None
) -> None:
    """Reverse a confirmed invoice's stock and mark it cancelled; flushed, not
    committed. Raises CancelBlocked when a balance would go below zero, a
    serial unit on the invoice has left the shelf, or a debit note against it
    is confirmed (the bill row is locked: a debit note confirm waits on it).
    Draft debit notes stay (dead: they can't be confirmed any more); their
    serial picks go with the deleted units."""
    notes = debit_note_refs(db, inv.id, status="confirmed")
    if notes:
        numbers = ", ".join(str(n["number"]) for n in notes)
        raise CancelBlocked(f"Cancel debit note {numbers} first")
    # Lock order note: this locks serial units *before* balances, the reverse
    # of sales-invoice issue/cancel (balances -> serial units). That's safe
    # only because delete_units_for_invoice runs _invoice_block first and
    # aborts (CancelBlocked) when any unit is on a sales invoice, so a unit
    # a sales invoice could lock never reaches the balance locks below.
    serials_removed = delete_units_for_invoice(db, actor, inv.id, SERIALS_CANCEL_REASON)
    receipts = db.scalars(
        select(StockMovement)
        .where(
            StockMovement.purchase_invoice_id == inv.id,
            StockMovement.type == "purchase_receipt",
        )
        # Fixed lock order across balances, so concurrent cancels sharing
        # products cannot deadlock each other.
        .order_by(StockMovement.product_id, StockMovement.warehouse_id)
    ).all()
    returned = []
    for mv in receipts:
        product = db.get(Product, mv.product_id)
        warehouse = db.get(Warehouse, mv.warehouse_id)
        assert product is not None and warehouse is not None
        try:
            remove_stock(
                db,
                actor=actor,
                product=product,
                warehouse=warehouse,
                qty=mv.qty,
                unit_cost=mv.unit_cost,
                vendor_id=mv.vendor_id,
                purchase_invoice_id=inv.id,
            )
        except InsufficientStock as e:
            raise CancelBlocked(
                f"Cannot cancel: stock for {e.product_name} "
                "is lower than this invoice added"
            ) from e
        returned.append({"product_id": str(product.id), "qty": str(mv.qty)})
    inv.status = "cancelled"
    inv.cancelled_by = actor.id
    inv.cancelled_at = datetime.now(UTC)
    inv.cancel_reason = reason
    record(
        db,
        actor=actor,
        action="purchase_invoice.cancelled",
        entity_type="purchase_invoice",
        entity_id=inv.id,
        before={"status": "confirmed", "number": inv.number},
        after={
            "status": "cancelled",
            "reason": reason,
            "returned": returned,
            "serials_removed": serials_removed,
        },
    )
    db.flush()
    on_bill_cancelled(db, actor, inv)  # paid money back to advance first
    # its settlements are undone before its own journal (counter last)
    undo_all_for(db, actor, "purchase_invoice", inv.id, reason or "Cancelled")
    reverse_source(
        db, "purchase_invoice", inv.id, actor=actor, reason=reason or "Cancelled"
    )


def cancel_invoice(
    db: Session, invoice_id: uuid.UUID, actor: User, reason: str | None
) -> PurchaseInvoice:
    """Reverse a confirmed invoice's stock and mark it cancelled — one transaction.

    Idempotent: an already cancelled invoice is returned unchanged. The number is
    kept. Raises DraftError(404/409) and CancelBlocked; on failure nothing is
    written.
    """
    inv = _lock_invoice(db, invoice_id)
    if inv.status == "cancelled":
        db.commit()  # release the row lock
        return inv
    if inv.status != "confirmed":
        db.rollback()
        raise DraftError("Only confirmed invoices can be cancelled", 409)

    try:
        _apply_cancel(db, inv, actor, _s(reason))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return inv


# --- Cancel & correct -------------------------------------------------------------

NOT_CORRECTABLE = "Only confirmed invoices can be cancelled and corrected"


def _booked_choices(db: Session, inv: PurchaseInvoice, data: InvoiceData) -> dict:
    """`corrected` for a correction draft: the original's final data with the
    vendor and each line's product it was booked against pinned as choices."""
    booked = dict(
        db.execute(
            select(PurchaseInvoiceLine.line_no, PurchaseInvoiceLine.product_id).where(
                PurchaseInvoiceLine.purchase_invoice_id == inv.id
            )
        ).all()
    )
    n = len(data.lines)
    return DraftUpdate(
        data=data,
        vendor_id=inv.vendor_id,
        line_product_ids=[booked.get(i + 1) for i in range(n)],
        new_vendor=False,
        line_new_product=[False] * n,
    ).model_dump(mode="json")


def cancel_and_correct(
    db: Session,
    invoice_id: uuid.UUID,
    actor: User,
    reason: str | None,
    storage: Storage,
) -> tuple[PurchaseInvoice, PurchaseInvoice]:
    """Cancel a confirmed invoice and open a pre-filled draft correcting it.

    The bill (if any) is copied first, outside the transaction: a copy failure
    raises StorageError and nothing changes; a missing source blob is logged and
    the draft gets no bill. Then one transaction cancels the
    original (same checks as cancel_invoice) and inserts the draft with its own
    stored_files row for the copy; if that fails the copy is deleted. Raises
    DraftError(404/409), CancelBlocked, StorageError. Returns (cancelled, draft).
    """
    inv = db.get(PurchaseInvoice, invoice_id, populate_existing=True)
    if inv is None:
        db.rollback()
        raise DraftError("Purchase invoice not found", 404)
    if inv.status != "confirmed":
        db.rollback()
        raise DraftError(NOT_CORRECTABLE, 409)
    src = db.get(StoredFile, inv.file_id) if inv.file_id is not None else None
    copy_row: StoredFile | None = None
    if src is not None:
        file_id, key = new_file_key(src.purpose, src.content_type)
        copy_row = StoredFile(
            id=file_id,
            key=key,
            original_name=src.original_name,
            content_type=src.content_type,
            size_bytes=src.size_bytes,
            sha256=src.sha256,
            purpose=src.purpose,
            uploaded_by_id=actor.id,
        )
        src_key, src_name = src.key, src.original_name
        db.rollback()  # don't hold a transaction open across the storage call
        try:
            result = storage.copy(src_key, key, filename=src_name)
        except FileNotFoundError:
            # The bill's blob is gone (e.g. the storage backend was switched):
            # correct without a bill, as for an invoice that never had one.
            log.warning(
                "bill missing for invoice %s (key %s); correcting without it",
                invoice_id,
                src_key,
            )
            copy_row = None
        else:
            copy_row.external_id = result.external_id
            copy_row.web_url = result.web_url
    else:
        db.rollback()

    try:
        inv = _lock_invoice(db, invoice_id)
        if inv.status != "confirmed":  # lost a race with another cancel
            raise DraftError(NOT_CORRECTABLE, 409)
        reason = _s(reason)
        data = draft_data(inv)
        corrected = _booked_choices(db, inv, data)
        _apply_cancel(db, inv, actor, reason)
        if copy_row is not None:
            db.add(copy_row)
            db.flush()
            record(
                db,
                actor=actor,
                action="file.copy",
                entity_type="stored_file",
                entity_id=copy_row.id,
                before={"file_id": str(inv.file_id)},
                after={"original_name": copy_row.original_name},
            )
        draft = PurchaseInvoice(
            status="draft",
            file_id=copy_row.id if copy_row is not None else None,
            corrects_id=inv.id,
            extracted=inv.extracted,
            corrected=corrected,
            created_by=actor.id,
        )
        db.add(draft)
        db.flush()
        record(
            db,
            actor=actor,
            action="purchase_invoice.correction_created",
            entity_type="purchase_invoice",
            entity_id=draft.id,
            after={
                "corrects_id": str(inv.id),
                "corrects_number": inv.number,
                "file_id": str(draft.file_id) if draft.file_id else None,
            },
        )
        db.commit()
    except BaseException:
        db.rollback()
        if copy_row is not None:
            try:
                storage.delete(copy_row.key)
            except Exception:
                log.exception("failed to delete orphan copy %s", copy_row.key)
        raise
    return inv, draft
