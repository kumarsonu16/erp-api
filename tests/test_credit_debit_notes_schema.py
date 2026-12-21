"""Credit / debit notes foundation: migration 0028, tables, checks, payment
kinds, serial links, permissions, numbering."""

import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from testcontainers.community.postgres import PostgresContainer

from alembic import command
from app.accounting.posting import SOURCE_TYPES
from app.credit_notes.models import (
    CREDIT_REASONS,
    CreditNote,
    CreditNoteLine,
    CreditNoteLineSerial,
)
from app.debit_notes.models import (
    DEBIT_REASONS,
    DebitNote,
    DebitNoteLine,
    DebitNoteLineSerial,
)
from app.inventory.models import Product, StockMovement
from app.inventory.service import main_warehouse
from app.invoices.models import SalesInvoiceLine
from app.numbering.service import next_number
from app.payments.models import PAYMENT_KINDS, CustomerPayment
from app.purchases.models import PurchaseInvoiceLine
from app.rbac.models import Role
from app.rbac.permissions import IN_USE_MODULES, MODULES
from app.serials.models import SerialUnit
from app.vendor_payments.models import VENDOR_PAYMENT_KINDS, VendorPayment
from tests.test_invoices_schema import _invoice, _order_row
from tests.test_rbac import seeded  # noqa: F401
from tests.test_round2_schema import _bill, _vendor

API_DIR = Path(__file__).resolve().parent.parent
D = Decimal
TODAY = date(2026, 12, 14)


def _rejects(db, obj):
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(obj)
        db.flush()


def _inv_line(db):
    o, ol = _order_row(db)
    inv = _invoice(o, "issued", number=f"INV-{uuid.uuid4().hex[:6]}")
    db.add(inv)
    db.flush()
    ln = SalesInvoiceLine(
        invoice_id=inv.id,
        sales_order_line_id=ol.id,
        line_no=1,
        product_id=ol.product_id,
        description="x",
        qty=D(5),
        unit="nos",
        unit_price=D(10),
    )
    db.add(ln)
    db.flush()
    return o, inv, ln


def _cn(db, inv, **kw) -> CreditNote:
    kw.setdefault("note_date", TODAY)
    kw.setdefault("reason", "returned")
    cn = CreditNote(invoice_id=inv.id, customer_id=inv.customer_id, **kw)
    db.add(cn)
    db.flush()
    return cn


def _bill_line(db, bill):
    p = Product(name=f"P {uuid.uuid4().hex[:6]}", unit="nos", gst_rate=D(18))
    db.add(p)
    db.flush()
    ln = PurchaseInvoiceLine(
        purchase_invoice_id=bill.id,
        line_no=1,
        product_id=p.id,
        description="x",
        qty=D(5),
        rate=D(10),
        taxable=D(50),
    )
    db.add(ln)
    db.flush()
    return ln


def _dn(db, bill, **kw) -> DebitNote:
    kw.setdefault("note_date", TODAY)
    kw.setdefault("reason", "returned")
    dn = DebitNote(bill_id=bill.id, vendor_id=bill.vendor_id, **kw)
    db.add(dn)
    db.flush()
    return dn


def test_constants():
    assert CREDIT_REASONS == ("returned", "damaged", "wrong_item", "other")
    assert DEBIT_REASONS == ("returned", "damaged", "excess", "other")
    assert PAYMENT_KINDS == ("receipt", "refund", "opening", "credit_note")
    assert VENDOR_PAYMENT_KINDS == ("payment", "opening", "debit_note")
    assert {"credit_note", "debit_note"} <= set(SOURCE_TYPES)
    assert {"credit_notes", "debit_notes"} <= set(MODULES)
    assert {"credit_notes", "debit_notes"} <= IN_USE_MODULES


def test_credit_note_roundtrip_and_checks(db):
    _o, inv, iln = _inv_line(db)
    cn = _cn(db, inv)
    assert cn.status == "draft" and cn.number is None
    assert cn.total == D(0) and cn.cess == D(0) and cn.taxable_total == D(0)
    ln = CreditNoteLine(
        credit_note_id=cn.id,
        invoice_line_id=iln.id,
        product_id=iln.product_id,
        qty=D("2.5"),
        unit_taxable=D("10.0000"),
        gst_rate=D(18),
        position=1,
    )
    db.add(ln)
    db.flush()
    assert ln.back_in_stock is False and ln.stock_value is None
    assert ln.taxable == D(0) and ln.total == D(0)
    for q in (D(0), D(-1)):
        _rejects(
            db,
            CreditNoteLine(
                credit_note_id=cn.id,
                invoice_line_id=iln.id,
                product_id=iln.product_id,
                qty=q,
                unit_taxable=D(1),
                gst_rate=D(18),
                position=2,
            ),
        )
    _rejects(
        db,
        CreditNoteLine(
            credit_note_id=cn.id,
            invoice_line_id=iln.id,
            product_id=iln.product_id,
            qty=D(1),
            unit_taxable=D(1),
            gst_rate=D(18),
            position=1,
        ),
    )
    _rejects(
        db,
        CreditNote(
            invoice_id=inv.id,
            customer_id=inv.customer_id,
            note_date=TODAY,
            reason="whim",
        ),
    )
    _rejects(
        db,
        CreditNote(
            invoice_id=inv.id,
            customer_id=inv.customer_id,
            note_date=TODAY,
            reason="other",
            status="posted",
        ),
    )
    _rejects(
        db,
        CreditNote(
            invoice_id=inv.id,
            customer_id=inv.customer_id,
            note_date=TODAY,
            reason="other",
            number=cn.number or "x",
            total=D(-1),
        ),
    )


