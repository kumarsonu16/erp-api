"""Quotation / sales order PDFs: headers, extractable text, copy rules."""

import io
from decimal import Decimal

import pytest
from pypdf import PdfReader

from app.files.models import StoredFile
from app.sales.pdf import format_inr
from tests.helpers_sales import SO, make_ctx
from tests.test_quotations import URL as QT
from tests.test_quotations import (  # noqa: F401
    _body,
    _customer,
    _hsn,
    _ln,
    _product,
    seeded,
)
from tests.test_rbac import _hdr, _make

D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    c = make_ctx(client, db)
    c.prof.gstin = "27AAPFU0939F1ZV"
    c.prof.trade_name = "Acme Traders"
    c.prof.address_line1 = "12 MG Road"
    c.prof.city = "Pune"
    c.prof.pin = "411001"
    c.prof.state = "Maharashtra"
    c.prof.quotation_terms = "Payment within 15 days"
    db.commit()
    return c


def _text(resp) -> str:
    assert resp.status_code == 200, resp.text
    reader = PdfReader(io.BytesIO(resp.content))
    return "\n".join(p.extract_text() for p in reader.pages)


def _flat(resp) -> str:
    return " ".join(_text(resp).split())


def _quote(client, ctx, c, lines, **kw):
    r = client.post(QT, headers=ctx.hdr, json=_body(c, lines, **kw))
    assert r.status_code == 201, r.text
    return r.json()


def _setup(client, db, ctx, **kw):
    c = _customer(db)
    p = _product(db, price="100000", rate="20")
    return _quote(client, ctx, c, [_ln(p, qty="1", price="100000")], **kw)


def test_indian_grouping_format():
    assert format_inr(D("120000.5")) == "1,20,000.50"
    assert format_inr(D("0")) == "0.00"
    assert format_inr(D("999.999")) == "1,000.00"
    assert format_inr(D("12345678.9")) == "1,23,45,678.90"
    assert format_inr(D("-0.49")) == "-0.49"
    assert format_inr(D("-100000")) == "-1,00,000.00"


def test_quote_pdf_headers_and_text(client, db, ctx):
    q = _setup(client, db, ctx, quote_date="2026-12-05", notes="Note <b>x</b>")
    r = client.get(f"{QT}/{q['id']}/pdf", headers=ctx.hdr)
    assert r.headers["content-type"] == "application/pdf"
    assert (
        r.headers["content-disposition"] == 'attachment; filename="QT-26-27-00001.pdf"'
    )
    t = _flat(r)
    assert r.content[:4] == b"%PDF"
    for s in (
        "QT/26-27/00001",
        "05-12-2026",
        "Acme Pvt Ltd",
        "27AAPFU0939F1ZV",
        "Beta Traders",
        "27 \u2013 Maharashtra",
        "1,20,000.00",
        "Rupees One Lakh Twenty Thousand Only",
        "This is a quotation, not a tax invoice.",
        "Payment within 15 days",
        "CGST",
        "SGST",
        "Note <b>x</b>",
    ):
        assert s in t, s
    assert "Prices exclusive of GST" not in t


def test_quote_pdf_no_gst_copy_and_no_tax_columns(client, db, ctx):
    q = _setup(client, db, ctx, include_gst=False)
    t = _flat(client.get(f"{QT}/{q['id']}/pdf", headers=ctx.hdr))
    assert "Prices exclusive of GST. GST extra as applicable." in t
    assert "1,00,000.00" in t
    assert "1,20,000.00" not in t
    for s in ("CGST", "SGST", "IGST", "HSN", "GST %"):
        assert s not in t, s


def test_igst_summary_by_rate(client, db, ctx):
    c = _customer(db, name="Far Away", pos="29")
    p1 = _product(db, name="A", price="1000", rate="18")
    p2 = _product(db, name="B", price="1000", rate="5")
    q = _quote(client, ctx, c, [_ln(p1, qty="1"), _ln(p2, qty="1")])
    t = _flat(client.get(f"{QT}/{q['id']}/pdf", headers=ctx.hdr))
    assert "IGST" in t and "CGST" not in t
    assert "29 \u2013 Karnataka" in t
    assert "180.00" in t and "50.00" in t


def test_pdf_never_contains_cost_or_bank(client, db, ctx):
    c = _customer(db)
    p = _product(db, price="1000", rate="18")
    p.avg_cost = D("777.77")
    db.commit()
    q = _quote(client, ctx, c, [_ln(p, qty="1")])
    t = _flat(client.get(f"{QT}/{q['id']}/pdf", headers=ctx.hdr)).lower()
    for s in ("777.77", "margin", "cost", "bank", "ifsc", "account no"):
        assert s not in t, s


def test_pdf_logo_missing_storage_still_renders(client, db, ctx):
    u = _make(db, "up@x.com", ["Admin"])
    f = StoredFile(
        key="missing/logo.png",
        original_name="logo.png",
        content_type="image/png",
        size_bytes=1,
        sha256="0" * 64,
        purpose="document",
        uploaded_by_id=u.id,
    )
    db.add(f)
    db.commit()
    ctx.prof.logo_file_id = f.id
    db.commit()
    q = _setup(client, db, ctx)
    assert "QT/26-27/00001" in _flat(client.get(f"{QT}/{q['id']}/pdf", headers=ctx.hdr))


def test_order_pdf_title_and_po(client, db, ctx):
    c = _customer(db)
    p = _product(db, price="1000", rate="18")
    r = client.post(
        SO,
        headers=ctx.hdr,
        json=_body(c, [_ln(p, qty="1")], customer_po_number="PO-77"),
    )
    assert r.status_code == 201, r.text
    o = r.json()
    resp = client.get(f"{SO}/{o['id']}/pdf", headers=ctx.hdr)
    assert resp.headers["content-disposition"] == (
        'attachment; filename="SO-26-27-00001.pdf"'
    )
    t = _flat(resp)
    assert "Sales Order" in t and "SO/26-27/00001" in t
    assert "PO-77" in t and "1,180.00" in t
    assert "not a tax invoice" not in t


def test_pdf_not_found(client, db, ctx):
    u = "00000000-0000-0000-0000-000000000009"
    assert client.get(f"{QT}/{u}/pdf", headers=ctx.hdr).status_code == 404
    assert client.get(f"{SO}/{u}/pdf", headers=ctx.hdr).status_code == 404


def test_pdf_permissions(client, db, ctx):
    q = _setup(client, db, ctx)
    o = client.post(
        SO,
        headers=ctx.hdr,
        json=_body(_customer(db, name="Z"), [_ln(_product(db, name="Q"))]),
    ).json()
    _make(db, "emp2@x.com", ["Employee"])
    h = _hdr(client, "emp2@x.com")
    assert client.get(f"{QT}/{q['id']}/pdf", headers=h).status_code == 403
    assert client.get(f"{SO}/{o['id']}/pdf", headers=h).status_code == 403
    assert client.get(f"{QT}/{q['id']}/pdf").status_code == 401
