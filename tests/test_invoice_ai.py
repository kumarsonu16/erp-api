import json
import threading
import time
from datetime import date
from decimal import Decimal

import httpx
import pytest
from google.genai import errors

from app.config import Settings
from app.invoice_ai import provider as provider_mod
from app.invoice_ai.gemini import GeminiProvider
from app.invoice_ai.provider import ExtractionError, NoneProvider, get_provider
from app.invoice_ai.schema import (
    ExtractedInvoice,
    ExtractedLine,
    parse_decimal,
    to_invoice_data,
)


def test_parse_amounts():
    x = ExtractedInvoice(
        total_taxable="12,800.00",
        total_cgst="₹ 3,500",
        total_sgst="9.00 %",
        total_igst="N/A",
        grand_total=None,
        invoice_date="2026-11-02",
        due_date="02-11-2026",
        lines=[ExtractedLine(quantity="Rs. 1,000", rate="INR 5")],
    )
    d = to_invoice_data(x)
    assert d.total_taxable == Decimal("12800.00")
    assert d.total_cgst == Decimal(3500)
    assert d.total_sgst == Decimal("9.00")
    assert d.total_igst is None
    assert d.grand_total is None
    assert d.invoice_date == date(2026, 11, 2)
    assert d.due_date is None
    assert d.lines[0].quantity == Decimal(1000)
    assert d.lines[0].rate == Decimal(5)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Rs. 15,104/-", Decimal(15104)),
        ("3,500/-", Decimal(3500)),
        ("\u22120.40", Decimal("-0.40")),
        ("(1,000.00)", Decimal("-1000.00")),
        ("2 Nos", Decimal(2)),
        ("2.000 PCS", Decimal("2.000")),
        ("NaN", None),
        ("Infinity", None),
        ("-Infinity", None),
        ("1e5", None),
        ("", None),
    ],
)
def test_parse_decimal_cases(raw, expected):
    assert parse_decimal(raw) == expected


class FakeResponse:
    def __init__(self, text):
        self.text = text


class FakeModels:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def generate_content(self, **kwargs):
        self.calls += 1
        o = self.outcomes.pop(0)
        if isinstance(o, Exception):
            raise o
        return FakeResponse(o)


class FakeClient:
    def __init__(self, outcomes):
        self.models = FakeModels(outcomes)


def _err(code=503):
    return errors.APIError(code, {"error": {"message": "high demand", "status": "X"}})


GOOD = json.dumps({"vendor_name": "Acme", "invoice_number": "A/1", "lines": []})


def test_gemini_retries_503_then_succeeds():
    sleeps = []
    client = FakeClient([_err(503), _err(429), GOOD])
    p = GeminiProvider("k", "m", client=client, sleep=sleeps.append)
    out = p.extract(b"x", "image/jpeg")
    assert out.vendor_name == "Acme"
    assert sleeps == [2, 4]


def test_gemini_gives_up_after_retries():
    sleeps = []
    client = FakeClient([_err(), _err(), _err()])
    p = GeminiProvider("k", "m", client=client, sleep=sleeps.append)
    with pytest.raises(ExtractionError):
        p.extract(b"x", "image/jpeg")
    assert client.models.calls == 3
    assert sleeps == [2, 4]


def test_gemini_non_retryable_error_fails_fast():
    client = FakeClient([_err(400)])
    p = GeminiProvider("k", "m", client=client, sleep=lambda s: None)
    with pytest.raises(ExtractionError):
        p.extract(b"x", "image/jpeg")
    assert client.models.calls == 1


def test_gemini_bad_json_raises_extraction_error():
    p = GeminiProvider(
        "k", "m", client=FakeClient(["not json {"]), sleep=lambda s: None
    )
    with pytest.raises(ExtractionError):
        p.extract(b"x", "image/jpeg")


def test_get_provider_none_by_default(monkeypatch):
    monkeypatch.setattr(
        provider_mod, "get_settings", lambda: Settings(invoice_ai_provider="none")
    )
    p = get_provider()
    assert isinstance(p, NoneProvider)
    with pytest.raises(ExtractionError, match="AI extraction is turned off"):
        p.extract(b"x", "image/jpeg")


def test_get_provider_gemini_requires_key(monkeypatch):
    monkeypatch.setattr(
        provider_mod,
        "get_settings",
        lambda: Settings(invoice_ai_provider="gemini", gemini_api_key=""),
    )
    with pytest.raises(ExtractionError, match="GEMINI_API_KEY is not set"):
        get_provider().extract(b"x", "image/jpeg")


def test_get_provider_gemini_with_key(monkeypatch):
    monkeypatch.setattr(
        provider_mod,
        "get_settings",
        lambda: Settings(invoice_ai_provider="gemini", gemini_api_key="abc"),
    )
    assert isinstance(get_provider(), GeminiProvider)


def test_gemini_429_retry_then_succeeds():
    sleeps = []
    p = GeminiProvider(
        "k", "m", client=FakeClient([_err(429), GOOD]), sleep=sleeps.append
    )
    assert p.extract(b"x", "image/jpeg").vendor_name == "Acme"
    assert sleeps == [2]


