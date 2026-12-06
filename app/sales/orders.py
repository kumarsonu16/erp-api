"""Sales orders: create (direct or from a quotation), edit, confirm with stock
reservation, top up, cancel. Callers lock the order row before confirm /
reserve / edit / cancel; reservations.py then locks balances in product order.
Functions flush; routers commit."""

import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.common.time import now_utc, today_ist
from app.company.service import require_profile_ready
from app.inventory.models import Product, StockBalance
from app.invoices.models import SalesInvoice, SalesInvoiceLine
from app.numbering.service import next_number
from app.payments import allocations as palloc
from app.payments import hooks
from app.sales import quotations as qsvc
from app.sales.models import (
    OPEN_ORDER_STATUSES,
    Quotation,
    SalesOrder,
    SalesOrderLine,
)
from app.sales.quotations import Built, QuotationError
from app.sales.reservations import (
    available,
    can_invoice_now,
    lock_balances,
    release_order,
    reserve_for_order,
    set_line_reserved,
)
from app.sales.schemas import SalesOrderIn, SalesOrderLineIn

_ZERO = Decimal(0)


class OrderError(QuotationError):
    """Same shape as QuotationError (status code, optional body loc)."""


# --- loading ----------------------------------------------------------------


def get_order(db: Session, oid: uuid.UUID, *, lock: bool = False) -> SalesOrder:
    o = db.get(SalesOrder, oid, with_for_update=lock, populate_existing=lock)
    if o is None:
        raise OrderError("Sales order not found", 404)
    return o


def get_lines(db: Session, oid: uuid.UUID) -> list[SalesOrderLine]:
    return list(
        db.scalars(
            select(SalesOrderLine)
            .where(SalesOrderLine.sales_order_id == oid)
            .order_by(SalesOrderLine.line_no)
        )
    )


def _audit_state(o: SalesOrder, lines: Sequence[SalesOrderLine]) -> dict[str, Any]:
    return {
        "number": o.number,
        "status": o.status,
        "customer_id": str(o.customer_id),
        "order_date": o.order_date.isoformat(),
        "customer_po_number": o.customer_po_number,
        "grand_total": str(o.grand_total),
        "lines": [
            {
                "line_no": ln.line_no,
                "product_id": str(ln.product_id),
                "qty": str(ln.qty),
                "unit_price": str(ln.unit_price),
                "discount_pct": str(ln.discount_pct),
                "gst_rate": str(ln.gst_rate),
                "gst_rate_manual": ln.gst_rate_manual,
                "reserved_qty": str(ln.reserved_qty),
            }
            for ln in lines
        ],
    }


