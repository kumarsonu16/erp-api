"""Review fixes for sales invoices: order edits vs invoice lines, status
recompute, split PUT, customer / seller snapshots, nullable draft date,
back-dating bound, serial guards, draft warnings, open orders on product."""

import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.invoices import service as svc
from app.invoices.models import SalesInvoice
from app.invoices.schemas import InvoiceIn
from app.sales import orders as osvc
from app.sales.models import SalesOrder, SalesOrderLine
from app.serials.models import SerialUnit
from tests.helpers_sales import SO, assert_reservation_invariant, make_ctx, stock_in
from tests.test_invoices_cancel import cancel
from tests.test_invoices_issue import (  # noqa: F401
    INV,
    _hsn_code,
    confirmed,
    draft,
    fixed_today,
    get_order,
    issue,
    serial_units,
    serialized_product,
)
from tests.test_quotations import (  # noqa: F401
    _body,
    _customer,
    _ln,
    _product,
    seeded,
)
from tests.test_rbac import _hdr, _make
from tests.test_sales_orders import _act, _order

D = Decimal


@pytest.fixture
def ctx(client, db, seeded):  # noqa: F811
    return make_ctx(client, db)


def two_lines(client, db, ctx):
    c = _customer(db, name=f"Cust {uuid.uuid4().hex[:6]}")
    p1 = _product(db, name="Disk", hsn=_hsn_code(db))
    p2 = _product(db, name="RAM", hsn=_hsn_code(db))
    stock_in(db, p1, "10", "500")
    stock_in(db, p2, "10", "500")
    o = _order(client, ctx, c, [_ln(p1, "3"), _ln(p2, "3")])
    o = _act(client, ctx.hdr, o["id"], "confirm").json()
    return SimpleNamespace(c=c, p1=p1, p2=p2, o=o, l1=o["lines"][0], l2=o["lines"][1])


def put_order(client, ctx, e, lines):
    return client.put(f"{SO}/{e.o['id']}", headers=ctx.hdr, json=_body(e.c, lines))


def inv_body(*lines):
    return {
        "lines": [
            {
                "sales_order_line_id": lid,
                "qty": q,
                "serial_unit_ids": [str(s) for s in ss],
            }
            for lid, q, *rest in lines
            for ss in [rest[0] if rest else []]
        ]
    }


# --- 1. order line on a (cancelled) invoice can't be removed -------------------


def test_removing_line_on_cancelled_invoice_is_422(client, db, ctx):
    e = two_lines(client, db, ctx)
    d = client.post(
        f"{SO}/{e.o['id']}/invoices", headers=ctx.hdr, json=inv_body((e.l1["id"], "1"))
    ).json()
    assert issue(client, ctx, d["id"]).status_code == 200
    assert cancel(client, ctx, d["id"]).status_code == 200
    assert get_order(client, ctx, e.o["id"])["status"] == "confirmed"
    msg = "Line 1 is on invoice INV/26-27/00001 and can't be removed"
    # by id: line 1 left out
    r = put_order(client, ctx, e, [_ln(e.p2, "3", id=e.l2["id"])])
    assert r.status_code == 422 and r.json()["detail"] == msg
    # id-less re-match: no stored line of p1 is claimed
    r = put_order(client, ctx, e, [_ln(e.p2, "3")])
    assert r.status_code == 422 and r.json()["detail"] == msg
    # id-less with the line's product swapped for another one
    other = _product(db, name="Cable")
    r = put_order(client, ctx, e, [_ln(other, "1"), _ln(e.p2, "3")])
    assert r.status_code == 422 and r.json()["detail"] == msg
    # keeping it (id-less, same product) is fine
    r = put_order(client, ctx, e, [_ln(e.p1, "3"), _ln(e.p2, "2")])
    assert r.status_code == 200, r.text
    assert r.json()["lines"][0]["id"] == e.l1["id"]
    assert_reservation_invariant(db)


