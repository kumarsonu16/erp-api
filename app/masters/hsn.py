import re
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.common.time import today_ist
from app.invoice_ai.schema import InvoiceLine
from app.masters.models import HsnCode, HsnRate
from app.masters.schemas import (
    HsnCreate,
    HsnRateUpdate,
    HsnUpdate,
)
from app.masters.service import (
    MastersError,
    Status,
    _delete_or_deactivate,
    _escape,
    hsn_in_use,
)

Source = Literal["manual", "invoice", "backfill"]

_STRIP = re.compile(r"[\s.\-]")


# --- pure helpers -----------------------------------------------------------


def normalise_hsn(raw: str | None) -> str | None:
    """Strip spaces, dots and dashes; None when blank. Does not validate."""
    if raw is None:
        return None
    s = _STRIP.sub("", raw)
    return s or None


def is_valid_hsn(code: str) -> bool:
    return code.isascii() and code.isdigit() and len(code) in (4, 6, 8)


def infer_kind(code: str) -> Literal["hsn", "sac"]:
    return "sac" if code.startswith("99") else "hsn"


def line_gst_rate(ln: InvoiceLine) -> Decimal | None:
    """Total GST % of a line: IGST if set, else CGST + SGST. None = unknown
    (all three absent); an explicit 0 is a real rate."""
    if ln.igst_pct is not None:
        return ln.igst_pct
    if ln.cgst_pct is None and ln.sgst_pct is None:
        return None
    return (ln.cgst_pct or Decimal(0)) + (ln.sgst_pct or Decimal(0))


# --- lookups ----------------------------------------------------------------


def find_code(db: Session, code: str) -> HsnCode | None:
    norm = normalise_hsn(code)
    if norm is None:
        return None
    return db.scalar(select(HsnCode).where(HsnCode.code == norm))


def rate_on(db: Session, hsn_code_id: uuid.UUID, on: date) -> HsnRate | None:
    return db.scalar(
        select(HsnRate)
        .where(
            HsnRate.hsn_code_id == hsn_code_id,
            HsnRate.effective_from <= on,
            (HsnRate.effective_to.is_(None)) | (HsnRate.effective_to >= on),
        )
        .order_by(HsnRate.effective_from.desc())
        .limit(1)
    )


def current_rate(db: Session, hsn_code_id: uuid.UUID) -> Decimal | None:
    r = rate_on(db, hsn_code_id, today_ist())
    return r.gst_rate if r else None


def list_rates(db: Session, hsn_code_id: uuid.UUID) -> list[HsnRate]:
    return list(
        db.scalars(
            select(HsnRate)
            .where(HsnRate.hsn_code_id == hsn_code_id)
            .order_by(HsnRate.effective_from, HsnRate.id)
        ).all()
    )


# --- rates ------------------------------------------------------------------


def _lock(db: Session, hsn_code_id: uuid.UUID) -> None:
    db.execute(select(HsnCode.id).where(HsnCode.id == hsn_code_id).with_for_update())


def _overlap(a_from: date, a_to: date | None, b: HsnRate) -> bool:
    return (b.effective_to is None or a_from <= b.effective_to) and (
        a_to is None or b.effective_from <= a_to
    )


def _overlap_error(r: HsnRate) -> MastersError:
    return MastersError(
        f"Overlaps the {r.gst_rate.normalize():f}% rate from {r.effective_from.isoformat()}",
        422,
    )


def _check_period(frm: date, to: date | None) -> None:
    if to is not None and to < frm:
        raise MastersError(
            "Effective to cannot be before effective from", 422, "effective_to"
        )


def add_rate(
    db: Session,
    actor: User | None,
    code: HsnCode,
    gst_rate: Decimal,
    effective_from: date,
    effective_to: date | None,
) -> HsnRate:
    """Add a dated rate. A start after the open rate's start closes that rate
    the day before; any other overlap is a 422. Flushes only."""
    _check_period(effective_from, effective_to)
    _lock(db, code.id)
    existing = list_rates(db, code.id)
    open_rate = next((r for r in existing if r.effective_to is None), None)
    closes = None
    if open_rate is not None and effective_from > open_rate.effective_from:
        closes = open_rate
    for r in existing:
        if r is closes:
            continue
        if _overlap(effective_from, effective_to, r):
            raise _overlap_error(r)
    if closes is not None:
        before = closes.effective_to
        closes.effective_to = effective_from - timedelta(days=1)
        db.flush()
        record(
            db,
            actor=actor,
            action="hsn_rate.updated",
            entity_type="hsn_rate",
            entity_id=closes.id,
            before={"effective_to": before},
            after={"effective_to": closes.effective_to},
        )
    rate = HsnRate(
        hsn_code_id=code.id,
        gst_rate=gst_rate,
        effective_from=effective_from,
        effective_to=effective_to,
    )
    db.add(rate)
    db.flush()
    record(
        db,
        actor=actor,
        action="hsn_rate.created",
        entity_type="hsn_rate",
        entity_id=rate.id,
        after={
            "hsn_code_id": code.id,
            "gst_rate": gst_rate,
            "effective_from": effective_from,
            "effective_to": effective_to,
        },
    )
    return rate


def update_rate(
    db: Session, actor: User, code: HsnCode, rate: HsnRate, upd: HsnRateUpdate
) -> HsnRate:
    fields = upd.model_dump(exclude_unset=True)
    if fields.get("gst_rate") is None:
        fields.pop("gst_rate", None)
    if fields.get("effective_from") is None:
        fields.pop("effective_from", None)
    changes = {k: v for k, v in fields.items() if getattr(rate, k) != v}
    if not changes:
        return rate
    _lock(db, code.id)
    frm = changes.get("effective_from", rate.effective_from)
    to = changes.get("effective_to", rate.effective_to)
    _check_period(frm, to)
    for r in list_rates(db, code.id):
        if r.id != rate.id and _overlap(frm, to, r):
            raise _overlap_error(r)
    before = {k: getattr(rate, k) for k in changes}
    for k, v in changes.items():
        setattr(rate, k, v)
    db.flush()
    record(
        db,
        actor=actor,
        action="hsn_rate.updated",
        entity_type="hsn_rate",
        entity_id=rate.id,
        before=before,
        after=changes,
    )
    return rate


