"""Credit and debit note PDFs: content, headers, draft refusal, watermark,
permissions."""

import io
import uuid
from datetime import date
from decimal import Decimal as D

from pypdf import PdfReader

from app.invoice_ai.schema import ExtractedLine
from app.sales.pdf import fmt_date
from app.vendors.models import Vendor
from tests.purchase_fixtures import URL, sample1, upload
from tests.test_credit_notes import (  # noqa: F401
    CN,
    cancel,
    confirm,
    confirmed_note,
    ctx,
    fixed_today,
    ln,
    note,
    sold,
)
from tests.test_debit_notes import (
    DN,
    ONE,
    bill_lines,
    make_bill,
    vendor_of,
)
from tests.test_debit_notes import cancel as dn_cancel
from tests.test_debit_notes import confirmed_note as dn_confirmed
from tests.test_debit_notes import ln as dn_ln
from tests.test_debit_notes import note as dn_note
from tests.test_payments_hooks import cust
from tests.test_quotations import seeded  # noqa: F401
from tests.test_rbac import _hdr, _make


def _flat(r) -> str:
    assert r.status_code == 200, r.text
    reader = PdfReader(io.BytesIO(r.content))
    return " ".join(" ".join(p.extract_text() for p in reader.pages).split())


def test_credit_note_pdf(client, db, ctx):  # noqa: F811
    ctx.prof.gstin = "27AAPFU0939F1ZV"
    db.commit()
    s = sold(client, db, ctx, "2")
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")], reason="damaged")
    r = client.get(f"{CN}/{n['id']}/pdf", headers=ctx.hdr)
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"] == (
        'attachment; filename="Credit-Note-CN-26-27-00001.pdf"'
    )
    t = _flat(r)
    for x in (
        "Credit Note",
        "CN/26-27/00001",
        f"Against invoice {s.inv['number']} dated",
        "Damaged in transit",
        "27AAPFU0939F1ZV",
        "CGST",
        "SGST",
        "Authorised Signatory",
        "One Thousand",
    ):
        assert x in t, x
    assert s.line["hsn_code"] in t
    assert "CANCELLED" not in t


def test_credit_note_draft_refused_and_cancelled_watermark(client, db, ctx):  # noqa: F811
    s = sold(client, db, ctx, "2")
    d = note(client, ctx, s.inv, [ln(s.line, "1")])
    r = client.get(f"{CN}/{d['id']}/pdf", headers=ctx.hdr)
    assert r.status_code == 409 and r.json()["detail"] == (
        "Confirm the credit note first"
    )
    assert confirm(client, ctx, d["id"]).status_code == 200
    assert cancel(client, ctx, d["id"]).status_code == 200
    assert "CANCELLED" in _flat(client.get(f"{CN}/{d['id']}/pdf", headers=ctx.hdr))
    assert client.get(f"{CN}/{uuid.uuid4()}/pdf", headers=ctx.hdr).status_code == 404


def test_credit_note_pdf_needs_view(client, db, ctx):  # noqa: F811
    s = sold(client, db, ctx, "2")
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    _make(db, "nobody@example.com", ["Employee"])
    hdr = _hdr(client, "nobody@example.com")
    assert client.get(f"{CN}/{n['id']}/pdf", headers=hdr).status_code == 403


def test_debit_note_pdf(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, ONE, number="VB-77")
    (line,) = bill_lines(db, b)
    n = dn_confirmed(pclient, padmin, b, [dn_ln(line, "1")], reason="damaged")
    r = pclient.get(f"{DN}/{n['id']}/pdf", headers=padmin)
    assert r.headers["content-disposition"] == (
        'attachment; filename="Debit-Note-DN-26-27-00001.pdf"'
    )
    t = _flat(r)
    for x in (
        "Debit Note",
        "DN/26-27/00001",
        f"Against bill VB-77 (our ref {b['number']}) dated",
        "Damaged / defective",
        "Digit Computers Pvt Ltd",
        "94013900",
        "CGST",
        "SGST",
        "1,180.00",
    ):
        assert x in t, x
    assert "CANCELLED" not in t


def test_debit_note_draft_refused_and_cancelled_watermark(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, ONE)
    (line,) = bill_lines(db, b)
    d = dn_note(pclient, padmin, b, [dn_ln(line, "1")])
    r = pclient.get(f"{DN}/{d['id']}/pdf", headers=padmin)
    assert r.status_code == 409 and r.json()["detail"] == (
        "Confirm the debit note first"
    )
    assert pclient.post(f"{DN}/{d['id']}/confirm", headers=padmin).status_code == 200
    assert dn_cancel(pclient, padmin, d["id"]).status_code == 200
    assert "CANCELLED" in _flat(pclient.get(f"{DN}/{d['id']}/pdf", headers=padmin))


# --- IGST, cess, escaping, dates, GSTINs, words, permissions ------------------------


