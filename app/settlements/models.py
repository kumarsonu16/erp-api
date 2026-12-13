import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Index,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, UUIDPk
from app.sales.models import _fk, _in

SETTLEMENT_DOC_TYPES = ("purchase_invoice", "sales_invoice")
SETTLEMENT_STATUSES = ("active", "reversed")


class DocumentSettlement(UUIDPk, Base):
    """A bill or invoice closed for less than it was worth ("settled for
    less"): the amount forgiven, with the reason."""

    __tablename__ = "document_settlements"
    __table_args__ = (
        CheckConstraint(
            _in("doc_type", SETTLEMENT_DOC_TYPES), name="ck_document_settlements_type"
        ),
        CheckConstraint(
            _in("status", SETTLEMENT_STATUSES), name="ck_document_settlements_status"
        ),
        CheckConstraint("amount > 0", name="ck_document_settlements_amount"),
        Index("ix_document_settlements_doc", "doc_type", "doc_id"),
    )

    doc_type: Mapped[str] = mapped_column(String(20), nullable=False)
    # purchase_invoices.id or sales_invoices.id by doc_type, so no foreign key
    doc_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(10), default="active", server_default="active", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    created_by: Mapped[uuid.UUID | None] = _fk("users.id")
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversed_by: Mapped[uuid.UUID | None] = _fk("users.id")
