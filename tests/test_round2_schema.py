"""Round 2 foundation: migration 0025, vendor payment / settlement / opening
tables, terms and bank fields, due dates."""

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
from app.accounting.models import Account
from app.accounting.posting import SOURCE_TYPES
from app.customers.models import Customer
from app.numbering.service import next_number
from app.openings.models import PartyOpeningBalance
from app.payments.models import (
    ALLOC_TARGETS as C_TARGETS,
)
from app.payments.models import (
    PAYMENT_KINDS,
    CustomerPayment,
    PaymentAllocation,
)
from app.purchases.models import PurchaseInvoice
from app.rbac.permissions import IN_USE_MODULES
from app.settlements.models import DocumentSettlement
from app.vendor_payments.models import (
    ALLOC_SOURCES,
    ALLOC_TARGETS,
    VendorPayment,
    VendorPaymentAllocation,
    VendorPaymentMove,
)
from app.vendors.models import Vendor
from tests.purchase_fixtures import URL, sample1, upload
from tests.test_invoices_issue import (  # noqa: F401
    confirmed,
    draft,
    fixed_today,
    issue,
)
from tests.test_posting_purchases import _confirm
from tests.test_quotations import seeded  # noqa: F401

API_DIR = Path(__file__).resolve().parent.parent
D = Decimal


def _vendor(db, **kw) -> Vendor:
    v = Vendor(name=f"Vendor {uuid.uuid4().hex[:6]}", **kw)
    db.add(v)
    db.flush()
    return v


def _bill(db, vendor, number="PI-1") -> PurchaseInvoice:
    b = PurchaseInvoice(
        number=f"{number}-{uuid.uuid4().hex[:6]}",
        status="confirmed",
        vendor_id=vendor.id,
        invoice_date=date(2026, 12, 1),
        grand_total=D("1000.00"),
        created_by=_user(db),
    )
    db.add(b)
    db.flush()
    return b


def _user(db):
    from app.auth.service import create_user

    return create_user(db, f"u{uuid.uuid4().hex[:6]}@x.com", "U", "x" * 12).id


def _vpay(vendor, **kw) -> VendorPayment:
    kw.setdefault("mode", "cash")
    kw.setdefault("amount", D("100.00"))
    kw.setdefault("number", f"VPAY-{uuid.uuid4().hex[:8]}")
    return VendorPayment(vendor_id=vendor.id, payment_date=date(2026, 12, 6), **kw)


def _rejects(db, obj):
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(obj)
        db.flush()


def test_constants():
    assert ALLOC_TARGETS == ("bill", "opening", "advance")
    assert ALLOC_SOURCES == (
        "manual",
        "auto_confirm",
        "bill_cancel",
        "apply_advance",
        "reallocate",
        "payment_cancel",
    )
    assert C_TARGETS == ("order", "invoice", "credit", "opening")
    assert PAYMENT_KINDS == ("receipt", "refund", "opening", "credit_note")
    assert {
        "vendor_payment",
        "vendor_payment_move",
        "party_opening",
        "settlement",
    } <= set(SOURCE_TYPES)


