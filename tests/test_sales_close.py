"""Close remaining on a partly invoiced sales order."""

import pytest
from sqlalchemy import select

from app.audit.models import AuditLog
from app.sales.models import SalesOrder
from tests.helpers_sales import (
    SO,
    assert_reservation_invariant,
    balance,
    make_ctx,
)
from tests.test_invoices_issue import (  # noqa: F401
    confirmed,
    draft,
    fixed_today,
    get_order,
    issue,
)
from tests.test_quotations import seeded  # noqa: F401
from tests.test_rbac import _hdr, _make
from tests.test_sales_orders import _act


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def close(client, hdr, oid, reason="Customer doesn't need the rest"):
    body = {"reason": reason} if reason is not None else None
    return _act(client, hdr, oid, "close", body)


def test_close_releases_and_freezes(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5", stock="10")
    issue(client, ctx, draft(client, ctx, e, "2")["id"])
    before = get_order(client, ctx, e.o["id"])
    assert before["lines"][0]["reserved_qty"] == "3.000"
    r = close(client, ctx.hdr, e.o["id"], "  No longer needed ")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "closed"
    assert j["close_reason"] == "No longer needed" and j["closed_at"] is not None
    assert j["lines"][0]["reserved_qty"] == "0.000"
    assert j["lines"][0]["can_invoice_now"] == "0.000"
    assert j["grand_total"] == before["grand_total"]
    assert j["lines"][0]["qty"] == before["lines"][0]["qty"]
    assert j["invoiced_total"] == before["invoiced_total"]
    assert balance(db, e.p.id).reserved == 0
    body = {"lines": [{"sales_order_line_id": e.line["id"], "qty": "1"}]}
    r = client.post(f"{SO}/{e.o['id']}/invoices", headers=ctx.hdr, json=body)
    assert r.status_code == 409
    acts = [a.action for a in db.scalars(select(AuditLog))]
    assert "sales_order.closed" in acts
    assert_reservation_invariant(db)


def test_close_only_partly_invoiced(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    r = close(client, ctx.hdr, e.o["id"])
    assert r.status_code == 409
    issue(client, ctx, draft(client, ctx, e, "5")["id"])
    assert close(client, ctx.hdr, e.o["id"]).status_code == 409  # invoiced
    e2 = confirmed(client, db, ctx, qty="5")
    issue(client, ctx, draft(client, ctx, e2, "1")["id"])
    assert close(client, ctx.hdr, e2.o["id"], None).status_code == 422
    assert close(client, ctx.hdr, e2.o["id"], "  ").status_code == 422
    draft(client, ctx, e2, "1")
    r = close(client, ctx.hdr, e2.o["id"])
    assert r.status_code == 409
    assert r.json()["detail"] == "Finish or delete the draft invoice first"
    assert db.get(SalesOrder, e2.o["id"]).status == "partly_invoiced"


def test_close_needs_sales_edit(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    issue(client, ctx, draft(client, ctx, e, "1")["id"])
    _make(db, "acc4@x.com", ["Accountant"])
    r = close(client, _hdr(client, "acc4@x.com"), e.o["id"])
    assert r.status_code == 403
    _make(db, "se4@x.com", ["Sales Executive"])  # sales.create only
    assert close(client, _hdr(client, "se4@x.com"), e.o["id"]).status_code == 403
