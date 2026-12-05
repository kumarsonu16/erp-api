"""Stock reservation by sales orders: confirm, top-up, edit, cancel, the
reserved-stock guard on removals, stock views, and concurrent confirms."""

import threading
import uuid
from datetime import date
from decimal import Decimal
from time import monotonic

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.audit.models import AuditLog
from app.customers.models import Customer
from app.inventory.models import Product, StockBalance, StockMovement
from app.inventory.service import (
    InsufficientStock,
    ReservedStockConflict,
    main_warehouse,
    remove_stock,
)
from app.sales import orders as order_svc
from app.sales import reservations
from app.sales.models import SalesOrder, SalesOrderLine, StockReservation
from tests.helpers_sales import (
    SO,
    assert_reservation_invariant,
    balance,
    make_ctx,
    stock_in,
)
from tests.purchase_fixtures import URL as PI
from tests.purchase_fixtures import upload
from tests.test_quotations import _body, _customer, _ln, _product
from tests.test_rbac import seeded  # noqa: F401

D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def _order(client, ctx, c, lines, **kw):
    r = client.post(SO, headers=ctx.hdr, json=_body(c, lines, **kw))
    assert r.status_code == 201, r.text
    return r.json()


def _act(client, ctx, oid, action, json=None):
    return client.post(f"{SO}/{oid}/{action}", headers=ctx.hdr, json=json)


def _confirmed(client, ctx, c, lines):
    o = _order(client, ctx, c, lines)
    r = _act(client, ctx, o["id"], "confirm")
    assert r.status_code == 200, r.text
    return r.json()


def _put(client, ctx, oid, c, lines):
    r = client.put(f"{SO}/{oid}", headers=ctx.hdr, json=_body(c, lines))
    assert r.status_code == 200, r.text
    return r.json()


def _log(db, oid):
    return db.scalars(
        select(StockReservation)
        .where(StockReservation.sales_order_id == uuid.UUID(oid))
        .order_by(StockReservation.created_at, StockReservation.id)
        .execution_options(populate_existing=True)
    ).all()


def test_confirm_reserves_min_qty_available_and_logs(client, db, ctx):
    c, p = _customer(db), _product(db)
    stock_in(db, p, 5)
    o = _confirmed(client, ctx, c, [_ln(p, qty="3")])
    assert o["status"] == "confirmed" and o["confirmed_at"] is not None
    ln = o["lines"][0]
    assert D(ln["reserved_qty"]) == 3 and D(ln["short_qty"]) == 0
    assert D(ln["available_now"]) == 2 and o["has_shortfall"] is False
    bal = balance(db, p.id)
    assert bal.reserved == 3 and bal.on_hand == 5
    (row,) = _log(db, o["id"])
    assert row.reason == "confirm" and row.qty_delta == 3
    assert row.order_line_id == uuid.UUID(ln["id"]) and row.product_id == p.id
    assert row.created_by is not None
    a = db.scalars(
        select(AuditLog).where(
            AuditLog.action == "sales_order.confirmed",
            AuditLog.entity_id == uuid.UUID(o["id"]),
        )
    ).one()
    assert a.after["status"] == "confirmed"
    assert_reservation_invariant(db)


def test_confirm_partial_shows_shortfall(client, db, ctx):
    c, p, none = _customer(db), _product(db), _product(db, "No Stock")
    stock_in(db, p, 2)
    # the second line of the same product sees what the first left
    o = _confirmed(
        client, ctx, c, [_ln(p, qty="1"), _ln(p, qty="5"), _ln(none, qty="1")]
    )
    a, b, n = o["lines"]
    assert D(a["reserved_qty"]) == 1
    assert D(b["reserved_qty"]) == 1 and D(b["short_qty"]) == 4
    assert D(n["reserved_qty"]) == 0 and D(n["short_qty"]) == 1
    assert D(b["available_now"]) == 0 and o["has_shortfall"] is True
    # product with no balance row gets one (reserved 0); no zero log rows
    assert balance(db, none.id).reserved == 0
    assert [r.qty_delta for r in _log(db, o["id"])] == [D(1), D(1)]
    assert_reservation_invariant(db)