def igst_bill(pclient, padmin, fake, lines, number="IG-1"):
    """A confirmed inter-state bill. `lines`: (part_code, qty, taxable, gst %,
    cess)."""
    ext, tt, tax, cess_t = [], D(0), D(0), D(0)
    for part, qty, taxable, pct, cess in lines:
        t, g = D(taxable), (D(taxable) * D(pct) / 100).quantize(D("0.01"))
        ext.append(
            ExtractedLine(
                description=f"Item {part}",
                part_code=part,
                hsn="94013900",
                quantity=str(qty),
                unit="Nos",
                rate=str((t / D(qty)).quantize(D("0.0001"))),
                taxable_value=str(t),
                igst_pct=str(pct),
                igst_amount=str(g),
                cess=str(cess) if cess else None,
                total=str(t + g + D(cess)),
            )
        )
        tt, tax, cess_t = tt + t, tax + g, cess_t + D(cess)
    grand = tt + tax + cess_t
    fake.result = sample1().model_copy(
        update={
            "invoice_number": number,
            "place_of_supply": "27-Maharashtra",
            "total_taxable": str(tt),
            "total_cgst": None,
            "total_sgst": None,
            "total_igst": str(tax),
            "total_cess": str(cess_t) if cess_t else None,
            "round_off": None,
            "grand_total": str(grand),
            "lines": ext,
        }
    )
    b = upload(pclient, padmin).json()
    r = pclient.post(f"{URL}/{b['id']}/confirm", headers=padmin)
    assert r.status_code == 200, r.text
    return r.json()


def test_debit_note_pdf_igst_bill_with_zero_rate_line(pclient, padmin, db, fake):
    b = igst_bill(pclient, padmin, fake, [("ZR-1", 2, "1000.00", 0, 0)])
    (line,) = bill_lines(db, b)
    n = dn_confirmed(pclient, padmin, b, [dn_ln(line, "1")])
    assert D(n["igst"]) == 0 and D(n["cgst"]) == 0
    t = _flat(pclient.get(f"{DN}/{n['id']}/pdf", headers=padmin))
    assert "IGST" in t and "CGST" not in t and "SGST" not in t


def test_debit_note_pdf_igst_cess_dates_gstins_words(pclient, padmin, db, fake):
    b = igst_bill(
        pclient,
        padmin,
        fake,
        [("IG-A", 2, "2000.00", 18, "40.00"), ("IG-B", 1, "500.00", 0, 0)],
    )
    la, lb = bill_lines(db, b)
    from app.company.service import get_profile

    get_profile(db).gstin = "27AAPFU0939F1ZV"
    db.commit()
    n = dn_confirmed(pclient, padmin, b, [dn_ln(la, "2"), dn_ln(lb, "1")])
    assert D(n["cess"]) == D("40.00") and D(n["igst"]) == D("360.00")
    t = _flat(pclient.get(f"{DN}/{n['id']}/pdf", headers=padmin))
    assert "IGST" in t and "CGST" not in t and "Cess" in t
    assert "07AADCD9156G1ZJ" in t and "27AAPFU0939F1ZV" in t
    assert fmt_date(date(2026, 11, 2)) in t
    assert "Rupees" in t and "Only" in t  # amount in words
    assert "2,900.00" in t


def test_debit_note_pdf_escapes_party_name(pclient, padmin, db, fake):
    b = make_bill(pclient, padmin, fake, ONE)
    (line,) = bill_lines(db, b)
    db.get(Vendor, vendor_of(db, b)).name = "Acme <b>&</b> Traders"
    db.commit()
    n = dn_confirmed(pclient, padmin, b, [dn_ln(line, "1")])
    t = _flat(pclient.get(f"{DN}/{n['id']}/pdf", headers=padmin))
    assert "Acme <b>&</b> Traders" in t


def test_debit_note_pdf_404_and_403(pclient, padmin, db, fake):
    assert pclient.get(f"{DN}/{uuid.uuid4()}/pdf", headers=padmin).status_code == 404
    b = make_bill(pclient, padmin, fake, ONE)
    (line,) = bill_lines(db, b)
    n = dn_confirmed(pclient, padmin, b, [dn_ln(line, "1")])
    _make(db, "nobody2@example.com", ["Employee"])
    hdr = _hdr(pclient, "nobody2@example.com")
    assert pclient.get(f"{DN}/{n['id']}/pdf", headers=hdr).status_code == 403


def test_credit_note_pdf_igst_escaping_date_gstins(client, db, ctx):  # noqa: F811
    ctx.prof.gstin = "27AAPFU0939F1ZV"
    c = cust(db)
    c.place_of_supply = "29"  # inter-state
    c.company_name = "Zed <b>&</b> Sons"
    c.gstin = "29AABCZ1234F1Z5"
    db.commit()
    s = sold(client, db, ctx, "2", c=c)
    n = confirmed_note(client, ctx, s.inv, [ln(s.line, "1")])
    assert D(n["igst"]) > 0
    t = _flat(client.get(f"{CN}/{n['id']}/pdf", headers=ctx.hdr))
    assert "IGST" in t and "CGST" not in t
    assert "Zed <b>&</b> Sons" in t
    assert "27AAPFU0939F1ZV" in t and "29AABCZ1234F1Z5" in t
    assert f"Against invoice {s.inv['number']} dated" in t
    assert fmt_date(date.fromisoformat(s.inv["invoice_date"])) in t
