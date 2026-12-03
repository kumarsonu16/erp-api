import time
from collections.abc import Callable
from typing import Any

from google import genai
from google.genai import errors, types
from pydantic import ValidationError

from app.invoice_ai.provider import ExtractionError
from app.invoice_ai.schema import ExtractedInvoice

TIMEOUT_MS = 60_000
BACKOFF_SECONDS = (2, 4)
RETRY_CODES = {429, 503}

PROMPT = """You are reading an Indian GST purchase invoice (image or PDF).
Extract the fields into the given JSON schema.
Rules:
- Dates must be formatted YYYY-MM-DD.
- Copy numbers exactly as printed on the page; do not reformat or round them.
- part_code is the model/part number if one is printed (often under the
  description); otherwise null.
- Use null for anything that is not on the page.
- Never compute or infer missing values.
"""


class GeminiProvider:
    def __init__(
        self,
        api_key: str,
        model: str,
        client: Any = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.model = model
        self.sleep = sleep
        self.client = client or genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=TIMEOUT_MS)
        )

    def _generate(self, data: bytes, content_type: str) -> Any:
        for attempt in range(len(BACKOFF_SECONDS) + 1):
            try:
                return self.client.models.generate_content(
                    model=self.model,
                    contents=[
                        types.Part.from_bytes(data=data, mime_type=content_type),
                        PROMPT,
                    ],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=ExtractedInvoice,
                        temperature=0,
                    ),
                )
            except errors.APIError as e:
                if e.code in RETRY_CODES and attempt < len(BACKOFF_SECONDS):
                    self.sleep(BACKOFF_SECONDS[attempt])
                    continue
                if e.code in RETRY_CODES:
                    raise ExtractionError(
                        "Gemini is busy right now, please retry in a minute"
                    ) from e
                raise ExtractionError(f"Gemini request failed (HTTP {e.code})") from e
            except Exception as e:  # network/timeout errors from the SDK's transport
                raise ExtractionError("Could not reach Gemini") from e
        raise AssertionError("unreachable")

    def extract(self, data: bytes, content_type: str) -> ExtractedInvoice:
        resp = self._generate(data, content_type)
        try:
            return ExtractedInvoice.model_validate_json(resp.text)
        except (ValidationError, ValueError, TypeError) as e:
            raise ExtractionError("Gemini returned an unreadable response") from e
