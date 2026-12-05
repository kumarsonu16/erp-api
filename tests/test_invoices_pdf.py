"""Tax invoice PDF: copy labels, serials, tax split, bank, banners, rules."""

import io
import os
import re
from decimal import Decimal

import pytest
from pypdf import PdfReader

from app.sales import pdf as pdf_mod
from tests.helpers_sales import make_ctx
from tests.test_invoices_cancel import cancel
from tests.test_invoices_issue import (  # noqa: F401
    INV,
    confirmed,
    draft,
    fixed_today,
    issue,
    serial_units,
    serialized_product,
)
from tests.test_quotations import seeded  # noqa: F401
from tests.test_rbac import _hdr, _make

D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    c = make_ctx(client, db)
    c.prof.gstin = "27AAPFU0939F1ZV"
    c.prof.address_line1 = "12 MG Road"
    c.prof.city = "Pune"
    c.prof.state = "Maharashtra"
    db.commit()
    return c


def _flat(r) -> str:
    assert r.status_code == 200, r.text
    reader = PdfReader(io.BytesIO(r.content))
    return " ".join(" ".join(p.extract_text() for p in reader.pages).split())


def _pdf(client, ctx, iid, **params):
    return client.get(f"{INV}/{iid}/pdf", headers=ctx.hdr, params=params)


def _issued(client, db, ctx, **kw):
    e = confirmed(client, db, ctx, **kw)
    d = draft(client, ctx, e, "2")
    assert issue(client, ctx, d["id"]).status_code == 200
    return d["id"]


def test_issued_pdf_content_and_headers(client, db, ctx):
    ctx.prof.bank_account_name = "Acme Traders"
    ctx.prof.bank_name = "HDFC Bank"
    ctx.prof.bank_account_number = "50100012345678"
    ctx.prof.bank_ifsc = "HDFC0001234"
    ctx.prof.bank_branch = "Pune Main"
    ctx.prof.upi_id = "acme@hdfc"
    db.commit()
    iid = _issued(client, db, ctx)
    from app.invoices.models import SalesInvoice

    inv = db.get(SalesInvoice, iid)
    inv.ship_to = {"line1": "Dock 9 Warehouse", "city": "Pune", "state_code": "27"}
    inv.irn = "a" * 64
    inv.irn_ack_no = "112233"
    inv.eway_bill_number = "331000123456"
    db.commit()
    r = _pdf(client, ctx, iid)
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"] == (
        'attachment; filename="INV-26-27-00001.pdf"'
    )
    t = _flat(r)
    for s in (
        "Tax Invoice",
        "Original for Recipient",
        "INV/26-27/00001",
        "05-12-2026",
        "SO/26-27/",
        "SHIP TO",
        "Dock 9 Warehouse",
        "PLACE OF SUPPLY",
        "Reverse charge: No",
        "HSN",
        "CGST",
        "SGST",
        "Round off",
        "Rupees",
        "HDFC Bank",
        "50100012345678",
        "HDFC0001234",
        "UPI: acme@hdfc",
        "IRN:",
        "331000123456",
        "Authorised Signatory",
    ):
        assert s in t, s
    # the IRN may wrap inside its box (pypdf then adds a space)
    assert "IRN:" + "a" * 64 in t.replace(" ", "")
    assert t.count("Reverse charge") == 1
    for s in ("DRAFT", "CANCELLED"):
        assert s not in t, s
    # never cost or margin: no such word, and not the stored unit cost
    assert re.search(r"\b(cost|margin)\b", t, re.IGNORECASE) is None
    from app.invoices.service import get_lines

    unit_cost = get_lines(db, inv.id)[0].unit_cost
    assert unit_cost == D("500.0000") and f"{unit_cost:f}" not in t


def test_copy_labels(client, db, ctx):
    iid = _issued(client, db, ctx)
    for copy, label in (
        ("duplicate", "Duplicate for Transporter"),
        ("triplicate", "Triplicate for Supplier"),
    ):
        t = _flat(_pdf(client, ctx, iid, copy=copy))
        assert label in t and "Original for Recipient" not in t
    assert _pdf(client, ctx, iid, copy="fourth").status_code == 422


def test_no_bank_block_when_unset(client, db, ctx):
    t = _flat(_pdf(client, ctx, _issued(client, db, ctx)))
    assert "Bank" not in t and "UPI" not in t and "IRN" not in t
    assert "E-way" not in t


def test_serials_listed(client, db, ctx):
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["SN-ONE", "SN-TWO"])
    e = confirmed(client, db, ctx, qty="2", stock=None, p=p)
    d = draft(client, ctx, e, "2", serials=[units["SN-ONE"].id, units["SN-TWO"].id])
    assert issue(client, ctx, d["id"]).status_code == 200
    assert "S/N: SN-ONE, SN-TWO" in _flat(_pdf(client, ctx, d["id"]))


def test_inter_state_shows_igst(client, db, ctx):
    from app.invoices.models import SalesInvoice

    iid = _issued(client, db, ctx)
    db.get(SalesInvoice, iid).place_of_supply = "29"
    db.commit()
    t = _flat(_pdf(client, ctx, iid))
    assert "IGST" in t and "CGST" not in t


