import re
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.inventory.models import StockMovement
from app.purchases.models import PurchaseInvoice
from app.vendors.gstin import (
    is_valid_gstin,
    is_valid_pan,
    normalise_gstin,
    normalise_pan,
    pan_from_gstin,
    valid_pan_or_none,
)
from app.vendors.models import Vendor
from app.vendors.schemas import VendorUpdate


@dataclass
class VendorMatch:
    vendor: Vendor | None
    matched_by: Literal["gstin", "pan"] | None
    gstin_differs: bool


def match_vendor(db: Session, gstin: str | None, pan: str | None) -> VendorMatch:
    g = normalise_gstin(gstin)
    if g:
        v = db.scalar(select(Vendor).where(Vendor.gstin == g))
        if v:
            return VendorMatch(v, "gstin", False)
    p = valid_pan_or_none(pan)  # an invalid explicit PAN is ignored
    if not p and g and len(g) >= 12:
        p = pan_from_gstin(g)
    if p:
        v = db.scalar(
            select(Vendor).where(Vendor.pan == p).order_by(Vendor.created_at).limit(1)
        )
        if v:
            return VendorMatch(v, "pan", bool(g) and v.gstin != g)
    return VendorMatch(None, None, False)


def create_vendor(
    db: Session,
    *,
    actor: User,
    name: str,
    gstin: str | None,
    pan: str | None,
    state: str | None,
    state_code: str | None,
    address: str | None,
    phone: str | None,
    email: str | None,
) -> Vendor:
    g = normalise_gstin(gstin)
    # Never store a junk PAN: fall back to the GSTIN-derived one.
    p = valid_pan_or_none(pan) or valid_pan_or_none(pan_from_gstin(g) if g else None)
    v = Vendor(
        name=name,
        gstin=g,
        pan=p,
        state=state,
        state_code=state_code,
        address=address,
        phone=phone,
        email=email,
    )
    db.add(v)
    db.flush()
    record(
        db,
        actor=actor,
        action="vendor.created",
        entity_type="vendor",
        entity_id=v.id,
        after={"name": name, "gstin": g, "pan": p},
    )
    return v


_MAX_LEN = {
    "name": 200,
    "state": 100,
    "state_code": 2,
    "city": 100,
    "pin": 10,
    "phone": 30,
    "email": 255,
    "bank_account_name": 200,
    "bank_account_number": 50,
    "bank_ifsc": 11,
    "bank_name": 200,
    "bank_upi": 100,
}
_BANK_TEXT = ("bank_account_name", "bank_account_number", "bank_name", "bank_upi")
_IFSC = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")


class VendorError(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def update_vendor(
    db: Session, vendor: Vendor, upd: VendorUpdate, actor: User
) -> Vendor:
    """Apply only the fields present in `upd`. Flushes; the caller commits.

    Raises VendorError (422 invalid input, 409 GSTIN clash) with nothing written.
    """
    fields = upd.model_dump(exclude_unset=True)
    if "name" in fields:
        name = (fields["name"] or "").strip()
        if not name:
            raise VendorError("Name is required", 422)
        fields["name"] = name
    if "status" in fields and fields["status"] is None:
        raise VendorError("Invalid status", 422)
    for key in _BANK_TEXT:  # trimmed; blank clears
        if key in fields:
            fields[key] = (fields[key] or "").strip() or None
    if "bank_ifsc" in fields:
        ifsc = (fields["bank_ifsc"] or "").strip().upper() or None
        if ifsc is not None and not _IFSC.match(ifsc):
            raise VendorError("Invalid IFSC", 422)
        fields["bank_ifsc"] = ifsc
    if "gstin" in fields:
        g = normalise_gstin(fields["gstin"])
        if g is not None and not is_valid_gstin(g):
            raise VendorError("Invalid GSTIN", 422)
        fields["gstin"] = g
    if "pan" in fields:
        p = normalise_pan(fields["pan"])
        if p is not None and not is_valid_pan(p):
            raise VendorError("Invalid PAN", 422)
        fields["pan"] = p
    eff_gstin = fields.get("gstin", vendor.gstin)
    if eff_gstin:
        derived = pan_from_gstin(eff_gstin)
        if fields.get("pan") and fields["pan"] != derived:
            raise VendorError("PAN does not match GSTIN", 422)
        if ("pan" not in fields and "gstin" in fields) or (
            "pan" in fields and fields["pan"] is None
        ):
            fields["pan"] = derived
    for key, limit in _MAX_LEN.items():
        val = fields.get(key)
        if isinstance(val, str) and len(val) > limit:
            raise VendorError(f"{key} must be at most {limit} characters", 422)
    if fields.get("gstin"):
        clash = db.scalar(
            select(Vendor.id).where(
                Vendor.gstin == fields["gstin"], Vendor.id != vendor.id
            )
        )
        if clash is not None:
            raise VendorError("Another vendor already has this GSTIN", 409)
    before = {k: getattr(vendor, k) for k in fields if getattr(vendor, k) != fields[k]}
    after = {k: fields[k] for k in before}
    if not before:
        return vendor
    for k, val in after.items():
        setattr(vendor, k, val)
    try:
        db.flush()
    except IntegrityError as e:  # concurrent GSTIN clash
        db.rollback()
        raise VendorError("Another vendor already has this GSTIN", 409) from e
    record(
        db,
        actor=actor,
        action="vendor.updated",
        entity_type="vendor",
        entity_id=vendor.id,
        before=before,
        after=after,
    )
    return vendor


def vendor_usage(db: Session, vendor_id) -> tuple[int, bool]:
    """(purchase invoices of any status, whether any stock movement exists)."""
    count = db.scalar(
        select(func.count())
        .select_from(PurchaseInvoice)
        .where(PurchaseInvoice.vendor_id == vendor_id)
    )
    has_mv = (
        db.scalar(
            select(StockMovement.id)
            .where(StockMovement.vendor_id == vendor_id)
            .limit(1)
        )
        is not None
    )
    return int(count or 0), has_mv


def delete_or_deactivate_vendor(
    db: Session, vendor: Vendor, actor: User
) -> Literal["deleted", "deactivated"]:
    """Hard-delete an unused vendor, else mark it inactive. Flushes only."""
    count, has_mv = vendor_usage(db, vendor.id)
    snap = {"name": vendor.name, "gstin": vendor.gstin, "pan": vendor.pan}
    if count == 0 and not has_mv:
        vid = vendor.id
        try:
            with db.begin_nested():
                db.delete(vendor)
                db.flush()
        except IntegrityError:
            # A reference landed after the usage check: deactivate instead.
            db.refresh(vendor)
        else:
            record(
                db,
                actor=actor,
                action="vendor.deleted",
                entity_type="vendor",
                entity_id=vid,
                before=snap,
            )
            return "deleted"
    before_status = vendor.status
    vendor.status = "inactive"
    db.flush()
    record(
        db,
        actor=actor,
        action="vendor.deactivated",
        entity_type="vendor",
        entity_id=vendor.id,
        before={"status": before_status},
        after={"status": "inactive"},
    )
    return "deactivated"
