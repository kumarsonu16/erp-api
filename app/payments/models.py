import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Numeric,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk
from app.sales.models import _fk, _in

PAYMENT_MODES = ("cash", "upi", "bank_transfer", "cheque")
PAYMENT_KINDS = ("receipt", "refund")
PAYMENT_STATUSES = ("active", "cancelled")
ALLOC_TARGETS = ("order", "invoice", "credit")
ALLOC_SOURCES = (
    "manual",
    "auto_issue",
    "invoice_cancel",
    "order_close",
    "order_cancel",
    "apply_credit",
    "reallocate",
    "order_edit",
)


def _target_check(target: str, order: str, invoice: str) -> str:
    return (
        f"({target} = 'order' AND {order} IS NOT NULL AND {invoice} IS NULL) OR "
        f"({target} = 'invoice' AND {invoice} IS NOT NULL AND {order} IS NULL) OR "
        f"({target} = 'credit' AND {order} IS NULL AND {invoice} IS NULL)"
    )


def _from_check() -> str:
    """A move's source: NULL (new money, e.g. a receipt being recorded) with
    no ids, or a target with exactly its id."""
    return (
        "(from_target IS NULL AND from_order_id IS NULL AND from_invoice_id IS NULL)"
        " OR (from_target IS NOT NULL AND ("
        + _target_check("from_target", "from_order_id", "from_invoice_id")
        + "))"
    )


class CustomerPayment(UUIDPk, Timestamps, Base):
    """A receipt from, or a refund to, a customer (refunds are kind='refund')."""

    __tablename__ = "customer_payments"
    __table_args__ = (
        CheckConstraint(_in("kind", PAYMENT_KINDS), name="ck_customer_payments_kind"),
        CheckConstraint(_in("mode", PAYMENT_MODES), name="ck_customer_payments_mode"),
        CheckConstraint(
            _in("status", PAYMENT_STATUSES), name="ck_customer_payments_status"
        ),
        CheckConstraint("amount > 0", name="ck_customer_payments_amount"),
        Index("ix_customer_payments_customer_date", "customer_id", "payment_date"),
    )

    number: Mapped[str] = mapped_column(String(30), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(
        String(10), default="receipt", server_default="receipt", nullable=False
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("customers.id"), nullable=False
    )
    payment_date: Mapped[date] = mapped_column(Date, nullable=False)
    mode: Mapped[str] = mapped_column(String(20), nullable=False)
    reference: Mapped[str | None] = mapped_column(String(100))
    cheque_date: Mapped[date | None] = mapped_column(Date)
    bank_name: Mapped[str | None] = mapped_column(String(200))
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    proof_file_id: Mapped[uuid.UUID | None] = _fk("stored_files.id")
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", nullable=False
    )
    cancel_reason: Mapped[str | None] = mapped_column(Text)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[uuid.UUID | None] = _fk("users.id")
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")


class PaymentAllocation(UUIDPk, Base):
    __tablename__ = "payment_allocations"
    __table_args__ = (
        CheckConstraint(
            _in("target", ALLOC_TARGETS), name="ck_payment_allocations_target"
        ),
        CheckConstraint(
            _in("source", ALLOC_SOURCES), name="ck_payment_allocations_source"
        ),
        CheckConstraint("amount > 0", name="ck_payment_allocations_amount"),
        CheckConstraint(
            _target_check("target", "sales_order_id", "sales_invoice_id"),
            name="ck_payment_allocations_target_fks",
        ),
        # a customer's credit rows, oldest first (apply credit, refunds)
        Index(
            "ix_payment_allocations_credit",
            "payment_id",
            postgresql_where=text("target = 'credit'"),
        ),
    )

    payment_id: Mapped[uuid.UUID] = _fk(
        "customer_payments.id", index=True, ondelete="CASCADE"
    )
    target: Mapped[str] = mapped_column(String(10), nullable=False)
    sales_order_id: Mapped[uuid.UUID | None] = _fk("sales_orders.id", index=True)
    sales_invoice_id: Mapped[uuid.UUID | None] = _fk("sales_invoices.id", index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")


class PaymentAllocationMove(UUIDPk, Base):
    """Append-only history of money moving between targets. `from_target`
    NULL = new money arriving (a receipt's first allocation)."""

    __tablename__ = "payment_allocation_moves"
    __table_args__ = (
        CheckConstraint(
            _in("from_target", ALLOC_TARGETS), name="ck_payment_moves_from_target"
        ),
        CheckConstraint(
            _in("to_target", ALLOC_TARGETS), name="ck_payment_moves_to_target"
        ),
        CheckConstraint(_in("source", ALLOC_SOURCES), name="ck_payment_moves_source"),
        CheckConstraint("amount > 0", name="ck_payment_moves_amount"),
        CheckConstraint(_from_check(), name="ck_payment_moves_from_fks"),
        CheckConstraint(
            _target_check("to_target", "to_order_id", "to_invoice_id"),
            name="ck_payment_moves_to_fks",
        ),
    )

    # insertion order (history is listed by it; created_at is the
    # transaction's start time, shared by every move in one transaction)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False)
    payment_id: Mapped[uuid.UUID] = _fk(
        "customer_payments.id", index=True, ondelete="CASCADE"
    )
    from_target: Mapped[str | None] = mapped_column(String(10))
    from_order_id: Mapped[uuid.UUID | None] = _fk("sales_orders.id")
    from_invoice_id: Mapped[uuid.UUID | None] = _fk("sales_invoices.id")
    to_target: Mapped[str] = mapped_column(String(10), nullable=False)
    to_order_id: Mapped[uuid.UUID | None] = _fk("sales_orders.id")
    to_invoice_id: Mapped[uuid.UUID | None] = _fk("sales_invoices.id")
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")


class RefundSource(Base):
    """Which receipts a refund was paid out of."""

    __tablename__ = "refund_sources"
    __table_args__ = (CheckConstraint("amount > 0", name="ck_refund_sources_amount"),)

    refund_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("customer_payments.id", ondelete="CASCADE"),
        primary_key=True,
    )
    payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("customer_payments.id"),
        primary_key=True,
        index=True,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