def test_tables_and_checks(db):
    v = _vendor(db)
    bill = _bill(db, v)
    p = _vpay(v)
    db.add(p)
    db.flush()
    assert p.kind == "payment" and p.status == "active"

    for target, bid in (("bill", bill.id), ("opening", None), ("advance", None)):
        db.add(
            VendorPaymentAllocation(
                payment_id=p.id,
                target=target,
                purchase_invoice_id=bid,
                amount=D(10),
                source="manual",
            )
        )
    db.add(
        VendorPaymentMove(
            payment_id=p.id,
            from_target="advance",
            to_target="bill",
            to_bill_id=bill.id,
            amount=D(5),
            source="apply_advance",
        )
    )
    db.add(
        VendorPaymentMove(
            payment_id=p.id, to_target="advance", amount=D(1), source="manual"
        )
    )
    db.add(
        VendorPaymentMove(
            payment_id=p.id, from_target="advance", amount=D(1), source="payment_cancel"
        )
    )
    db.flush()

    def alloc(**kw):
        base = {
            "payment_id": p.id,
            "target": "advance",
            "purchase_invoice_id": None,
            "amount": D(1),
            "source": "manual",
        }
        return VendorPaymentAllocation(**{**base, **kw})

    _rejects(db, alloc(target="bill"))  # bill without a bill id
    _rejects(db, alloc(target="advance", purchase_invoice_id=bill.id))
    _rejects(db, alloc(target="opening", purchase_invoice_id=bill.id))
    _rejects(db, alloc(amount=D(0)))
    _rejects(db, alloc(amount=D("-1")))
    _rejects(db, alloc(source="bogus"))
    _rejects(db, alloc(target="credit"))
    _rejects(
        db,
        VendorPaymentMove(
            payment_id=p.id,
            from_target="bill",
            to_target="advance",
            amount=D(1),
            source="reallocate",
        ),
    )
    _rejects(
        db,
        VendorPaymentMove(
            payment_id=p.id,
            from_bill_id=bill.id,
            to_target="advance",
            amount=D(1),
            source="reallocate",
        ),
    )

    # payments
    for bad in (D(0), D("-1")):
        _rejects(db, _vpay(v, amount=bad))
    _rejects(db, _vpay(v, mode="card"))
    _rejects(db, _vpay(v, mode=None))  # mode only optional for 'opening'
    _rejects(db, _vpay(v, kind="refund"))
    _rejects(db, _vpay(v, status="void"))
    _rejects(db, _vpay(v, number=p.number))
    db.add(_vpay(v, kind="opening", mode=None))
    db.flush()

    # settlements
    for doc_type in ("purchase_invoice", "sales_invoice"):
        db.add(DocumentSettlement(doc_type=doc_type, doc_id=uuid.uuid4(), amount=D(5)))
    db.flush()
    s = DocumentSettlement(
        doc_type="purchase_invoice", doc_id=uuid.uuid4(), amount=D(5)
    )
    assert s.status is None  # server default applies on insert
    db.add(s)
    db.flush()
    db.refresh(s)
    assert s.status == "active"
    _rejects(db, DocumentSettlement(doc_type="x", doc_id=uuid.uuid4(), amount=D(5)))
    _rejects(
        db,
        DocumentSettlement(doc_type="sales_invoice", doc_id=uuid.uuid4(), amount=D(0)),
    )
    _rejects(
        db,
        DocumentSettlement(
            doc_type="sales_invoice", doc_id=uuid.uuid4(), amount=D(1), status="gone"
        ),
    )

    # openings: one per party
    db.add(
        PartyOpeningBalance(
            party_type="vendor",
            party_id=v.id,
            as_of=date(2026, 4, 1),
            amount=D(50),
            direction="we_owe",
        )
    )
    db.flush()

    def opening(**kw):
        base = {
            "party_type": "vendor",
            "party_id": uuid.uuid4(),
            "as_of": date(2026, 4, 1),
            "amount": D(50),
            "direction": "advance",
        }
        return PartyOpeningBalance(**{**base, **kw})

    _rejects(db, opening(party_id=v.id))  # one opening per party
    _rejects(db, opening(direction="they_owe"))  # not a vendor direction
    _rejects(db, opening(party_type="customer", direction="advance"))
    _rejects(db, opening(direction="owed"))
    _rejects(db, opening(party_type="supplier"))
    _rejects(db, opening(amount=D(0)))
    db.add(opening(party_type="customer", direction="credit"))
    db.flush()


def test_customer_opening_kind_and_target(db):
    c = Customer(
        client_id=f"C{uuid.uuid4().hex[:8]}",
        customer_type="company",
        company_name="Acme",
        gst_registration_type="regular",
    )
    db.add(c)
    db.flush()
    pay = CustomerPayment(
        number=f"OB-{uuid.uuid4().hex[:6]}",
        kind="opening",
        customer_id=c.id,
        payment_date=date(2026, 4, 1),
        mode=None,
        amount=D(10),
    )
    db.add(pay)
    db.flush()
    db.add(
        PaymentAllocation(
            payment_id=pay.id, target="opening", amount=D(5), source="manual"
        )
    )
    db.flush()
    _rejects(
        db,
        CustomerPayment(
            number="X-1",
            customer_id=c.id,
            payment_date=date(2026, 4, 1),
            mode=None,
            amount=D(1),
        ),
    )  # a receipt still needs a mode
    _rejects(
        db,
        PaymentAllocation(
            payment_id=pay.id,
            target="opening",
            amount=D(5),
            source="manual",
            sales_order_id=uuid.uuid4(),
        ),
    )


def test_doc_prefixes(db):
    assert next_number(db, "vendor_payment", date(2026, 12, 6)) == "VPAY/26-27/00001"
    assert next_number(db, "opening_balance", date(2026, 12, 6)) == "OB/26-27/00001"


