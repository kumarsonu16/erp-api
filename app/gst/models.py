import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, DateTime, Index, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk
from app.payments.models import PAYMENT_MODES
from app.sales.models import _fk, _in

GST_PAYMENT_STATUSES = ("confirmed", "cancelled")


def _head() -> Mapped[Decimal]:
    return mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal(0), server_default="0"
    )


class GstPayment(UUIDPk, Timestamps, Base):
    """Money paid to the government against one month's output GST. `for_month`
    is the first day of the month the payment settles (it may differ from the
    month it was paid in)."""

    __tablename__ = "gst_payments"
    __table_args__ = (
        CheckConstraint(
            _in("status", GST_PAYMENT_STATUSES), name="ck_gst_payments_status"
        ),
        CheckConstraint(_in("mode", PAYMENT_MODES), name="ck_gst_payments_mode"),
        CheckConstraint(
            "EXTRACT(DAY FROM for_month) = 1", name="ck_gst_payments_for_month"
        ),
        CheckConstraint(
            "cgst >= 0 AND sgst >= 0 AND igst >= 0 AND cess >= 0",
            name="ck_gst_payments_heads",
        ),
        CheckConstraint(
            "total > 0 AND total = cgst + sgst + igst + cess",
            name="ck_gst_payments_total",
        ),
        Index("ix_gst_payments_for_month", "for_month"),
        Index("ix_gst_payments_paid_on", "paid_on"),
    )

    number: Mapped[str] = mapped_column(String(30), unique=True, nullable=False)
    for_month: Mapped[date] = mapped_column(Date, nullable=False)
    paid_on: Mapped[date] = mapped_column(Date, nullable=False)
    mode: Mapped[str] = mapped_column(String(20), nullable=False)
    reference: Mapped[str | None] = mapped_column(String(100))
    cgst: Mapped[Decimal] = _head()
    sgst: Mapped[Decimal] = _head()
    igst: Mapped[Decimal] = _head()
    cess: Mapped[Decimal] = _head()
    total: Mapped[Decimal] = _head()
    status: Mapped[str] = mapped_column(
        String(20), default="confirmed", server_default="confirmed", nullable=False
    )
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")
    cancelled_by: Mapped[uuid.UUID | None] = _fk("users.id")
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(Text)
