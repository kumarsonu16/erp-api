from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.company.models import CompanyProfile
from app.company.schemas import CompanyIn
from app.customers.gst import STATES
from app.files.models import StoredFile

NOT_READY = "Set up the company profile first (legal name, GSTIN/state)"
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
    """PUT the whole profile. Flushes; the caller commits."""
    fields = data.model_dump()
    for k, v in fields.items():
        if isinstance(v, str):
            fields[k] = v.strip() or None
    gstin = fields["gstin"]
    if fields["state_code"] is None and gstin:
        fields["state_code"] = gstin[:2]
    code = fields["state_code"]
    if code is not None and code not in STATES:
        raise CompanyError("Unknown state code", 422, "state_code")
    logo = fields["logo_file_id"]
    if logo is not None and db.get(StoredFile, logo) is None:
        raise CompanyError("Logo file not found", 422, "logo_file_id")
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