def test_debit_note_roundtrip_and_checks(db):
    v = _vendor(db)
    bill = _bill(db, v)
    bl = _bill_line(db, bill)
    dn = _dn(db, bill)
    assert dn.status == "draft" and dn.number is None and dn.total == D(0)
    ln = DebitNoteLine(
        debit_note_id=dn.id,
        bill_line_id=bl.id,
        product_id=bl.product_id,
        qty=D(1),
        unit_taxable=D("10"),
        gst_rate=D(18),
        position=1,
    )
    db.add(ln)
    db.flush()
    assert ln.stock_value is None
    _rejects(
        db,
        DebitNoteLine(
            debit_note_id=dn.id,
            bill_line_id=bl.id,
            product_id=bl.product_id,
            qty=D(0),
            unit_taxable=D(1),
            gst_rate=D(18),
            position=2,
        ),
    )
    _rejects(
        db,
        DebitNote(bill_id=bill.id, vendor_id=v.id, note_date=TODAY, reason="restock"),
    )
    _rejects(
        db,
        DebitNote(
            bill_id=bill.id,
            vendor_id=v.id,
            note_date=TODAY,
            reason="other",
            status="posted",
        ),
    )


def test_duplicate_number_rejected(db):
    _, inv, _ = _inv_line(db)
    _cn(db, inv, number="CN/26-27/00001")
    _rejects(
        db,
        CreditNote(
            invoice_id=inv.id,
            customer_id=inv.customer_id,
            note_date=TODAY,
            reason="other",
            number="CN/26-27/00001",
        ),
    )


def test_movement_can_link_notes(db):
    _, inv, iln = _inv_line(db)
    cn = _cn(db, inv)
    v = _vendor(db)
    dn = _dn(db, _bill(db, v))
    for kw in ({"credit_note_id": cn.id}, {"debit_note_id": dn.id}):
        m = StockMovement(
            product_id=iln.product_id,
            warehouse_id=main_warehouse(db).id,
            type="manual_adjustment",
            qty=D(1),
            unit_cost=D(5),
            **kw,
        )
        db.add(m)
        db.flush()


def test_note_line_serials(db):
    v = _vendor(db)
    bill = _bill(db, v)
    bl = _bill_line(db, bill)
    _, inv, iln = _inv_line(db)
    cn = _cn(db, inv)
    cl = CreditNoteLine(
        credit_note_id=cn.id,
        invoice_line_id=iln.id,
        product_id=iln.product_id,
        qty=D(1),
        unit_taxable=D(1),
        gst_rate=D(18),
        position=1,
    )
    dn = _dn(db, bill)
    dl = DebitNoteLine(
        debit_note_id=dn.id,
        bill_line_id=bl.id,
        product_id=bl.product_id,
        qty=D(1),
        unit_taxable=D(1),
        gst_rate=D(18),
        position=1,
    )
    db.add_all([cl, dl])
    db.flush()
    u = SerialUnit(
        product_id=bl.product_id, serial="R1", purchase_invoice_line_id=bl.id
    )
    db.add(u)
    db.flush()
    db.add_all(
        [
            CreditNoteLineSerial(credit_note_line_id=cl.id, serial_unit_id=u.id),
            DebitNoteLineSerial(debit_note_line_id=dl.id, serial_unit_id=u.id),
        ]
    )
    db.flush()
    # once per line
    _rejects(db, CreditNoteLineSerial(credit_note_line_id=cl.id, serial_unit_id=u.id))
    _rejects(db, DebitNoteLineSerial(debit_note_line_id=dl.id, serial_unit_id=u.id))
    # the link rows go with their line
    db.delete(cl)
    db.delete(dl)
    db.flush()
    db.expire_all()
    for m in (CreditNoteLineSerial, DebitNoteLineSerial):
        assert db.scalars(select(m).where(m.serial_unit_id == u.id)).all() == []
    # serial_units carries no note columns
    assert not {"credit_note_line_id", "returned_by_debit_note_line_id"} & set(
        SerialUnit.__table__.columns.keys()
    )


def test_customer_credit_note_payment_kind(db):
    o, inv, _ = _inv_line(db)
    cn = _cn(db, inv)

    def pay(**kw):
        kw.setdefault("amount", D(10))
        return CustomerPayment(
            number=f"CNP-{uuid.uuid4().hex[:8]}",
            customer_id=o.customer_id,
            payment_date=TODAY,
            **kw,
        )

    p = pay(kind="credit_note", credit_note_id=cn.id)  # mode NULL allowed
    db.add(p)
    db.flush()
    assert p.mode is None
    _rejects(db, pay(kind="credit_note"))  # needs the note
    _rejects(db, pay(kind="receipt", mode="cash", credit_note_id=cn.id))
    _rejects(db, pay(kind="receipt"))  # still needs a mode