def test_reserve_available_tops_up_after_receipt(client, db, ctx):
    c, p = _customer(db), _product(db)
    stock_in(db, p, 2)
    o = _confirmed(client, ctx, c, [_ln(p, qty="5")])
    stock_in(db, p, 10)
    # receiving doesn't auto-reserve
    assert balance(db, p.id).reserved == 2
    r = _act(client, ctx, o["id"], "reserve")
    assert r.status_code == 200, r.text
    v = r.json()
    assert D(v["lines"][0]["reserved_qty"]) == 5 and v["has_shortfall"] is False
    assert [(x.reason, x.qty_delta) for x in _log(db, o["id"])] == [
        ("confirm", D(2)),
        ("top_up", D(3)),
    ]
    assert balance(db, p.id).reserved == 5
    # nothing more to reserve: no new rows
    assert _act(client, ctx, o["id"], "reserve").status_code == 200
    assert len(_log(db, o["id"])) == 2
    assert db.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.action == "sales_order.reserved")
    )
    assert_reservation_invariant(db)


def test_edit_confirmed_releases_excess(client, db, ctx):
    c, p = _customer(db), _product(db)
    stock_in(db, p, 10)
    o = _confirmed(client, ctx, c, [_ln(p, qty="5")])
    v = _put(client, ctx, o["id"], c, [_ln(p, qty="3", price="900")])
    ln = v["lines"][0]
    assert ln["id"] == o["lines"][0]["id"] and v["status"] == "confirmed"
    assert D(ln["qty"]) == 3 and D(ln["reserved_qty"]) == 3
    assert balance(db, p.id).reserved == 3
    assert [(x.reason, x.qty_delta) for x in _log(db, o["id"])][-1] == (
        "edit",
        D(-2),
    )
    assert_reservation_invariant(db)


def test_remove_line_releases(client, db, ctx):
    c, p, p2 = _customer(db), _product(db), _product(db, "RAM 16GB")
    stock_in(db, p, 10)
    stock_in(db, p2, 10)
    o = _confirmed(client, ctx, c, [_ln(p, qty="4"), _ln(p2, qty="2")])
    v = _put(client, ctx, o["id"], c, [_ln(p2, qty="2")])
    assert len(v["lines"]) == 1 and D(v["lines"][0]["reserved_qty"]) == 2
    assert balance(db, p.id).reserved == 0
    rel = [x for x in _log(db, o["id"]) if x.reason == "release"]
    assert len(rel) == 1 and rel[0].qty_delta == -4 and rel[0].product_id == p.id
    assert rel[0].order_line_id is None  # line deleted -> SET NULL
    # a line added after confirm starts with nothing reserved
    v = _put(client, ctx, o["id"], c, [_ln(p2, qty="2"), _ln(p, qty="1")])
    assert D(v["lines"][1]["reserved_qty"]) == 0
    assert D(v["lines"][1]["short_qty"]) == 1 and v["has_shortfall"] is True
    assert_reservation_invariant(db)


def test_increase_qty_does_not_auto_reserve(client, db, ctx):
    c, p = _customer(db), _product(db)
    stock_in(db, p, 10)
    o = _confirmed(client, ctx, c, [_ln(p, qty="3")])
    v = _put(client, ctx, o["id"], c, [_ln(p, qty="6")])
    ln = v["lines"][0]
    assert D(ln["reserved_qty"]) == 3 and D(ln["short_qty"]) == 3
    assert balance(db, p.id).reserved == 3 and len(_log(db, o["id"])) == 1
    assert_reservation_invariant(db)


def test_cancel_releases_and_requires_reason(client, db, ctx):
    c, p = _customer(db), _product(db)
    stock_in(db, p, 10)
    o = _confirmed(client, ctx, c, [_ln(p, qty="4")])
    for body in (None, {"reason": "   "}):
        r = _act(client, ctx, o["id"], "cancel", body)
        assert r.status_code == 422
        assert r.json()["detail"] == "Give a reason"
    assert balance(db, p.id).reserved == 4
    r = _act(client, ctx, o["id"], "cancel", {"reason": "Customer withdrew"})
    assert r.status_code == 200, r.text
    v = r.json()
    assert v["status"] == "cancelled" and v["cancel_reason"] == "Customer withdrew"
    assert v["cancelled_at"] is not None
    assert D(v["lines"][0]["reserved_qty"]) == 0 and v["has_shortfall"] is False
    assert balance(db, p.id).reserved == 0
    assert [(x.reason, x.qty_delta) for x in _log(db, o["id"])][-1] == (
        "release",
        D(-4),
    )
    assert db.scalars(
        select(AuditLog).where(AuditLog.action == "sales_order.cancelled")
    ).one()
    assert_reservation_invariant(db)


