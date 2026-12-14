"""Sales invoices: drafts (create / edit / delete / preview), issue, cancel,
references after issue, views. Callers lock the order row (FOR UPDATE), then
the invoice row; issue / cancel then lock MAIN balances in product-id order and
serial units in id order. Functions flush; routers commit."""

import uuid
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.accounting.posting import post_sales_invoice, reverse_source
from app.audit.service import record
from app.auth.models import User
from app.common.time import now_utc, today_ist
from app.company import bank_accounts as banks
from app.company.bank_accounts import BankAccountError
from app.company.models import CompanyProfile
from app.company.service import get_profile, require_profile_ready
from app.credit_notes.models import CreditNote
from app.customers.models import Customer
from app.inventory.models import Product
from app.inventory.service import (
    InsufficientStock,
    ReservedStockConflict,
    fmt_qty,
    main_warehouse,
    receive_stock,
    remove_stock,
)
from app.invoices.models import SalesInvoice, SalesInvoiceLine, SalesInvoiceLineSerial
from app.invoices.schemas import InvoiceIn, InvoiceReferencesIn
from app.masters.models import HsnCode
from app.numbering.service import next_number
from app.payments import allocations as palloc
from app.payments import hooks
from app.payments.models import PaymentAllocation
from app.sales import orders as osvc
from app.sales import quotations as qsvc
from app.sales import tax
from app.sales.models import OPEN_ORDER_STATUSES, SalesOrder, SalesOrderLine
from app.sales.quotations import QuotationError
from app.sales.reservations import (
    available,
    can_invoice_now,
    lock_balances,
    set_line_reserved,
)
from app.serials.models import SerialUnit
from app.settlements.models import DocumentSettlement
from app.settlements.service import active_settlements, undo_all_for

_ZERO = Decimal(0)
DRAFT_EXISTS = "Finish or delete the draft invoice first"
ONE_DRAFT_INDEX = "uq_sales_invoices_one_draft"
_HEADER = ("transporter_name", "vehicle_number", "notes", "terms", "bank_account_id")


class InvoiceError(QuotationError):
    """Same shape as QuotationError (status code, optional body loc)."""


