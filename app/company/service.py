from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.company.models import CompanyProfile
from app.company.schemas import CompanyIn
from app.customers.gst import STATES
from app.files.models import StoredFile
from app.files.service import detect_content_type, save_upload
from app.files.storage import Storage

NOT_READY = "Set up the company profile first (legal name, GSTIN/state)"
LOGO_MAX_BYTES = 1024 * 1024
LOGO_TYPES = ("image/png", "image/jpeg")
_FIELDS = tuple(CompanyIn.model_fields)


class CompanyError(Exception):
    def __init__(self, message: str, status_code: int = 422, field: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.field = field


class CompanyNotReady(CompanyError):
    def __init__(self) -> None:
        super().__init__(NOT_READY, 422)


def get_profile(db: Session) -> CompanyProfile:
    """The single profile row (created by migration 0019)."""
    row = db.scalar(select(CompanyProfile).order_by(CompanyProfile.created_at).limit(1))
    if row is None:  # defensive: an emptied table is recreated, never a 500
        row = CompanyProfile()
        db.add(row)
        db.flush()
    return row


def require_profile_ready(db: Session) -> CompanyProfile:
    row = get_profile(db)
    if not row.legal_name or not row.state_code:
        raise CompanyNotReady
    return row


def _snapshot(row: CompanyProfile) -> dict[str, Any]:
    return {k: getattr(row, k) for k in _FIELDS}


def update_profile(db: Session, actor: User, data: CompanyIn) -> CompanyProfile:
    """PUT the whole profile; `logo_file_id` left out keeps the stored logo
    (the logo endpoints manage it). Flushes; the caller commits."""
    fields = data.model_dump()
    if "logo_file_id" not in data.model_fields_set:
        fields.pop("logo_file_id")
    for k, v in fields.items():
        if isinstance(v, str):
            fields[k] = v.strip() or None
    gstin = fields["gstin"]
    if fields["state_code"] is None and gstin:
        fields["state_code"] = gstin[:2]
    code = fields["state_code"]
    if code is not None and code not in STATES:
        raise CompanyError("Unknown state code", 422, "state_code")
    logo = fields.get("logo_file_id")
    if logo is not None:
        f = db.get(StoredFile, logo)
        if f is None:
            raise CompanyError("Logo file not found", 422, "logo_file_id")
        if f.content_type not in LOGO_TYPES:
            # The logo is readable by every user: never let it point at a
            # private upload such as a purchase bill.
            raise CompanyError("Logo must be a PNG or JPEG image", 422, "logo_file_id")
    row = get_profile(db)
    before = _snapshot(row)
    for k, v in fields.items():
        setattr(row, k, v)
    db.flush()
    record(
        db,
        actor=actor,
        action="company_profile.updated",
        entity_type="company_profile",
        entity_id=row.id,
        before=before,
        after=_snapshot(row),
    )
    return row


def _set_logo(
    db: Session, actor: User, file_id: Any, action: str, ip: str | None = None
) -> CompanyProfile:
    row = get_profile(db)
    before = row.logo_file_id
    row.logo_file_id = file_id
    db.flush()
    record(
        db,
        actor=actor,
        action=f"company_profile.{action}",
        entity_type="company_profile",
        entity_id=row.id,
        before={"logo_file_id": str(before) if before else None},
        after={"logo_file_id": str(file_id) if file_id else None},
        ip=ip,
    )
    return row


def upload_logo(
    db: Session,
    actor: User,
    data: bytes,
    filename: str,
    storage: Storage,
    ip: str | None = None,
) -> CompanyProfile:
    """Store a PNG/JPEG (by its leading bytes, at most 1 MB) and make it the
    company logo. Flushes; the caller commits (or deletes the blob on a
    failed commit)."""
    if not data:
        raise CompanyError("Choose an image file", 422, "file")
    if len(data) > LOGO_MAX_BYTES:
        raise CompanyError("Logo must be 1 MB or smaller", 422, "file")
    if detect_content_type(data) not in LOGO_TYPES:
        raise CompanyError("Logo must be a PNG or JPEG image", 422, "file")
    f = save_upload(
        db,
        data=data,
        original_name=filename,
        purpose="document",
        actor=actor,
        storage=storage,
        ip=ip,
    )
    return _set_logo(db, actor, f.id, "logo_updated", ip)


def remove_logo(db: Session, actor: User) -> CompanyProfile:
    """Clear the logo; the stored file is kept (audit trail)."""
    return _set_logo(db, actor, None, "logo_removed")


def logo_file(db: Session) -> StoredFile | None:
    fid = get_profile(db).logo_file_id
    f = db.get(StoredFile, fid) if fid else None
    # Defence in depth: only ever serve an image as the logo.
    return f if f is not None and f.content_type in LOGO_TYPES else None