def test_inactive_product_as_new_line_on_confirmed_422(client, db, ctx):
    c, p, old = _customer(db), _product(db), _product(db, "Old Model")
    stock_in(db, p, 5)
    o = _confirmed(client, ctx, c, [_ln(p, qty="2")])
    old.status = "inactive"
    db.commit()
    r = client.put(
        f"{SO}/{o['id']}",
        headers=ctx.hdr,
        json=_body(c, [_ln(p, qty="2"), _ln(old, qty="1")]),
    )
    assert r.status_code == 422
    assert r.json()["detail"] == "Old Model is inactive"
    # an existing line whose product went inactive can still be edited
    p.status = "inactive"
    db.commit()
    v = _put(client, ctx, o["id"], c, [_ln(p, qty="1")])
    assert D(v["lines"][0]["reserved_qty"]) == 1
    assert_reservation_invariant(db)


def test_reserve_available_skips_inactive(client, db, ctx):
    c, p, p2 = _customer(db), _product(db), _product(db, "RAM 16GB")
    o = _confirmed(client, ctx, c, [_ln(p, qty="2"), _ln(p2, qty="2")])
    stock_in(db, p, 5)
    stock_in(db, p2, 5)
    p.status = "inactive"
    db.commit()
    r = _act(client, ctx, o["id"], "reserve")
    assert r.status_code == 200, r.text
    a, b = r.json()["lines"]
    assert D(a["reserved_qty"]) == 0 and D(b["reserved_qty"]) == 2
    assert balance(db, p.id).reserved == 0
    assert_reservation_invariant(db)


def test_reservations_never_write_movements(client, db, ctx):
    c, p = _customer(db), _product(db)
    stock_in(db, p, 3, cost="700")
    count = select(func.count()).select_from(StockMovement)
    before = db.scalar(count)
    o = _confirmed(client, ctx, c, [_ln(p, qty="5")])
    stock_in(db, p, 2, cost="700")
    before += 1
    _act(client, ctx, o["id"], "reserve")
    _put(client, ctx, o["id"], c, [_ln(p, qty="2")])
    _act(client, ctx, o["id"], "cancel", {"reason": "x"})
    assert db.scalar(count) == before
    bal = balance(db, p.id)
    assert bal.on_hand == 5 and bal.avg_cost == D("700")
    assert_reservation_invariant(db)


def test_remove_stock_guard(db, ctx, client):
    c, p = _customer(db), _product(db)
    stock_in(db, p, 5)
    _confirmed(client, ctx, c, [_ln(p, qty="3")])

    def rm(qty):
        remove_stock(
            db,
            actor=None,
            product=p,
            warehouse=main_warehouse(db),
            qty=D(qty),
            unit_cost=D(500),
            vendor_id=None,
            purchase_invoice_id=None,
            movement_type="manual_adjustment",
        )

    rm(2)  # 5 - 2 = 3 >= 3 reserved
    with pytest.raises(ReservedStockConflict) as e:
        rm(1)
    assert not isinstance(e.value, InsufficientStock)
    assert str(e.value) == (
        "3 units of SSD 1TB are reserved for sales orders — release them first"
    )
    with pytest.raises(InsufficientStock):
        rm(9)
    db.rollback()


def test_remove_stock_guard_counts_damaged(db, ctx, client):
    c, p = _customer(db), _product(db)
    stock_in(db, p, 5)
    _confirmed(client, ctx, c, [_ln(p, qty="3")])
    bal = balance(db, p.id)
    bal.damaged = D(1)
    db.commit()

    def rm():
        remove_stock(
            db,
            actor=None,
            product=p,
            warehouse=main_warehouse(db),
            qty=D(1),
            unit_cost=D(500),
            vendor_id=None,
            purchase_invoice_id=None,
            movement_type="manual_adjustment",
        )

    rm()  # 4 on hand - 1 damaged = 3 available to cover 3 reserved
    with pytest.raises(ReservedStockConflict):
        rm()  # would leave 3 - 1 damaged = 2 < 3 reserved
    db.rollback()


def test_purchase_cancel_blocked_by_reservation(pclient, padmin, db, ctx):
    b = upload(pclient, padmin).json()
    assert pclient.post(f"{PI}/{b['id']}/confirm", headers=padmin).status_code == 200
    p = db.scalars(select(Product)).one()
    c = _customer(db)
    _confirmed(pclient, ctx, c, [_ln(p, qty="1")])
    msg = f"1 units of {p.name} are reserved for sales orders — release them first"
    r = pclient.post(f"{PI}/{b['id']}/cancel", headers=padmin, json={"reason": "x"})
    assert r.status_code == 409 and r.json()["detail"] == msg
    r = pclient.post(f"{PI}/{b['id']}/cancel-and-correct", headers=padmin)
    assert r.status_code == 409 and r.json()["detail"] == msg
    assert balance(db, p.id).on_hand == 1
    assert pclient.get(f"{PI}/{b['id']}", headers=padmin).json()["status"] == (
        "confirmed"
    )
    assert_reservation_invariant(db)