def delete_rate(db: Session, actor: User, rate: HsnRate) -> None:
    snap = {
        "hsn_code_id": rate.hsn_code_id,
        "gst_rate": rate.gst_rate,
        "effective_from": rate.effective_from,
        "effective_to": rate.effective_to,
    }
    rid = rate.id
    db.delete(rate)
    db.flush()
    record(
        db,
        actor=actor,
        action="hsn_rate.deleted",
        entity_type="hsn_rate",
        entity_id=rid,
        before=snap,
    )


# --- codes ------------------------------------------------------------------


def _clash() -> MastersError:
    return MastersError("This HSN/SAC code already exists", 409)


def _snapshot(c: HsnCode) -> dict:
    return {
        "code": c.code,
        "kind": c.kind,
        "status": c.status,
        "needs_review": c.needs_review,
        "source": c.source,
    }


def create_code(db: Session, actor: User, data: HsnCreate) -> HsnCode:
    code = normalise_hsn(data.code) or ""
    if not is_valid_hsn(code):
        raise MastersError("Code must be 4, 6 or 8 digits", 422, "code")
    if data.gst_rate is not None and data.effective_from is None:
        raise MastersError(
            "Effective from is required with a GST rate", 422, "effective_from"
        )
    if find_code(db, code) is not None:
        raise _clash()
    row = HsnCode(
        code=code,
        kind=data.kind or infer_kind(code),
        description=data.description or None,
        status="active",
        needs_review=False,
        source="manual",
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError as e:
        raise _clash() from e
    record(
        db,
        actor=actor,
        action="hsn_code.created",
        entity_type="hsn_code",
        entity_id=row.id,
        after=_snapshot(row),
    )
    if data.gst_rate is not None and data.effective_from is not None:
        add_rate(db, actor, row, data.gst_rate, data.effective_from, None)
    return row


def update_code(db: Session, row: HsnCode, upd: HsnUpdate, actor: User) -> HsnCode:
    fields = upd.model_dump(exclude_unset=True)
    for k in ("kind", "status", "needs_review"):
        if fields.get(k) is None:
            fields.pop(k, None)
    changes = {k: v for k, v in fields.items() if getattr(row, k) != v}
    if not changes:
        return row
    before = {k: getattr(row, k) for k in changes}
    for k, v in changes.items():
        setattr(row, k, v)
    db.flush()
    record(
        db,
        actor=actor,
        action="hsn_code.updated",
        entity_type="hsn_code",
        entity_id=row.id,
        before=before,
        after=changes,
    )
    return row


def delete_or_deactivate_code(
    db: Session, row: HsnCode, actor: User
) -> Literal["deleted", "deactivated"]:
    """Hard-delete an unused code (its rates cascade), else mark it inactive."""
    return _delete_or_deactivate(
        db,
        row,
        actor,
        prefix="hsn_code",
        in_use=hsn_in_use(db, row.id),
        snap=_snapshot(row),
    )


def list_codes(
    db: Session,
    *,
    q: str | None,
    kind: Literal["hsn", "sac"] | None,
    status: Status,
    needs_review: bool | None,
    limit: int,
    offset: int,
) -> tuple[list[HsnCode], int]:
    base = select(HsnCode)
    if status != "all":
        base = base.where(HsnCode.status == status)
    if kind is not None:
        base = base.where(HsnCode.kind == kind)
    if needs_review is not None:
        base = base.where(HsnCode.needs_review.is_(needs_review))
    term = (q or "").strip()
    if term:
        esc = _escape(term)
        digits = normalise_hsn(term) or ""
        cond = HsnCode.description.ilike(f"%{esc}%", escape="\\")
        if digits.isdigit():
            cond = cond | HsnCode.code.like(f"{digits}%")
        base = base.where(cond)
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    rows = db.scalars(
        base.order_by(HsnCode.code, HsnCode.id).limit(limit).offset(offset)
    ).all()
    return list(rows), int(total or 0)


def ensure_code(
    db: Session,
    actor: User | None,
    code: str,
    *,
    gst_rate: Decimal | None,
    effective_from: date | None,
    source: Literal["invoice", "backfill"],
) -> HsnCode:
    """Find or create a code. Creation is `INSERT .. ON CONFLICT DO NOTHING` so
    concurrent callers end up with one row. An existing code is returned
    untouched (no rate, no re-flag, no audit)."""
    norm = normalise_hsn(code) or ""
    if not is_valid_hsn(norm):
        raise MastersError("Code must be 4, 6 or 8 digits", 422, "code")
    new_id = db.execute(
        insert(HsnCode)
        .values(
            code=norm,
            kind=infer_kind(norm),
            status="active",
            needs_review=True,
            source=source,
        )
        .on_conflict_do_nothing(index_elements=["code"])
        .returning(HsnCode.id)
    ).scalar_one_or_none()
    row = db.scalar(
        select(HsnCode)
        .where(HsnCode.code == norm)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    if new_id is None:
        return row
    record(
        db,
        actor=actor,
        action="hsn_code.created",
        entity_type="hsn_code",
        entity_id=row.id,
        after={**_snapshot(row), "source": source},
    )
    if gst_rate is not None and effective_from is not None:
        add_rate(db, actor, row, gst_rate, effective_from, None)
    return row
