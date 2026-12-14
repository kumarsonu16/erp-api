"""Credit and debit note PDFs: content, headers, draft refusal, watermark,
permissions."""

import io
import uuid

from pypdf import PdfReader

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
)
from tests.test_debit_notes import cancel as dn_cancel
from tests.test_debit_notes import confirmed_note as dn_confirmed
from tests.test_debit_notes import ln as dn_ln
from tests.test_debit_notes import note as dn_note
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
