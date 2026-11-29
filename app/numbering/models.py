from sqlalchemy import Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk


class DocumentSequence(UUIDPk, Timestamps, Base):
    __tablename__ = "document_sequences"
    __table_args__ = (
        UniqueConstraint(
            "doc_type", "fiscal_year", name="uq_document_sequences_type_fy"
        ),
    )

    doc_type: Mapped[str] = mapped_column(String(50), nullable=False)
    fiscal_year: Mapped[str] = mapped_column(String(7), nullable=False)
    prefix: Mapped[str] = mapped_column(String(20), nullable=False)
    # The value to hand out next (starts at 1).
    next_value: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    padding: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
