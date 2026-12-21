"""Final review fixes: same-day ordering, payment figures hidden without
payments.view, Purchase Manager grants, CRM additions, refund / PDF minors."""

import io
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.config import Config
from pypdf import PdfReader
from sqlalchemy import create_engine, func, select, text
from testcontainers.community.postgres import PostgresContainer

from alembic import command
from app.auth.models import User
from app.invoices import service as isvc
from app.payments import allocations as alloc
from app.payments import hooks
from app.payments import service as psvc
from app.payments.allocations import PaymentError
from app.payments.models import CustomerPayment, PaymentAllocationMove
from app.payments.schemas import ReceiptIn
from app.rbac.seed import DEFAULT_ROLES
from app.sales.models import SalesOrder
from tests.helpers_sales import make_ctx
from tests.test_payments_credit_refund import (
    RFND,
    apply_inv,
    apply_order,
    cancel,
    cancel_refund,
    realloc,
    refund,
)
from tests.test_payments_hooks import (
    CREDIT,
    INV,
    PAY,
    SO,
    TODAY,
    I,
    O,
    assert_invariant,
    cancel_inv,
    cust,
    get_inv,
    get_order,
    issue_ok,
    opened,
    pay,
    rows,
)
from tests.test_quotations import seeded  # noqa: F401
from tests.test_rbac import _hdr, _make
from tests.test_sales_orders import _act, _role_with

D = Decimal
API_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(isvc, "today_ist", lambda: TODAY)
    monkeypatch.setattr(psvc, "today_ist", lambda: TODAY)


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def user_with(client, db, email, *codes):
    """A user holding exactly `codes` (custom role); returns auth headers."""
    name = f"role {uuid.uuid4().hex[:8]}"
    _role_with(db, name, *codes)
    _make(db, email, [name])
    return _hdr(client, email)


def pdf_text(r) -> str:
    assert r.status_code == 200, r.text
    reader = PdfReader(io.BytesIO(r.content))
    return " ".join(" ".join(p.extract_text() for p in reader.pages).split())


def older_first(db, a, b):
    """Of two same-day payments, make the one with the larger id the older
    (created an hour earlier), so ordering by id would pick the wrong one.
    Returns (older, newer) payment dicts."""
    older, newer = sorted([a, b], key=lambda p: uuid.UUID(p["id"]), reverse=True)
    db.expire_all()
    base = db.get(CustomerPayment, uuid.UUID(older["id"])).created_at
    db.get(CustomerPayment, uuid.UUID(newer["id"])).created_at = base + timedelta(
        hours=1
    )
    db.commit()
    return older, newer


# --- 1. same-day ordering -------------------------------------------------------


def test_same_day_advance_older_created_used_first(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)  # 5,000
    a = pay(client, ctx, c, "2000", [("order", e.o["id"], "2000")])
    b = pay(client, ctx, c, "2000", [("order", e.o["id"], "2000")])
    older, newer = older_first(db, a, b)
    o = get_order(client, ctx, e.o["id"])
    assert [x["id"] for x in o["payments"]] == [older["id"], newer["id"]]
    inv = issue_ok(client, ctx, e, "2")  # 2,000
    assert rows(db, older["id"]) == {I(inv): D("2000.00")}
    assert rows(db, newer["id"]) == {O(e): D("2000.00")}
    assert [x["id"] for x in get_inv(client, ctx, inv["id"])["payments"]] == [
        older["id"]
    ]


