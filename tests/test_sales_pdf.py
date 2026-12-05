"""Quotation / sales order PDFs: headers, extractable text, copy rules."""

import io
import struct
import zlib
from decimal import Decimal

import pytest
from pypdf import PdfReader

from app.files.models import StoredFile
from app.files.storage import LocalStorage
from app.sales import pdf as pdf_mod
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
    p3 = _product(db, name="C", price="500", rate="18")
    q = _quote(client, ctx, c, [_ln(p1, qty="1"), _ln(p2, qty="1"), _ln(p3, qty="1")])
    t = _flat(client.get(f"{QT}/{q['id']}/pdf", headers=ctx.hdr))
    assert "IGST" in t and "CGST" not in t
    assert "29 \u2013 Karnataka" in t
    # one row per rate: the two 18% lines (2,000.00 taxable) collapse
    assert "18% 2,000.00 360.00" in t
    assert t.count("18% 2,000.00") == 1
    assert "5% 1,000.00 50.00" in t


def test_intra_summary_rows_show_cgst_sgst(client, db, ctx):
    c = _customer(db)
    p1 = _product(db, name="A", price="1000", rate="18")
    q = _quote(client, ctx, c, [_ln(p1, qty="1")])
    t = _flat(client.get(f"{QT}/{q['id']}/pdf", headers=ctx.hdr))
    assert "18% 1,000.00 90.00 90.00" in t


def test_addresses_and_ship_to(client, db, ctx):
    c = _customer(
        db,
        billing={
            "line1": "5 Park Street",
            "line2": "Block B",
            "city": "Mumbai",
            "state_code": "27",
            "pincode": "400001",
        },
    )
    c.shipping_address = {
        "line1": "Plot 9 Warehouse Lane",
        "city": "Bengaluru",
        "state_code": "29",
        "pincode": "560001",
    }
    db.commit()
    p = _product(db)
    q = _quote(client, ctx, c, [_ln(p, qty="1")])
    t = _flat(client.get(f"{QT}/{q['id']}/pdf", headers=ctx.hdr))
    for s in (
        "5 Park Street",
        "Block B",
        "Mumbai 400001",
        "Maharashtra",
        "SHIP TO",
        "Plot 9 Warehouse Lane",
        "Bengaluru 560001",
        "Karnataka",
    ):
        assert s in t, s


def test_no_gst_pdf_still_shows_place_of_supply(client, db, ctx):
    q = _setup(client, db, ctx, include_gst=False)
    t = _flat(client.get(f"{QT}/{q['id']}/pdf", headers=ctx.hdr))
    assert "PLACE OF SUPPLY 27 \u2013 Maharashtra" in t


def test_pdf_never_contains_cost_or_bank(client, db, ctx):
    c = _customer(db)
    p = _product(db, price="1000", rate="18")
    p.avg_cost = D("777.77")
    db.commit()
    q = _quote(client, ctx, c, [_ln(p, qty="1")])
    t = _flat(client.get(f"{QT}/{q['id']}/pdf", headers=ctx.hdr)).lower()
    for s in (
        "777.77",
        "avg cost",
        "unit cost",
        "margin",
        "bank name",
        "ifsc",
        "account no",
        "a/c no",
        "swift",
    ):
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


def _png() -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    raw = b"".join(b"\x00" + b"\xff\x00\x00" * 8 for _ in range(8))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def test_pdf_logo_success_embeds_image(client, db, ctx, tmp_path, monkeypatch):
    store = LocalStorage(tmp_path)
    store.put("logo/logo.png", _png(), "image/png")
    monkeypatch.setattr(pdf_mod, "get_storage", lambda: store)
    u = _make(db, "up2@x.com", ["Admin"])
    f = StoredFile(
        key="logo/logo.png",
        original_name="logo.png",
        content_type="image/png",
        size_bytes=1,
        sha256="1" * 64,
        purpose="document",
        uploaded_by_id=u.id,
    )
    db.add(f)
    db.commit()
    ctx.prof.logo_file_id = f.id
    db.commit()
    q = _setup(client, db, ctx)
    r = client.get(f"{QT}/{q['id']}/pdf", headers=ctx.hdr)
    assert r.status_code == 200
    images = PdfReader(io.BytesIO(r.content)).pages[0].images
    assert len(images) == 1


def test_pdf_engine_unavailable_is_503(client, db, ctx, monkeypatch):
    q = _setup(client, db, ctx)

    def boom():
        raise pdf_mod.PdfEngineUnavailable("no pango")

    monkeypatch.setattr(pdf_mod, "_html_cls", boom)
    r = client.get(f"{QT}/{q['id']}/pdf", headers=ctx.hdr)
    assert r.status_code == 503
    assert r.json()["detail"] == "PDF engine is not available on this server"


def test_pdf_engine_loads_here():
    """Fail loudly (never skip) when pango/WeasyPrint can't load."""
    assert pdf_mod._html_cls() is not None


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


def _quote_text(client, ctx, qid):
    return _flat(client.get(f"{QT}/{qid}/pdf", headers=ctx.hdr))


def test_quote_pdf_status_banners(client, db, ctx):
    from tests.test_quotations import _expire

    c = _customer(db)
    p = _product(db, price="100000", rate="20")

    def new():
        return _quote(client, ctx, c, [_ln(p, qty="1", price="100000")])

    q = new()
    assert "DRAFT" in _quote_text(client, ctx, q["id"])
    assert client.post(f"{QT}/{q['id']}/send", headers=ctx.hdr).status_code == 200
    t = _quote_text(client, ctx, q["id"])
    for s in ("DRAFT", "CANCELLED", "REJECTED", "EXPIRED"):
        assert s not in t, s
    _expire(db, q["id"])
    assert "EXPIRED" in _quote_text(client, ctx, q["id"])
    r = client.post(f"{QT}/{q['id']}/reject", headers=ctx.hdr)
    assert r.status_code == 200, r.text
    assert "REJECTED" in _quote_text(client, ctx, q["id"])
    q2 = new()
    assert client.post(f"{QT}/{q2['id']}/cancel", headers=ctx.hdr).status_code == 200
    assert "CANCELLED" in _quote_text(client, ctx, q2["id"])
    q3 = new()
    for a in ("send", "accept"):
        assert client.post(f"{QT}/{q3['id']}/{a}", headers=ctx.hdr).status_code == 200
    t = _quote_text(client, ctx, q3["id"])
    for s in ("DRAFT", "CANCELLED", "REJECTED", "EXPIRED"):
        assert s not in t, s


def test_order_pdf_status_banners(client, db, ctx):
    c = _customer(db)
    p = _product(db, price="1000", rate="18")
    o = client.post(SO, headers=ctx.hdr, json=_body(c, [_ln(p, qty="1")])).json()

    def text():
        return _flat(client.get(f"{SO}/{o['id']}/pdf", headers=ctx.hdr))

    assert "DRAFT" in text()
    assert client.post(f"{SO}/{o['id']}/confirm", headers=ctx.hdr).status_code == 200
    t = text()
    assert "DRAFT" not in t and "CANCELLED" not in t
    r = client.post(f"{SO}/{o['id']}/cancel", headers=ctx.hdr, json={"reason": "x"})
    assert r.status_code == 200, r.text
    assert "CANCELLED" in text()


def test_quote_pdf_cleared_terms_stay_empty(client, db, ctx):
    q = _setup(client, db, ctx, terms=None)
    t = _quote_text(client, ctx, q["id"])
    assert "Payment within 15 days" not in t
    assert "Terms and conditions" not in t
