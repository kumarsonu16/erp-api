import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models_base import Base, Timestamps, UUIDPk


class CompanyProfile(UUIDPk, Timestamps, Base):
    """The single seller row (created empty by migration 0019)."""

    __tablename__ = "company_profile"

    legal_name: Mapped[str | None] = mapped_column(String(300))
    trade_name: Mapped[str | None] = mapped_column(String(300))
    gstin: Mapped[str | None] = mapped_column(String(15))
    state_code: Mapped[str | None] = mapped_column(String(2))
    address_line1: Mapped[str | None] = mapped_column(String(200))
    address_line2: Mapped[str | None] = mapped_column(String(200))
    city: Mapped[str | None] = mapped_column(String(100))
    pin: Mapped[str | None] = mapped_column(String(10))
    state: Mapped[str | None] = mapped_column(String(100))
    phone: Mapped[str | None] = mapped_column(String(30))
    email: Mapped[str | None] = mapped_column(String(200))
    logo_file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("stored_files.id")
    )
    invoice_terms: Mapped[str | None] = mapped_column(Text)
    quotation_terms: Mapped[str | None] = mapped_column(Text)
    quotation_validity_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=15, server_default="15"
    )


ACCOUNT_TYPES = ("savings", "current")


class CompanyBankAccount(UUIDPk, Timestamps, Base):
    """One of the company's bank accounts (Settings -> Bank accounts).
    Exactly one active account is the default; it prints on tax invoices
    unless the invoice picks another."""

    __tablename__ = "company_bank_accounts"
    __table_args__ = (
        CheckConstraint(
            "account_type IN ('savings', 'current')",
            name="ck_company_bank_accounts_type",
        ),
        CheckConstraint(
            "ifsc IS NULL OR ifsc ~ '^[A-Z]{4}0[A-Z0-9]{6}$'",
            name="ck_company_bank_accounts_ifsc",
        ),
        CheckConstraint(
            "NOT is_default OR is_active", name="ck_company_bank_accounts_default"
        ),
        Index(
            "uq_company_bank_accounts_one_default",
            "is_default",
            unique=True,
            postgresql_where=text("is_default"),
        ),
    )

    nickname: Mapped[str | None] = mapped_column(String(100))
    account_name: Mapped[str | None] = mapped_column(String(200))
    bank_name: Mapped[str | None] = mapped_column(String(200))
    account_number: Mapped[str | None] = mapped_column(String(40))
    ifsc: Mapped[str | None] = mapped_column(String(11))
    branch: Mapped[str | None] = mapped_column(String(200))
    account_type: Mapped[str] = mapped_column(String(10), nullable=False)
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    upis: Mapped[list["CompanyBankUpi"]] = relationship(
        order_by="CompanyBankUpi.position",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class CompanyBankUpi(UUIDPk, Timestamps, Base):
    """A UPI ID on a company bank account; `is_primary` prints on invoices."""

    __tablename__ = "company_bank_upis"
    __table_args__ = (
        UniqueConstraint("upi_id", name="uq_company_bank_upis_upi_id"),
        Index(
            "uq_company_bank_upis_one_primary",
            "bank_account_id",
            unique=True,
            postgresql_where=text("is_primary"),
        ),
    )

    bank_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("company_bank_accounts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    upi_id: Mapped[str] = mapped_column(String(100), nullable=False)
    is_primary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    position: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
