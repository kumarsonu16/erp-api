import itertools
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select

from app.auth.models import User
from app.purchases.models import PurchaseInvoice
from app.vendors.models import Vendor
from tests.purchase_fixtures import URL

_seq = itertools.count(1)


def _mk(db, **kw):
    uid = db.scalar(select(User.id).where(User.email == "padm@x.com"))
    kw.setdefault("status", "draft")
    kw.setdefault("created_by", uid)
    n = next(_seq)
    kw.setdefault(
        "created_at", datetime(2026, 11, 1, tzinfo=UTC) + timedelta(minutes=n)
    )
    inv = PurchaseInvoice(**kw)
    db.add(inv)
    db.commit()
    return inv


def _get(pclient, padmin, **params):
    r = pclient.get(URL, headers=padmin, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _ids(body):
    return {i["id"] for i in body["items"]}


def test_default_status_hides_cancelled(pclient, padmin, db):
    d = _mk(db)
    c = _mk(db, status="confirmed", number="PI/1")
    x = _mk(db, status="cancelled", number="PI/2")
    body = _get(pclient, padmin)
    assert _ids(body) == {str(d.id), str(c.id)}
    assert body["total"] == 2
    assert str(x.id) in _ids(_get(pclient, padmin, status="all"))


def test_status_each_value(pclient, padmin, db):
    d = _mk(db)
    c = _mk(db, status="confirmed", number="PI/1")
    x = _mk(db, status="cancelled", number="PI/2")
    for st, inv in (("draft", d), ("confirmed", c), ("cancelled", x)):
        assert _ids(_get(pclient, padmin, status=st)) == {str(inv.id)}
    assert _get(pclient, padmin, status="all")["total"] == 3
    assert _get(pclient, padmin, status="active")["total"] == 2
    assert (
        pclient.get(URL, headers=padmin, params={"status": "bogus"}).status_code == 422
    )


def test_search_by_pi_number_vendor_invoice_no_vendor_name_gstin(pclient, padmin, db):
    v = Vendor(name="Acme Traders", gstin="07AADCD9156G1ZJ")
    db.add(v)
    db.commit()
    a = _mk(db, status="confirmed", number="PI/26-27/00077")
    b = _mk(db, status="confirmed", number="PI/9", vendor_invoice_no="XYZ-123")
    c = _mk(db, status="confirmed", number="PI/10", vendor_id=v.id)
    assert _ids(_get(pclient, padmin, q="00077")) == {str(a.id)}
    assert _ids(_get(pclient, padmin, q=" xyz-1 ")) == {str(b.id)}
    assert _ids(_get(pclient, padmin, q="acme")) == {str(c.id)}
    assert _ids(_get(pclient, padmin, q="aadcd9156")) == {str(c.id)}
    assert _get(pclient, padmin, q="   ")["total"] == 3
    assert _get(pclient, padmin, q="nomatch")["total"] == 0


def test_search_finds_unconfirmed_draft_by_gstin(pclient, padmin, db):
    ext = _mk(
        db,
        extracted={
            "vendor_name": "Raw Co",
            "vendor_gstin": "29ABCDE1234F1Z5",
            "invoice_number": "RAW-1",
        },
    )
    cor = _mk(
        db,
        extracted={"vendor_name": "Old Name", "vendor_gstin": "27OLDOLD1234F1Z5"},
        corrected={
            "data": {
                "vendor_name": "Fixed Co",
                "vendor_gstin": "33FIXED1234F1Z5",
                "invoice_number": "FIX-9",
            }
        },
    )
    assert _ids(_get(pclient, padmin, q="abcde1234")) == {str(ext.id)}
    assert _ids(_get(pclient, padmin, q="raw-1")) == {str(ext.id)}
    assert _ids(_get(pclient, padmin, q="fixed")) == {str(cor.id)}
    assert _ids(_get(pclient, padmin, q="FIX-9")) == {str(cor.id)}
    # corrected shadows extracted
    assert _get(pclient, padmin, q="oldname")["total"] == 0
    assert _get(pclient, padmin, q="27OLDOLD")["total"] == 0
    row = _get(pclient, padmin, q="fixed")["items"][0]
    assert row["vendor_name"] == "Fixed Co"


def test_date_range_inclusive(pclient, padmin, db):
    a = _mk(db, status="confirmed", number="A", invoice_date=date(2026, 11, 1))
    b = _mk(db, status="confirmed", number="B", invoice_date=date(2026, 11, 5))
    c = _mk(db, status="confirmed", number="C", invoice_date=date(2026, 11, 10))
    got = _ids(_get(pclient, padmin, date_from="2026-11-01", date_to="2026-11-05"))
    assert got == {str(a.id), str(b.id)}
    assert _ids(_get(pclient, padmin, date_from="2026-11-10")) == {str(c.id)}
    assert _ids(_get(pclient, padmin, date_to="2026-11-01")) == {str(a.id)}


def test_date_filter_uses_upload_date_for_undated_drafts(pclient, padmin, db):
    # 20:00 UTC on 10 Nov is 01:30 IST on 11 Nov.
    d = _mk(db, created_at=datetime(2026, 11, 10, 20, 0, tzinfo=UTC))
    assert _ids(
        _get(pclient, padmin, date_from="2026-11-11", date_to="2026-11-11")
    ) == {str(d.id)}
    assert (
        _get(pclient, padmin, date_from="2026-11-10", date_to="2026-11-10")["total"]
        == 0
    )


def test_date_from_after_to_422(pclient, padmin):
    r = pclient.get(
        URL, headers=padmin, params={"date_from": "2026-11-05", "date_to": "2026-11-01"}
    )
    assert r.status_code == 422


def test_paging_total_and_offset(pclient, padmin, db):
    for _ in range(60):
        db.add(
            PurchaseInvoice(
                status="draft",
                created_by=db.scalar(select(User.id).where(User.email == "padm@x.com")),
                created_at=datetime(2026, 11, 1, tzinfo=UTC)
                + timedelta(minutes=next(_seq)),
            )
        )
    db.commit()
    p1 = _get(pclient, padmin)
    assert len(p1["items"]) == 50 and p1["total"] == 60
    p2 = _get(pclient, padmin, limit=50, offset=50)
    assert len(p2["items"]) == 10 and p2["total"] == 60
    assert not (_ids(p1) & _ids(p2))


def test_limit_max_200_422_above(pclient, padmin):
    assert pclient.get(URL, headers=padmin, params={"limit": 200}).status_code == 200
    assert pclient.get(URL, headers=padmin, params={"limit": 201}).status_code == 422