def test_invoice_ref_check_names_a_draft(db, client, ctx):
    e = two_lines(client, db, ctx)
    client.post(
        f"{SO}/{e.o['id']}/invoices", headers=ctx.hdr, json=inv_body((e.l1["id"], "1"))
    )
    line = db.get(SalesOrderLine, e.l1["id"])
    with pytest.raises(osvc.OrderError) as ex:
        osvc.check_invoice_refs(db, [line])
    assert str(ex.value) == "Line 1 is on a draft invoice and can't be removed"


# --- 2. update_order recomputes status -----------------------------------------


def test_cutting_order_to_invoiced_qty_marks_invoiced(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    assert issue(client, ctx, draft(client, ctx, e, "2")["id"]).status_code == 200
    assert get_order(client, ctx, e.o["id"])["status"] == "partly_invoiced"
    r = put_order(client, ctx, e, [_ln(e.p, "2", price="1000", id=e.line["id"])])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "invoiced"
    assert r.json()["lines"][0]["reserved_qty"] == "0.000"
    assert_reservation_invariant(db)


# --- 3. split PUT ---------------------------------------------------------------


def test_draft_put_schema_422_loc(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e)
    r = client.put(
        f"{INV}/{d['id']}", headers=ctx.hdr, json=inv_body((e.line["id"], "0"))
    )
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "lines", 0, "qty"]
    # a references-only body on the draft PUT needs lines (schema 422)
    r = client.put(f"{INV}/{d['id']}", headers=ctx.hdr, json={"irn": "x"})
    assert r.status_code == 422
    # references can't be edited on a draft
    r = client.put(f"{INV}/{d['id']}/references", headers=ctx.hdr, json={"irn": "x"})
    assert r.status_code == 409


def test_issued_put_is_draft_only_and_references_endpoint(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e)
    assert issue(client, ctx, d["id"]).status_code == 200
    r = client.put(
        f"{INV}/{d['id']}", headers=ctx.hdr, json=inv_body((e.line["id"], "1"))
    )
    assert r.status_code == 409
    assert r.json()["detail"] == "Invoice is issued; only a draft can be edited"
    r = client.put(
        f"{INV}/{d['id']}/references",
        headers=ctx.hdr,
        json=inv_body((e.line["id"], "1")),
    )
    assert r.status_code == 422
    r = client.put(
        f"{INV}/{d['id']}/references", headers=ctx.hdr, json={"irn": "  abc "}
    )
    assert r.status_code == 200 and r.json()["irn"] == "abc"


# --- 4. customer details refreshed; GSTIN state check --------------------------


def test_customer_snapshot_refreshed_at_create_and_issue(client, db, ctx):
    e = confirmed(client, db, ctx)
    e.c.company_name = "Renamed Pvt Ltd"
    e.c.billing_address = {"line1": "1 New St", "city": "Pune", "state_code": "27"}
    e.c.shipping_address = {"line1": "Dock 4", "city": "Pune", "state_code": "27"}
    db.commit()
    d = draft(client, ctx, e)
    assert d["customer_name"] == "Renamed Pvt Ltd"
    assert d["customer_snapshot"]["billing_address"]["line1"] == "1 New St"
    assert d["ship_to"]["line1"] == "Dock 4"
    assert d["place_of_supply"] == e.o["place_of_supply"]
    e.c.company_name = "Final Name"
    e.c.gstin = "27AAPFU0939F1ZV"
    e.c.shipping_address = None
    db.commit()
    r = issue(client, ctx, d["id"])
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["customer_name"] == "Final Name"
    assert j["customer_snapshot"]["gstin"] == "27AAPFU0939F1ZV"
    assert j["ship_to"]["line1"] == "1 New St"  # billing when no shipping
    assert j["place_of_supply"] == e.o["place_of_supply"]
    assert j["seller_state_code"] == e.o["seller_state_code"]


def test_gstin_state_must_match_place_of_supply(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e)
    e.c.gstin = "29AAPFU0939F1ZV"
    db.commit()
    r = issue(client, ctx, d["id"])
    assert r.status_code == 422
    assert r.json()["detail"] == (
        "Customer GSTIN is for state 29 but this order's place of supply is 27. "
        "Close the remaining items and create a new order for the new state."
    )
    assert db.get(SalesInvoice, d["id"]).number is None