def test_new_accounts(db):
    rows = {
        a.code: a
        for a in db.scalars(select(Account).where(Account.code.in_(["4200", "5300"])))
    }
    assert rows["4200"].type == "income" and rows["4200"].name == "Discount Received"
    assert rows["5300"].type == "expense" and rows["5300"].name == "Discount Allowed"
    assert all(a.is_system for a in rows.values())


def test_vendor_payments_in_use_module():
    assert "vendor_payments" in IN_USE_MODULES


def test_bill_due_date_from_terms(pclient, padmin, db, fake):
    _vendor(db, gstin="07AADCD9156G1ZJ", payment_terms_days=30)
    db.commit()
    iid = _upload_confirm(pclient, padmin, fake)
    assert db.get(PurchaseInvoice, uuid.UUID(iid)).due_date == date(2026, 12, 2)
    # the API returns it on the detail and the list
    assert (
        pclient.get(f"{URL}/{iid}", headers=padmin).json()["due_date"] == "2026-12-02"
    )
    rows = pclient.get(URL, headers=padmin).json()["items"]
    assert {r["id"]: r["due_date"] for r in rows}[iid] == "2026-12-02"


def _upload_confirm(pclient, padmin, fake, **kw):
    fake.result = sample1().model_copy(update=kw)
    b = upload(pclient, padmin).json()
    r = _confirm(pclient, padmin, b["id"])
    assert r.status_code == 200, r.text
    return b["id"]


def test_bill_due_date_extracted_wins_and_none(pclient, padmin, db, fake):
    _vendor(db, gstin="07AADCD9156G1ZJ", payment_terms_days=30)
    db.commit()
    iid = _upload_confirm(pclient, padmin, fake, due_date="2026-11-20")
    assert db.get(PurchaseInvoice, uuid.UUID(iid)).due_date == date(2026, 11, 20)
    assert (
        pclient.get(f"{URL}/{iid}", headers=padmin).json()["due_date"] == "2026-11-20"
    )


def test_bill_due_date_null_without_terms(pclient, padmin, db, fake):
    iid = _upload_confirm(pclient, padmin, fake)
    assert db.get(PurchaseInvoice, uuid.UUID(iid)).due_date is None
    assert pclient.get(f"{URL}/{iid}", headers=padmin).json()["due_date"] is None


def test_invoice_due_date_from_terms(client, db, ctx, fixed_today):  # noqa: F811
    e = confirmed(client, db, ctx)
    e.c.payment_terms_days = 15
    db.commit()
    d = draft(client, ctx, e)
    r = issue(client, ctx, d["id"], "2026-12-01")
    assert r.status_code == 200, r.text
    from app.invoices.models import SalesInvoice

    inv = db.get(SalesInvoice, uuid.UUID(d["id"]))
    db.refresh(inv)
    assert inv.due_date == date(2026, 12, 16)
    api = client.get(f"/api/crm/sales-invoices/{d['id']}", headers=ctx.hdr).json()
    assert api["due_date"] == "2026-12-16"
    rows = client.get("/api/crm/sales-invoices", headers=ctx.hdr).json()["items"]
    assert {r["id"]: r["due_date"] for r in rows}[d["id"]] == "2026-12-16"

    e2 = confirmed(client, db, ctx)  # no terms
    d2 = draft(client, ctx, e2)
    assert issue(client, ctx, d2["id"], "2026-12-01").status_code == 200
    inv2 = db.get(SalesInvoice, uuid.UUID(d2["id"]))
    db.refresh(inv2)
    assert inv2.due_date is None
    api2 = client.get(f"/api/crm/sales-invoices/{d2['id']}", headers=ctx.hdr).json()
    assert api2["due_date"] is None


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    from tests.helpers_sales import make_ctx

    return make_ctx(client, db)