def test_opening_stock_cancel_blocked_by_reservation(client, db, ctx):
    c, p = _customer(db), _product(db)
    os_url = "/api/crm/opening-stock"
    r = client.post(
        os_url,
        headers=ctx.hdr,
        json={"lines": [{"product_id": str(p.id), "qty": "5", "unit_cost": "100"}]},
    )
    assert r.status_code == 201, r.text
    eid = r.json()["id"]
    assert client.post(f"{os_url}/{eid}/confirm", headers=ctx.hdr).status_code == 200
    _confirmed(client, ctx, c, [_ln(p, qty="5")])
    r = client.post(f"{os_url}/{eid}/cancel", headers=ctx.hdr, json={"reason": "x"})
    assert r.status_code == 409
    assert r.json()["detail"] == (
        "5 units of SSD 1TB are reserved for sales orders — release them first"
    )
    assert balance(db, p.id).on_hand == 5
    assert_reservation_invariant(db)


def test_stock_row_reserved_available_and_product_open_orders(client, db, ctx):
    c, p = _customer(db), _product(db)
    stock_in(db, p, 5)
    o1 = _confirmed(client, ctx, c, [_ln(p, qty="2"), _ln(p, qty="1")])
    o2 = _confirmed(client, ctx, c, [_ln(p, qty="4")])
    _order(client, ctx, c, [_ln(p, qty="9")])  # draft: not listed
    cancelled = _confirmed(client, ctx, c, [_ln(p, qty="1")])
    _act(client, ctx, cancelled["id"], "cancel", {"reason": "x"})
    row = next(
        r
        for r in client.get("/api/crm/stock", headers=ctx.hdr).json()
        if r["product_id"] == str(p.id)
    )
    assert D(row["on_hand"]) == 5 and D(row["reserved"]) == 5
    assert D(row["available"]) == 0
    d = client.get(f"/api/crm/products/{p.id}", headers=ctx.hdr).json()
    assert D(d["reserved"]) == 5 and D(d["available"]) == 0
    got = {x["number"]: x for x in d["open_orders"]}
    assert set(got) == {o1["number"], o2["number"]}
    assert D(got[o1["number"]]["qty"]) == 3
    assert D(got[o1["number"]]["reserved_qty"]) == 3
    assert D(got[o2["number"]]["qty"]) == 4
    assert D(got[o2["number"]]["reserved_qty"]) == 2
    assert got[o2["number"]]["customer_name"] == "Beta Traders"
    assert got[o2["number"]]["id"] == o2["id"]
    assert_reservation_invariant(db)


# --- concurrency (real commits on separate connections) ----------------------