# --- 5. nullable draft date -------------------------------------------------------


def test_draft_date_only_when_sent(client, db, ctx):
    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e)
    assert d["invoice_date"] is None
    assert db.get(SalesInvoice, d["id"]).invoice_date is None
    assert get_order(client, ctx, e.o["id"])["invoices"][0]["invoice_date"] is None
    lst = client.get(INV, headers=ctx.hdr).json()
    assert lst["items"][0]["invoice_date"] is None
    # undated drafts drop out once a date filter is set
    r = client.get(INV, headers=ctx.hdr, params={"date_from": "2026-01-01"})
    assert r.json()["total"] == 0
    assert client.get(f"{INV}/{d['id']}/pdf", headers=ctx.hdr).status_code == 200
    body = inv_body((e.line["id"], "2"))
    r = client.put(
        f"{INV}/{d['id']}", headers=ctx.hdr, json={**body, "invoice_date": "2026-12-01"}
    )
    assert r.json()["invoice_date"] == "2026-12-01"
    r = client.put(f"{INV}/{d['id']}", headers=ctx.hdr, json=body)  # omitted: kept
    assert r.json()["invoice_date"] == "2026-12-01"
    r = client.put(
        f"{INV}/{d['id']}", headers=ctx.hdr, json={**body, "invoice_date": None}
    )
    assert r.json()["invoice_date"] is None
    r = issue(client, ctx, d["id"])
    assert r.status_code == 200 and r.json()["invoice_date"] == "2026-12-05"


def test_preview_without_date(client, db, ctx):
    e = confirmed(client, db, ctx)
    r = client.post(
        f"{INV}/preview",
        headers=ctx.hdr,
        json={**inv_body((e.line["id"], "1")), "sales_order_id": e.o["id"]},
    )
    assert r.status_code == 200 and r.json()["invoice_date"] is None


# --- 6. back-dating bound ---------------------------------------------------------


def test_invoice_date_in_this_or_previous_fy(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    msg = "Invoice date must be in this or the previous financial year"
    body = {**inv_body((e.line["id"], "1")), "invoice_date": "2025-03-31"}
    r = client.post(f"{SO}/{e.o['id']}/invoices", headers=ctx.hdr, json=body)
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"] == msg
    assert r.json()["detail"][0]["loc"] == ["body", "invoice_date"]
    d = draft(client, ctx, e, "1")
    r = issue(client, ctx, d["id"], "2025-03-31")
    assert r.status_code == 422 and r.json()["detail"] == msg
    r = issue(client, ctx, d["id"], "2025-04-01")
    assert r.status_code == 200 and r.json()["number"] == "INV/25-26/00001"


# --- 7. seller snapshot -----------------------------------------------------------


def test_seller_snapshot_frozen_at_issue(client, db, ctx):
    from app.invoices import pdf as pdf_svc

    ctx.prof.gstin = "27AAPFU0939F1ZV"
    ctx.prof.bank_name = "HDFC Bank"
    ctx.prof.upi_id = "acme@hdfc"
    db.commit()
    e = confirmed(client, db, ctx, qty="5")
    d = draft(client, ctx, e)
    assert db.get(SalesInvoice, d["id"]).seller_snapshot is None
    assert issue(client, ctx, d["id"]).status_code == 200
    inv = db.get(SalesInvoice, d["id"])
    snap = inv.seller_snapshot
    assert snap["legal_name"] == "Acme Pvt Ltd" and snap["gstin"] == "27AAPFU0939F1ZV"
    assert snap["state_code"] == "27" and snap["bank_name"] == "HDFC Bank"
    assert snap["upi_id"] == "acme@hdfc"
    ctx.prof.legal_name = "Newco Pvt Ltd"
    ctx.prof.bank_name = "SBI"
    db.commit()
    html = pdf_svc.invoice_html(db, inv)
    assert "Acme Pvt Ltd" in html and "HDFC Bank" in html
    assert "Newco" not in html and "SBI" not in html
    d2 = draft(client, ctx, e, "1")
    html = pdf_svc.invoice_html(db, db.get(SalesInvoice, d2["id"]))
    assert "Newco Pvt Ltd" in html and "SBI" in html


# --- 8. serial edits blocked on issued invoices -----------------------------------


def test_serial_edit_blocked_on_issued_invoice(client, db, ctx):
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["S1", "S2"])
    e = confirmed(client, db, ctx, qty="2", stock=None, p=p)
    d = draft(client, ctx, e, "1", serials=[units["S1"].id])
    url = f"/api/crm/serials/{units['S1'].id}"
    # still a draft: editable
    r = client.patch(url, headers=ctx.hdr, json={"imei": "490154203237518"})
    assert r.status_code == 200, r.text
    assert issue(client, ctx, d["id"]).status_code == 200
    msg = "Serial S1 is on invoice INV/26-27/00001 and can't be changed"
    for body in ({"serial": "S9"}, {"imei": None}):
        r = client.patch(url, headers=ctx.hdr, json=body)
        assert r.status_code == 409 and r.json()["detail"] == msg
    assert client.patch(url, headers=ctx.hdr, json={"notes": "ok"}).status_code == 200


