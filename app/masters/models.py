import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk

NIL_UUID = "00000000-0000-0000-0000-000000000000"


class Brand(UUIDPk, Timestamps, Base):
    __tablename__ = "brands"
    __table_args__ = (
        CheckConstraint("status IN ('active','inactive')", name="ck_brands_status"),
        Index("uq_brands_name_lower", text("lower(name)"), unique=True),
    )

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", nullable=False
    )


class Category(UUIDPk, Timestamps, Base):
    __tablename__ = "categories"
    __table_args__ = (
        CheckConstraint("status IN ('active','inactive')", name="ck_categories_status"),
        Index(
            "uq_categories_parent_name_lower",
            text(f"coalesce(parent_id, '{NIL_UUID}'::uuid)"),
            text("lower(name)"),
            unique=True,
        ),
    )

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("categories.id", ondelete="RESTRICT"),
        index=True,
    )
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", nullable=False
    )


class HsnCode(UUIDPk, Timestamps, Base):
    __tablename__ = "hsn_codes"
    __table_args__ = (
        CheckConstraint("kind IN ('hsn','sac')", name="ck_hsn_codes_kind"),
        CheckConstraint("status IN ('active','inactive')", name="ck_hsn_codes_status"),
        CheckConstraint(
            "source IN ('manual','invoice','backfill')", name="ck_hsn_codes_source"
        ),
    )

    code: Mapped[str] = mapped_column(String(8), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(3), nullable=False)
    description: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", nullable=False
    )
    needs_review: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    source: Mapped[str] = mapped_column(
        String(20), default="manual", server_default="manual", nullable=False
    )


class HsnRate(UUIDPk, Base):
    __tablename__ = "hsn_rates"
    __table_args__ = (
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="ck_hsn_rates_period",
        ),
        CheckConstraint("gst_rate >= 0 AND gst_rate <= 100", name="ck_hsn_rates_rate"),
    )

    hsn_code_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("hsn_codes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    gst_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
