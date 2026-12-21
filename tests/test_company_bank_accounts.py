"""Company bank accounts: CRUD, one default, UPI IDs, invoices pick one."""

from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from testcontainers.community.postgres import PostgresContainer

from alembic import command
from app.invoices.models import SalesInvoice
from tests.helpers_sales import make_ctx
from tests.test_invoices_issue import (  # noqa: F401
    INV,
    confirmed,
    draft,
    fixed_today,
    issue,
)
from tests.test_quotations import seeded  # noqa: F401
from tests.test_rbac import _hdr, _make

URL = "/api/crm/company/bank-accounts"
API_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def body(**kw):
    b = {
        "account_name": "Acme Pvt Ltd",
        "bank_name": "HDFC Bank",
        "account_number": "5010 0012 345678",
        "ifsc": " hdfc0001234 ",
        "branch": "Pune",
        "account_type": "current",
        "upis": [{"upi_id": "acme@hdfc"}, {"upi_id": "acme.pay@okicici"}],
    }
    return {**b, **kw}


def create(client, ctx, **kw):
    r = client.post(URL, headers=ctx.hdr, json=body(**kw))
    assert r.status_code == 201, r.text
    return r.json()


def test_create_first_is_default_and_normalised(client, ctx):
    a = create(client, ctx)
    assert a["is_default"] and a["is_active"] and not a["in_use"]
    assert a["account_number"] == "50100012345678" and a["ifsc"] == "HDFC0001234"
    assert a["account_type"] == "current" and a["label"] == "HDFC Bank ••5678"
    assert [u["upi_id"] for u in a["upis"]] == ["acme@hdfc", "acme.pay@okicici"]
    assert [u["is_primary"] for u in a["upis"]] == [True, False]  # first prints
    b = create(
        client,
        ctx,
        nickname="SBI savings",
        bank_name="SBI",
        account_number="11112222",
        ifsc="SBIN0000001",
        account_type="savings",
        upis=[{"upi_id": "acme@sbi"}, {"upi_id": "acme2@sbi", "is_primary": True}],
    )
    assert not b["is_default"] and b["label"] == "SBI savings"
    assert [u["is_primary"] for u in b["upis"]] == [False, True]
    rows = client.get(URL, headers=ctx.hdr).json()
    assert [r["id"] for r in rows] == [a["id"], b["id"]]  # default first


def test_make_default_moves_the_badge(client, ctx):
    a = create(client, ctx)
    b = create(client, ctx, account_number="999988887777", upis=[], is_default=True)
    assert b["is_default"]
    assert client.get(f"{URL}/{a['id']}", headers=ctx.hdr).json()["is_default"] is False
    r = client.post(f"{URL}/{a['id']}/make-default", headers=ctx.hdr)
    assert r.status_code == 200 and r.json()["is_default"]
    rows = client.get(URL, headers=ctx.hdr).json()
    assert [r["is_default"] for r in rows] == [True, False]


def test_default_cannot_be_deactivated(client, ctx):
    a = create(client, ctx)
    b = create(client, ctx, account_number="999988887777", upis=[])
    r = client.post(f"{URL}/{a['id']}/deactivate", headers=ctx.hdr)
    assert r.status_code == 409 and "default" in r.json()["detail"]
    r = client.post(f"{URL}/{b['id']}/deactivate", headers=ctx.hdr)
    assert r.status_code == 200 and r.json()["is_active"] is False
    r = client.post(f"{URL}/{b['id']}/make-default", headers=ctx.hdr)
    assert r.status_code == 409
    active = client.get(URL, headers=ctx.hdr, params={"include_inactive": False})
    assert [x["id"] for x in active.json()] == [a["id"]]
    r = client.post(f"{URL}/{b['id']}/activate", headers=ctx.hdr)
    assert r.status_code == 200 and r.json()["is_active"] and not r.json()["is_default"]


def test_update_replaces_upis_and_validates(client, ctx):
    a = create(client, ctx)
    r = client.put(
        f"{URL}/{a['id']}",
        headers=ctx.hdr,
        json=body(account_type="savings", upis=[{"upi_id": "new@ybl"}]),
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["account_type"] == "savings" and [u["upi_id"] for u in d["upis"]] == [
        "new@ybl"
    ]
    # the freed UPI id can go on another account; a used one can't
    create(client, ctx, account_number="999988887777", upis=[{"upi_id": "acme@hdfc"}])
    r = client.post(
        URL,
        headers=ctx.hdr,
        json=body(account_number="555566667777", upis=[{"upi_id": "new@ybl"}]),
    )
    assert r.status_code == 409


@pytest.mark.parametrize(
    "patch",
    [
        {"ifsc": "HDFC001234"},
        {"account_type": "fixed"},
        {"account_number": "12-34"},
        {"bank_name": ""},
        {"upis": [{"upi_id": "no-at-sign"}]},
        {"upis": [{"upi_id": "a@b"}, {"upi_id": "A@b"}]},
        {
            "upis": [
                {"upi_id": "a@b", "is_primary": True},
                {"upi_id": "c@d", "is_primary": True},
            ]
        },
    ],
)
def test_rejects_bad_input(client, ctx, patch):
    assert client.post(URL, headers=ctx.hdr, json=body(**patch)).status_code == 422


def test_duplicate_account_409(client, ctx):
    create(client, ctx)
    r = client.post(URL, headers=ctx.hdr, json=body(upis=[]))
    assert r.status_code == 409


def test_permissions(client, db, ctx):
    a = create(client, ctx)
    _make(db, "se@x.com", ["Sales Executive"])
    h = _hdr(client, "se@x.com")
    assert client.get(URL, headers=h).status_code == 200  # read: any user
    assert client.post(URL, headers=h, json=body()).status_code == 403
    assert client.put(f"{URL}/{a['id']}", headers=h, json=body()).status_code == 403
    assert client.post(f"{URL}/{a['id']}/make-default", headers=h).status_code == 403
    assert client.delete(f"{URL}/{a['id']}", headers=h).status_code == 403
    assert client.get(URL).status_code == 401


def test_delete_unused_only(client, db, ctx):
    a = create(client, ctx)
    b = create(client, ctx, account_number="999988887777", upis=[])
    r = client.delete(f"{URL}/{a['id']}", headers=ctx.hdr)
    assert r.status_code == 409  # default while another active account exists
    assert client.delete(f"{URL}/{b['id']}", headers=ctx.hdr).status_code == 204
    assert client.get(f"{URL}/{b['id']}", headers=ctx.hdr).status_code == 404
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e, bank_account_id=a["id"])
    assert d["bank_account_id"] == a["id"]
    r = client.delete(f"{URL}/{a['id']}", headers=ctx.hdr)
    assert r.status_code == 409 and "Deactivate" in r.json()["detail"]
    assert client.get(f"{URL}/{a['id']}", headers=ctx.hdr).json()["in_use"] is True