# --- 9. same serial on two lines ---------------------------------------------------


def test_same_serial_on_two_lines_422(client, db, ctx):
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["S1", "S2"])
    c = _customer(db, name=f"Cust {uuid.uuid4().hex[:6]}")
    o = _order(client, ctx, c, [_ln(p, "1"), _ln(p, "1")])
    o = _act(client, ctx.hdr, o["id"], "confirm").json()
    s1 = units["S1"].id
    body = inv_body((o["lines"][0]["id"], "1", [s1]), (o["lines"][1]["id"], "1", [s1]))
    r = client.post(f"{SO}/{o['id']}/invoices", headers=ctx.hdr, json=body)
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "lines", 1, "serial_unit_ids"]
    assert r.json()["detail"][0]["msg"] == "Serial S1 is on another line"


# --- 10. serial status and draft warnings ------------------------------------------


def test_draft_warnings_and_serial_status(client, db, ctx):
    p = serialized_product(db)
    units = serial_units(client, db, ctx, p, ["S1", "S2"])
    e = confirmed(client, db, ctx, qty="2", stock=None, p=p)
    d = draft(client, ctx, e, "1", serials=[units["S1"].id])
    units["S1"].status = "defective"
    db.commit()
    j = client.get(f"{INV}/{d['id']}", headers=ctx.hdr).json()
    assert j["lines"][0]["serials"][0]["status"] == "defective"
    codes = {w["code"]: w for w in j["warnings"]}
    assert codes["serial_unavailable"]["message"] == "Line 1: serial S1 is not in stock"
    # short + no HSN on a quantity product
    e2 = confirmed(client, db, ctx, qty="5", stock="3", p=_product(db, name="Bare"))
    d2 = draft(client, ctx, e2, "5")
    w = {x["code"]: x for x in d2["warnings"]}
    assert w["short"]["message"] == "Line 1: only 3 can be invoiced now"
    assert w["short"]["line_no"] == 1
    assert "no_hsn" in w


