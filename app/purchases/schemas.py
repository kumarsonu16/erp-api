import uuid
from typing import Literal, Self

from pydantic import BaseModel, model_validator

from app.invoice_ai.schema import ExtractedInvoice, InvoiceData
from app.purchases.validation import Issue


class DraftUpdate(BaseModel):
    data: InvoiceData
    vendor_id: uuid.UUID | None = None
    line_product_ids: list[uuid.UUID | None] = []

    @model_validator(mode="after")
    def _choices_match_lines(self) -> Self:
        if len(self.line_product_ids) != len(self.data.lines):
            raise ValueError(
                "line_product_ids must have one entry per line "
                f"({len(self.line_product_ids)} given, {len(self.data.lines)} lines)"
            )
        return self


class NameMatch(BaseModel):
    id: uuid.UUID
    name: str


class VendorSuggestion(BaseModel):
    vendor_id: uuid.UUID | None = None
    name: str | None = None
    matched_by: Literal["gstin", "pan", "chosen"] | None = None
    gstin_differs: bool = False
    name_matches: list[NameMatch] = []


class LineSuggestion(BaseModel):
    product_id: uuid.UUID | None = None
    product_name: str | None = None
    matched_by: Literal["part_code", "chosen"] | None = None


class DraftOut(BaseModel):
    id: uuid.UUID
    status: Literal["draft", "confirmed"]
    number: str | None
    file_id: uuid.UUID
    data: InvoiceData
    extracted: ExtractedInvoice | None
    extraction_error: str | None
    vendor: VendorSuggestion
    lines: list[LineSuggestion]
    errors: list[Issue]
    warnings: list[Issue]
    duplicate_of: str | None
