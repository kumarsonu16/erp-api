import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
from google import genai
from google.genai import errors, types
from pydantic import ValidationError

from app.invoice_ai.provider import ExtractionError
from app.invoice_ai.schema import ExtractedInvoice

logger = logging.getLogger(__name__)

TOTAL_TIMEOUT_MS = 60_000
MIN_ATTEMPT_MS = 1_000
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

TOO_SLOW = "Gemini took too long to respond, please retry"


# Each Gemini call runs in a worker thread so we can bound its wall-clock time
# regardless of httpx/SDK timeout semantics. An abandoned call finishes (or hits
# its own httpx timeout) in the background.
_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="gemini")


def _http_options(timeout_ms: int) -> types.HttpOptions:
    # The SDK retries 408/429/5xx on its own (5 attempts) unless told not to;
    # we own retries so the total deadline holds.
    return types.HttpOptions(
        timeout=timeout_ms,
        retry_options=types.HttpRetryOptions(attempts=1),
    )


class GeminiProvider:
    def __init__(
        self,
        api_key: str,
        model: str,
        client: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic=time.monotonic,
        total_timeout_ms: int = TOTAL_TIMEOUT_MS,
    ) -> None:
        self.model = model
        self.total_timeout_ms = total_timeout_ms
        self.sleep = sleep
        self.monotonic = monotonic
        self.client = client or genai.Client(
            api_key=api_key, http_options=_http_options(total_timeout_ms)
        )

    def _generate(self, data: bytes, content_type: str) -> Any:
        deadline = self.monotonic() + self.total_timeout_ms / 1000
        for attempt in range(len(BACKOFF_SECONDS) + 1):
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                raise ExtractionError(TOO_SLOW)
            try:
                future = _executor.submit(
                    self.client.models.generate_content,
                    model=self.model,
                    contents=[
                        types.Part.from_bytes(data=data, mime_type=content_type),
                        PROMPT,
                    ],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=ExtractedInvoice,
                        temperature=0,
                        http_options=_http_options(
                            max(int(remaining * 1000), MIN_ATTEMPT_MS)
                        ),
                    ),
                )
                return future.result(timeout=remaining)
            except errors.APIError as e:
                logger.warning("Gemini API error %s: %s", e.code, e.message)
                if e.code in RETRY_CODES:
                    if attempt < len(BACKOFF_SECONDS):
                        backoff = BACKOFF_SECONDS[attempt]
                        if self.monotonic() + backoff >= deadline:
                            raise ExtractionError(TOO_SLOW) from e
                        self.sleep(backoff)
                        continue
                    raise ExtractionError(
                        "Gemini is busy right now, please retry in a minute"
                    ) from e
                if e.code in (401, 403):
                    raise ExtractionError("Gemini API key was rejected") from e
                if e.code == 404:
                    raise ExtractionError(
                        f"Gemini model '{self.model}' is not available"
                    ) from e
                raise ExtractionError(
                    f"Gemini rejected the request (HTTP {e.code})"
                ) from e
            except (TimeoutError, httpx.TimeoutException) as e:
                raise ExtractionError(TOO_SLOW) from e
            except httpx.TransportError as e:
                raise ExtractionError("Could not reach Gemini") from e
            except Exception as e:
                logger.exception("Unexpected error calling Gemini")
                raise ExtractionError("Gemini extraction failed") from e
        raise AssertionError("unreachable")

    def extract(self, data: bytes, content_type: str) -> ExtractedInvoice:
        resp = self._generate(data, content_type)
        try:
            return ExtractedInvoice.model_validate_json(resp.text)
        except (ValidationError, ValueError, TypeError) as e:
            raise ExtractionError("Gemini returned an unreadable response") from e
