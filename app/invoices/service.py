"""Sales invoices. Drafts here: create / edit / delete / preview / views.
Callers lock the order row (FOR UPDATE) before create / update / delete; the
invoice row is locked after it. Functions flush; routers commit."""

import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.common.time import today_ist
from app.company.service import get_profile
from app.inventory.models import Product
from app.invoices.models import SalesInvoice, SalesInvoiceLine, SalesInvoiceLineSerial
from app.invoices.schemas import InvoiceIn
from app.masters.models import HsnCode
from app.sales import orders as osvc
from app.sales import quotations as qsvc
from app.sales import tax
from app.sales.models import OPEN_ORDER_STATUSES, SalesOrder
from app.sales.quotations import QuotationError
from app.sales.reservations import can_invoice_now  # noqa: F401  (re-exported)
from app.serials.models import SerialUnit

_ZERO = Decimal(0)
DRAFT_EXISTS = "Finish or delete the draft invoice first"
_HEADER = ("transporter_name", "vehicle_number", "notes", "terms")


class InvoiceError(QuotationError):
    """Same shape as QuotationError (status code, optional body loc)."""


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


def _serials_by_line(
    db: Session, line_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[SerialUnit]]:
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
        "invoice_date": inv.invoice_date.isoformat(),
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
    return lines, serials, totals


def _set_totals(inv: SalesInvoice, t: tax.Totals) -> None:
    inv.taxable_total = t.taxable_total
    inv.cgst_total = t.cgst_total
    inv.sgst_total = t.sgst_total
    inv.igst_total = t.igst_total
    inv.round_off = t.round_off
    inv.grand_total = t.grand_total


def _apply_header(inv: SalesInvoice, data: InvoiceIn, *, partial: bool) -> None:
    fs = data.model_fields_set
    for f in _HEADER:
        if not partial or f in fs:
            setattr(inv, f, getattr(data, f))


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
    lines, serials, totals = _build(db, o, data)
    snap = o.customer_snapshot or {}
    try:
        with db.begin_nested():
            inv = SalesInvoice(
                status="draft",
                sales_order_id=o.id,
                customer_id=o.customer_id,
                customer_snapshot=o.customer_snapshot,
                ship_to=snap.get("shipping_address") or snap.get("billing_address"),
                place_of_supply=o.place_of_supply,
                seller_state_code=o.seller_state_code,
                invoice_date=data.invoice_date or today_ist(),
                customer_po_number=o.customer_po_number,
                created_by=actor.id,
                updated_by=actor.id,
            )
            _apply_header(inv, data, partial=False)
            if "terms" not in data.model_fields_set:
                inv.terms = get_profile(db).invoice_terms
            _set_totals(inv, totals)
            db.add(inv)
            db.flush()
            _save_lines(db, inv, lines, serials)
    except IntegrityError as e:
        raise InvoiceError(DRAFT_EXISTS, 409) from e
    _audit(db, actor, inv, "created", after=_audit_state(inv, lines))
    return inv


def _require_draft(inv: SalesInvoice, verb: str) -> None:
    if inv.status != "draft":
        raise InvoiceError(f"Invoice is {inv.status}; only a draft can be {verb}", 409)


def update_draft(
    db: Session, actor: User, o: SalesOrder, inv: SalesInvoice, data: InvoiceIn
) -> SalesInvoice:
    _require_draft(inv, "edited")
    _require_open(o)
    old = get_lines(db, inv.id)
    before = _audit_state(inv, old)
    lines, serials, totals = _build(db, o, data)
    db.execute(delete(SalesInvoiceLine).where(SalesInvoiceLine.invoice_id == inv.id))
    db.expire_all()
    inv = get_invoice(db, inv.id)
    if data.invoice_date is not None:
        inv.invoice_date = data.invoice_date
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


# --- views ------------------------------------------------------------------


def _view(
    db: Session,
    inv: SalesInvoice,
    o: SalesOrder,
    lines: Sequence[SalesInvoiceLine],
    serials: dict[int, list[SerialUnit]],
) -> dict[str, Any]:
    rows, warnings = qsvc.line_views(db, lines, inv.invoice_date)
    for row, ln in zip(rows, lines, strict=True):
        if ln.unit_cost is not None:  # issued: the cost the stock left at
            row["cost"] = ln.unit_cost
            row["margin_pct"] = qsvc.margin_pct(
                ln.unit_price, ln.discount_pct, ln.unit_cost
            )
        row["sales_order_line_id"] = ln.sales_order_line_id
        row["serials"] = [
            {"id": u.id, "serial": u.serial, "imei": u.imei}
            for u in serials.get(id(ln), [])
        ]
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
        "taxable_total": inv.taxable_total,
        "cgst_total": inv.cgst_total,
        "sgst_total": inv.sgst_total,
        "igst_total": inv.igst_total,
        "round_off": inv.round_off,
        "grand_total": inv.grand_total,
        "lines": rows,
        "warnings": warnings,
    }


def invoice_view(db: Session, inv: SalesInvoice) -> dict[str, Any]:
    o = osvc.get_order(db, inv.sales_order_id)
    lines = get_lines(db, inv.id)
    by_line = _serials_by_line(db, [ln.id for ln in lines])
    return {
        **_view(db, inv, o, lines, {id(ln): by_line.get(ln.id, []) for ln in lines}),
        "id": inv.id,
        "number": inv.number,
        "status": inv.status,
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
        "created_by": inv.created_by,
        "created_at": inv.created_at,
        "updated_at": inv.updated_at,
    }


def preview(db: Session, order_id: uuid.UUID, data: InvoiceIn) -> dict[str, Any]:
    """Priced draft without saving (a saved draft can be re-previewed)."""
    o = osvc.get_order(db, order_id)
    _require_open(o)
    lines, serials, totals = _build(db, o, data)
    snap = o.customer_snapshot or {}
    inv = SalesInvoice(
        customer_id=o.customer_id,
        customer_snapshot=o.customer_snapshot,
        ship_to=snap.get("shipping_address") or snap.get("billing_address"),
        place_of_supply=o.place_of_supply,
        seller_state_code=o.seller_state_code,
        invoice_date=data.invoice_date or today_ist(),
        customer_po_number=o.customer_po_number,
    )
    _apply_header(inv, data, partial=False)
    if "terms" not in data.model_fields_set:
        inv.terms = get_profile(db).invoice_terms
    _set_totals(inv, totals)
    return _view(
        db, inv, o, lines, {id(ln): s for ln, s in zip(lines, serials, strict=True)}
    )


# --- list -------------------------------------------------------------------


def list_invoices(
    db: Session,
    *,
    status: str | None,
    customer_id: uuid.UUID | None,
    date_from: date | None,
    date_to: date | None,
    q: str | None,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    name = SalesInvoice.customer_snapshot["name"].astext
    conds: list[Any] = []
    if status is not None:
        conds.append(SalesInvoice.status == status)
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
    base = select(SalesInvoice, SalesOrder.number).join(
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
            "customer_id": r.customer_id,
            "customer_name": (r.customer_snapshot or {}).get("name", ""),
            "sales_order_id": r.sales_order_id,
            "order_number": onum,
            "grand_total": r.grand_total,
        }
        for r, onum in rows
    ], total