def test_vendor_and_customer_fields_api(pclient, padmin, db):
    v = _vendor(db)
    db.commit()
    body = {
        "payment_terms_days": 45,
        "bank_account_name": " Acme Ltd ",
        "bank_account_number": "1234567890",
        "bank_ifsc": "hdfc0001234",
        "bank_name": "HDFC Bank",
        "bank_upi": "acme@hdfc",
    }
    r = pclient.patch(f"/api/crm/vendors/{v.id}", headers=padmin, json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["payment_terms_days"] == 45
    assert out["bank_account_name"] == "Acme Ltd"
    assert out["bank_ifsc"] == "HDFC0001234"
    assert pclient.get(f"/api/crm/vendors/{v.id}", headers=padmin).json()[
        "bank_upi"
    ] == ("acme@hdfc")
    bad = pclient.patch(
        f"/api/crm/vendors/{v.id}", headers=padmin, json={"bank_ifsc": "X1"}
    )
    assert bad.status_code == 422
    neg = pclient.patch(
        f"/api/crm/vendors/{v.id}", headers=padmin, json={"payment_terms_days": -1}
    )
    assert neg.status_code == 422
    clr = pclient.patch(
        f"/api/crm/vendors/{v.id}",
        headers=padmin,
        json={"payment_terms_days": None, "bank_upi": ""},
    )
    assert clr.json()["payment_terms_days"] is None and clr.json()["bank_upi"] is None

    c = pclient.post(
        "/api/crm/customers",
        headers=padmin,
        json={
            "customer_type": "company",
            "company_name": "Acme",
            "payment_terms_days": 21,
        },
    )
    assert c.status_code == 201, c.text
    assert c.json()["payment_terms_days"] == 21
    cid = c.json()["id"]
    r = pclient.patch(
        f"/api/crm/customers/{cid}", headers=padmin, json={"payment_terms_days": 7}
    )
    assert r.json()["payment_terms_days"] == 7
    r = pclient.patch(
        f"/api/crm/customers/{cid}", headers=padmin, json={"other_details": "x"}
    )
    assert r.json()["payment_terms_days"] == 7  # untouched
    r = pclient.patch(
        f"/api/crm/customers/{cid}", headers=padmin, json={"payment_terms_days": None}
    )
    assert r.json()["payment_terms_days"] is None
    r = pclient.patch(
        f"/api/crm/customers/{cid}", headers=padmin, json={"payment_terms_days": 9999}
    )
    assert r.status_code == 422


def test_default_roles_get_vendor_payment_perms(db, seeded):  # noqa: F811
    from app.rbac.models import Role

    want = {f"vendor_payments.{a}" for a in ("view", "create", "delete", "download")}
    for name in ("Purchase Manager", "Accountant"):
        role = db.scalar(select(Role).where(Role.name == name))
        got = {
            p.code for p in role.permissions if p.code.startswith("vendor_payments.")
        }
        assert got == want, name


def test_migration_0025_up_down_up():
    tables = {
        "vendor_payments",
        "vendor_payment_allocations",
        "vendor_payment_moves",
        "party_opening_balances",
        "document_settlements",
    }
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0024")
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

        pm, acc, custom, adm = (uuid.uuid4() for _ in range(4))
        try:
            for rid, name, system in (
                (pm, "Purchase Manager", True),
                (acc, "Accountant", True),
                (adm, "Admin", True),
                (custom, "Purchase Manager", False),
            ):
                one(
                    "INSERT INTO roles (id, name, is_system) VALUES (:i, :n, :s)",
                    i=rid,
                    n=name if system else "Custom PM",
                    s=system,
                )
            vid = uuid.uuid4()
            one("INSERT INTO vendors (id, name) VALUES (:i, 'V')", i=vid)
            command.upgrade(cfg, "0025")
            assert tables <= set(inspect(engine).get_table_names())
            want = {
                f"vendor_payments.{a}" for a in ("view", "create", "delete", "download")
            }
            assert role_codes("Purchase Manager") == want
            assert role_codes("Accountant") == want
            assert role_codes("Custom PM") == set()
            all_vp = {
                f"vendor_payments.{a}"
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
            assert role_codes("Admin") == all_vp
            assert {
                r[0]
                for r in one("SELECT code FROM accounts WHERE code IN ('4200','5300')")
            } == {
                "4200",
                "5300",
            }
            cols = {c["name"] for c in inspect(engine).get_columns("vendors")}
            assert {"payment_terms_days", "bank_ifsc", "bank_upi"} <= cols
            assert "due_date" in {
                c["name"] for c in inspect(engine).get_columns("sales_invoices")
            }

            command.downgrade(cfg, "0024")
            assert not tables & set(inspect(engine).get_table_names())
            assert role_codes("Purchase Manager") == set()
            assert role_codes("Admin") == set()
            assert not one("SELECT 1 FROM accounts WHERE code IN ('4200','5300')")
            assert not one(
                "SELECT 1 FROM permissions WHERE code LIKE 'vendor\\_payments.%'"
            )
            assert "payment_terms_days" not in {
                c["name"] for c in inspect(engine).get_columns("customers")
            }
            command.upgrade(cfg, "0025")
            assert tables <= set(inspect(engine).get_table_names())
            assert role_codes("Accountant") == want
            assert role_codes("Admin") == all_vp
        finally:
            engine.dispose()
