"""Shared fixtures for purchase invoice tests (drafts and confirm).

Registered as a pytest plugin in tests/conftest.py, so test modules use the
fixtures (fake, pstorage, pclient, padmin) without importing them.
"""

from pathlib import Path

import pytest

from app.files.storage import LocalStorage, get_storage
from app.invoice_ai.provider import get_provider
from app.invoice_ai.schema import ExtractedInvoice, ExtractedLine
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

FIX = Path(__file__).parent / "fixtures"
URL = "/api/crm/purchase-invoices"
JPEG = (FIX / "sample.jpg").read_bytes()


def sample1() -> ExtractedInvoice:
    """Shaped like bills-sample/sample1.jpeg (Digit Computers)."""
    return ExtractedInvoice(
        vendor_name="Digit Computers Pvt Ltd",
        vendor_gstin="07AADCD9156G1ZJ",
        vendor_state="Delhi",
        vendor_state_code="07",
        invoice_number="DCPL/09858/26-27",
        invoice_date="2026-11-02",
        place_of_supply="07-Delhi",
        total_taxable="12,800.00",
        total_cgst="1,152.00",
        total_sgst="1,152.00",
        grand_total="15,104.00",
        lines=[
            ExtractedLine(
                description="CORSAIR TC100 RELAXED FAB BLK/GREY CHAIR",
                part_code="CF-9010052-WW",
                hsn="94013900",
                quantity="1",
                unit="Nos",
                rate="12,800.00",
                taxable_value="12,800.00",
                cgst_pct="9",
                cgst_amount="1,152.00",
                sgst_pct="9",
                sgst_amount="1,152.00",
                total="15,104.00",
            )
        ],
    )


class FakeProvider:
    def __init__(
        self,
        result: ExtractedInvoice | None = None,
        error: Exception | None = None,
    ) -> None:
        self.result = result if result is not None else sample1()
        self.error = error
        self.calls: list[str] = []

    def extract(self, data: bytes, content_type: str) -> ExtractedInvoice:
        self.calls.append(content_type)
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture
def fake():
    return FakeProvider()


@pytest.fixture
def pstorage(tmp_path):
    return LocalStorage(tmp_path / "uploads")


@pytest.fixture
def pclient(client, fake, pstorage):
    client.app.dependency_overrides[get_provider] = lambda: fake
    client.app.dependency_overrides[get_storage] = lambda: pstorage
    return client


@pytest.fixture
def padmin(pclient, db, seeded):  # noqa: F811
    _make(db, "padm@x.com", ["Admin"])
    return _hdr(pclient, "padm@x.com")


def upload(client, hdr, data: bytes = JPEG, name: str = "bill.jpg"):
    return client.post(URL, headers=hdr, files={"file": (name, data, "image/jpeg")})