def _constraint(e: IntegrityError) -> str | None:
    """Name of the constraint / unique index a psycopg error tripped."""
    diag = getattr(e.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


# --- loading ----------------------------------------------------------------


def get_invoice(db: Session, iid: uuid.UUID, *, lock: bool = False) -> SalesInvoice:
    inv = db.get(SalesInvoice, iid, with_for_update=lock, populate_existing=lock)
    if inv is None:
        raise InvoiceError("Invoice not found", 404)
    return inv


def get_lines(db: Session, iid: uuid.UUID) -> list[SalesInvoiceLine]:
    return list(
        db.scalars(
            select(SalesInvoiceLine)
            .where(SalesInvoiceLine.invoice_id == iid)
            .order_by(SalesInvoiceLine.line_no)
        )
    )


def serials_by_line(
    db: Session, line_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[SerialUnit]]:
    """Serial units picked on each invoice line, by serial."""
    out: dict[uuid.UUID, list[SerialUnit]] = {}
    if not line_ids:
        return out
    rows = db.execute(
        select(SalesInvoiceLineSerial.line_id, SerialUnit)
        .join(SerialUnit, SerialUnit.id == SalesInvoiceLineSerial.serial_unit_id)
        .where(SalesInvoiceLineSerial.line_id.in_(line_ids))
        .order_by(SerialUnit.serial)
    ).all()
    for lid, u in rows:
        out.setdefault(lid, []).append(u)
    return out


def _audit_state(
    inv: SalesInvoice, lines: Sequence[SalesInvoiceLine]
) -> dict[str, Any]:
    return {
        "number": inv.number,
        "status": inv.status,
        "sales_order_id": str(inv.sales_order_id),
        "invoice_date": inv.invoice_date.isoformat() if inv.invoice_date else None,
        "bank_account_id": str(inv.bank_account_id) if inv.bank_account_id else None,
        "grand_total": str(inv.grand_total),
        "lines": [
            {
                "line_no": ln.line_no,
                "sales_order_line_id": str(ln.sales_order_line_id),
                "product_id": str(ln.product_id),
                "qty": str(ln.qty),
                "line_total": str(ln.line_total),
            }
            for ln in lines
        ],
    }


def _audit(
    db: Session,
    actor: User | None,
    inv: SalesInvoice,
    action: str,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    record(
        db,
        actor=actor,
        action=f"sales_invoice.{action}",
        entity_type="sales_invoice",
        entity_id=inv.id,
        before=before,
        after=after,
    )


# --- building ---------------------------------------------------------------


def _require_open(o: SalesOrder) -> None:
    if o.status not in OPEN_ORDER_STATUSES:
        raise InvoiceError(f"Order is {o.status} and can't be invoiced", 409)


def _product_hsn(db: Session, p: Product) -> str | None:
    if p.hsn_code_id is None:
        return None
    code = db.get(HsnCode, p.hsn_code_id)
    return code.code if code else None


def _build(
    db: Session, o: SalesOrder, data: InvoiceIn
) -> tuple[list[SalesInvoiceLine], list[list[SerialUnit]], tax.Totals]:
    """Validate and price the lines (unsaved rows + their serial units)."""
    olines = {ln.id: ln for ln in osvc.get_lines(db, o.id)}
    prods = {
        p.id: p
        for p in db.scalars(
            select(Product).where(
                Product.id.in_({ln.product_id for ln in olines.values()})
            )
        )
    }
    ids = {sid for ln in data.lines for sid in ln.serial_unit_ids}
    units = (
        {u.id: u for u in db.scalars(select(SerialUnit).where(SerialUnit.id.in_(ids)))}
        if ids
        else {}
    )
    seen: set[uuid.UUID] = set()
    seen_serials: set[uuid.UUID] = set()  # across lines of this invoice
    lines: list[SalesInvoiceLine] = []
    serials: list[list[SerialUnit]] = []
    for i, ln in enumerate(data.lines):
        loc: list[str | int] = ["body", "lines", i]
        ol = olines.get(ln.sales_order_line_id)
        if ol is None:
            raise InvoiceError(
                "Line is not on this order", 422, [*loc, "sales_order_line_id"]
            )
        if ol.id in seen:
            raise InvoiceError(
                "Line is listed twice", 422, [*loc, "sales_order_line_id"]
            )
        seen.add(ol.id)
        p = prods[ol.product_id]
        remaining = ol.qty - ol.invoiced_qty
        if ln.qty > remaining:
            raise InvoiceError(
                f"Only {format(remaining.normalize(), 'f')} left to invoice",
                422,
                [*loc, "qty"],
            )
        if p.tracking_type == "serialized" and ln.qty != ln.qty.to_integral_value():
            raise InvoiceError(
                f"Quantity of {p.name} must be a whole number", 422, [*loc, "qty"]
            )
        if len(set(ln.serial_unit_ids)) != len(ln.serial_unit_ids):
            raise InvoiceError("Serial listed twice", 422, [*loc, "serial_unit_ids"])
        if ln.serial_unit_ids and p.tracking_type != "serialized":
            raise InvoiceError(
                f"{p.name} isn't serialized", 422, [*loc, "serial_unit_ids"]
            )
        if len(ln.serial_unit_ids) > ln.qty:
            raise InvoiceError(
                "More serials than quantity", 422, [*loc, "serial_unit_ids"]
            )
        picked: list[SerialUnit] = []
        for sid in ln.serial_unit_ids:
            u = units.get(sid)
            if u is None or u.product_id != ol.product_id:
                raise InvoiceError(
                    f"Serial doesn't belong to {p.name}", 422, [*loc, "serial_unit_ids"]
                )
            if sid in seen_serials:
                raise InvoiceError(
                    f"Serial {u.serial} is on another line",
                    422,
                    [*loc, "serial_unit_ids"],
                )
            seen_serials.add(sid)
            picked.append(u)
        lines.append(
            SalesInvoiceLine(
                sales_order_line_id=ol.id,
                line_no=i + 1,
                product_id=ol.product_id,
                description=ol.description,
                hsn_code=ol.hsn_code or _product_hsn(db, p),
                qty=ln.qty,
                unit=ol.unit,
                unit_price=ol.unit_price,
                discount_pct=ol.discount_pct,
                gst_rate=ol.gst_rate,
                gst_rate_manual=ol.gst_rate_manual,
            )
        )
        serials.append(picked)
    return lines, serials, _price(o, lines)


def _price(o: SalesOrder, lines: Sequence[SalesInvoiceLine]) -> tax.Totals:
    """Set each line's tax amounts (GST-inclusive invoice) and return totals."""
    taxes, totals = tax.compute(
        [
            tax.LineIn(ln.qty, ln.unit_price, ln.discount_pct, ln.gst_rate)
            for ln in lines
        ],
        intra_state=o.place_of_supply == o.seller_state_code,
        include_gst=True,
    )
    for ln, t in zip(lines, taxes, strict=True):
        ln.taxable_value, ln.cgst, ln.sgst, ln.igst, ln.line_total = (
            t.taxable,
            t.cgst,
            t.sgst,
            t.igst,
            t.line_total,
        )
    return totals


def _set_totals(inv: SalesInvoice, t: tax.Totals) -> None:
    inv.taxable_total = t.taxable_total
    inv.cgst_total = t.cgst_total
    inv.sgst_total = t.sgst_total
    inv.igst_total = t.igst_total
    inv.round_off = t.round_off
    inv.grand_total = t.grand_total


def _check_bank(db: Session, data: InvoiceIn) -> None:
    """A bank account the draft names must be active."""
    if "bank_account_id" not in data.model_fields_set:
        return
    try:
        banks.check_pickable(db, data.bank_account_id)
    except BankAccountError as e:
        raise InvoiceError(str(e), 422, ["body", "bank_account_id"]) from e


def _apply_header(inv: SalesInvoice, data: InvoiceIn, *, partial: bool) -> None:
    fs = data.model_fields_set
    for f in _HEADER:
        if not partial or f in fs:
            setattr(inv, f, getattr(data, f))


def _refresh_party(db: Session, inv: SalesInvoice, o: SalesOrder) -> Customer:
    """Customer name, GSTIN and addresses from the customer master (same
    snapshot shape as orders); place of supply and seller state stay the
    order's (they fixed the tax split at confirm)."""
    c = db.get(Customer, o.customer_id)
    if c is None:  # FK; only a broken database gets here
        raise InvoiceError("Customer not found", 409)
    snap = qsvc.customer_snapshot(c, o.place_of_supply or "")
    inv.customer_id = c.id
    inv.customer_snapshot = snap
    inv.ship_to = snap.get("shipping_address") or snap.get("billing_address")
    inv.place_of_supply = o.place_of_supply
    inv.seller_state_code = o.seller_state_code
    return c


def _check_gstin_state(c: Customer, pos: str | None) -> None:
    state = (c.gstin or "")[:2]
    if state and state != pos:
        raise InvoiceError(
            f"Customer GSTIN is for state {state} but this order's place of "
            f"supply is {pos}. Close the remaining items and create a new order "
            "for the new state.",
            422,
        )


FY_BOUND = "Invoice date must be in this or the previous financial year"


def _check_fy_bound(d: date, loc: list[str | int] | None = None) -> None:
    """Back-dating stops at the start of the previous fiscal year."""
    this_start, _ = _fy_bounds(today_ist())
    if d < date(this_start.year - 1, 4, 1):
        raise InvoiceError(FY_BOUND, 422, loc)


SELLER_FIELDS = (
    "legal_name",
    "trade_name",
    "gstin",
    "state_code",
    "address_line1",
    "address_line2",
    "city",
    "pin",
    "state",
    "phone",
    "email",
)
SNAPSHOT_FIELDS = SELLER_FIELDS + banks.BANK_SNAPSHOT_KEYS


def seller_snapshot(profile: CompanyProfile, bank: Any = None) -> dict[str, Any]:
    """Company details as printed on the invoice (frozen at issue): the
    profile plus the invoice's bank account."""
    return {
        **{f: getattr(profile, f) for f in SELLER_FIELDS},
        **banks.bank_fields(bank),
    }


def issue_bank(db: Session, inv: SalesInvoice) -> Any:
    """The account an invoice prints at issue: its pick (must still be
    active), else the default; None without any account."""
    if inv.bank_account_id is not None:
        acc = banks.resolve_for_invoice(db, inv.bank_account_id, share=True)
        if acc is None or acc.id != inv.bank_account_id or not acc.is_active:
            raise InvoiceError(
                "The bank account picked for this invoice is deactivated. "
                "Pick another one.",
                422,
                ["body", "bank_account_id"],
            )
        return acc
    return banks.default_account(db, share=True)


def _save_lines(
    db: Session,
    inv: SalesInvoice,
    lines: list[SalesInvoiceLine],
    serials: list[list[SerialUnit]],
) -> None:
    for ln in lines:
        ln.invoice_id = inv.id
    db.add_all(lines)
    db.flush()
    db.add_all(
        SalesInvoiceLineSerial(line_id=ln.id, serial_unit_id=u.id)
        for ln, picked in zip(lines, serials, strict=True)
        for u in picked
    )
    db.flush()


# --- commands ---------------------------------------------------------------


def create_draft(
    db: Session, actor: User, o: SalesOrder, data: InvoiceIn
) -> SalesInvoice:
    _require_open(o)
    if osvc.open_draft_invoice_id(db, o.id) is not None:
        raise InvoiceError(DRAFT_EXISTS, 409)
    if data.invoice_date is not None:
        _check_fy_bound(data.invoice_date, ["body", "invoice_date"])
    _check_bank(db, data)
    lines, serials, totals = _build(db, o, data)
    try:
        with db.begin_nested():
            inv = SalesInvoice(
                status="draft",
                sales_order_id=o.id,
                invoice_date=data.invoice_date,  # only a date the user chose
                customer_po_number=o.customer_po_number,
                created_by=actor.id,
                updated_by=actor.id,
            )
            _refresh_party(db, inv, o)
            _apply_header(inv, data, partial=False)
            if "terms" not in data.model_fields_set:
                inv.terms = get_profile(db).invoice_terms
            _set_totals(inv, totals)
            db.add(inv)
            db.flush()
            _save_lines(db, inv, lines, serials)
    except IntegrityError as e:
        # a concurrent draft for the same order; anything else is a bug
        if _constraint(e) != ONE_DRAFT_INDEX:
            raise
        raise InvoiceError(DRAFT_EXISTS, 409) from e
    _audit(db, actor, inv, "created", after=_audit_state(inv, lines))
    return inv


def _require_draft(inv: SalesInvoice, verb: str) -> None:
    if inv.status != "draft":
        raise InvoiceError(f"Invoice is {inv.status}; only a draft can be {verb}", 409)


def _drop_lines(db: Session, old: Sequence[SalesInvoiceLine]) -> None:
    """Delete a draft's lines through the session (only those rows leave the
    identity map, instead of expiring everything); their serial picks go by
    ON DELETE CASCADE and aren't loaded on the draft paths. Flushed so the
    replacement lines can reuse the line numbers."""
    for ln in old:
        db.delete(ln)
    db.flush()


def update_draft(
    db: Session, actor: User, o: SalesOrder, inv: SalesInvoice, data: InvoiceIn
) -> SalesInvoice:
    _require_draft(inv, "edited")
    _require_open(o)
    fs = data.model_fields_set
    if "invoice_date" in fs and data.invoice_date is not None:
        _check_fy_bound(data.invoice_date, ["body", "invoice_date"])
    _check_bank(db, data)
    old = get_lines(db, inv.id)
    before = _audit_state(inv, old)
    lines, serials, totals = _build(db, o, data)
    _drop_lines(db, old)
    if "invoice_date" in fs:  # null clears it; omitted keeps it
        inv.invoice_date = data.invoice_date
    _refresh_party(db, inv, o)
    _apply_header(inv, data, partial=True)
    _set_totals(inv, totals)
    inv.updated_by = actor.id
    _save_lines(db, inv, lines, serials)
    _audit(db, actor, inv, "updated", before=before, after=_audit_state(inv, lines))
    return inv


def delete_draft(db: Session, actor: User, inv: SalesInvoice) -> None:
    _require_draft(inv, "deleted")
    lines = get_lines(db, inv.id)
    before = _audit_state(inv, lines)
    iid = inv.id
    db.execute(delete(SalesInvoiceLine).where(SalesInvoiceLine.invoice_id == iid))
    db.delete(inv)
    db.flush()
    record(
        db,
        actor=actor,
        action="sales_invoice.deleted",
        entity_type="sales_invoice",
        entity_id=iid,
        before=before,
    )


# --- issue / cancel / references ---------------------------------------------


def _fy_bounds(d: date) -> tuple[date, date]:
    start = d.year if d.month >= 4 else d.year - 1
    return date(start, 4, 1), date(start + 1, 3, 31)


def _check_not_before_last(db: Session, inv: SalesInvoice, d: date) -> None:
    """Not before the latest numbered invoice of the date's fiscal year. Run
    after `next_number` so the sequence lock is held and earlier issues of the
    same series are committed and visible."""
    lo, hi = _fy_bounds(d)
    last = db.scalar(
        select(func.max(SalesInvoice.invoice_date)).where(
            SalesInvoice.number.is_not(None),
            SalesInvoice.id != inv.id,
            SalesInvoice.invoice_date.between(lo, hi),
        )
    )
    if last is not None and d < last:
        raise InvoiceError(
            f"Invoice date can't be before {last:%d-%m-%Y} (last issued invoice)",
            422,
        )


def _serial_ids_by_line(
    db: Session, line_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[uuid.UUID]]:
    out: dict[uuid.UUID, list[uuid.UUID]] = {lid: [] for lid in line_ids}
    if not line_ids:
        return out
    for lid, uid in db.execute(
        select(
            SalesInvoiceLineSerial.line_id, SalesInvoiceLineSerial.serial_unit_id
        ).where(SalesInvoiceLineSerial.line_id.in_(line_ids))
    ).all():
        out[lid].append(uid)
    return out


def _lock_units(db: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, SerialUnit]:
    """Serial units FOR UPDATE in id order (last in the lock order)."""
    if not ids:
        return {}
    rows = db.scalars(
        select(SerialUnit)
        .where(SerialUnit.id.in_(ids))
        .order_by(SerialUnit.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    return {u.id: u for u in rows}


def _order_lines(db: Session, o: SalesOrder) -> dict[uuid.UUID, SalesOrderLine]:
    return {
        ln.id: ln
        for ln in db.scalars(
            select(SalesOrderLine)
            .where(SalesOrderLine.sales_order_id == o.id)
            .order_by(SalesOrderLine.line_no)
            .execution_options(populate_existing=True)
        )
    }


def _products(db: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, Product]:
    return {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ids)))}


def issue(
    db: Session, actor: User | None, inv: SalesInvoice, invoice_date: date | None
) -> SalesInvoice:
    """Issue a draft. Caller holds the order row, then the invoice row (FOR
    UPDATE); balances and serial units are locked here, in that order, then
    the payments / allocation rows the order's advance sits on (hooks). Line
    values are re-read from the order lines and totals recomputed. The order's
    advance pays the invoice, oldest payment first."""
    _require_draft(inv, "issued")
    o = osvc.get_order(db, inv.sales_order_id)
    _require_open(o)
    require_profile_ready(db)
    d = invoice_date or inv.invoice_date or today_ist()
    if d > today_ist():
        raise InvoiceError("Invoice date can't be in the future", 422)
    _check_fy_bound(d)
    bank = issue_bank(db, inv)
    customer = _refresh_party(db, inv, o)
    _check_gstin_state(customer, inv.place_of_supply)
    lines = get_lines(db, inv.id)
    olines = _order_lines(db, o)
    prods = _products(db, {ln.product_id for ln in lines})
    # refresh from the order (never stale draft copies)
    for ln in lines:
        ol = olines.get(ln.sales_order_line_id)
        if ol is None:
            raise InvoiceError(f"Line {ln.line_no} is no longer on the order", 409)
        p = prods[ln.product_id]
        ln.description = ol.description
        ln.unit = ol.unit
        ln.unit_price = ol.unit_price
        ln.discount_pct = ol.discount_pct
        ln.gst_rate = ol.gst_rate
        ln.gst_rate_manual = ol.gst_rate_manual
        ln.hsn_code = ol.hsn_code or _product_hsn(db, p)
        if not ln.hsn_code:
            raise InvoiceError(
                f"Line {ln.line_no}: {p.name} has no HSN code — add it on the product",
                422,
            )
    before = _audit_state(inv, lines)
    _set_totals(inv, _price(o, lines))
    serial_ids = _serial_ids_by_line(db, [ln.id for ln in lines])
    balances = lock_balances(db, prods)
    units = _lock_units(db, {u for ids in serial_ids.values() for u in ids})
    wh = main_warehouse(db)
    sold_at = now_utc()
    for ln in lines:
        ol, p = olines[ln.sales_order_line_id], prods[ln.product_id]
        bal = balances[ln.product_id]
        can = can_invoice_now(ol, bal)
        too_many = InvoiceError(
            f"Line {ln.line_no}: only {fmt_qty(can)} can be invoiced now", 422
        )
        if ln.qty > can:
            raise too_many
        picked = [units[u] for u in serial_ids[ln.id]]
        if p.tracking_type == "serialized" and len(picked) != ln.qty:
            raise InvoiceError(
                f"Line {ln.line_no}: pick {fmt_qty(ln.qty)} serial number(s) "
                f"for {p.name}",
                422,
            )
        for u in sorted(picked, key=lambda u: u.serial):
            if u.status != "in_stock" or u.product_id != ln.product_id:
                raise InvoiceError(f"Serial {u.serial} is not in stock", 422)
        take = min(ol.reserved_qty, ln.qty)
        if take > 0:
            set_line_reserved(
                db, actor, ol, ol.reserved_qty - take, "invoice", balances=balances
            )
        cost = bal.avg_cost
        try:
            remove_stock(
                db,
                actor=actor,
                product=p,
                warehouse=wh,
                qty=ln.qty,
                unit_cost=cost,
                vendor_id=None,
                purchase_invoice_id=None,
                movement_type="sales_dispatch",
                sales_invoice_id=inv.id,
            )
        except (InsufficientStock, ReservedStockConflict) as e:
            raise too_many from e
        ln.unit_cost = cost
        ol.invoiced_qty = ol.invoiced_qty + ln.qty
        for u in picked:
            u.status = "sold"
            u.customer_id = inv.customer_id
            u.sold_at = sold_at
    db.flush()
    number = next_number(db, "tax_invoice", d)
    _check_not_before_last(db, inv, d)
    inv.number = number
    inv.status = "issued"
    inv.invoice_date = d
    inv.due_date = (
        d + timedelta(days=customer.payment_terms_days)
        if customer.payment_terms_days is not None
        else None
    )
    inv.bank_account_id = bank.id if bank is not None else None
    inv.seller_snapshot = seller_snapshot(get_profile(db), bank)
    inv.issued_at = sold_at
    inv.issued_by = actor.id if actor else None
    inv.updated_by = actor.id if actor else None
    osvc.recompute_status(o, list(olines.values()))
    db.flush()
    # order advance -> this invoice; leftovers -> credit if now invoiced
    hooks.on_invoice_issued(db, actor, inv)
    post_sales_invoice(db, inv, actor)  # journal counter is the last lock
    _audit(db, actor, inv, "issued", before=before, after=_audit_state(inv, lines))
    return inv


def cancel(
    db: Session, actor: User | None, inv: SalesInvoice, reason: str | None
) -> SalesInvoice:
    """Cancel an issued invoice (number kept). Same lock order as issue:
    stock back at each line's unit cost, serials back in stock, invoiced qty
    returned to the order and re-reserved as far as available; a closed order
    reopens. Money on the invoice goes back to the order as advance, or to
    customer credit if the order was closed."""
    if inv.status == "draft":
        raise InvoiceError("Invoice is draft; delete it instead", 409)
    if inv.status != "issued":
        raise InvoiceError(
            f"Invoice is {inv.status}; only an issued invoice can be cancelled", 409
        )
    reason = (reason or "").strip() or None
    if reason is None:
        raise InvoiceError("Give a reason", 422, ["body", "reason"])
    # the invoice row is locked: a credit note confirm waits on it
    notes = credit_note_refs(db, inv.id, status="confirmed")
    if notes:
        numbers = ", ".join(n["number"] for n in notes)
        raise InvoiceError(f"Cancel credit note {numbers} first", 409)
    o = osvc.get_order(db, inv.sales_order_id)
    lines = get_lines(db, inv.id)
    olines = _order_lines(db, o)
    prods = _products(db, {ln.product_id for ln in lines})
    serial_ids = _serial_ids_by_line(db, [ln.id for ln in lines])
    balances = lock_balances(db, prods)
    units = _lock_units(db, {u for ids in serial_ids.values() for u in ids})
    for ln in lines:
        for uid in serial_ids[ln.id]:
            u = units[uid]
            if u.status != "sold" or u.customer_id != inv.customer_id:
                raise InvoiceError(
                    f"Serial {u.serial} is no longer sold on this invoice", 409
                )
    wh = main_warehouse(db)
    for ln in lines:
        ol = olines[ln.sales_order_line_id]
        receive_stock(
            db,
            actor=actor,
            product=prods[ln.product_id],
            warehouse=wh,
            qty=ln.qty,
            unit_cost=ln.unit_cost if ln.unit_cost is not None else _ZERO,
            vendor_id=None,
            purchase_invoice_id=None,
            movement_type="sales_cancel",
            sales_invoice_id=inv.id,
        )
        ol.invoiced_qty = ol.invoiced_qty - ln.qty
        for uid in serial_ids[ln.id]:
            u = units[uid]
            u.status, u.customer_id, u.sold_at = "in_stock", None, None
    was = o.status
    if was == "closed":  # reopen; recompute picks partly_invoiced / confirmed
        o.status = "partly_invoiced"
        o.closed_at = o.closed_by = o.close_reason = None
    osvc.recompute_status(o, list(olines.values()))
    db.flush()
    for ln in lines:  # re-reserve the cancelled qty, as far as available
        ol = olines[ln.sales_order_line_id]
        short = ol.qty - ol.invoiced_qty - ol.reserved_qty
        take = min(ln.qty, short, max(available(balances[ln.product_id]), _ZERO))
        if take > 0:
            set_line_reserved(
                db,
                actor,
                ol,
                ol.reserved_qty + take,
                "invoice_cancel",
                balances=balances,
            )
    inv.status = "cancelled"
    inv.cancelled_at = now_utc()
    inv.cancelled_by = actor.id if actor else None
    inv.cancel_reason = reason
    inv.updated_by = actor.id if actor else None
    db.flush()
    # its money -> back to the order as advance (credit if it was closed)
    hooks.on_invoice_cancelled(db, actor, inv, o, order_was=was)
    # its settlements are undone before its own journals (counter last)
    undo_all_for(db, actor, "sales_invoice", inv.id, reason)
    for source in ("sales_invoice", "sales_invoice_cost"):
        reverse_source(db, source, inv.id, actor=actor, reason=reason)
    _audit(
        db,
        actor,
        inv,
        "cancelled",
        before={"status": "issued", "order_status": was},
        after={
            "status": "cancelled",
            "number": inv.number,
            "reason": reason,
            "order_status": o.status,
        },
    )
    return inv


_REFS = (
    "irn",
    "irn_ack_no",
    "irn_ack_date",
    "eway_bill_number",
    "eway_bill_date",
    "transporter_name",
    "vehicle_number",
    "notes",
)


def update_references(
    db: Session, actor: User, inv: SalesInvoice, data: InvoiceReferencesIn
) -> SalesInvoice:
    """Issued invoices: only IRN / ack / e-way bill / transport / notes."""
    if inv.status != "issued":
        raise InvoiceError(
            f"Invoice is {inv.status}; references can be edited only after issue",
            409,
        )
    fs = [f for f in _REFS if f in data.model_fields_set]
    if not fs:
        return inv

    def snap() -> dict[str, Any]:
        return {f: _jsonable(getattr(inv, f)) for f in fs}

    before = snap()
    for f in fs:
        setattr(inv, f, getattr(data, f))
    inv.updated_by = actor.id
    db.flush()
    _audit(db, actor, inv, "references_updated", before=before, after=snap())
    return inv


def _jsonable(v: Any) -> Any:
    return v.isoformat() if isinstance(v, date) else v


# --- views ------------------------------------------------------------------


def _draft_warnings(
    db: Session,
    o: SalesOrder,
    lines: Sequence[SalesInvoiceLine],
    serials: dict[int, list[SerialUnit]],
    balances: dict[uuid.UUID, Any],
) -> list[dict[str, Any]]:
    """What would stop issue now (besides no HSN, which line_views flags):
    more than can be invoiced, or a picked serial that left the shelf."""
    olines = {ln.id: ln for ln in osvc.get_lines(db, o.id)}
    out: list[dict[str, Any]] = []
    for ln in lines:
        ol = olines.get(ln.sales_order_line_id)
        if ol is not None:
            can = can_invoice_now(
                ol,
                balances.get(ln.product_id),
                order_open=o.status in OPEN_ORDER_STATUSES,
            )
            if ln.qty > can:
                out.append(
                    {
                        "code": "short",
                        "line_no": ln.line_no,
                        "message": f"Line {ln.line_no}: only {fmt_qty(can)} "
                        "can be invoiced now",
                    }
                )
        for u in serials.get(id(ln), []):
            if u.status != "in_stock":
                out.append(
                    {
                        "code": "serial_unavailable",
                        "line_no": ln.line_no,
                        "message": f"Line {ln.line_no}: serial {u.serial} "
                        "is not in stock",
                    }
                )
    return out


def _bank_label(db: Session, inv: SalesInvoice) -> str | None:
    """Draft / preview: the pick, else today's default. Issued / cancelled:
    the account frozen at issue (never today's default)."""
    if inv.status in (None, "draft"):
        acc = banks.resolve_for_invoice(db, inv.bank_account_id)
        return banks.label(acc) if acc is not None else None
    if inv.bank_account_id is not None:
        acc = db.get(banks.CompanyBankAccount, inv.bank_account_id)
        if acc is not None:
            return banks.label(acc)
    snap = inv.seller_snapshot or {}
    bank, num = snap.get("bank_name"), snap.get("bank_account_number") or ""
    if not bank and not num:
        return None
    return f"{bank or 'Bank account'} ••{num[-4:]}" if num else bank


def _view(
    db: Session,
    inv: SalesInvoice,
    o: SalesOrder,
    lines: Sequence[SalesInvoiceLine],
    serials: dict[int, list[SerialUnit]],
) -> dict[str, Any]:
    balances: dict[uuid.UUID, Any] = {}
    rows, warnings = qsvc.line_views(
        db, lines, inv.invoice_date or today_ist(), balances
    )
    for row, ln in zip(rows, lines, strict=True):
        if ln.unit_cost is not None:  # issued: the cost the stock left at
            row["cost"] = ln.unit_cost
            row["margin_pct"] = qsvc.margin_pct(
                ln.unit_price, ln.discount_pct, ln.unit_cost
            )
        row["sales_order_line_id"] = ln.sales_order_line_id
        row["serials"] = [
            {"id": u.id, "serial": u.serial, "imei": u.imei, "status": u.status}
            for u in serials.get(id(ln), [])
        ]
    if inv.status in (None, "draft"):  # preview rows have no status yet
        warnings += _draft_warnings(db, o, lines, serials, balances)
    snap = inv.customer_snapshot or {}
    return {
        "sales_order": {"id": o.id, "number": o.number},
        "customer_id": inv.customer_id,
        "customer_name": snap.get("name", ""),
        "customer_snapshot": inv.customer_snapshot,
        "ship_to": inv.ship_to,
        "place_of_supply": inv.place_of_supply,
        "seller_state_code": inv.seller_state_code,
        "invoice_date": inv.invoice_date,
        "customer_po_number": inv.customer_po_number,
        "transporter_name": inv.transporter_name,
        "vehicle_number": inv.vehicle_number,
        "notes": inv.notes,
        "terms": inv.terms,
        "bank_account_id": inv.bank_account_id,
        "bank_account_label": _bank_label(db, inv),
        "taxable_total": inv.taxable_total,
        "cgst_total": inv.cgst_total,
        "sgst_total": inv.sgst_total,
        "igst_total": inv.igst_total,
        "round_off": inv.round_off,
        "grand_total": inv.grand_total,
        "lines": rows,
        "warnings": warnings,
    }


def credit_note_refs(
    db: Session, invoice_id: uuid.UUID, *, status: str | None = None
) -> list[dict[str, Any]]:
    """The invoice's credit notes (any status unless given), oldest first:
    {id, number, date, total, status}."""
    q = select(CreditNote).where(CreditNote.invoice_id == invoice_id)
    if status is not None:
        q = q.where(CreditNote.status == status)
    return [
        {
            "id": n.id,
            "number": n.number,
            "date": n.note_date,
            "total": n.total,
            "status": n.status,
        }
        for n in db.scalars(
            q.order_by(CreditNote.created_at, CreditNote.id).execution_options(
                populate_existing=True
            )
        )
    ]


def payment_block(db: Session, inv: SalesInvoice) -> dict[str, Any]:
    """The invoice's payment figures (shown with payments.view only)."""
    paid = palloc.invoice_paid(db, inv.id)
    settled = palloc.invoice_settled(db, inv.id)
    return {
        "paid": paid,
        "settled": settled,
        "settlements": active_settlements(db, "sales_invoice", inv.id),
        "due": palloc.invoice_due(db, inv, paid, settled),
        "payment_status": palloc.payment_status(inv, paid, settled),
        "payments": palloc.invoice_payments(db, inv.id),
        "customer_credit": palloc.customer_credit(db, inv.customer_id),
    }


PAYMENT_KEYS = (
    "paid",
    "settled",
    "settlements",
    "due",
    "payment_status",
    "payments",
    "customer_credit",
)


def invoice_view(
    db: Session, inv: SalesInvoice, *, payments: bool = True
) -> dict[str, Any]:
    """`payments` False (caller lacks payments.view): the payment figures
    are null."""
    o = osvc.get_order(db, inv.sales_order_id)
    lines = get_lines(db, inv.id)
    by_line = serials_by_line(db, [ln.id for ln in lines])
    return {
        **_view(db, inv, o, lines, {id(ln): by_line.get(ln.id, []) for ln in lines}),
        **(payment_block(db, inv) if payments else dict.fromkeys(PAYMENT_KEYS)),
        "id": inv.id,
        "number": inv.number,
        "status": inv.status,
        "due_date": inv.due_date,
        "irn": inv.irn,
        "irn_ack_no": inv.irn_ack_no,
        "irn_ack_date": inv.irn_ack_date,
        "eway_bill_number": inv.eway_bill_number,
        "eway_bill_date": inv.eway_bill_date,
        "issued_at": inv.issued_at,
        "issued_by": inv.issued_by,
        "cancelled_at": inv.cancelled_at,
        "cancelled_by": inv.cancelled_by,
        "cancel_reason": inv.cancel_reason,
        "credit_notes": credit_note_refs(db, inv.id),
        "created_by": inv.created_by,
        "created_at": inv.created_at,
        "updated_at": inv.updated_at,
    }


def preview(db: Session, order_id: uuid.UUID, data: InvoiceIn) -> dict[str, Any]:
    """Priced draft without saving (a saved draft can be re-previewed)."""
    o = osvc.get_order(db, order_id)
    _require_open(o)
    lines, serials, totals = _build(db, o, data)
    inv = SalesInvoice(
        invoice_date=data.invoice_date, customer_po_number=o.customer_po_number
    )
    _refresh_party(db, inv, o)
    _apply_header(inv, data, partial=False)
    if "terms" not in data.model_fields_set:
        inv.terms = get_profile(db).invoice_terms
    _set_totals(inv, totals)
    return _view(
        db, inv, o, lines, {id(ln): s for ln, s in zip(lines, serials, strict=True)}
    )


# --- list -------------------------------------------------------------------


def _row_status(inv: SalesInvoice, paid: Decimal, settled: Decimal) -> str | None:
    """The payment status, or "overdue" when due > 0 past the due date."""
    status = palloc.payment_status(inv, paid, settled)
    if (
        status in ("unpaid", "partly_paid")
        and inv.due_date is not None
        and inv.due_date < today_ist()
    ):
        return "overdue"
    return status


def list_invoices(
    db: Session,
    *,
    status: str | None,
    payment_status: str | None = None,
    customer_id: uuid.UUID | None,
    date_from: date | None,
    date_to: date | None,
    q: str | None,
    limit: int,
    offset: int,
    payments: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Date filters compare `invoice_date`, so drafts saved without a date
    drop out when either bound is set; descending date order puts them first
    (NULLS FIRST). `payment_status` keeps issued invoices only. `payments`
    False (caller lacks payments.view): `due` / `payment_status` are null."""
    name = SalesInvoice.customer_snapshot["name"].astext
    # per invoice, via the allocations' invoice index; only the filter puts
    # it in the count
    paid = (
        select(func.coalesce(func.sum(PaymentAllocation.amount), 0))
        .where(
            PaymentAllocation.target == "invoice",
            PaymentAllocation.sales_invoice_id == SalesInvoice.id,
        )
        .correlate(SalesInvoice)
        .scalar_subquery()
    )
    settled = (
        select(func.coalesce(func.sum(DocumentSettlement.amount), 0))
        .where(
            DocumentSettlement.doc_type == "sales_invoice",
            DocumentSettlement.status == "active",
            DocumentSettlement.doc_id == SalesInvoice.id,
        )
        .correlate(SalesInvoice)
        .scalar_subquery()
    )
    got = paid + settled
    conds: list[Any] = []
    if status is not None:
        conds.append(SalesInvoice.status == status)
    if payment_status is not None:
        conds.append(SalesInvoice.status == "issued")
        late = (
            (SalesInvoice.grand_total - got > 0)
            & SalesInvoice.due_date.is_not(None)
            & (SalesInvoice.due_date < today_ist())
        )
        conds.append(
            {
                "unpaid": (got <= 0) & ~late,
                "partly_paid": (got > 0) & (got < SalesInvoice.grand_total) & ~late,
                # got > 0: a ₹0 invoice is unpaid, never both
                "paid": (got > 0) & (got >= SalesInvoice.grand_total),
                "overdue": late,
            }[payment_status]
        )
    if customer_id is not None:
        conds.append(SalesInvoice.customer_id == customer_id)
    if date_from is not None:
        conds.append(SalesInvoice.invoice_date >= date_from)
    if date_to is not None:
        conds.append(SalesInvoice.invoice_date <= date_to)
    term = (q or "").strip()
    if term:
        pat = f"%{qsvc.escape_like(term)}%"
        conds.append(
            or_(
                SalesInvoice.number.ilike(pat, escape="\\"),
                name.ilike(pat, escape="\\"),
                SalesOrder.number.ilike(pat, escape="\\"),
            )
        )
    base = select(SalesInvoice, SalesOrder.number, paid, settled).join(
        SalesOrder, SalesOrder.id == SalesInvoice.sales_order_id
    )
    total = (
        db.scalar(
            select(func.count())
            .select_from(SalesInvoice)
            .join(SalesOrder, SalesOrder.id == SalesInvoice.sales_order_id)
            .where(*conds)
        )
        or 0
    )
    rows = db.execute(
        base.where(*conds)
        .order_by(
            SalesInvoice.invoice_date.desc(),
            SalesInvoice.number.desc().nulls_first(),
            SalesInvoice.created_at.desc(),
        )
        .limit(limit)
        .offset(offset)
    ).all()
    return [
        {
            "id": r.id,
            "number": r.number,
            "status": r.status,
            "invoice_date": r.invoice_date,
            "due_date": r.due_date,
            "customer_id": r.customer_id,
            "customer_name": (r.customer_snapshot or {}).get("name", ""),
            "sales_order_id": r.sales_order_id,
            "order_number": onum,
            "grand_total": r.grand_total,
            "due": palloc.invoice_due(db, r, Decimal(p), Decimal(st))
            if payments
            else None,
            "payment_status": _row_status(r, Decimal(p), Decimal(st))
            if payments
            else None,
        }
        for r, onum, p, st in rows
    ], total
