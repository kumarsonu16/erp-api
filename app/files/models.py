import uuid

from sqlalchemy import BigInteger, Boolean, CheckConstraint, ForeignKey, String, false
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models_base import Base, Timestamps, UUIDPk

PURPOSES = ("invoice_upload", "document", "product_image", "pdf_output")


class StoredFile(UUIDPk, Timestamps, Base):
    __tablename__ = "stored_files"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ('invoice_upload','document','product_image','pdf_output')",
            name="ck_stored_files_purpose",
        ),
    )

    key: Mapped[str] = mapped_column(String(300), unique=True, nullable=False)
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Indexed (not unique): identical uploads are stored twice; index allows
    # future dedup / lookup by content hash.
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    purpose: Mapped[str] = mapped_column(String(30), nullable=False)
    uploaded_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=False
    )
    external_id: Mapped[str | None] = mapped_column(String(200))
    web_url: Mapped[str | None] = mapped_column(String(500))
    relocate_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