def test_draft_and_cancelled_banners(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e, "2")
    r = _pdf(client, ctx, d["id"])
    assert "DRAFT" in _flat(r)
    assert r.headers["content-disposition"] == 'attachment; filename="INV-DRAFT.pdf"'
    assert issue(client, ctx, d["id"]).status_code == 200
    assert cancel(client, ctx, d["id"]).status_code == 200
    t = _flat(_pdf(client, ctx, d["id"]))
    assert "CANCELLED" in t and "INV/26-27/00001" in t


def test_engine_unavailable_is_503(client, db, ctx, monkeypatch):
    iid = _issued(client, db, ctx)

    def boom():
        raise pdf_mod.PdfEngineUnavailable("no pango")

    monkeypatch.setattr(pdf_mod, "_html_cls", boom)
    r = _pdf(client, ctx, iid)
    assert r.status_code == 503
    assert r.json()["detail"] == "PDF engine is not available on this server"


def test_permission_and_404(client, db, ctx):
    iid = _issued(client, db, ctx)
    _make(db, "emp-inv@x.com", ["Employee"])
    h = _hdr(client, "emp-inv@x.com")
    assert client.get(f"{INV}/{iid}/pdf", headers=h).status_code == 403
    assert client.get(f"{INV}/{iid}/pdf").status_code == 401
    missing = "00000000-0000-0000-0000-000000000000"
    assert _pdf(client, ctx, missing).status_code == 404


def _irn_cell(html: str) -> str:
    m = re.search(r'<td class="irn[^"]*"[^>]*>', html)
    assert m, "no IRN cell"
    return m.group(0)


def test_irn_box_and_bank_block_html(client, db, ctx):
    from app.invoices import pdf as pdf_svc
    from app.invoices.models import SalesInvoice

    ctx.prof.bank_name = "HDFC Bank"
    db.commit()
    inv = db.get(SalesInvoice, _issued(client, db, ctx))
    inv.irn = "c" * 64
    db.commit()
    html = pdf_svc.invoice_html(db, inv)
    # alone: one full-width box, label and value together, wrappable
    cell = _irn_cell(html)
    assert "full" in cell and 'colspan="2"' in cell
    assert "<div>IRN:&nbsp;" + "c" * 64 + "</div>" in html
    assert re.search(r"\.irn \{[^}]*overflow-wrap: anywhere", html)
    # bank details don't inherit pre-wrap (no blank lines between rows)
    assert 'class="block bank"' in html
    assert re.search(r"\.bank \{ white-space: normal; \}", html)
    assert html.count("Reverse charge") == 1
    inv.eway_bill_number = "331000123456"
    db.commit()
    html = pdf_svc.invoice_html(db, inv)
    assert "full" not in _irn_cell(html)


def test_draft_pdf_without_date(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e, "2")
    assert d["invoice_date"] is None
    t = _flat(_pdf(client, ctx, d["id"]))
    assert "DRAFT" in t and "Not set" in t


def _sample_profile(db, ctx):
    ctx.prof.bank_account_name = "Acme Traders"
    ctx.prof.bank_name = "HDFC Bank"
    ctx.prof.bank_account_number = "50100012345678"
    ctx.prof.bank_ifsc = "HDFC0001234"
    ctx.prof.bank_branch = "Pune Main"
    ctx.prof.upi_id = "acme@hdfc"
    db.commit()


def test_write_sample(client, db, ctx):
    """Render the reviewer samples when SAMPLE_PDF (issued) and / or
    SAMPLE_DRAFT_PDF name output paths."""
    out, out_draft = os.environ.get("SAMPLE_PDF"), os.environ.get("SAMPLE_DRAFT_PDF")
    if not out and not out_draft:
        pytest.skip("SAMPLE_PDF / SAMPLE_DRAFT_PDF not set")
    from app.invoices.models import SalesInvoice

    _sample_profile(db, ctx)
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["SN-ONE", "SN-TWO", "SN-THREE"])
    e = confirmed(client, db, ctx, qty="3", stock=None, p=p)
    e.c.shipping_address = {
        "line1": "Dock 9 Warehouse",
        "line2": "MIDC Bhosari",
        "city": "Pune",
        "pincode": "411026",
        "state_code": "27",
    }
    db.commit()
    d = draft(client, ctx, e, "2", serials=[units["SN-ONE"].id, units["SN-TWO"].id])
    assert issue(client, ctx, d["id"]).status_code == 200
    inv = db.get(SalesInvoice, d["id"])
    inv.irn = "b" * 64
    inv.irn_ack_no = "112233445566"
    inv.eway_bill_number = "331000123456"
    inv.transporter_name = "VRL Logistics"
    inv.vehicle_number = "MH12AB1234"
    db.commit()
    if out:
        with open(out, "wb") as f:
            f.write(_pdf(client, ctx, d["id"]).content)
    if out_draft:
        d2 = draft(client, ctx, e, "1", serials=[units["SN-THREE"].id])
        with open(out_draft, "wb") as f:
            f.write(_pdf(client, ctx, d2["id"]).content)