def test_invoice_uses_default_or_its_pick(client, db, ctx):
    a = create(client, ctx)
    b = create(
        client,
        ctx,
        nickname="SBI savings",
        bank_name="SBI",
        account_number="11112222",
        ifsc="SBIN0000001",
        account_type="savings",
        upis=[{"upi_id": "acme@sbi"}],
    )
    e = confirmed(client, db, ctx, qty="5")
    d = draft(client, ctx, e)
    assert d["bank_account_id"] is None and d["bank_account_label"] == a["label"]
    # pick B on the draft, then issue: B is frozen on the invoice
    r = client.put(
        f"{INV}/{d['id']}",
        headers=ctx.hdr,
        json={
            "bank_account_id": b["id"],
            "lines": [{"sales_order_line_id": e.line["id"], "qty": "2"}],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["bank_account_label"] == "SBI savings"
    assert issue(client, ctx, d["id"]).status_code == 200
    inv = db.get(SalesInvoice, d["id"])
    db.refresh(inv)
    assert inv.bank_account_id is not None and str(inv.bank_account_id) == b["id"]
    snap = inv.seller_snapshot
    assert snap["bank_name"] == "SBI" and snap["bank_account_type"] == "savings"
    assert snap["upi_id"] == "acme@sbi"
    # a second draft without a pick stores the default it used at issue
    d2 = draft(client, ctx, e, "1")
    assert issue(client, ctx, d2["id"]).status_code == 200
    inv2 = db.get(SalesInvoice, d2["id"])
    db.refresh(inv2)
    assert str(inv2.bank_account_id) == a["id"]
    assert inv2.seller_snapshot["bank_name"] == "HDFC Bank"


def test_invoice_pick_must_be_active(client, db, ctx):
    create(client, ctx)
    b = create(client, ctx, account_number="999988887777", upis=[])
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e, bank_account_id=b["id"])
    client.post(f"{URL}/{b['id']}/deactivate", headers=ctx.hdr)
    r = issue(client, ctx, d["id"])
    assert r.status_code == 422 and "deactivated" in r.text
    assert db.get(SalesInvoice, d["id"]).status == "draft"
    # and a new draft can't pick it
    r = client.put(
        f"{INV}/{d['id']}",
        headers=ctx.hdr,
        json={
            "bank_account_id": b["id"],
            "lines": [{"sales_order_line_id": e.line["id"], "qty": "2"}],
        },
    )
    assert r.status_code == 422


def test_issue_without_any_account(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e)
    assert d["bank_account_label"] is None
    assert issue(client, ctx, d["id"]).status_code == 200
    inv = db.get(SalesInvoice, d["id"])
    db.refresh(inv)
    assert inv.bank_account_id is None and inv.seller_snapshot["bank_name"] is None
    # an account added later is not shown on the already-issued invoice
    create(client, ctx)
    r = client.get(f"{INV}/{d['id']}", headers=ctx.hdr)
    assert r.json()["bank_account_label"] is None


def test_migration_0026_moves_profile_bank_and_back() -> None:
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0025")
        engine = create_engine(url)
        try:
            with engine.begin() as c:
                c.execute(
                    text(
                        "UPDATE company_profile SET bank_name = 'HDFC Bank', "
                        "bank_account_number = '50100012345678', "
                        "bank_ifsc = 'HDFC0001234', upi_id = 'acme@hdfc'"
                    )
                )
            command.upgrade(cfg, "0026")
            with engine.connect() as c:
                acc = c.execute(
                    text(
                        "SELECT id, bank_name, account_number, ifsc, account_type, "
                        "is_default FROM company_bank_accounts"
                    )
                ).one()
                assert acc[1:] == (
                    "HDFC Bank",
                    "50100012345678",
                    "HDFC0001234",
                    "current",
                    True,
                )
                upi = c.execute(
                    text("SELECT upi_id, is_primary FROM company_bank_upis")
                ).one()
                assert tuple(upi) == ("acme@hdfc", True)
            command.downgrade(cfg, "0025")
            with engine.connect() as c:
                row = c.execute(
                    text("SELECT bank_name, bank_ifsc, upi_id FROM company_profile")
                ).one()
                assert tuple(row) == ("HDFC Bank", "HDFC0001234", "acme@hdfc")
            command.upgrade(cfg, "head")
        finally:
            engine.dispose()
