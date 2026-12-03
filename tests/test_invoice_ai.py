import json
from datetime import date
from decimal import Decimal

import pytest
from google.genai import errors

from app.config import Settings
from app.invoice_ai import provider as provider_mod
from app.invoice_ai.gemini import GeminiProvider
from app.invoice_ai.provider import ExtractionError, NoneProvider, get_provider
from app.invoice_ai.schema import ExtractedInvoice, ExtractedLine, to_invoice_data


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