def test_vendor_debit_note_payment_kind(db):
    v = _vendor(db)
    dn = _dn(db, _bill(db, v))

    def pay(**kw):
        return VendorPayment(
            number=f"DNP-{uuid.uuid4().hex[:8]}",
            vendor_id=v.id,
            payment_date=TODAY,
            amount=D(10),
            **kw,
        )

    p = pay(kind="debit_note", debit_note_id=dn.id)
    db.add(p)
    db.flush()
    assert p.mode is None
    _rejects(db, pay(kind="debit_note"))
    _rejects(db, pay(kind="payment", mode="cash", debit_note_id=dn.id))
    _rejects(db, pay(kind="payment"))


def test_number_prefixes(db):
    assert next_number(db, "credit_note", TODAY) == "CN/26-27/00001"
    assert next_number(db, "debit_note", TODAY) == "DN/26-27/00001"


def test_default_roles_get_note_perms(db, seeded):  # noqa: F811
    def codes(name, mod):
        role = db.scalar(select(Role).where(Role.name == name))
        return {p.code for p in role.permissions if p.code.startswith(f"{mod}.")}

    for mod, owner in (
        ("credit_notes", "Sales Manager"),
        ("debit_notes", "Purchase Manager"),
    ):
        assert len(codes("Admin", mod)) == 7
        assert len(codes(owner, mod)) == 7
        assert codes("Accountant", mod) == {f"{mod}.view", f"{mod}.create"}
    assert codes("Purchase Manager", "credit_notes") == set()
    assert codes("Sales Manager", "debit_notes") == set()
    assert codes("Employee", "credit_notes") == set()


def test_migration_0028_up_down_up():
    tables = {
        "credit_notes",
        "credit_note_lines",
        "credit_note_line_serials",
        "debit_notes",
        "debit_note_lines",
        "debit_note_line_serials",
    }
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0027")
        engine = create_engine(url)

        def one(sql, **p):
            with engine.begin() as c:
                res = c.execute(text(sql), p)
                return res.all() if res.returns_rows else []

        def role_codes(role):
            return {
                r[0]
                for r in one(
                    "SELECT p.code FROM role_permissions rp "
                    "JOIN permissions p ON p.id = rp.permission_id "
                    "JOIN roles r ON r.id = rp.role_id WHERE r.name = :n",
                    n=role,
                )
            }

        for n in ("Sales Manager", "Purchase Manager", "Accountant", "Admin"):
            one(
                "INSERT INTO roles (id, name, is_system) VALUES (:i, :n, true)",
                i=uuid.uuid4(),
                n=n,
            )
        one(
            "INSERT INTO roles (id, name, is_system) VALUES (:i, 'Custom SM', false)",
            i=uuid.uuid4(),
        )
        try:
            command.upgrade(cfg, "0028")
            insp = inspect(engine)
            assert tables <= set(insp.get_table_names())
            assert len(role_codes("Admin")) == 14
            assert len(role_codes("Sales Manager")) == 7
            assert role_codes("Purchase Manager") == {
                f"debit_notes.{a}"
                for a in (
                    "view",
                    "create",
                    "edit",
                    "delete",
                    "approve",
                    "export",
                    "download",
                )
            }
            assert role_codes("Accountant") == {
                "credit_notes.view", "credit_notes.create",
                "debit_notes.view", "debit_notes.create",
            }  # fmt: skip
            assert role_codes("Custom SM") == set()
            cols = {c["name"] for c in insp.get_columns("serial_units")}
            assert not {"credit_note_line_id", "returned_by_debit_note_line_id"} & cols
            assert {
                c["name"] for c in insp.get_columns("credit_note_line_serials")
            } == {"id", "credit_note_line_id", "serial_unit_id"}
            assert {c["name"] for c in insp.get_columns("debit_note_line_serials")} == {
                "id",
                "debit_note_line_id",
                "serial_unit_id",
            }
            mcols = {c["name"] for c in insp.get_columns("stock_movements")}
            assert {"credit_note_id", "debit_note_id"} <= mcols
            assert "credit_note_id" in {
                c["name"] for c in insp.get_columns("customer_payments")
            }
            assert "debit_note_id" in {
                c["name"] for c in insp.get_columns("vendor_payments")
            }

            command.downgrade(cfg, "0027")
            insp = inspect(engine)
            assert not tables & set(insp.get_table_names())
            assert role_codes("Admin") == set()
            assert not one(
                "SELECT 1 FROM permissions WHERE code LIKE 'credit\\_notes.%' "
                "OR code LIKE 'debit\\_notes.%'"
            )
            assert "credit_note_id" not in {
                c["name"] for c in insp.get_columns("customer_payments")
            }

            command.upgrade(cfg, "0028")
            assert tables <= set(inspect(engine).get_table_names())
            assert len(role_codes("Admin")) == 14
        finally:
            engine.dispose()