@pytest.mark.parametrize(
    ("exc", "msg"),
    [
        (httpx.ConnectError("boom"), "Could not reach Gemini"),
        (httpx.ReadTimeout("slow"), "took too long"),
    ],
)
def test_gemini_transport_errors(exc, msg):
    p = GeminiProvider("k", "m", client=FakeClient([exc]), sleep=lambda s: None)
    with pytest.raises(ExtractionError, match=msg):
        p.extract(b"x", "image/jpeg")


def test_gemini_unexpected_error_is_generic():
    p = GeminiProvider("k", "m", client=FakeClient([RuntimeError("bug")]))
    with pytest.raises(ExtractionError, match="Gemini extraction failed"):
        p.extract(b"x", "image/jpeg")


@pytest.mark.parametrize(
    ("code", "msg"),
    [
        (401, "API key was rejected"),
        (403, "API key was rejected"),
        (404, "model 'm' is not available"),
        (400, "rejected the request .HTTP 400."),
    ],
)
def test_gemini_client_error_messages(code, msg):
    p = GeminiProvider("k", "m", client=FakeClient([_err(code)]))
    with pytest.raises(ExtractionError, match=msg):
        p.extract(b"x", "image/jpeg")


def test_gemini_empty_text_raises_extraction_error():
    p = GeminiProvider("k", "m", client=FakeClient([None]))
    with pytest.raises(ExtractionError):
        p.extract(b"x", "image/jpeg")


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class SlowModels(FakeModels):
    """Each attempt burns its whole timeout, then fails with 503."""

    def __init__(self, clock, per_attempt=30.0):
        super().__init__([])
        self.clock = clock
        self.per_attempt = per_attempt
        self.timeouts = []

    def generate_content(self, **kwargs):
        self.calls += 1
        t = kwargs["config"].http_options.timeout / 1000
        self.timeouts.append(t)
        assert kwargs["config"].http_options.retry_options.attempts == 1
        self.clock.t += min(t, self.per_attempt)
        raise _err(503)


def test_gemini_total_deadline_is_60s():
    clock = Clock()
    client = FakeClient([])
    client.models = SlowModels(clock)
    p = GeminiProvider("k", "m", client=client, sleep=clock.sleep, monotonic=clock.now)
    with pytest.raises(ExtractionError, match="too long"):
        p.extract(b"x", "image/jpeg")
    assert clock.t <= 60
    assert client.models.timeouts == sorted(client.models.timeouts, reverse=True)
    assert client.models.timeouts[0] == 60 and client.models.timeouts[1] == 28


def test_gemini_hard_wall_clock_bound_on_blocked_call():
    release = threading.Event()

    class BlockedModels:
        def generate_content(self, **kwargs):
            release.wait(30)
            return FakeResponse(GOOD)

    client = FakeClient([])
    client.models = BlockedModels()
    p = GeminiProvider("k", "m", client=client, total_timeout_ms=200)
    start = time.monotonic()
    try:
        with pytest.raises(ExtractionError, match="too long"):
            p.extract(b"x", "image/jpeg")
        assert time.monotonic() - start < 2
    finally:
        release.set()


QUOTA_MSG = "Gemini quota or rate limit reached"
BUSY_MSG = "Gemini is busy right now, please retry in a minute"


def _quota_err(message, quota_id="GenerateRequestsPerMinutePerProjectPerModel"):
    return errors.APIError(
        429,
        {
            "error": {
                "message": message,
                "status": "RESOURCE_EXHAUSTED",
                "details": [{"violations": [{"quotaId": quota_id}]}],
            }
        },
    )


def test_gemini_429_exhausted_gets_quota_message():
    sleeps = []
    client = FakeClient([_err(429), _err(429), _err(429)])
    p = GeminiProvider("k", "m", client=client, sleep=sleeps.append)
    with pytest.raises(ExtractionError) as ei:
        p.extract(b"x", "image/jpeg")
    assert str(ei.value) == (
        "Gemini quota or rate limit reached — try again later; "
        "if it keeps happening, check the Gemini API plan"
    )
    assert client.models.calls == 3
    assert sleeps == [2, 4]


def test_gemini_503_exhausted_keeps_busy_message():
    p = GeminiProvider(
        "k", "m", client=FakeClient([_err(503)] * 3), sleep=lambda s: None
    )
    with pytest.raises(ExtractionError, match=BUSY_MSG):
        p.extract(b"x", "image/jpeg")


@pytest.mark.parametrize(
    ("message", "quota_id"),
    [
        ("Quota exceeded, limit 20 per day", "X"),
        ("Quota exceeded", "GenerateRequestsPerDayPerProjectPerModel-FreeTier"),
        ("Quota exceeded for metric: generate_content_free_tier_requests", "X"),
    ],
)
def test_gemini_daily_quota_429_is_not_retried(message, quota_id):
    sleeps = []
    client = FakeClient([_quota_err(message, quota_id), GOOD])
    p = GeminiProvider("k", "m", client=client, sleep=sleeps.append)
    with pytest.raises(ExtractionError, match=QUOTA_MSG):
        p.extract(b"x", "image/jpeg")
    assert client.models.calls == 1
    assert sleeps == []


def test_gemini_per_minute_429_is_retried():
    sleeps = []
    client = FakeClient([_quota_err("Rate limit exceeded"), GOOD])
    p = GeminiProvider("k", "m", client=client, sleep=sleeps.append)
    assert p.extract(b"x", "image/jpeg").vendor_name == "Acme"
    assert sleeps == [2]