def test_concurrent_confirm_never_over_reserves(engine, monkeypatch):
    tag = uuid.uuid4().hex[:8]
    with Session(engine) as s:
        p = Product(name=f"Last units {tag}", unit="nos", gst_rate=D(18))
        cust = Customer(
            client_id=f"C{tag}",
            customer_type="company",
            company_name="Race Co",
            gst_registration_type="regular",
            place_of_supply="27",
        )
        s.add_all([p, cust])
        s.flush()
        s.add(
            StockBalance(
                product_id=p.id,
                warehouse_id=main_warehouse(s).id,
                on_hand=D(3),
                reserved=D(0),
                damaged=D(0),
                avg_cost=D(100),
            )
        )
        oids = []
        for i in range(2):
            o = SalesOrder(
                number=f"SO/TEST-{tag}/{i}",
                order_date=date(2026, 12, 5),
                customer_id=cust.id,
                status="draft",
            )
            s.add(o)
            s.flush()
            s.add(
                SalesOrderLine(
                    sales_order_id=o.id,
                    product_id=p.id,
                    line_no=1,
                    description=p.name,
                    qty=D(3),
                    unit="nos",
                    unit_price=D(100),
                )
            )
            oids.append(o.id)
        s.commit()
        pid, cid = p.id, cust.id

    # Deterministic interleaving: A takes the balance locks, then waits until
    # B is seen blocked on a lock (or, if nothing blocked it, finished) before
    # committing. Without FOR UPDATE, B would read stale stock and over-reserve.
    a_locked = threading.Event()
    b_done = threading.Event()
    b_pid: list[int] = []
    errors: list[BaseException] = []
    real_lock = reservations.lock_balances

    def b_blocked_or_done() -> bool:
        if b_done.is_set():
            return True
        with engine.connect() as c:
            wait = c.scalar(
                text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :p"),
                {"p": b_pid[0]},
            )
        return wait == "Lock"

    def lock_then_hold(db, product_ids):
        out = real_lock(db, product_ids)
        if threading.current_thread().name == "A":
            a_locked.set()
            deadline = monotonic() + 20
            while not b_blocked_or_done():
                assert monotonic() < deadline, "B never reached the lock"
                b_done.wait(0.01)  # poll the condition, not a timed handoff
        return out

    monkeypatch.setattr(reservations, "lock_balances", lock_then_hold)

    def worker(oid):
        me = threading.current_thread().name
        try:
            with Session(engine) as s:
                if me == "B":
                    b_pid.append(s.scalar(text("SELECT pg_backend_pid()")))
                    assert a_locked.wait(20)
                o = order_svc.get_order(s, oid, lock=True)
                order_svc.confirm(s, None, o)
                s.commit()
        except BaseException as e:  # noqa: BLE001 - surfaced below
            errors.append(e)
        finally:
            if me == "B":
                b_done.set()

    threads = [
        threading.Thread(target=worker, args=(oid,), name=name)
        for oid, name in zip(oids, ("A", "B"), strict=True)
    ]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not errors, errors
        with Session(engine) as s:
            reserved = s.scalars(
                select(SalesOrderLine.reserved_qty).where(
                    SalesOrderLine.sales_order_id.in_(oids)
                )
            ).all()
            assert sum(reserved) == 3 and sorted(reserved) == [D(0), D(3)]
            bal = s.scalars(
                select(StockBalance).where(StockBalance.product_id == pid)
            ).one()
            assert bal.reserved == 3 and bal.on_hand == 3
            assert_reservation_invariant(s)
    finally:
        # FK order with triggers on (cascades/constraints enforced).
        with Session(engine) as s:
            s.execute(
                delete(StockReservation).where(
                    StockReservation.sales_order_id.in_(oids)
                )
            )
            s.execute(
                delete(SalesOrderLine).where(SalesOrderLine.sales_order_id.in_(oids))
            )
            s.execute(delete(SalesOrder).where(SalesOrder.id.in_(oids)))
            s.execute(delete(StockMovement).where(StockMovement.product_id == pid))
            s.execute(delete(StockBalance).where(StockBalance.product_id == pid))
            s.execute(delete(Product).where(Product.id == pid))
            s.execute(delete(Customer).where(Customer.id == cid))
            s.commit()
        # audit_logs is append-only: only this delete bypasses triggers, alone
        # in its own transaction.
        with Session(engine) as s:
            s.execute(text("SET LOCAL session_replication_role = replica"))
            s.execute(delete(AuditLog).where(AuditLog.entity_id.in_(oids)))
            s.commit()
        with Session(engine) as s:
            left = s.scalar(
                select(func.count())
                .select_from(SalesOrderLine)
                .where(
                    (SalesOrderLine.sales_order_id.in_(oids))
                    | (SalesOrderLine.product_id == pid)
                )
            )
            left += s.scalar(
                select(func.count())
                .select_from(StockReservation)
                .where(
                    (StockReservation.sales_order_id.in_(oids))
                    | (StockReservation.product_id == pid)
                )
            )
            assert left == 0


def test_delete_line_by_id_releases_that_lines_reservation(client, db, ctx):
    c, p = _customer(db), _product(db)
    stock_in(db, p, 3)
    o = _confirmed(client, ctx, c, [_ln(p, qty="2"), _ln(p, qty="2")])
    first, second = o["lines"]
    assert D(first["reserved_qty"]) == 2 and D(second["reserved_qty"]) == 1
    r = client.put(
        f"{SO}/{o['id']}",
        headers=ctx.hdr,
        json=_body(c, [_ln(p, qty="2", id=second["id"])]),
    )
    assert r.status_code == 200, r.text
    (kept,) = r.json()["lines"]
    assert kept["id"] == second["id"] and D(kept["reserved_qty"]) == 1
    assert balance(db, p.id).reserved == 1
    rel = [x for x in _log(db, o["id"]) if x.reason == "release"]
    assert [x.qty_delta for x in rel] == [D(-2)]
    assert rel[0].order_line_id is None  # deleted line: SET NULL
    assert_reservation_invariant(db)


def test_order_line_id_not_on_order_422(client, db, ctx):
    c, p = _customer(db), _product(db)
    a = _order(client, ctx, c, [_ln(p)])
    b = _order(client, ctx, c, [_ln(p)])
    r = client.put(
        f"{SO}/{a['id']}",
        headers=ctx.hdr,
        json=_body(c, [_ln(p, id=b["lines"][0]["id"])]),
    )
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"] == "Line not found on this document"
