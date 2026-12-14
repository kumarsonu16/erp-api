import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounting.posting import post_gst_payment, reverse_source
from app.audit.service import record
from app.auth.models import User
from app.common.time import now_utc, today_ist
from app.gst.models import GstPayment
from app.gst.schemas import GstPaymentIn
from app.invoices.service import _fy_bounds
from app.numbering.service import next_number


class GstError(Exception):
    """`loc` set -> a 422 tied to that body path; else a plain message."""

    def __init__(
        self, message: str, status_code: int = 422, loc: list[str | int] | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.loc = loc


FY_BOUND = "This is before the previous financial year"


def _check_dates(for_month: date, paid_on: date) -> None:
    today = today_ist()
    floor = date(_fy_bounds(today)[0].year - 1, 4, 1)
    if for_month > today.replace(day=1):
        raise GstError(
            "The month can't be after this month", 422, ["body", "for_month"]
        )
    if for_month < floor:
        raise GstError(FY_BOUND, 422, ["body", "for_month"])
    if paid_on > today:
        raise GstError("Paid-on date can't be in the future", 422, ["body", "paid_on"])
    if paid_on < for_month:
        raise GstError(
            "Paid-on date can't be before the month it pays",
            422,
            ["body", "paid_on"],
        )
    if paid_on < floor:
        raise GstError(FY_BOUND, 422, ["body", "paid_on"])


def create_payment(db: Session, actor: User, data: GstPaymentIn) -> GstPayment:
    year, month = (int(x) for x in data.for_month.split("-"))
    for_month = date(year, month, 1)
    _check_dates(for_month, data.paid_on)
    # no output cess account exists in the chart, so cess can't be paid
    if data.cess > 0:
        raise GstError("There is no output cess to pay", 422, ["body", "cess"])
    total = data.cgst + data.sgst + data.igst + data.cess
    if total <= Decimal(0):
        raise GstError("Enter an amount for at least one tax head", 422, ["body"])
    p = GstPayment(
        number=next_number(db, "gst_payment", data.paid_on),
        for_month=for_month,
        paid_on=data.paid_on,
        mode=data.mode,
        reference=data.reference,
        cgst=data.cgst,
        sgst=data.sgst,
        igst=data.igst,
        cess=data.cess,
        total=total,
        status="confirmed",
        created_by=actor.id,
    )
    db.add(p)
    db.flush()
    post_gst_payment(db, p, actor)
    record(
        db,
        actor=actor,
        action="gst_payment.create",
        entity_type="gst_payment",
        entity_id=p.id,
        after={
            "number": p.number,
            "for_month": data.for_month,
            "paid_on": data.paid_on,
            "mode": p.mode,
            "total": p.total,
        },
    )
    return p


def get_payment(
    db: Session, payment_id: uuid.UUID, *, lock: bool = False
) -> GstPayment:
    q = select(GstPayment).where(GstPayment.id == payment_id)
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    p = db.scalar(q)
    if p is None:
        raise GstError("GST payment not found", 404)
    return p


def cancel_payment(
    db: Session, actor: User, payment_id: uuid.UUID, reason: str
) -> GstPayment:
    reason = (reason or "").strip()
    if not reason:
        raise GstError("Give a reason", 422, ["body", "reason"])
    p = get_payment(db, payment_id, lock=True)
    if p.status != "confirmed":
        raise GstError("This GST payment is already cancelled", 409)
    reverse_source(
        db,
        "gst_payment",
        p.id,
        actor=actor,
        reason=reason,
        entry_date=today_ist(),
    )
    p.status = "cancelled"
    p.cancel_reason = reason
    p.cancelled_at = now_utc()
    p.cancelled_by = actor.id
    db.flush()
    record(
        db,
        actor=actor,
        action="gst_payment.cancel",
        entity_type="gst_payment",
        entity_id=p.id,
        before={"status": "confirmed"},
        after={"status": "cancelled", "reason": reason},
    )
    return p


def _month_start(v: str) -> date:
    y, m = v.split("-")
    return date(int(y), int(m), 1)


def list_payments(
    db: Session,
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    status: str | None = None,
    for_month_from: str | None = None,
    for_month_to: str | None = None,
) -> list[GstPayment]:
    """Newest paid first. `date_from` / `date_to` bound `paid_on`;
    `for_month_from` / `for_month_to` (YYYY-MM) bound the month settled."""
    q = select(GstPayment)
    if date_from is not None:
        q = q.where(GstPayment.paid_on >= date_from)
    if date_to is not None:
        q = q.where(GstPayment.paid_on <= date_to)
    if for_month_from is not None:
        q = q.where(GstPayment.for_month >= _month_start(for_month_from))
    if for_month_to is not None:
        q = q.where(GstPayment.for_month <= _month_start(for_month_to))
    if status is not None:
        q = q.where(GstPayment.status == status)
    return list(
        db.scalars(
            q.order_by(
                GstPayment.paid_on.desc(), GstPayment.created_at.desc(), GstPayment.id
            )
        )
    )