def test_issued_has_no_draft_warnings(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    d = draft(client, ctx, e, "2")
    j = issue(client, ctx, d["id"]).json()
    assert j["warnings"] == []


# --- 11. product open orders show remaining ----------------------------------------


def test_product_open_orders_show_remaining(client, db, ctx):
    e = confirmed(client, db, ctx, qty="5")
    assert issue(client, ctx, draft(client, ctx, e, "2")["id"]).status_code == 200
    d = client.get(f"/api/crm/products/{e.p.id}", headers=ctx.hdr).json()
    assert [(x["number"], x["qty"]) for x in d["open_orders"]] == [
        (e.o["number"], "3.000")
    ]


# --- 12. create_draft maps only the draft index ------------------------------------


def test_create_draft_reraises_other_integrity_errors(client, db, ctx, monkeypatch):
    e = confirmed(client, db, ctx)
    from app.auth.models import User

    o = db.get(SalesOrder, e.o["id"])
    user = db.get(User, o.created_by)
    data = InvoiceIn.model_validate(inv_body((e.line["id"], "1")))

    def boom(*a, **k):
        raise IntegrityError("x", {}, Exception("ck_other"))

    monkeypatch.setattr(svc, "_save_lines", boom)
    with pytest.raises(IntegrityError):
        svc.create_draft(db, user, o, data)
    db.rollback()
    monkeypatch.undo()
    monkeypatch.setattr(svc, "today_ist", lambda: date(2026, 12, 5))
    # a draft created behind the pre-check's back hits the unique index
    assert draft(client, ctx, e)["status"] == "draft"
    monkeypatch.setattr(osvc, "open_draft_invoice_id", lambda db, oid: None)
    with pytest.raises(svc.InvoiceError) as ex:
        svc.create_draft(db, user, db.get(SalesOrder, e.o["id"]), data)
    assert str(ex.value) == svc.DRAFT_EXISTS


# --- 13. purchase cancel blocked by a draft-picked serial ----------------------------


def test_purchase_cancel_blocked_by_draft_serial(pclient, padmin, db, fake):
    from tests.test_purchase_cancel import _cancel, _with_serials

    b, p = _with_serials(pclient, padmin, db, fake)
    sctx = make_ctx(pclient, db)
    p.hsn_code_id = _hsn_code(db).id
    db.commit()
    c = _customer(db, name=f"Cust {uuid.uuid4().hex[:6]}")
    o = _order(pclient, sctx, c, [_ln(p, "1")])
    o = _act(pclient, sctx.hdr, o["id"], "confirm").json()
    u = db.scalars(select(SerialUnit).where(SerialUnit.serial == "ABC123")).one()
    r = pclient.post(
        f"{SO}/{o['id']}/invoices",
        headers=sctx.hdr,
        json=inv_body((o["lines"][0]["id"], "1", [u.id])),
    )
    assert r.status_code == 201, r.text
    r = _cancel(pclient, padmin, b["id"], "Wrong bill")
    assert r.status_code == 409
    assert r.json()["detail"] == (
        f"Serial ABC123 is picked on a draft invoice for {o['number']}; "
        "remove it there first"
    )


# --- 15. leftovers -----------------------------------------------------------------


def test_cancel_closed_order_message(client, db, ctx):
    c, p = _customer(db), _product(db)
    o = _order(client, ctx, c, [_ln(p)])
    db.get(SalesOrder, o["id"]).status = "closed"
    db.commit()
    r = _act(client, ctx.hdr, o["id"], "cancel", {"reason": "x"})
    assert r.status_code == 409
    assert r.json()["detail"] == "Order is closed and can't be cancelled"


def test_bank_text_blank_is_null(client, db, ctx):
    r = client.put(
        "/api/crm/company",
        headers=ctx.hdr,
        json={
            "legal_name": "Acme Pvt Ltd",
            "state_code": "27",
            "bank_account_name": "  ",
            "bank_name": "",
            "bank_account_number": " ",
            "bank_branch": "",
        },
    )
    assert r.status_code == 200, r.text
    j = r.json()
    for f in ("bank_account_name", "bank_name", "bank_account_number", "bank_branch"):
        assert j[f] is None, f


def test_references_permission(client, db, ctx):
    from app.rbac.models import Permission, Role

    e = confirmed(client, db, ctx)
    d = draft(client, ctx, e)
    assert issue(client, ctx, d["id"]).status_code == 200
    perms = list(
        db.scalars(
            select(Permission).where(
                Permission.code.in_(["invoices.create", "invoices.view"])
            )
        )
    )
    db.add(Role(name="Biller2", permissions=perms))
    db.commit()
    _make(db, "biller2@x.com", ["Biller2"])
    bh = _hdr(client, "biller2@x.com")
    r = client.put(f"{INV}/{d['id']}/references", headers=bh, json={"notes": "x"})
    assert r.status_code == 403
