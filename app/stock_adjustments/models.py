import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk

STATUSES = ("draft", "confirmed", "cancelled")
REASONS = ("count_correction", "damaged", "lost", "found", "other")
DIRECTIONS = ("in", "out")


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


class StockAdjustment(UUIDPk, Timestamps, Base):
    __tablename__ = "stock_adjustments"
    __table_args__ = (
        CheckConstraint(_in("status", STATUSES), name="ck_stock_adjustments_status"),
        CheckConstraint(_in("reason", REASONS), name="ck_stock_adjustments_reason"),
    )

    number: Mapped[str | None] = mapped_column(String(30), unique=True)
    status: Mapped[str] = mapped_column(
        String(20), default="draft", server_default="draft", nullable=False
    )
    adj_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    reason: Mapped[str] = mapped_column(String(30), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id")
    )
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id")
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id")
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(Text)


class StockAdjustmentLine(UUIDPk, Base):
    __tablename__ = "stock_adjustment_lines"
    __table_args__ = (
        UniqueConstraint(
            "adjustment_id", "position", name="uq_stock_adjustment_lines_position"
        ),
        CheckConstraint("qty > 0", name="ck_stock_adjustment_lines_qty"),
        CheckConstraint(
            _in("direction", DIRECTIONS), name="ck_stock_adjustment_lines_direction"
        ),
        CheckConstraint(
            "unit_cost IS NULL OR unit_cost >= 0",
            name="ck_stock_adjustment_lines_cost",
        ),
    )

    adjustment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("stock_adjustments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id"), nullable=False, index=True
    )
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 3), nullable=False)
    # entered for 'in' lines only; 'out' lines leave at the average cost
    unit_cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 4))
    # qty x cost, set when the adjustment is confirmed
    value: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    note: Mapped[str | None] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
