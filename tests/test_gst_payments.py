"""GST payments: migration 0029, record / cancel, journals, labels, backfill,
permissions."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from testcontainers.community.postgres import PostgresContainer

from alembic import command
from app.accounting import posting
from app.accounting.models import JournalEntry, JournalLine
from app.accounting.posting import SOURCE_TYPES
from app.gst import service as gsvc
from app.gst.models import GstPayment
from app.numbering.service import DOC_PREFIXES
from app.rbac.permissions import IN_USE_MODULES
from tests.test_rbac import _hdr, _make, seeded  # noqa: F401

D = Decimal
API_DIR = Path(__file__).resolve().parent.parent
URL = "/api/crm/gst-payments"
TODAY = date(2026, 12, 14)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(gsvc, "today_ist", lambda: TODAY)


@pytest.fixture
def acct(client, db, seeded):  # noqa: F811
    _make(db, "gacc@x.com", ["Accountant"])
    return _hdr(client, "gacc@x.com")


def body(**kw):
    b = {
        "for_month": "2026-11",
        "paid_on": "2026-12-10",
        "mode": "bank_transfer",
        "reference": "CHALLAN 123",
        "cgst": "100.00",
        "sgst": "100.00",
        "igst": "50.50",
        "cess": "0",
    }
    b.update(kw)
    return b


def lines(db, source_id, reversal=False):
    e = db.scalars(
        select(JournalEntry).where(
            JournalEntry.source_id == source_id,
            JournalEntry.reverses_id.is_not(None)
            if reversal
            else JournalEntry.reverses_id.is_(None),
        )
    ).one()
    out = {}
    for ln in db.scalars(select(JournalLine).where(JournalLine.entry_id == e.id)):
        out[ln.account.code] = (ln.debit, ln.credit)
    return e, out


def test_constants():
    assert "gst_payment" in SOURCE_TYPES
    assert DOC_PREFIXES["gst_payment"] == "GSTP"
    assert "gst" in IN_USE_MODULES


def test_create_posts_journal_per_head(client, db, acct):
    r = client.post(URL, headers=acct, json=body())
    assert r.status_code == 201, r.text
    j = r.json()
    assert j["number"] == "GSTP/26-27/00001"
    assert j["for_month"] == "2026-11"
    assert j["paid_on"] == "2026-12-10"
    assert j["mode"] == "bank_transfer"
    assert j["reference"] == "CHALLAN 123"
    assert (j["cgst"], j["sgst"], j["igst"], j["cess"]) == (
        "100.00",
        "100.00",
        "50.50",
        "0.00",
    )
    assert j["total"] == "250.50"
    assert j["status"] == "confirmed"
    assert j["cancel_reason"] is None and j["cancelled_at"] is None
    row = db.get(GstPayment, uuid.UUID(j["id"]))
    assert row.for_month == date(2026, 11, 1)
    e, ls = lines(db, row.id)
    assert e.entry_date == date(2026, 12, 10)
    assert ls == {
        "2100": (D("100.00"), D("0.00")),
        "2101": (D("100.00"), D("0.00")),
        "2102": (D("50.50"), D("0.00")),
        "1010": (D("0.00"), D("250.50")),
    }


def test_single_head_and_cash_account(client, db, acct):
    r = client.post(URL, headers=acct, json=body(cgst="0", sgst="0", mode="cash"))
    assert r.status_code == 201, r.text
    _, ls = lines(db, uuid.UUID(r.json()["id"]))
    assert ls == {"2102": (D("50.50"), D("0.00")), "1000": (D("0.00"), D("50.50"))}
    for mode in ("upi", "cheque"):
        r = client.post(URL, headers=acct, json=body(mode=mode))
        _, ls = lines(db, uuid.UUID(r.json()["id"]))
        assert "1010" in ls and "1000" not in ls


def test_defaults_and_second_number(client, acct):
    r = client.post(
        URL,
        headers=acct,
        json={
            "for_month": "2026-12",
            "paid_on": "2026-12-14",
            "mode": "upi",
            "cgst": "1",
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["sgst"] == "0.00" and r.json()["reference"] is None
    r2 = client.post(URL, headers=acct, json=body())
    assert r2.json()["number"] == "GSTP/26-27/00002"


def test_cancel_reverses_today(client, db, acct):
    j = client.post(URL, headers=acct, json=body()).json()
    r = client.post(f"{URL}/{j['id']}/cancel", headers=acct, json={"reason": "typo"})
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["status"] == "cancelled" and c["cancel_reason"] == "typo"
    assert c["cancelled_at"] is not None
    e, ls = lines(db, uuid.UUID(j["id"]), reversal=True)
    assert e.entry_date == TODAY
    assert ls["1010"] == (D("250.50"), D("0.00"))
    assert ls["2100"] == (D("0.00"), D("100.00"))
    again = client.post(f"{URL}/{j['id']}/cancel", headers=acct, json={"reason": "x"})
    assert again.status_code == 409


def test_cancel_needs_reason_and_exists(client, acct):
    j = client.post(URL, headers=acct, json=body()).json()
    for b in ({}, {"reason": "  "}):
        assert (
            client.post(f"{URL}/{j['id']}/cancel", headers=acct, json=b).status_code
            == 422
        )
    nope = client.post(
        f"{URL}/{uuid.uuid4()}/cancel", headers=acct, json={"reason": "r"}
    )
    assert nope.status_code == 404


@pytest.mark.parametrize(
    "over,field",
    [
        ({"paid_on": "2026-12-15"}, "paid_on"),
        ({"for_month": "2027-01"}, "for_month"),
        ({"for_month": "2025-03", "paid_on": "2025-03-31"}, "for_month"),
        ({"for_month": "2026-12", "paid_on": "2026-11-30"}, "paid_on"),
        ({"for_month": "2025-04", "paid_on": "2025-03-31"}, "paid_on"),
        ({"cgst": "0", "sgst": "0", "igst": "0"}, None),
        ({"cgst": "-1"}, "cgst"),
        ({"cess": "5"}, "cess"),
        ({"mode": "barter"}, "mode"),
        ({"for_month": "2026-13"}, "for_month"),
        ({"for_month": "Nov 2026"}, "for_month"),
    ],
)
def test_validation(client, acct, over, field):
    r = client.post(URL, headers=acct, json=body(**over))
    assert r.status_code == 422, r.text
    if field:
        assert any(field in e["loc"] for e in r.json()["detail"])


def test_cess_message(client, acct):
    r = client.post(URL, headers=acct, json=body(cess="5"))
    assert r.json()["detail"][0]["msg"] == "There is no output cess to pay"


def test_boundaries_ok(client, acct):
    for over in (
        {"for_month": "2026-12", "paid_on": "2026-12-14"},
        {"for_month": "2025-04", "paid_on": "2025-04-01"},
        {"for_month": "2026-12", "paid_on": "2026-12-01"},
    ):
        assert client.post(URL, headers=acct, json=body(**over)).status_code == 201


def test_list_and_get(client, acct):
    a = client.post(URL, headers=acct, json=body(paid_on="2026-12-01")).json()
    b = client.post(URL, headers=acct, json=body(paid_on="2026-12-10")).json()
    client.post(f"{URL}/{b['id']}/cancel", headers=acct, json={"reason": "r"})
    rows = client.get(URL, headers=acct).json()
    assert [x["id"] for x in rows] == [b["id"], a["id"]]
    only = client.get(URL, headers=acct, params={"from": "2026-12-05"}).json()
    assert [x["id"] for x in only] == [b["id"]]
    only = client.get(URL, headers=acct, params={"to": "2026-12-05"}).json()
    assert [x["id"] for x in only] == [a["id"]]
    only = client.get(URL, headers=acct, params={"status": "cancelled"}).json()
    assert [x["id"] for x in only] == [b["id"]]
    assert client.get(URL, headers=acct, params={"status": "bogus"}).status_code == 422
    assert client.get(f"{URL}/{a['id']}", headers=acct).json()["id"] == a["id"]
    assert client.get(f"{URL}/{uuid.uuid4()}", headers=acct).status_code == 404


def test_permissions(client, db, seeded):  # noqa: F811
    _make(db, "gemp@x.com", ["Employee"])
    _make(db, "gadm@x.com", ["Admin"])
    emp = _hdr(client, "gemp@x.com")
    adm = _hdr(client, "gadm@x.com")
    assert client.get(URL, headers=emp).status_code == 403
    assert client.post(URL, headers=emp, json=body()).status_code == 403
    assert client.get(URL).status_code == 401
    j = client.post(URL, headers=adm, json=body()).json()
    assert client.get(f"{URL}/{j['id']}", headers=emp).status_code == 403
    assert (
        client.post(
            f"{URL}/{j['id']}/cancel", headers=emp, json={"reason": "r"}
        ).status_code
        == 403
    )


def test_journals_filter_and_label(client, db, acct):
    j = client.post(URL, headers=acct, json=body()).json()
    client.post(f"{URL}/{j['id']}/cancel", headers=acct, json={"reason": "r"})
    other = client.post(URL, headers=acct, json=body()).json()
    r = client.get(
        "/api/crm/journals", headers=acct, params={"gst_payment_id": j["id"]}
    )
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert len(items) == 2
    assert {i["source_label"] for i in items} == {"GSTP/26-27/00001"}
    ids = {
        i["source_id"]
        for i in client.get(
            "/api/crm/journals", headers=acct, params={"gst_payment_id": other["id"]}
        ).json()["items"]
    }
    assert ids == {other["id"]}


def _raw(db, status="confirmed", **kw):
    p = GstPayment(
        number=f"GSTP/26-27/{uuid.uuid4().int % 99999:05d}",
        for_month=date(2026, 11, 1),
        paid_on=date(2026, 12, 2),
        mode="cash",
        cgst=D("10"),
        sgst=D("10"),
        igst=D("0"),
        cess=D("0"),
        total=D("20"),
        status=status,
        **kw,
    )
    db.add(p)
    db.flush()
    return p


def test_backfill(db, seeded):  # noqa: F811
    from app.auth.service import create_user

    u = create_user(db, "su@x.com", "su", "x" * 12, is_superadmin=True)
    a = _raw(db)
    b = _raw(
        db,
        status="cancelled",
        cancel_reason="oops",
        cancelled_at=datetime(2026, 12, 5, 6, 0, tzinfo=UTC),
    )
    db.commit()
    report = posting.backfill(db, None)
    assert report.posted.get("gst_payment") == 2
    assert report.reversed.get("gst_payment") == 1
    _, ls = lines(db, a.id)
    assert ls["1000"] == (D("0.00"), D("20.00"))
    e, _ = lines(db, b.id, reversal=True)
    assert e.entry_date == date(2026, 12, 5)
    again = posting.backfill(db, None)
    assert again.posted.get("gst_payment", 0) == 0
    assert u is not None


def test_migration_0029_up_down_up():
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0028")
        engine = create_engine(url)

        def one(sql, **p):
            with engine.begin() as c:
                res = c.execute(text(sql), p)
                return res.all() if res.returns_rows else []

        command.upgrade(cfg, "0029")
        assert one("SELECT to_regclass('gst_payments')")[0][0] == "gst_payments"
        ins = (
            "INSERT INTO gst_payments (id, number, for_month, paid_on, mode, cgst, "
            "sgst, igst, cess, total, status) VALUES (:i, :n, :fm, '2026-12-01', "
            "'cash', :c, 0, 0, 0, :t, 'confirmed')"
        )
        from sqlalchemy.exc import IntegrityError

        for kw in (
            {"fm": date(2026, 11, 2), "c": 5, "t": 5},  # not first of month
            {"fm": date(2026, 11, 1), "c": 5, "t": 6},  # total mismatch
            {"fm": date(2026, 11, 1), "c": 0, "t": 0},  # nothing paid
        ):
            with pytest.raises(IntegrityError):
                one(ins, i=uuid.uuid4(), n="X", **kw)
        one(ins, i=uuid.uuid4(), n="GSTP/26-27/00001", fm=date(2026, 11, 1), c=5, t=5)
        with pytest.raises(Exception, match="GST payments exist"):
            command.downgrade(cfg, "0028")
        one("DELETE FROM gst_payments")
        command.downgrade(cfg, "0028")
        assert one("SELECT to_regclass('gst_payments')")[0][0] is None
        command.upgrade(cfg, "0029")


def test_list_by_for_month(client, acct):
    a = client.post(URL, headers=acct, json=body(for_month="2026-10")).json()
    b = client.post(URL, headers=acct, json=body(for_month="2026-11")).json()
    c = client.post(URL, headers=acct, json=body(for_month="2026-12")).json()

    def ids(**p):
        return {x["id"] for x in client.get(URL, headers=acct, params=p).json()}

    assert ids(for_month_from="2026-11") == {b["id"], c["id"]}
    assert ids(for_month_to="2026-11") == {a["id"], b["id"]}
    assert ids(for_month_from="2026-11", for_month_to="2026-11") == {b["id"]}
    assert ids(for_month_from="2026-11", **{"from": "2026-12-11"}) == set()
    r = client.get(URL, headers=acct, params={"for_month_from": "2026-13"})
    assert r.status_code == 422
