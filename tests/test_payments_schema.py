"""Migration 0023 and the customer payment tables."""

import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from testcontainers.community.postgres import PostgresContainer

from alembic import command
from app.numbering.service import next_number
from app.payments.models import (
    ALLOC_SOURCES,
    ALLOC_TARGETS,
    PAYMENT_KINDS,
    PAYMENT_MODES,
    CustomerPayment,
    PaymentAllocation,
    PaymentAllocationMove,
    RefundSource,
)
from tests.test_invoices_schema import _invoice, _order_row

API_DIR = Path(__file__).resolve().parent.parent
D = Decimal


def test_constants():
    assert PAYMENT_MODES == ("cash", "upi", "bank_transfer", "cheque")
    assert PAYMENT_KINDS == ("receipt", "refund", "opening", "credit_note")
    assert ALLOC_TARGETS == ("order", "invoice", "credit", "opening")
    assert ALLOC_SOURCES == (
        "manual",
        "auto_issue",
        "invoice_cancel",
        "order_close",
        "order_cancel",
        "apply_credit",
        "reallocate",
        "order_edit",
        "refund",
        "refund_cancel",
        "payment_cancel",
    )


def _pay(customer_id, number=None, **kw) -> CustomerPayment:
    kw.setdefault("mode", "cash")
    kw.setdefault("amount", D("100.00"))
    return CustomerPayment(
        number=number or f"RCPT-{uuid.uuid4().hex[:8]}",
        customer_id=customer_id,
        payment_date=date(2026, 12, 6),
        **kw,
    )


def _rejects(db, obj):
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(obj)
        db.flush()


def test_payment_tables_and_checks(db):
    o, _ = _order_row(db)
    inv = _invoice(o, "issued", number="INV/26-27/1")
    db.add(inv)
    p = _pay(o.customer_id)
    db.add(p)
    db.flush()
    assert p.kind == "receipt" and p.status == "active"

    for target, oid, iid in (
        ("order", o.id, None),
        ("invoice", None, inv.id),
        ("credit", None, None),
    ):
        db.add(
            PaymentAllocation(
                payment_id=p.id,
                target=target,
                sales_order_id=oid,
                sales_invoice_id=iid,
                amount=D(10),
                source="manual",
            )
        )
    db.add(
        PaymentAllocationMove(
            payment_id=p.id,
            from_target="credit",
            to_target="order",
            to_order_id=o.id,
            amount=D(5),
            source="apply_credit",
        )
    )
    refund = _pay(o.customer_id, kind="refund", amount=D(20))
    db.add(refund)
    db.flush()
    db.add(RefundSource(refund_id=refund.id, payment_id=p.id, amount=D(20)))
    db.flush()

    # payment checks
    for bad_amount in (D(0), D("-1")):
        _rejects(db, _pay(o.customer_id, amount=bad_amount))
    _rejects(db, _pay(o.customer_id, mode="card"))
    _rejects(db, _pay(o.customer_id, kind="adjustment"))
    _rejects(db, _pay(o.customer_id, status="void"))
    _rejects(db, _pay(o.customer_id, number=p.number))

    def alloc(**kw):
        base = {
            "payment_id": p.id,
            "target": "credit",
            "sales_order_id": None,
            "sales_invoice_id": None,
            "amount": D(1),
            "source": "manual",
        }
        return PaymentAllocation(**{**base, **kw})

    _rejects(db, alloc(target="order"))  # order without order id
    _rejects(db, alloc(target="credit", sales_order_id=o.id))
    _rejects(db, alloc(target="invoice", sales_order_id=o.id))  # no invoice id
    _rejects(db, alloc(target="invoice", sales_invoice_id=inv.id, sales_order_id=o.id))
    _rejects(db, alloc(amount=D(0)))
    _rejects(db, alloc(source="bogus"))
    _rejects(db, alloc(target="loan"))
    _rejects(
        db,
        PaymentAllocationMove(
            payment_id=p.id,
            from_target="order",
            to_target="credit",
            amount=D(1),
            source="reallocate",
        ),
    )
    # "from nothing" (new money) moves: no from target, and then no from ids
    db.add(
        PaymentAllocationMove(
            payment_id=p.id, to_target="credit", amount=D(1), source="manual"
        )
    )
    db.flush()
    _rejects(
        db,
        PaymentAllocationMove(
            payment_id=p.id,
            from_order_id=o.id,
            to_target="credit",
            amount=D(1),
            source="manual",
        ),
    )
    # "to nothing" (money leaving: cancel / refund): no to target, no to ids
    db.add(
        PaymentAllocationMove(
            payment_id=p.id,
            from_target="credit",
            to_target=None,
            amount=D(1),
            source="refund",
        )
    )
    db.flush()
    _rejects(
        db,
        PaymentAllocationMove(
            payment_id=p.id,
            from_target="credit",
            to_order_id=o.id,
            amount=D(1),
            source="payment_cancel",
        ),
    )
    _rejects(db, RefundSource(refund_id=refund.id, payment_id=p.id, amount=D(1)))
    other = _pay(o.customer_id)
    db.add(other)
    db.flush()
    _rejects(db, RefundSource(refund_id=refund.id, payment_id=other.id, amount=D(0)))


