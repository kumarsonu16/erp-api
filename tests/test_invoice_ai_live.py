import os
from decimal import Decimal
from pathlib import Path

import pytest

from app.config import get_settings
from app.invoice_ai.gemini import GeminiProvider
from app.invoice_ai.schema import to_invoice_data

_s = get_settings()
SAMPLE = Path(__file__).resolve().parent.parent / "bills-sample" / "sample1.jpeg"


@pytest.mark.skipif(
    not (_s.gemini_api_key and os.environ.get("RUN_LIVE_GEMINI") == "1"),
    reason="live Gemini test (paid API): set GEMINI_API_KEY and RUN_LIVE_GEMINI=1",
)
def test_live_sample1():
    p = GeminiProvider(_s.gemini_api_key, _s.gemini_model)
    out = p.extract(SAMPLE.read_bytes(), "image/jpeg")
    assert out.vendor_gstin == "07AADCD9156G1ZJ"
    assert out.invoice_number == "DCPL/09858/26-27"
    assert [ln.part_code for ln in out.lines] == ["CF-9010052-WW"]
    assert to_invoice_data(out).grand_total == Decimal("15104.00")
