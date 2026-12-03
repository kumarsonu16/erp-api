from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.vendors.gstin import normalise_gstin, pan_from_gstin, valid_pan_or_none
from app.vendors.models import Vendor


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