def test_same_day_credit_older_created_used_first(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    inv = issue_ok(client, ctx, e, "1")  # 1,000 due
    a = pay(client, ctx, c, "1000")
    b = pay(client, ctx, c, "1000")
    older, newer = older_first(db, a, b)
    assert apply_inv(client, ctx, inv["id"]).status_code == 200
    assert rows(db, older["id"]) == {I(inv): D("1000.00")}
    assert rows(db, newer["id"]) == {CREDIT: D("1000.00")}
    rf = refund(client, ctx, c, "400").json()
    assert [x["id"] for x in rf["refund_links"]] == [newer["id"]]


# --- 2. payment block needs payments.view ---------------------------------------


INV_BLOCK = ("paid", "due", "payment_status", "payments", "customer_credit")
ORDER_BLOCK = (
    "advance",
    "received",
    "payments",
    "room_for_advance",
    "unpaid_invoices_due",
    "customer_credit",
)


def test_payment_block_hidden_without_payments_view(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)
    pay(client, ctx, c, "1500", [("order", e.o["id"], "1500")])
    inv = issue_ok(client, ctx, e, "1")
    blind = user_with(client, db, "blind@x.com", "invoices.view", "sales.view")
    sees = user_with(
        client, db, "sees@x.com", "invoices.view", "sales.view", "payments.view"
    )

    j = client.get(f"{INV}/{inv['id']}", headers=blind).json()
    assert {k: j[k] for k in INV_BLOCK} == dict.fromkeys(INV_BLOCK)
    j = client.get(f"{INV}/{inv['id']}", headers=sees).json()
    assert (j["paid"], j["due"], j["payment_status"]) == ("1000.00", "0.00", "paid")
    assert len(j["payments"]) == 1 and j["customer_credit"] == "0.00"

    o = client.get(f"{SO}/{e.o['id']}", headers=blind).json()
    assert {k: o[k] for k in ORDER_BLOCK} == dict.fromkeys(ORDER_BLOCK)
    o = client.get(f"{SO}/{e.o['id']}", headers=sees).json()
    assert (o["advance"], o["received"]) == ("500.00", "1500.00")

    params = {"customer_id": str(c.id)}
    (row,) = client.get(INV, headers=blind, params=params).json()["items"]
    assert (row["due"], row["payment_status"]) == (None, None)
    (row,) = client.get(INV, headers=sees, params=params).json()["items"]
    assert (row["due"], row["payment_status"]) == ("0.00", "paid")
    r = client.get(INV, headers=blind, params={**params, "payment_status": "paid"})
    assert r.status_code == 403
    r = client.get(INV, headers=sees, params={**params, "payment_status": "paid"})
    assert r.status_code == 200 and r.json()["total"] == 1


# --- 3. Purchase Manager loses payments.view ------------------------------------


def test_purchase_manager_seed_has_no_payments_view():
    assert not [
        c for c in DEFAULT_ROLES["Purchase Manager"] if c.startswith("payments.")
    ]


def test_migration_0023_revokes_purchase_manager_payments_view():
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0022")
        engine = create_engine(url)
        rid, other, vid, hid = (uuid.uuid4() for _ in range(4))

        def codes(role) -> set[str]:
            with engine.begin() as c:
                return {
                    r[0]
                    for r in c.execute(
                        text(
                            "SELECT p.code FROM role_permissions rp "
                            "JOIN permissions p ON p.id = rp.permission_id "
                            "WHERE rp.role_id = :r"
                        ),
                        {"r": role},
                    )
                }

        try:
            with engine.begin() as c:
                c.execute(
                    text(
                        "INSERT INTO roles (id, name, is_system) VALUES "
                        "(:i, 'Purchase Manager', true), (:o, 'Buyers', false)"
                    ),
                    {"i": rid, "o": other},
                )
                c.execute(
                    text(
                        "INSERT INTO permissions (id, code) VALUES "
                        "(:v, 'payments.view'), (:h, 'hsn.view')"
                    ),
                    {"v": vid, "h": hid},
                )
                c.execute(
                    text(
                        "INSERT INTO role_permissions (role_id, permission_id) "
                        "VALUES (:r, :v), (:r, :h), (:o, :v)"
                    ),
                    {"r": rid, "o": other, "v": vid, "h": hid},
                )
            command.upgrade(cfg, "0023")
            assert codes(rid) == {"hsn.view"}
            assert codes(other) == {"payments.view"}  # custom role untouched
            command.downgrade(cfg, "0022")
            assert codes(rid) == {"hsn.view", "payments.view"}
            command.upgrade(cfg, "0023")
            assert codes(rid) == {"hsn.view"}
        finally:
            engine.dispose()


# --- 5. CRM additions -----------------------------------------------------------


def test_customer_summary_open_orders_and_history_cap(client, db, ctx):
    c = cust(db)
    a = opened(client, db, ctx, c)  # 5,000 confirmed
    b = opened(client, db, ctx, c)  # 5,000, partly invoiced below
    done = opened(client, db, ctx, c)
    pay(client, ctx, c, "2000", [("order", a.o["id"], "2000")])
    issue_ok(client, ctx, b, "1")
    r = _act(client, ctx.hdr, done.o["id"], "cancel", {"reason": "x"})
    assert r.status_code == 200, r.text
    s = client.get(f"/api/crm/customers/{c.id}/payment-summary", headers=ctx.hdr)
    s = s.json()
    got = {o["id"]: o for o in s["open_orders"]}
    assert set(got) == {a.o["id"], b.o["id"]}
    assert got[a.o["id"]] == {
        "id": a.o["id"],
        "number": a.o["number"],
        "order_date": a.o["order_date"],
        "grand_total": "5000.00",
        "invoiced_total": "0.00",
        "advance": "2000.00",
        "room_for_advance": "3000.00",
    }
    assert (
        got[b.o["id"]]["invoiced_total"],
        got[b.o["id"]]["advance"],
        got[b.o["id"]]["room_for_advance"],
    ) == ("1000.00", "0.00", "4000.00")
    assert s["history_total"] == 1 and len(s["history"]) == 1

    admin = db.scalar(select(User).where(User.email == "soadm@x.com"))
    for _ in range(50):
        psvc.record_receipt(
            db,
            admin,
            ReceiptIn(customer_id=c.id, payment_date=TODAY, mode="cash", amount=D("1")),
        )
        db.commit()
    s = client.get(f"/api/crm/customers/{c.id}/payment-summary", headers=ctx.hdr).json()
    assert s["history_total"] == 51 and len(s["history"]) == 50
    assert s["history"][0]["payment_date"] == TODAY.isoformat()


def test_order_and_invoice_views_gain_credit_and_room(client, db, ctx):
    c = cust(db)
    e = opened(client, db, ctx, c)  # 5,000
    pay(client, ctx, c, "1500", [("order", e.o["id"], "1500")])
    inv = issue_ok(client, ctx, e, "2")  # 2,000: 1,500 from advance
    pay(client, ctx, c, "700")  # credit
    o = get_order(client, ctx, e.o["id"])
    assert (o["room_for_advance"], o["unpaid_invoices_due"], o["customer_credit"]) == (
        "3000.00",
        "500.00",
        "700.00",
    )
    assert get_inv(client, ctx, inv["id"])["customer_credit"] == "700.00"

    r = apply_inv(client, ctx, inv["id"], "200")
    assert r.json() == {
        "applied": "200.00",
        "credit_left": "500.00",
        "due": "300.00",
        "advance": None,
    }
    r = apply_order(client, ctx, e.o["id"], "100")
    assert r.json() == {
        "applied": "100.00",
        "credit_left": "400.00",
        "due": None,
        "advance": "100.00",
    }
    assert_invariant(db)


def test_refund_rows_show_receipts_drawn_and_summary(client, db, ctx):
    base = client.get(f"{PAY}/summary", headers=ctx.hdr).json()
    c = cust(db)
    p = pay(client, ctx, c, "1000")
    rf = refund(client, ctx, c, "300").json()
    params = {"customer_id": str(c.id), "kind": "refund"}
    (row,) = client.get(PAY, headers=ctx.hdr, params=params).json()["items"]
    assert row["applied_to"] == [
        {"target": "receipt", "number": p["number"], "amount": "300.00"}
    ]
    s = client.get(f"{PAY}/summary", headers=ctx.hdr).json()
    assert D(s["refunds_this_month"]) - D(base["refunds_this_month"]) == D("300")
    assert cancel_refund(client, ctx, rf["id"]).status_code == 200
    s = client.get(f"{PAY}/summary", headers=ctx.hdr).json()
    assert D(s["refunds_this_month"]) == D(base["refunds_this_month"])


def test_payment_out_user_names(client, db, ctx):
    c = cust(db)
    p = pay(client, ctx, c, "500")
    assert p["created_by_name"] == "soadm" and p["cancelled_by_name"] is None
    assert [m["created_by_name"] for m in p["moves"]] == ["soadm"]
    j = cancel(client, ctx, p["id"]).json()
    assert j["cancelled_by_name"] == "soadm"
    assert [m["created_by_name"] for m in j["moves"]] == ["soadm", "soadm"]


# --- 6. minors ------------------------------------------------------------------


def test_refund_takes_cheque_details(client, db, ctx):
    c = cust(db)
    pay(client, ctx, c, "1000")
    r = client.post(
        RFND,
        headers=ctx.hdr,
        json={
            "customer_id": str(c.id),
            "payment_date": "2026-12-05",
            "mode": "cheque",
            "reference": "000123",
            "cheque_date": "2026-12-04",
            "bank_name": " HDFC ",
            "amount": "100",
        },
    )
    assert r.status_code == 201, r.text
    assert (r.json()["cheque_date"], r.json()["bank_name"]) == ("2026-12-04", "HDFC")


def test_receipt_pdf_lists_active_refunds(client, db, ctx):
    c = cust(db)
    p = pay(client, ctx, c, "3000")
    rf = refund(client, ctx, c, "1000").json()
    t = pdf_text(client.get(f"{PAY}/{p['id']}/pdf", headers=ctx.hdr))
    assert f"Refunded ({rf['number']}) 1,000.00" in t
    assert "Credit 2,000.00" in t
    assert cancel_refund(client, ctx, rf["id"]).status_code == 200
    t = pdf_text(client.get(f"{PAY}/{p['id']}/pdf", headers=ctx.hdr))
    assert "Refunded" not in t and "Credit 3,000.00" in t


def test_pdf_routes_need_view_and_download(client, db, ctx):
    c = cust(db)
    p = pay(client, ctx, c, "100")
    rf = refund(client, ctx, c, "10").json()
    only_dl = user_with(client, db, "dl@x.com", "payments.download")
    only_view = user_with(client, db, "vw@x.com", "payments.view")
    both = user_with(client, db, "both@x.com", "payments.view", "payments.download")
    for h, want in ((only_dl, 403), (only_view, 403), (both, 200)):
        assert client.get(f"{PAY}/{p['id']}/pdf", headers=h).status_code == want
        assert client.get(f"{RFND}/{rf['id']}/pdf", headers=h).status_code == want


def test_cancelled_pdf_after_several_moves(client, db, ctx):
    c = cust(db)
    a = opened(client, db, ctx, c)
    b = opened(client, db, ctx, c)
    ia = issue_ok(client, ctx, a, "1")  # 1,000 due
    p = pay(client, ctx, c, "5000")  # all credit
    assert apply_inv(client, ctx, ia["id"], "1000").status_code == 200
    j = client.get(f"{PAY}/{p['id']}", headers=ctx.hdr).json()
    cid = next(x["id"] for x in j["allocations"] if x["target"] == "credit")
    r = realloc(client, ctx, p["id"], cid, "1500", "order", b.o["id"])
    assert r.status_code == 200, r.text
    ib = issue_ok(client, ctx, b, "1")  # 1,000 of the 1,500 advance
    cancel_inv(client, ctx, ib["id"])  # back to order b: 1,500 advance
    assert cancel(client, ctx, p["id"], "bounced").status_code == 200
    t = pdf_text(client.get(f"{PAY}/{p['id']}/pdf", headers=ctx.hdr))
    assert f"{ia['number']} 1,000.00" in t
    assert f"Advance on {b.o['number']} 1,500.00" in t
    assert "Credit 2,500.00" in t
    assert ib["number"] not in t


def test_on_order_edited_returns_amount_actually_moved(client, db, ctx, monkeypatch):
    c = cust(db)
    e = opened(client, db, ctx, c)  # 5,000
    pay(client, ctx, c, "2000", [("order", e.o["id"], "2000")])
    db.expire_all()
    o = db.get(SalesOrder, uuid.UUID(e.o["id"]))
    monkeypatch.setattr(alloc, "order_advance", lambda db_, oid: D("99999.00"))
    assert hooks.on_order_edited(db, None, o) == D("2000.00")
    db.rollback()


def test_cancel_refund_validates_every_source_before_adding(client, db, ctx):
    c = cust(db)
    a = pay(client, ctx, c, "500")
    b = pay(client, ctx, c, "500")
    rf = refund(client, ctx, c, "1000").json()
    later = max(uuid.UUID(a["id"]), uuid.UUID(b["id"]))
    db.expire_all()
    db.get(CustomerPayment, later).status = "cancelled"  # simulated bad source
    db.commit()
    with pytest.raises(PaymentError) as err:
        psvc.cancel_refund(db, None, uuid.UUID(rf["id"]), "x")
    assert err.value.status_code == 409
    n = db.scalar(
        select(func.count())
        .select_from(PaymentAllocationMove)
        .where(PaymentAllocationMove.source == "refund_cancel")
    )
    assert n == 0
    db.rollback()