def _audit(
    db: Session,
    actor: User | None,
    o: SalesOrder,
    action: str,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    record(
        db,
        actor=actor,
        action=f"sales_order.{action}",
        entity_type="sales_order",
        entity_id=o.id,
        before=before,
        after=after,
    )


# --- building ---------------------------------------------------------------


def _qty(d: Decimal) -> str:
    return format(d.normalize(), "f")


_READ_ONLY = ("cancelled", "invoiced", "closed")


def _check_editable(o: SalesOrder) -> None:
    if o.status in _READ_ONLY:
        raise OrderError(f"Order is {o.status} and can't be edited", 409)


def open_draft_invoice_id(db: Session, oid: uuid.UUID) -> uuid.UUID | None:
    return db.scalar(
        select(SalesInvoice.id).where(
            SalesInvoice.sales_order_id == oid, SalesInvoice.status == "draft"
        )
    )


def check_invoice_refs(db: Session, gone: Sequence[SalesOrderLine]) -> None:
    """A line any invoice line points at (a cancelled invoice included: it
    keeps its lines) can't be deleted."""
    if not gone:
        return
    by_id = {ln.id: ln for ln in gone}
    rows = db.execute(
        select(SalesInvoiceLine.sales_order_line_id, SalesInvoice.number)
        .join(SalesInvoice, SalesInvoice.id == SalesInvoiceLine.invoice_id)
        .where(SalesInvoiceLine.sales_order_line_id.in_(by_id))
    ).all()
    if not rows:
        return
    lid, number = min(rows, key=lambda r: (by_id[r[0]].line_no, r[1] is None))
    on = f"invoice {number}" if number else "a draft invoice"
    raise OrderError(f"Line {by_id[lid].line_no} is on {on} and can't be removed", 422)


def _check_invoiced_locks(db: Session, old: Sequence[SalesOrderLine], b: Built) -> None:
    """A line with invoiced_qty > 0: not removable, qty not below what's
    invoiced, price / discount / GST % fixed. A line on any invoice (a
    cancelled one too) isn't removable either. Lines without an id are
    matched to stored lines first, so this sees the id-less path too."""
    gone = qsvc.removed_lines(old, b)
    for ln in gone:
        if ln.invoiced_qty > 0:
            raise OrderError(
                f"Line {ln.line_no} has been invoiced and can't be removed", 422
            )
    check_invoice_refs(db, gone)
    for i, r in enumerate(b.resolved):
        ex = r.existing
        if ex is None or ex.invoiced_qty <= 0:
            continue
        if r.qty < ex.invoiced_qty:
            raise OrderError(
                f"Quantity can't be below the {_qty(ex.invoiced_qty)} already invoiced",
                422,
                ["body", "lines", i, "qty"],
            )
        if (r.unit_price, r.discount_pct, r.gst_rate) != (
            ex.unit_price,
            ex.discount_pct,
            ex.gst_rate,
        ):
            raise OrderError(
                f"Line {ex.line_no} has been invoiced; "
                "its price, discount and GST % are fixed",
                422,
            )


def _build(
    db: Session,
    data: SalesOrderIn,
    existing: Sequence[SalesOrderLine],
    order_date: date,
    cur: SalesOrder | None,
) -> Built:
    """Price the document (save and preview share this); a confirmed order
    keeps its customer and GST states (place of supply / seller) snapshot and
    takes no new line for an inactive product."""
    if cur is not None:
        _check_editable(cur)
    confirmed = cur is not None and cur.status in OPEN_ORDER_STATUSES
    if confirmed and cur is not None and data.customer_id != cur.customer_id:
        raise OrderError("Customer can't change after the order is confirmed", 409)
    b = qsvc.build(
        db,
        data.customer_id,
        data.lines,
        existing,
        order_date,
        include_gst=True,  # orders always include GST
        place_of_supply=cur.place_of_supply if confirmed and cur else None,
        seller_state_code=cur.seller_state_code if confirmed and cur else None,
    )
    if confirmed:
        for r in b.resolved:
            if r.existing is None and r.product.status == "inactive":
                raise OrderError(f"{r.product.name} is inactive", 422)
        _check_invoiced_locks(db, existing, b)
    return b


def _order_date(data: SalesOrderIn, cur: SalesOrder | None) -> date:
    if data.order_date is not None:
        return data.order_date
    return cur.order_date if cur is not None else today_ist()


def _apply_header(o: SalesOrder, data: SalesOrderIn, *, partial: bool) -> None:
    """Optional header fields; on a partial (PUT) update, omitted ones keep
    their stored value."""
    fs = data.model_fields_set
    for f in ("customer_po_number", "expected_dispatch_date", "notes"):
        if not partial or f in fs:
            setattr(o, f, getattr(data, f))


def _insert(
    db: Session,
    actor: User,
    b: Built,
    order_date: date,
    data: SalesOrderIn,
    *,
    quotation: Quotation | None = None,
) -> SalesOrder:
    try:
        with db.begin_nested():
            o = SalesOrder(
                number=next_number(db, "sales_order", order_date),
                status="draft",
                order_date=order_date,
                quotation_id=quotation.id if quotation else None,
                created_by=actor.id,
            )
            qsvc.set_party(o, b)
            qsvc.set_totals(o, b.totals)
            _apply_header(o, data, partial=False)
            db.add(o)
            db.flush()
            lines = qsvc.new_lines(b, SalesOrderLine)
            for ln in lines:
                ln.sales_order_id = o.id
            db.add_all(lines)
            db.flush()
    except IntegrityError as e:
        raise OrderError("Could not save the sales order; please retry", 409) from e
    extra = (
        {"quotation_id": str(quotation.id), "quotation_number": quotation.number}
        if quotation
        else {}
    )
    _audit(db, actor, o, "created", after={**_audit_state(o, lines), **extra})
    return o


# --- commands ---------------------------------------------------------------


def create_order(db: Session, actor: User, data: SalesOrderIn) -> SalesOrder:
    require_profile_ready(db)
    order_date = _order_date(data, None)
    b = _build(db, data, [], order_date, None)
    return _insert(db, actor, b, order_date, data)


def update_order(
    db: Session, actor: User, o: SalesOrder, data: SalesOrderIn
) -> SalesOrder:
    """Draft: anything. Confirmed: lines/qty/price/discount and header notes,
    not the customer. A line cut below its reserved qty releases the excess
    (`edit`); a removed line releases everything (`release`); raising a qty
    reserves nothing (use Reserve available). Advance above what's left to
    invoice becomes customer credit, newest payment first (`order_edit`); cut
    down to fully invoiced, all advance left does (`order_close`)."""
    _check_editable(o)
    if open_draft_invoice_id(db, o.id) is not None:
        raise OrderError("Finish or delete the draft invoice first", 409)
    old = get_lines(db, o.id)
    before = _audit_state(o, old)
    order_date = _order_date(data, o)
    b = _build(db, data, old, order_date, o)
    if o.status in OPEN_ORDER_STATUSES:
        balances = lock_balances(
            db, [ln.product_id for ln in old if ln.reserved_qty > 0]
        )
        for r in b.resolved:
            ex = r.existing
            cap = r.qty - ex.invoiced_qty if ex is not None else _ZERO
            if ex is not None and ex.reserved_qty > cap:
                set_line_reserved(db, actor, ex, cap, "edit", balances=balances)
        for ln in qsvc.removed_lines(old, b):
            if ln.reserved_qty > 0:
                set_line_reserved(db, actor, ln, _ZERO, "release", balances=balances)
        db.flush()  # log rows reference the lines before they're deleted
    else:
        # A draft re-reads the customer's place of supply on every save
        # (customer data wins until confirm), so a converted draft can differ
        # from its quote if the customer changed since.
        qsvc.set_party(o, b)
    o.order_date = order_date
    _apply_header(o, data, partial=True)
    qsvc.set_totals(o, b.totals)
    lines = qsvc.sync_lines(db, SalesOrderLine, {"sales_order_id": o.id}, old, b)
    if o.status in OPEN_ORDER_STATUSES:
        # e.g. a partly invoiced order cut down to what's invoiced -> invoiced
        recompute_status(o, lines)
        db.flush()
    after = _audit_state(o, lines)
    if o.status == "invoiced":  # advance left -> credit
        hooks.on_order_closed_or_done(db, actor, o, "order_close")
    elif o.status in OPEN_ORDER_STATUSES:
        moved = hooks.on_order_edited(db, actor, o)  # excess advance -> credit
        if moved > 0:
            after["advance_to_credit"] = str(moved)
    _audit(db, actor, o, "updated", before=before, after=after)
    return o


def confirm(db: Session, actor: User | None, o: SalesOrder) -> SalesOrder:
    if o.status != "draft":
        raise OrderError(f"Order is {o.status} and can't be confirmed", 409)
    lines = get_lines(db, o.id)
    prods = {
        p.id: p
        for p in db.scalars(
            select(Product).where(Product.id.in_({ln.product_id for ln in lines}))
        )
    }
    for ln in lines:
        p = prods[ln.product_id]
        if p.status == "inactive":
            raise OrderError(f"{p.name} is inactive", 422)
    o.status = "confirmed"
    o.confirmed_by = actor.id if actor else None
    o.confirmed_at = now_utc()
    db.flush()
    reserve_for_order(db, actor, o, "confirm")
    _audit(
        db,
        actor,
        o,
        "confirmed",
        before={"status": "draft"},
        after=_audit_state(o, lines),
    )
    return o


def reserve_available(db: Session, actor: User, o: SalesOrder) -> SalesOrder:
    """Top up lines with a shortfall from what's available now."""
    if o.status == "draft":
        raise OrderError("Order is draft; confirm it first", 409)
    if o.status not in OPEN_ORDER_STATUSES:
        raise OrderError(f"Order is {o.status} and can't reserve stock", 409)
    lines = get_lines(db, o.id)
    before = _audit_state(o, lines)
    if reserve_for_order(db, actor, o, "top_up") > 0:
        _audit(db, actor, o, "reserved", before=before, after=_audit_state(o, lines))
    return o


def cancel(db: Session, actor: User, o: SalesOrder, reason: str | None) -> SalesOrder:
    """Release all reservations; a reason is required once confirmed. Any
    advance on the order becomes customer credit."""
    if o.status == "cancelled":
        raise OrderError("Order is already cancelled", 409)
    if open_draft_invoice_id(db, o.id) is not None:
        raise OrderError("Finish or delete the draft invoice first", 409)
    if o.status == "closed":
        raise OrderError("Order is closed and can't be cancelled", 409)
    if o.status in ("partly_invoiced", "invoiced"):
        raise OrderError("Order has invoices; use Close remaining", 409)
    reason = (reason or "").strip() or None
    was = o.status
    if was in OPEN_ORDER_STATUSES:
        if reason is None:
            raise OrderError("Give a reason", 422)
        release_order(db, actor, o)
    o.status = "cancelled"
    o.cancelled_by = actor.id
    o.cancelled_at = now_utc()
    o.cancel_reason = reason
    db.flush()
    hooks.on_order_closed_or_done(db, actor, o, "order_cancel")  # advance -> credit
    _audit(
        db,
        actor,
        o,
        "cancelled",
        before={"status": was},
        after={"status": "cancelled", "number": o.number, "reason": reason},
    )
    return o


def recompute_status(o: SalesOrder, lines: Sequence[SalesOrderLine]) -> None:
    """Status from invoiced quantities (issue / cancel): nothing invoiced ->
    confirmed; some -> partly_invoiced; every line fully invoiced -> invoiced.
    A closed order stays closed (cancelling an invoice reopens it first)."""
    if o.status not in (*OPEN_ORDER_STATUSES, "invoiced"):
        return
    if lines and all(ln.invoiced_qty >= ln.qty for ln in lines):
        o.status = "invoiced"
    elif any(ln.invoiced_qty > 0 for ln in lines):
        o.status = "partly_invoiced"
    else:
        o.status = "confirmed"


def close_order(
    db: Session, actor: User, o: SalesOrder, reason: str | None
) -> SalesOrder:
    """Close remaining: drop the undelivered part of a partly invoiced order.
    Releases all reservations; quantities and totals are unchanged. Any
    advance left on the order becomes customer credit."""
    if o.status != "partly_invoiced":
        raise OrderError(
            f"Order is {o.status}; only a partly invoiced order can be closed", 409
        )
    if open_draft_invoice_id(db, o.id) is not None:
        raise OrderError("Finish or delete the draft invoice first", 409)
    reason = (reason or "").strip() or None
    if reason is None:
        raise OrderError("Give a reason", 422)
    release_order(db, actor, o)
    o.status = "closed"
    o.closed_by = actor.id
    o.closed_at = now_utc()
    o.close_reason = reason
    db.flush()
    hooks.on_order_closed_or_done(db, actor, o, "order_close")  # advance -> credit
    _audit(
        db,
        actor,
        o,
        "closed",
        before={"status": "partly_invoiced"},
        after={"status": "closed", "number": o.number, "reason": reason},
    )
    return o


def convert_quotation(db: Session, actor: User, q: Quotation) -> SalesOrder:
    """Draft order from an accepted quote: lines, prices and GST rates copied
    as-is, GST always added (even if the quote hid it). Quote -> converted."""
    if q.status == "converted":
        so = db.get(SalesOrder, q.sales_order_id) if q.sales_order_id else None
        ref = so.number if so else "a sales order"
        raise OrderError(f"Quotation already converted to {ref}", 409)
    if qsvc.is_expired(q):
        raise OrderError(
            f"Quotation expired on {q.valid_until:%d-%m-%Y}; extend Valid until first",
            422,
        )
    if q.status != "accepted":
        raise OrderError(f"Quotation is {q.status} and can't be converted", 409)
    qlines = qsvc.get_lines(db, q.id)
    data = SalesOrderIn(
        customer_id=q.customer_id,
        notes=q.notes,
        lines=[
            SalesOrderLineIn(
                product_id=ln.product_id,
                description=ln.description,
                qty=ln.qty,
                unit_price=ln.unit_price,
                discount_pct=ln.discount_pct,
                gst_rate=ln.gst_rate if ln.gst_rate_manual else None,
            )
            for ln in qlines
        ],
    )
    order_date = today_ist()
    b = qsvc.build(
        db,
        q.customer_id,
        data.lines,
        qlines,  # matched by product: rates and HSN stay as quoted
        order_date,
        include_gst=True,
        place_of_supply=q.place_of_supply,
        seller_state_code=q.seller_state_code,
    )
    o = _insert(db, actor, b, order_date, data, quotation=q)
    q.status = "converted"
    q.sales_order_id = o.id
    db.flush()
    record(
        db,
        actor=actor,
        action="quotation.converted",
        entity_type="quotation",
        entity_id=q.id,
        before={"status": "accepted"},
        after={
            "status": "converted",
            "number": q.number,
            "sales_order_id": str(o.id),
            "sales_order_number": o.number,
        },
    )
    return o


# --- views ------------------------------------------------------------------


def _line_rows(
    db: Session, lines: Sequence[SalesOrderLine], status: str, doc_date: date
) -> tuple[list[dict], list[dict], bool]:
    balances: dict[uuid.UUID, StockBalance] = {}
    rows, warnings = qsvc.line_views(db, lines, doc_date, balances)
    short_any = False
    is_open = status in OPEN_ORDER_STATUSES
    for row, ln in zip(rows, lines, strict=True):
        reserved = ln.reserved_qty if ln.reserved_qty is not None else _ZERO
        invoiced = ln.invoiced_qty if ln.invoiced_qty is not None else _ZERO
        short = ln.qty - invoiced - reserved if status in OPEN_ORDER_STATUSES else _ZERO
        short_any = short_any or short > 0
        bal = balances.get(ln.product_id)
        row["reserved_qty"] = reserved
        row["short_qty"] = short
        row["available_now"] = max(available(bal), _ZERO) if bal else _ZERO
        row["invoiced_qty"] = invoiced
        row["remaining_qty"] = ln.qty - invoiced
        row["can_invoice_now"] = can_invoice_now(ln, bal, order_open=is_open)
    return rows, warnings, short_any


def _view(
    db: Session, o: SalesOrder, lines: Sequence[SalesOrderLine], status: str
) -> dict[str, Any]:
    rows, warnings, short_any = _line_rows(db, lines, status, o.order_date)
    snap = o.customer_snapshot or {}
    return {
        "order_date": o.order_date,
        "customer_id": o.customer_id,
        "customer_name": snap.get("name", ""),
        "customer_snapshot": o.customer_snapshot,
        "place_of_supply": o.place_of_supply,
        "seller_state_code": o.seller_state_code,
        "customer_po_number": o.customer_po_number,
        "expected_dispatch_date": o.expected_dispatch_date,
        "notes": o.notes,
        "taxable_total": o.taxable_total,
        "cgst_total": o.cgst_total,
        "sgst_total": o.sgst_total,
        "igst_total": o.igst_total,
        "round_off": o.round_off,
        "grand_total": o.grand_total,
        "lines": rows,
        "warnings": warnings,
        "has_shortfall": short_any,
    }


ORDER_PAYMENT_KEYS = (
    "advance",
    "received",
    "payments",
    "room_for_advance",
    "unpaid_invoices_due",
    "customer_credit",
)


def order_payment_block(
    db: Session, o: SalesOrder, invs: list[SalesInvoice]
) -> dict[str, Any]:
    """The order's payment figures (shown with payments.view only).
    `room_for_advance`: 0 unless the order is open."""
    return {
        "advance": palloc.order_advance(db, o.id),
        "received": palloc.order_received(db, o),
        "payments": palloc.order_payments(db, o),
        "room_for_advance": palloc.order_open_for_advance(db, o)
        if o.status in OPEN_ORDER_STATUSES
        else palloc.ZERO,
        "unpaid_invoices_due": sum(
            (palloc.invoice_due(db, i) for i in invs if i.status == "issued"),
            palloc.ZERO,
        ),
        "customer_credit": palloc.customer_credit(db, o.customer_id),
    }


def order_view(db: Session, o: SalesOrder, *, payments: bool = True) -> dict[str, Any]:
    """`payments` False (caller lacks payments.view): the payment figures
    are null."""
    quote = None
    if o.quotation_id is not None:
        q = db.get(Quotation, o.quotation_id)
        if q is not None:
            quote = {"id": q.id, "number": q.number}
    invs = list(
        db.scalars(
            select(SalesInvoice)
            .where(SalesInvoice.sales_order_id == o.id)
            .order_by(SalesInvoice.created_at, SalesInvoice.id)
        )
    )
    return {
        **_view(db, o, get_lines(db, o.id), o.status),
        "id": o.id,
        "invoices": [
            {
                "id": i.id,
                "number": i.number,
                "status": i.status,
                "invoice_date": i.invoice_date,
                "grand_total": i.grand_total,
            }
            for i in invs
        ],
        "invoiced_total": sum(
            (i.grand_total for i in invs if i.status == "issued"), Decimal("0.00")
        ),
        **(
            order_payment_block(db, o, invs)
            if payments
            else dict.fromkeys(ORDER_PAYMENT_KEYS)
        ),
        "open_draft_invoice_id": next(
            (i.id for i in invs if i.status == "draft"), None
        ),
        "number": o.number,
        "status": o.status,
        "quotation": quote,
        "created_by": o.created_by,
        "confirmed_by": o.confirmed_by,
        "confirmed_at": o.confirmed_at,
        "cancelled_by": o.cancelled_by,
        "cancelled_at": o.cancelled_at,
        "cancel_reason": o.cancel_reason,
        "closed_by": o.closed_by,
        "closed_at": o.closed_at,
        "close_reason": o.close_reason,
        "created_at": o.created_at,
        "updated_at": o.updated_at,
    }


def preview(
    db: Session, data: SalesOrderIn, sales_order_id: uuid.UUID | None = None
) -> dict[str, Any]:
    """Priced order without saving or taking a number. With `sales_order_id`
    the stored lines' rates, GST snapshot and reservations are used exactly as
    a save would (reserved capped at the new qty)."""
    require_profile_ready(db)
    cur = get_order(db, sales_order_id) if sales_order_id else None
    existing = get_lines(db, cur.id) if cur else []
    order_date = _order_date(data, cur)
    b = _build(db, data, existing, order_date, cur)
    o = SalesOrder(order_date=order_date)
    if cur is not None:
        for f in ("customer_po_number", "expected_dispatch_date", "notes"):
            setattr(o, f, getattr(cur, f))
    if cur is not None and cur.status in OPEN_ORDER_STATUSES:
        for f in ("customer_id", "customer_snapshot", "place_of_supply"):
            setattr(o, f, getattr(cur, f))
        o.seller_state_code = cur.seller_state_code
    else:
        qsvc.set_party(o, b)
    _apply_header(o, data, partial=cur is not None)
    qsvc.set_totals(o, b.totals)
    lines = qsvc.new_lines(b, SalesOrderLine)
    for ln, r in zip(lines, b.resolved, strict=True):
        held = r.existing.reserved_qty if r.existing is not None else _ZERO
        ln.invoiced_qty = r.existing.invoiced_qty if r.existing is not None else _ZERO
        ln.reserved_qty = min(held, ln.qty - ln.invoiced_qty)
    return _view(db, o, lines, cur.status if cur else "draft")


# --- list -------------------------------------------------------------------


def _has_shortfall():
    return and_(
        SalesOrder.status.in_(OPEN_ORDER_STATUSES),
        exists().where(
            SalesOrderLine.sales_order_id == SalesOrder.id,
            SalesOrderLine.reserved_qty
            < SalesOrderLine.qty - SalesOrderLine.invoiced_qty,
        ),
    )


def list_orders(
    db: Session,
    *,
    status: str | None,
    customer_id: uuid.UUID | None,
    q: str | None,
    date_from: date | None,
    date_to: date | None,
    shortfall: bool | None,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    name = SalesOrder.customer_snapshot["name"].astext
    conds: list[Any] = []
    if status is not None:
        conds.append(SalesOrder.status == status)
    if customer_id is not None:
        conds.append(SalesOrder.customer_id == customer_id)
    term = (q or "").strip()
    if term:
        pat = f"%{qsvc.escape_like(term)}%"
        conds.append(
            or_(
                SalesOrder.number.ilike(pat, escape="\\"),
                name.ilike(pat, escape="\\"),
                SalesOrder.customer_po_number.ilike(pat, escape="\\"),
            )
        )
    if date_from is not None:
        conds.append(SalesOrder.order_date >= date_from)
    if date_to is not None:
        conds.append(SalesOrder.order_date <= date_to)
    if shortfall is True:
        conds.append(_has_shortfall())
    total = db.scalar(select(func.count()).select_from(SalesOrder).where(*conds)) or 0
    rows = db.execute(
        select(SalesOrder, _has_shortfall().label("has_shortfall"))
        .where(*conds)
        .order_by(SalesOrder.order_date.desc(), SalesOrder.number.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return [
        {
            "id": r.id,
            "number": r.number,
            "order_date": r.order_date,
            "customer_id": r.customer_id,
            "customer_name": (r.customer_snapshot or {}).get("name", ""),
            "customer_po_number": r.customer_po_number,
            "status": r.status,
            "grand_total": r.grand_total,
            "has_shortfall": bool(short),
            "quotation_id": r.quotation_id,
        }
        for r, short in rows
    ], total
