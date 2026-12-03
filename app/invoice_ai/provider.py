from typing import Protocol

from app.config import get_settings
from app.invoice_ai.schema import ExtractedInvoice


class ExtractionError(Exception):
    """Extraction failed; the message is safe to show to the user."""


class InvoiceExtractionProvider(Protocol):
    def extract(self, data: bytes, content_type: str) -> ExtractedInvoice: ...


class NoneProvider:
    def __init__(self, message: str = "AI extraction is turned off") -> None:
        self.message = message

    def extract(self, data: bytes, content_type: str) -> ExtractedInvoice:
        raise ExtractionError(self.message)


def get_provider() -> InvoiceExtractionProvider:
    s = get_settings()
    if s.invoice_ai_provider == "gemini":
        if not s.gemini_api_key:
            return NoneProvider("GEMINI_API_KEY is not set")
        from app.invoice_ai.gemini import GeminiProvider

        return GeminiProvider(s.gemini_api_key, s.gemini_model)
    return NoneProvider()
