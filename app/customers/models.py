from typing import Any

from sqlalchemy import Boolean, CheckConstraint, Integer, String, Text, false, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk

REG_TYPES_SQL = (
    "'regular','composition','sez','unregistered','consumer','overseas','uin'"
)


class Customer(UUIDPk, Timestamps, Base):
    __tablename__ = "customers"
    __table_args__ = (
        CheckConstraint(
            "customer_type IN ('individual','company')", name="ck_customers_type"
        ),
        CheckConstraint(
            "customer_type <> 'company' OR company_name IS NOT NULL",
            name="ck_customers_company_name",
        ),
        CheckConstraint(
            "customer_type <> 'individual' OR (contact_name IS NOT NULL "
            "AND jsonb_array_length(contact_numbers) >= 1)",
            name="ck_customers_individual_contact",
        ),
        CheckConstraint(
            f"gst_registration_type IN ({REG_TYPES_SQL})",
            name="ck_customers_reg_type",
        ),
        CheckConstraint("status IN ('active','inactive')", name="ck_customers_status"),
        CheckConstraint(
            "payment_terms_days IS NULL OR payment_terms_days >= 0",
            name="ck_customers_payment_terms",
        ),
    )

    client_id: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    customer_type: Mapped[str] = mapped_column(String(20), nullable=False)
    contact_name: Mapped[str | None] = mapped_column(String(200))
    company_name: Mapped[str | None] = mapped_column(String(200))
    legal_name: Mapped[str | None] = mapped_column(String(200))
    trade_name: Mapped[str | None] = mapped_column(String(200))
    gstin: Mapped[str | None] = mapped_column(String(15), unique=True)
    pan: Mapped[str | None] = mapped_column(String(10), index=True)
    gst_registration_type: Mapped[str] = mapped_column(String(20), nullable=False)
    # True when the user chose the registration type / place of supply
    # explicitly; derivation then leaves the value alone on later saves.
    registration_type_manual: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    gst_status: Mapped[str | None] = mapped_column(String(50))
    registered_state_code: Mapped[str | None] = mapped_column(String(2))
    contact_numbers: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    company_numbers: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    contact_email: Mapped[str | None] = mapped_column(String(255))
    company_email: Mapped[str | None] = mapped_column(String(255))
    billing_address: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    shipping_address: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    shipping_same_as_billing: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    place_of_supply: Mapped[str | None] = mapped_column(String(2))
    place_of_supply_manual: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    other_details: Mapped[str | None] = mapped_column(Text)
    payment_terms_days: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", nullable=False
    )