def test_refund_doc_prefix(db):
    assert next_number(db, "customer_refund", date(2026, 12, 6)) == "RFND/26-27/00001"


def test_payment_indexes_match_models(engine):
    insp = inspect(engine)
    assert "ix_customer_payments_customer_date" in {
        i["name"] for i in insp.get_indexes("customer_payments")
    }
    assert {
        "ix_payment_allocations_payment_id",
        "ix_payment_allocations_sales_order_id",
        "ix_payment_allocations_sales_invoice_id",
        "ix_payment_allocations_credit",
    } <= {i["name"] for i in insp.get_indexes("payment_allocations")}


def test_migration_0023_up_down_up():
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0023")
        engine = create_engine(url)
        tables = {
            "customer_payments",
            "payment_allocations",
            "payment_allocation_moves",
            "refund_sources",
        }
        try:
            assert tables <= set(inspect(engine).get_table_names())
            command.downgrade(cfg, "0022")
            assert not tables & set(inspect(engine).get_table_names())
            command.upgrade(cfg, "0023")
            assert tables <= set(inspect(engine).get_table_names())
        finally:
            engine.dispose()


def test_sales_executive_gets_payment_grants_on_existing_db():
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0022")
        engine = create_engine(url)
        rid, vid = uuid.uuid4(), uuid.uuid4()

        def codes() -> set[str]:
            with engine.begin() as c:
                return {
                    r[0]
                    for r in c.execute(
                        text(
                            "SELECT p.code FROM role_permissions rp "
                            "JOIN permissions p ON p.id = rp.permission_id "
                            "WHERE rp.role_id = :r"
                        ),
                        {"r": rid},
                    )
                }

        try:
            with engine.begin() as c:
                c.execute(
                    text(
                        "INSERT INTO roles (id, name, is_system) "
                        "VALUES (:i, 'Sales Executive', true)"
                    ),
                    {"i": rid},
                )
                c.execute(
                    text(
                        "INSERT INTO permissions (id, code) VALUES (:i, 'sales.view')"
                    ),
                    {"i": vid},
                )
                c.execute(
                    text(
                        "INSERT INTO role_permissions (role_id, permission_id) "
                        "VALUES (:r, :p)"
                    ),
                    {"r": rid, "p": vid},
                )
            command.upgrade(cfg, "0023")
            assert codes() == {"sales.view", "payments.view", "payments.create"}
            command.downgrade(cfg, "0022")
            assert codes() == {"sales.view"}
            command.upgrade(cfg, "0023")
            command.downgrade(cfg, "0022")
            command.upgrade(cfg, "0023")
            assert codes() == {"sales.view", "payments.view", "payments.create"}
        finally:
            engine.dispose()
