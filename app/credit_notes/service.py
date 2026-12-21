"""Credit notes (sales returns): drafts against an issued invoice, confirm
(number, stock back, serials, journal, the credit applied to the invoice)
and cancel.

Lock order, as taken:
- confirm: invoice row -> credit note row -> CN number sequence -> MAIN
  stock balances of back-in-stock products (product id order) -> the serial
  units on its lines (id order) -> the new holder payment (no wait) -> the
  journal counter (note entry, then the holder's move entries).
- cancel: invoice row -> credit note row -> MAIN balances of the products
  that came back (product id order) -> the serial units on its lines (id
  order) -> the holder payment -> its allocation rows -> the journal counter
  (reverse moves, then the note's reversal).
- draft create / update / delete: invoice row -> credit note row -> the
  picked serial units (id order).
No order row is locked. Locking the invoice first serialises everything that
returns goods from it (two notes can't both take the last units) and the
invoice's own cancel (which locks order -> invoice). Serial provenance (draft
picks and units taken back) lives in credit_note_line_serials; a unit is on
at most one live pick (see `_check_pick_conflicts`), checked under its lock.
The note's credit is held by a `CustomerPayment` of kind 'credit_note' (mode
NULL, number = the note's number) that goes through the allocation moves
like any receipt. Confirm and cancel commit; draft functions flush."""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from app.accounting.posting import original_entry, post_credit_note, reverse_source
from app.audit.service import record
from app.auth.models import User
from app.common.time import now_utc, today_ist
from app.credit_notes.models import (
    REASON_LABELS,
    CreditNote,
    CreditNoteLine,
    CreditNoteLineSerial,
)
from app.credit_notes.schemas import (
    CreditNoteIn,
    CreditNoteInvoice,
    CreditNoteLineIn,
    CreditNoteLineOut,
    CreditNoteOut,
    CreditNoteProduct,
    CreditNoteRow,
    CreditNoteSerial,
    CreditNoteUpdateIn,
    CreditNoteWarning,
    InvoiceReturnable,
    InvoiceReturnableLine,
)
from app.customers.models import Customer
from app.inventory.models import Product, StockBalance, StockMovement, Warehouse
from app.inventory.service import fmt_qty, main_warehouse, receive_stock, remove_stock
from app.invoices.models import SalesInvoice, SalesInvoiceLine, SalesInvoiceLineSerial
from app.invoices.service import _fy_bounds
from app.numbering.service import next_number
from app.payments import allocations as alloc
from app.payments.models import CustomerPayment, PaymentAllocation, RefundSource
from app.payments.service import customer_name_sql
from app.purchases.service import CancelBlocked
from app.sales.models import SalesOrder
from app.sales.quotations import customer_name, escape_like
from app.sales.tax import round2, round_rupee
from app.serials.models import SerialUnit

ZERO = Decimal("0.00")
_QTY0 = Decimal("0.000")
_UNIT = Decimal("0.0001")


class CreditNoteError(Exception):
    """`loc` set -> a 422 tied to that body path; else a plain message."""

    def __init__(
        self, message: str, status_code: int, loc: list[str | int] | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.loc = loc


# --- loading / locking -------------------------------------------------------------


def get_note(db: Session, note_id: uuid.UUID) -> CreditNote:
    note = db.get(CreditNote, note_id)
    if note is None:
        raise CreditNoteError("Credit note not found", 404)
    return note


def _lock_invoice(db: Session, invoice_id: uuid.UUID) -> SalesInvoice | None:
    return db.scalar(
        select(SalesInvoice)
        .where(SalesInvoice.id == invoice_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _lock_note(db: Session, note_id: uuid.UUID) -> CreditNote:
    note = db.scalar(
        select(CreditNote)
        .where(CreditNote.id == note_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if note is None:
        raise CreditNoteError("Credit note not found", 404)
    return note


def _lock_for_change(
    db: Session, note_id: uuid.UUID
) -> tuple[SalesInvoice, CreditNote]:
    """The note's invoice row, then the note row, both FOR UPDATE."""
    first = get_note(db, note_id)
    inv = _lock_invoice(db, first.invoice_id)
    note = _lock_note(db, note_id)
    assert inv is not None  # FK
    return inv, note


def _lines(db: Session, note_id: uuid.UUID) -> list[CreditNoteLine]:
    return list(
        db.scalars(
            select(CreditNoteLine)
            .where(CreditNoteLine.credit_note_id == note_id)
            .order_by(CreditNoteLine.position)
            .execution_options(populate_existing=True)
        )
    )


def _invoice_lines(db: Session, invoice_id: uuid.UUID) -> dict[uuid.UUID, Any]:
    return {
        ln.id: ln
        for ln in db.scalars(
            select(SalesInvoiceLine)
            .where(SalesInvoiceLine.invoice_id == invoice_id)
            .order_by(SalesInvoiceLine.line_no)
        )
    }


def _products(db: Session, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, Product]:
    want = set(ids)
    if not want:
        return {}
    return {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(want)))}


# --- what has come back already ----------------------------------------------------


@dataclass
class _Back:
    qty: Decimal = _QTY0
    taxable: Decimal = ZERO
    cgst: Decimal = ZERO
    sgst: Decimal = ZERO
    igst: Decimal = ZERO


def _returned(db: Session, invoice_id: uuid.UUID) -> dict[uuid.UUID, _Back]:
    """Per invoice line: Σ over the invoice's confirmed credit notes (read
    fresh; callers hold the invoice row, so no other note confirms
    meanwhile)."""
    L, N = CreditNoteLine, CreditNote
    rows = db.execute(
        select(
            L.invoice_line_id,
            func.sum(L.qty),
            func.sum(L.taxable),
            func.sum(L.cgst),
            func.sum(L.sgst),
            func.sum(L.igst),
        )
        .join(N, N.id == L.credit_note_id)
        .where(N.invoice_id == invoice_id, N.status == "confirmed")
        .group_by(L.invoice_line_id)
    ).all()
    return {
        lid: _Back(Decimal(q), Decimal(t), Decimal(c), Decimal(s), Decimal(i))
        for lid, q, t, c, s, i in rows
    }


def _earlier_total(db: Session, invoice_id: uuid.UUID) -> Decimal:
    total = db.scalar(
        select(func.sum(CreditNote.total)).where(
            CreditNote.invoice_id == invoice_id, CreditNote.status == "confirmed"
        )
    )
    return Decimal(total or 0).quantize(ZERO)


def _sold_units(
    db: Session, line_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[SerialUnit]]:
    """Units picked on each invoice line (any status), by serial."""
    out: dict[uuid.UUID, list[SerialUnit]] = {lid: [] for lid in line_ids}
    if not line_ids:
        return out
    for lid, u in db.execute(
        select(SalesInvoiceLineSerial.line_id, SerialUnit)
        .join(SerialUnit, SerialUnit.id == SalesInvoiceLineSerial.serial_unit_id)
        .where(SalesInvoiceLineSerial.line_id.in_(line_ids))
        .order_by(SerialUnit.serial)
        .execution_options(populate_existing=True)
    ).all():
        out[lid].append(u)
    return out


def _held_by(db: Session, unit_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    """Unit -> the issued invoice it was sold on last (a unit returned and
    sold again sits on two invoices)."""
    ids = list(set(unit_ids))
    if not ids:
        return {}
    rows = db.execute(
        select(SalesInvoiceLineSerial.serial_unit_id, SalesInvoice.id)
        .join(SalesInvoiceLine, SalesInvoiceLine.id == SalesInvoiceLineSerial.line_id)
        .join(SalesInvoice, SalesInvoice.id == SalesInvoiceLine.invoice_id)
        .where(
            SalesInvoiceLineSerial.serial_unit_id.in_(ids),
            SalesInvoice.status == "issued",
        )
        .order_by(SalesInvoice.issued_at.desc(), SalesInvoice.id.desc())
    ).all()
    out: dict[uuid.UUID, uuid.UUID] = {}
    for uid, iid in rows:
        out.setdefault(uid, iid)
    return out


def _returnable_units(
    db: Session, inv: SalesInvoice, line_ids: Sequence[uuid.UUID]
) -> tuple[dict[uuid.UUID, list[SerialUnit]], dict[uuid.UUID, list[SerialUnit]]]:
    """(all units sold on each line, those that can come back now: still
    sold to this customer on this invoice)."""
    sold = _sold_units(db, line_ids)
    held = _held_by(db, [u.id for us in sold.values() for u in us])
    ok = {
        lid: [
            u
            for u in us
            if u.status == "sold"
            and u.customer_id == inv.customer_id
            and held.get(u.id) == inv.id
        ]
        for lid, us in sold.items()
    }
    return sold, ok


# --- validation --------------------------------------------------------------------


FY_BOUND = "Credit note date must be in this or the previous financial year"


def _check_date(d: date, invoice_date: date | None, loc: list[str | int]) -> None:
    """Not in the future, not before the previous fiscal year, not before
    the invoice."""
    today = today_ist()
    if d > today:
        raise CreditNoteError("Credit note date can't be in the future", 422, loc)
    this_start, _ = _fy_bounds(today)
    if d < date(this_start.year - 1, 4, 1):
        raise CreditNoteError(FY_BOUND, 422, loc)
    if invoice_date is not None and d < invoice_date:
        raise CreditNoteError(
            f"Credit note date can't be before the invoice date "
            f"({invoice_date:%d-%m-%Y})",
            422,
            loc,
        )


def _require_issued(
    inv: SalesInvoice | None, loc: list[str | int] | None
) -> SalesInvoice:
    if inv is None:
        raise CreditNoteError("Invoice not found", 422, loc)
    if inv.status != "issued":
        raise CreditNoteError(
            f"Invoice is {inv.status}; only an issued invoice can take a credit note",
            422,
            loc,
        )
    return inv


def _left_message(left: Decimal) -> str:
    if left <= 0:
        return "nothing left to return"
    return f"only {fmt_qty(left)} left to return"


def _is_whole(q: Decimal) -> bool:
    return q == q.to_integral_value()


def _check_body(
    db: Session,
    inv: SalesInvoice,
    note_id: uuid.UUID | None,
    items: list[CreditNoteLineIn],
) -> tuple[dict[uuid.UUID, Any], dict[uuid.UUID, Product], dict[uuid.UUID, SerialUnit]]:
    """Lines are on the invoice, once each, within what's left to return;
    serial picks are units sold on that line, still with the customer, and
    not on another live note (`_check_pick_conflicts`). Returns the invoice
    lines, products and picked units."""
    # serial units FOR UPDATE (after the invoice and note rows): pick
    # conflicts are checked under their locks
    _lock_unit_ids(db, {sid for ln in items for sid in ln.serial_ids})
    ilines = _invoice_lines(db, inv.id)
    prods = _products(db, {il.product_id for il in ilines.values()})
    returned = _returned(db, inv.id)
    _, ok = _returnable_units(db, inv, list(ilines))
    picked: dict[uuid.UUID, SerialUnit] = {}
    seen: set[uuid.UUID] = set()
    for i, ln in enumerate(items):
        loc: list[str | int] = ["body", "lines", i]
        il = ilines.get(ln.invoice_line_id)
        if il is None:
            raise CreditNoteError(
                "Line is not on this invoice", 422, [*loc, "invoice_line_id"]
            )
        if il.id in seen:
            raise CreditNoteError(
                "Line is listed twice", 422, [*loc, "invoice_line_id"]
            )
        seen.add(il.id)
        p = prods[il.product_id]
        serialized = p.tracking_type == "serialized"
        if serialized and not _is_whole(ln.qty):
            raise CreditNoteError(
                f"Quantity of {p.name} must be a whole number", 422, [*loc, "qty"]
            )
        left = il.qty - returned.get(il.id, _Back()).qty
        if ln.qty > left:
            msg = _left_message(left)
            raise CreditNoteError(msg[0].upper() + msg[1:], 422, [*loc, "qty"])
        sloc = [*loc, "serial_ids"]
        if ln.serial_ids and not serialized:
            raise CreditNoteError(f"{p.name} isn't serialized", 422, sloc)
        if len(set(ln.serial_ids)) != len(ln.serial_ids):
            raise CreditNoteError("Serial listed twice", 422, sloc)
        if len(ln.serial_ids) > ln.qty:
            raise CreditNoteError("More serials than quantity", 422, sloc)
        can = {u.id: u for u in ok.get(il.id, [])}
        for sid in ln.serial_ids:
            u = can.get(sid)
            if u is None:
                got = db.get(SerialUnit, sid)
                name = f"Serial {got.serial}" if got else "Serial"
                raise CreditNoteError(
                    f"{name} can't be returned on this line: it wasn't sold on "
                    "it, or is already back",
                    422,
                    sloc,
                )
            picked[sid] = u
    _check_pick_conflicts(db, inv, note_id, list(picked.values()))
    return ilines, prods, picked


def _lock_unit_ids(db: Session, ids: Iterable[uuid.UUID]) -> list[SerialUnit]:
    want = sorted(set(ids))
    if not want:
        return []
    return list(
        db.scalars(
            select(SerialUnit)
            .where(SerialUnit.id.in_(want))
            .order_by(SerialUnit.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )


def _check_pick_conflicts(
    db: Session,
    inv: SalesInvoice,
    note_id: uuid.UUID | None,
    units: list[SerialUnit],
) -> None:
    """Callers hold the units' locks. A unit can be on one live pick at a
    time: refused when another draft credit note (any invoice) has it, or a
    confirmed one of this invoice took it back. A confirmed note of an
    earlier sale doesn't block it: the unit was sold again since (it is
    returnable here), so it can come back again; that older note's cancel is
    refused by its own checks."""
    if not units:
        return
    by_id = {u.id: u for u in units}
    conds = [
        CreditNoteLineSerial.serial_unit_id.in_(list(by_id)),
        CreditNote.status != "cancelled",
        or_(CreditNote.status == "draft", CreditNote.invoice_id == inv.id),
    ]
    if note_id is not None:
        conds.append(CreditNote.id != note_id)
    rows = db.execute(
        select(
            CreditNoteLineSerial.serial_unit_id, CreditNote.status, SalesInvoice.number
        )
        .join(
            CreditNoteLine,
            CreditNoteLine.id == CreditNoteLineSerial.credit_note_line_id,
        )
        .join(CreditNote, CreditNote.id == CreditNoteLine.credit_note_id)
        .join(SalesInvoice, SalesInvoice.id == CreditNote.invoice_id)
        .where(*conds)
        .order_by(CreditNoteLineSerial.serial_unit_id)
    ).all()
    if rows:
        uid, status, inv_no = rows[0]
        where = (
            f"another draft credit note (invoice {inv_no})"
            if status == "draft"
            else "a confirmed credit note of this invoice"
        )
        raise CreditNoteError(f"Serial {by_id[uid].serial} is already on {where}", 422)


# --- amounts -----------------------------------------------------------------------


def _price(
    db: Session,
    inv: SalesInvoice,
    note: CreditNote,
    lines: Sequence[CreditNoteLine],
    ilines: dict[uuid.UUID, Any] | None = None,
) -> None:
    """Each line from its invoice line: taxable pro rata, GST at the line's
    rate and split; a line returning the last of its invoice line takes
    exactly what is left of it. The total is rounded to the rupee like the
    invoice; when every invoice line is then fully returned it is the
    invoice total less the earlier confirmed notes (no paise left behind)."""
    ilines = ilines if ilines is not None else _invoice_lines(db, inv.id)
    returned = _returned(db, inv.id)
    intra = inv.place_of_supply == inv.seller_state_code
    this: dict[uuid.UUID, Decimal] = {}
    for ln in lines:
        il = ilines[ln.invoice_line_id]
        prev = returned.get(il.id, _Back())
        rate = il.gst_rate
        ln.product_id = il.product_id
        ln.gst_rate = rate
        ln.unit_taxable = (il.taxable_value / il.qty).quantize(_UNIT)
        if prev.qty + ln.qty == il.qty:
            taxable = il.taxable_value - prev.taxable
            cgst, sgst, igst = (
                il.cgst - prev.cgst,
                il.sgst - prev.sgst,
                il.igst - prev.igst,
            )
        else:
            taxable = round2(il.taxable_value * ln.qty / il.qty)
            if intra:
                half = round2(taxable * rate / 200)
                cgst, sgst, igst = half, half, ZERO
            else:
                cgst, sgst, igst = ZERO, ZERO, round2(taxable * rate / 100)
        ln.taxable, ln.cgst, ln.sgst, ln.igst = taxable, cgst, sgst, igst
        ln.cess = ZERO
        ln.total = taxable + cgst + sgst + igst
        this[il.id] = this.get(il.id, _QTY0) + ln.qty
    note.taxable_total = sum((ln.taxable for ln in lines), ZERO)
    note.cgst = sum((ln.cgst for ln in lines), ZERO)
    note.sgst = sum((ln.sgst for ln in lines), ZERO)
    note.igst = sum((ln.igst for ln in lines), ZERO)
    note.cess = ZERO
    raw = sum((ln.total for ln in lines), ZERO)
    full = all(
        returned.get(il.id, _Back()).qty + this.get(il.id, _QTY0) == il.qty
        for il in ilines.values()
    )
    total = inv.grand_total - _earlier_total(db, inv.id) if full else round_rupee(raw)
    note.total = total
    note.round_off = total - raw


# --- drafts ------------------------------------------------------------------------


def _replace_lines(
    db: Session, inv: SalesInvoice, note: CreditNote, items: list[CreditNoteLineIn]
) -> list[CreditNoteLine]:
    ilines, _, picked = _check_body(db, inv, note.id, items)
    for old in _lines(db, note.id):  # their picks go with them (cascade)
        db.delete(old)
    db.flush()
    rows = [
        CreditNoteLine(
            credit_note_id=note.id,
            position=i,
            invoice_line_id=ln.invoice_line_id,
            product_id=ilines[ln.invoice_line_id].product_id,
            qty=ln.qty,
            back_in_stock=ln.back_in_stock,
            unit_taxable=ZERO,
        )
        for i, ln in enumerate(items, start=1)
    ]
    db.add_all(rows)
    db.flush()
    db.add_all(
        CreditNoteLineSerial(credit_note_line_id=row.id, serial_unit_id=sid)
        for row, ln in zip(rows, items, strict=True)
        for sid in ln.serial_ids
        if sid in picked
    )
    _price(db, inv, note, rows, ilines)
    db.flush()
    return rows


def _picks(
    db: Session, line_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[SerialUnit]]:
    """Units on each note line (draft picks / taken back), by serial."""
    out: dict[uuid.UUID, list[SerialUnit]] = {lid: [] for lid in line_ids}
    if not line_ids:
        return out
    for lid, u in db.execute(
        select(CreditNoteLineSerial.credit_note_line_id, SerialUnit)
        .join(SerialUnit, SerialUnit.id == CreditNoteLineSerial.serial_unit_id)
        .where(CreditNoteLineSerial.credit_note_line_id.in_(line_ids))
        .order_by(SerialUnit.serial)
        .execution_options(populate_existing=True)
    ).all():
        out[lid].append(u)
    return out


def _head_audit(note: CreditNote, lines: Sequence[CreditNoteLine]) -> dict[str, Any]:
    return {
        "invoice_id": str(note.invoice_id),
        "note_date": note.note_date.isoformat(),
        "reason": note.reason,
        "total": str(note.total),
        "lines": [
            {
                "line_no": ln.position,
                "invoice_line_id": str(ln.invoice_line_id),
                "qty": str(ln.qty),
                "back_in_stock": ln.back_in_stock,
                "total": str(ln.total),
            }
            for ln in lines
        ],
    }


def _audit(
    db: Session,
    actor: User | None,
    note: CreditNote,
    action: str,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    record(
        db,
        actor=actor,
        action=f"credit_note.{action}",
        entity_type="credit_note",
        entity_id=note.id,
        before=before,
        after=after,
    )


def create_note(db: Session, actor: User, data: CreditNoteIn) -> CreditNote:
    """A draft against an issued invoice; flushed, not committed."""
    inv = _require_issued(_lock_invoice(db, data.invoice_id), ["body", "invoice_id"])
    d = data.note_date or today_ist()
    _check_date(d, inv.invoice_date, ["body", "note_date"])
    note = CreditNote(
        invoice_id=inv.id,
        customer_id=inv.customer_id,
        note_date=d,
        reason=data.reason,
        notes=data.notes,
        status="draft",
        created_by=actor.id,
    )
    db.add(note)
    db.flush()
    lines = _replace_lines(db, inv, note, data.lines)
    _audit(db, actor, note, "created", after=_head_audit(note, lines))
    return note


def update_note(
    db: Session, actor: User, note_id: uuid.UUID, data: CreditNoteUpdateIn
) -> CreditNote:
    """Replace date, reason, notes and all lines of a draft; flushed."""
    inv, note = _lock_for_change(db, note_id)
    if note.status != "draft":
        raise CreditNoteError("Only a draft can be edited", 409)
    _require_issued(inv, None)
    before = _head_audit(note, _lines(db, note.id))
    d = data.note_date or note.note_date
    _check_date(d, inv.invoice_date, ["body", "note_date"])
    note.note_date = d
    note.reason = data.reason
    note.notes = data.notes
    lines = _replace_lines(db, inv, note, data.lines)
    _audit(db, actor, note, "updated", before=before, after=_head_audit(note, lines))
    return note


def delete_note(db: Session, actor: User, note_id: uuid.UUID) -> None:
    """Hard delete a draft (lines cascade, picks let go); flushed."""
    _, note = _lock_for_change(db, note_id)
    if note.status != "draft":
        raise CreditNoteError("Only a draft can be deleted", 409)
    _audit(db, actor, note, "deleted", before=_head_audit(note, _lines(db, note.id)))
    db.delete(note)  # lines and their picks cascade
    db.flush()


# --- confirm -----------------------------------------------------------------------


def _lock_balances(
    db: Session, product_ids: set[uuid.UUID], wh: Warehouse
) -> dict[uuid.UUID, StockBalance]:
    if not product_ids:
        return {}
    return {
        b.product_id: b
        for b in db.scalars(
            select(StockBalance)
            .where(
                StockBalance.product_id.in_(product_ids),
                StockBalance.warehouse_id == wh.id,
            )
            .order_by(StockBalance.product_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }


def _lock_units(
    db: Session, line_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[SerialUnit]]:
    """Units on the note's lines (from credit_note_line_serials), FOR UPDATE
    in id order; by line."""
    links = db.execute(
        select(
            CreditNoteLineSerial.credit_note_line_id,
            CreditNoteLineSerial.serial_unit_id,
        ).where(CreditNoteLineSerial.credit_note_line_id.in_(list(line_ids)))
    ).all()
    units = {u.id: u for u in _lock_unit_ids(db, [uid for _, uid in links])}
    out: dict[uuid.UUID, list[SerialUnit]] = {}
    for lid, uid in links:
        out.setdefault(lid, []).append(units[uid])
    return out


def _sale_costs(db: Session, inv: SalesInvoice) -> dict[uuid.UUID, Decimal]:
    """Product -> the unit cost its stock left at on this invoice."""
    out: dict[uuid.UUID, Decimal] = {}
    for pid, cost in db.execute(
        select(StockMovement.product_id, StockMovement.unit_cost)
        .where(
            StockMovement.sales_invoice_id == inv.id,
            StockMovement.type == "sales_dispatch",
        )
        .order_by(StockMovement.created_at, StockMovement.id)
    ).all():
        out.setdefault(pid, cost)
    return out


def _serial_audit(
    db: Session, actor: User | None, u: SerialUnit, before: str, note: CreditNote
) -> None:
    record(
        db,
        actor=actor,
        action="serial_unit.updated",
        entity_type="serial_unit",
        entity_id=u.id,
        before={"status": before},
        after={"status": u.status, "credit_note_id": str(note.id)},
    )


def confirm_note(db: Session, actor: User | None, note_id: uuid.UUID) -> CreditNote:
    """Number the note, bring back-in-stock goods in at the cost they left
    at, take back the serials, post the journal and apply the credit to the
    invoice (the rest stays customer credit). One transaction, committed
    here; on any failure nothing is written."""
    try:
        inv, note = _lock_for_change(db, note_id)
        if note.status != "draft":
            raise CreditNoteError(f"Credit note is already {note.status}", 409)
        if inv.status != "issued":
            raise CreditNoteError(
                f"Invoice {inv.number} is {inv.status}; it can't take a credit note",
                409,
            )
        lines = _lines(db, note.id)
        if not lines:
            raise CreditNoteError("Add at least one line before confirming", 422)
        _check_date(note.note_date, inv.invoice_date, ["note_date"])
        ilines = _invoice_lines(db, inv.id)
        prods = _products(db, {ln.product_id for ln in lines})
        returned = _returned(db, inv.id)
        for ln in lines:
            il = ilines[ln.invoice_line_id]
            left = il.qty - returned.get(il.id, _Back()).qty
            if ln.qty > left:
                raise CreditNoteError(f"Line {ln.position}: {_left_message(left)}", 422)
        _price(db, inv, note, lines, ilines)
        note.number = next_number(db, "credit_note", note.note_date)
        wh = main_warehouse(db)
        back = [ln for ln in lines if ln.back_in_stock]
        _lock_balances(db, {ln.product_id for ln in back}, wh)
        by_line = _lock_units(db, [ln.id for ln in lines])
        _check_pick_conflicts(
            db, inv, note.id, [u for us in by_line.values() for u in us]
        )
        _, ok = _returnable_units(db, inv, list(ilines))
        sold = _sold_units(db, list(ilines))
        for ln in lines:
            p = prods[ln.product_id]
            picked = by_line.get(ln.id, [])
            need = int(ln.qty) if sold.get(ln.invoice_line_id) else 0
            if len(picked) != need:
                raise CreditNoteError(
                    f"Line {ln.position}: pick {need} serial number(s) for "
                    f"{p.name}; {len(picked)} picked",
                    422,
                )
            can = {u.id for u in ok.get(ln.invoice_line_id, [])}
            for u in picked:
                if u.id not in can:
                    raise CreditNoteError(
                        f"Serial {u.serial} can't be returned on this invoice now",
                        422,
                    )
        costs = _sale_costs(db, inv)
        for ln in sorted(lines, key=lambda x: (str(x.product_id), x.position)):
            if not ln.back_in_stock:
                ln.stock_value = None
                continue
            il = ilines[ln.invoice_line_id]
            # The invoice line's unit_cost is the unit cost of its own
            # sales_dispatch movement (issue writes both from one figure), so
            # it ties each line to its dispatch even when a product was sent
            # out at different costs on one invoice. Movements carry no line
            # id: the product's first dispatch movement is only the fallback
            # for lines with no cost recorded.
            cost = il.unit_cost
            if cost is None:
                cost = costs.get(ln.product_id, Decimal(0))
            receive_stock(
                db,
                actor=actor,
                product=prods[ln.product_id],
                warehouse=wh,
                qty=ln.qty,
                unit_cost=cost,
                vendor_id=None,
                purchase_invoice_id=None,
                movement_type="sales_return",
                credit_note_id=note.id,
            )
            ln.stock_value = round2(ln.qty * cost)
        for ln in lines:
            for u in by_line.get(ln.id, []):
                u.status = "in_stock" if ln.back_in_stock else "defective"
                u.customer_id = None
                u.sold_at = None
                _serial_audit(db, actor, u, "sold", note)
        note.status = "confirmed"
        note.confirmed_by = actor.id if actor else None
        note.confirmed_at = now_utc()
        db.flush()
        _audit(
            db,
            actor,
            note,
            "confirmed",
            before={"status": "draft"},
            after={
                "status": "confirmed",
                "number": note.number,
                **_head_audit(note, lines),
            },
        )
        _apply_money(db, actor, note, inv)  # payment rows, then the journal
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return note


def _apply_money(
    db: Session, actor: User | None, note: CreditNote, inv: SalesInvoice
) -> None:
    """The credit holder (a new 'credit_note' customer payment, locked first:
    the journal counter is the last lock), the note's journal (Cr 2300), then
    the credit onto the invoice up to its due (the usual move: Dr 2300 /
    Cr 1100) and the rest as customer credit, all dated the note date."""
    holder = None
    if note.total > 0:
        holder = CustomerPayment(
            number=note.number,
            kind="credit_note",
            customer_id=note.customer_id,
            payment_date=note.note_date,
            mode=None,  # no money moved
            amount=note.total,
            notes=f"Credit note {note.number}",
            status="active",
            credit_note_id=note.id,
            created_by=actor.id if actor else None,
        )
        db.add(holder)
        db.flush()
        alloc.lock_payments(db, [holder.id])  # new row: no wait
    post_credit_note(db, note, actor)
    if holder is None:
        return
    due = alloc.invoice_due(db, inv)
    on_invoice = min(max(due, ZERO), note.total)
    if on_invoice > 0:
        alloc.add(
            db,
            actor,
            holder,
            on_invoice,
            "invoice",
            invoice_id=inv.id,
            source="manual",
            entry_date=note.note_date,
        )
    if note.total > on_invoice:
        alloc.add(
            db,
            actor,
            holder,
            note.total - on_invoice,
            "credit",
            source="manual",
            entry_date=note.note_date,
        )
    record(
        db,
        actor=actor,
        action="customer_payment.create",
        entity_type="customer_payment",
        entity_id=holder.id,
        after={
            "number": holder.number,
            "kind": "credit_note",
            "customer_id": str(holder.customer_id),
            "payment_date": holder.payment_date.isoformat(),
            "amount": str(holder.amount),
            "credit_note_id": str(note.id),
            "on_invoice": str(on_invoice),
        },
    )


# --- cancel ------------------------------------------------------------------------


def _holder(db: Session, note_id: uuid.UUID) -> CustomerPayment | None:
    return db.scalar(
        select(CustomerPayment)
        .where(CustomerPayment.credit_note_id == note_id)
        .order_by(CustomerPayment.created_at.desc())
        .limit(1)
    )


def _elsewhere(
    db: Session,
    inv: SalesInvoice,
    holder: CustomerPayment,
    rows: list[PaymentAllocation],
) -> tuple[list[str], list[str]]:
    """Where the holder's money is besides the original invoice and unapplied
    credit: (on other invoices - can't be moved back, movable: order
    advance, opening balance, active refunds that drew from it)."""
    used: list[str] = []
    movable: list[str] = []
    for r in rows:
        if r.target == "credit":
            continue
        if r.target == "invoice" and r.sales_invoice_id == inv.id:
            continue
        if r.target == "invoice":
            other = db.get(SalesInvoice, r.sales_invoice_id)
            used.append(f"₹{r.amount} on invoice {other.number if other else '?'}")
        elif r.target == "order":
            o = db.get(SalesOrder, r.sales_order_id)
            movable.append(f"₹{r.amount} as advance on order {o.number if o else '?'}")
        else:
            movable.append(f"₹{r.amount} on the opening balance")
    R = aliased(CustomerPayment)
    for number, amount in db.execute(
        select(R.number, RefundSource.amount)
        .join(RefundSource, RefundSource.refund_id == R.id)
        .where(RefundSource.payment_id == holder.id, R.status == "active")
        .order_by(R.number)
    ).all():
        movable.append(f"₹{amount} refunded ({number})")
    return used, movable


def _later_note(
    db: Session, inv: SalesInvoice, note_id: uuid.UUID, unit_ids: list[uuid.UUID]
) -> str | None:
    """Why the note's units can't go back to the customer: a live credit
    note (draft or confirmed) of a later sale of the unit has one of them."""
    if not unit_ids:
        return None
    row = db.execute(
        select(SerialUnit.serial, CreditNote.number)
        .join(
            CreditNoteLineSerial, CreditNoteLineSerial.serial_unit_id == SerialUnit.id
        )
        .join(
            CreditNoteLine,
            CreditNoteLine.id == CreditNoteLineSerial.credit_note_line_id,
        )
        .join(CreditNote, CreditNote.id == CreditNoteLine.credit_note_id)
        .join(SalesInvoice, SalesInvoice.id == CreditNote.invoice_id)
        .where(
            SerialUnit.id.in_(unit_ids),
            CreditNote.id != note_id,
            CreditNote.status != "cancelled",
            SalesInvoice.issued_at > inv.issued_at,
        )
        .order_by(SerialUnit.serial)
        .limit(1)
    ).first()
    if row is None:
        return None
    serial, number = row
    on = f"credit note {number}" if number else "a draft credit note"
    return f"Cannot cancel: serial {serial} is on {on}"


def cancel_note(
    db: Session, actor: User | None, note_id: uuid.UUID, reason: str
) -> CreditNote:
    """Undo a confirmed note: its credit leaves the invoice / credit (the
    reverse moves post as usual), goods that came back go out again at the
    same cost, serials are sold to the customer again, and the journal is
    reversed, dated IST today. Refused (409) while any of its credit is used
    elsewhere or refunded, or the goods / serials are no longer here. One
    transaction, committed here."""
    reason = reason.strip()
    try:
        inv, note = _lock_for_change(db, note_id)
        if note.status != "confirmed":
            raise CreditNoteError("Only a confirmed credit note can be cancelled", 409)
        lines = _lines(db, note.id)
        movements = list(
            db.scalars(
                select(StockMovement)
                .where(StockMovement.credit_note_id == note.id, StockMovement.qty > 0)
                .order_by(StockMovement.product_id, StockMovement.id)
            )
        )
        prods = _products(db, {m.product_id for m in movements})
        _lock_balances(db, set(prods), main_warehouse(db))
        by_line = _lock_units(db, [ln.id for ln in lines])
        units = [u for us in by_line.values() for u in us]
        back = {ln.id: ln.back_in_stock for ln in lines}
        for lid, us in by_line.items():
            want = "in_stock" if back[lid] else "defective"
            for u in us:
                if u.status != want or u.customer_id is not None:
                    raise CancelBlocked(
                        f"Cannot cancel: serial {u.serial} is "
                        f"{u.status.replace('_', ' ')}"
                    )
        later = _later_note(db, inv, note.id, [u.id for u in units])
        if later:
            raise CancelBlocked(later)
        # free stock per product (one product may come back on several lines)
        want_out: dict[uuid.UUID, Decimal] = {}
        for mv in movements:
            want_out[mv.product_id] = want_out.get(mv.product_id, Decimal(0)) + mv.qty
        wh_ids = {mv.product_id: mv.warehouse_id for mv in movements}
        for pid, qty in want_out.items():
            bal = db.scalar(
                select(StockBalance)
                .where(
                    StockBalance.product_id == pid,
                    StockBalance.warehouse_id == wh_ids[pid],
                )
                .execution_options(populate_existing=True)
            )
            free = (
                max(bal.on_hand - bal.damaged - bal.reserved, Decimal(0))
                if bal
                else Decimal(0)
            )
            if qty > free:
                raise CancelBlocked(
                    f"Cannot cancel: only {fmt_qty(free)} of "
                    f"{prods[pid].name} is free to take back out; this "
                    f"credit note returned {fmt_qty(qty)}"
                )
        holder = _holder(db, note.id)
        rows: list[PaymentAllocation] = []
        if holder is not None:
            holder = alloc.lock_payments(db, [holder.id])[holder.id]
            rows = list(
                db.scalars(
                    select(PaymentAllocation)
                    .where(PaymentAllocation.payment_id == holder.id)
                    .order_by(PaymentAllocation.created_at, PaymentAllocation.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            used, movable = _elsewhere(db, inv, holder, rows)
            if used:
                first, *rest = used
                raise CreditNoteError(
                    "This credit note can't be cancelled: "
                    + first.replace(" on invoice", " of its credit is used on invoice")
                    + "".join(f"; {x}" for x in rest),
                    409,
                )
            if movable:
                raise CreditNoteError(
                    "Move the credit back first: " + "; ".join(movable), 409
                )
        # --- every check passed: undo -------------------------------------
        for mv in movements:
            remove_stock(
                db,
                actor=actor,
                product=prods[mv.product_id],
                warehouse=db.get(Warehouse, mv.warehouse_id),  # type: ignore[arg-type]
                qty=mv.qty,
                unit_cost=mv.unit_cost,
                vendor_id=None,
                purchase_invoice_id=None,
                movement_type="sales_return",
                credit_note_id=note.id,
            )
        for u in units:
            before = u.status
            u.status = "sold"
            u.customer_id = inv.customer_id
            u.sold_at = inv.issued_at
            _serial_audit(db, actor, u, before, note)
        today = today_ist()
        if holder is not None:
            alloc.spill(
                db, actor, rows, None, None, source="payment_cancel", entry_date=today
            )
            holder.status = "cancelled"
            holder.cancel_reason = reason
            holder.cancelled_at = now_utc()
            holder.cancelled_by = actor.id if actor else None
            db.flush()
            record(
                db,
                actor=actor,
                action="customer_payment.cancel",
                entity_type="customer_payment",
                entity_id=holder.id,
                before={"status": "active"},
                after={"status": "cancelled", "reason": reason},
            )
        reverse_source(
            db, "credit_note", note.id, actor=actor, reason=reason, entry_date=today
        )
        note.status = "cancelled"
        note.cancelled_by = actor.id if actor else None
        note.cancelled_at = now_utc()
        note.cancel_reason = reason
        db.flush()
        _audit(
            db,
            actor,
            note,
            "cancelled",
            before={"status": "confirmed", "number": note.number},
            after={
                "status": "cancelled",
                "reason": reason,
                "stock_out": [
                    {"product_id": str(m.product_id), "qty": str(m.qty)}
                    for m in movements
                ],
                "serials": len(units),
            },
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return note


# --- views -------------------------------------------------------------------------


def _product_ref(p: Product) -> CreditNoteProduct:
    return CreditNoteProduct(id=p.id, name=p.name, tracking_type=p.tracking_type)


def _serial_ref(u: SerialUnit) -> CreditNoteSerial:
    return CreditNoteSerial(id=u.id, serial=u.serial, imei=u.imei, status=u.status)


def _warnings(
    db: Session,
    inv: SalesInvoice,
    lines: Sequence[CreditNoteLine],
    ilines: dict[uuid.UUID, Any],
    picks: dict[uuid.UUID, list[SerialUnit]],
) -> list[CreditNoteWarning]:
    """Draft only: what would stop confirm now."""
    out: list[CreditNoteWarning] = []
    if inv.status != "issued":
        out.append(
            CreditNoteWarning(
                code="invoice_not_issued",
                line_no=None,
                message=f"Invoice {inv.number} is {inv.status}",
            )
        )
        return out
    returned = _returned(db, inv.id)
    sold, ok = _returnable_units(db, inv, list(ilines))
    for ln in lines:
        il = ilines[ln.invoice_line_id]
        left = il.qty - returned.get(il.id, _Back()).qty
        if ln.qty > left:
            out.append(
                CreditNoteWarning(
                    code="over_return",
                    line_no=ln.position,
                    message=f"Line {ln.position}: {_left_message(left)}",
                )
            )
        if sold.get(il.id):
            got = picks.get(ln.id, [])
            can = {u.id for u in ok.get(il.id, [])}
            if len(got) != ln.qty or any(u.id not in can for u in got):
                out.append(
                    CreditNoteWarning(
                        code="serials",
                        line_no=ln.position,
                        message=f"Line {ln.position}: pick {fmt_qty(ln.qty)} "
                        "serial number(s) sold on this line",
                    )
                )
    return out


def note_out(db: Session, note: CreditNote) -> CreditNoteOut:
    inv = db.get(SalesInvoice, note.invoice_id)
    assert inv is not None
    c = db.get(Customer, note.customer_id)
    lines = _lines(db, note.id)
    ilines = _invoice_lines(db, inv.id)
    prods = _products(db, {ln.product_id for ln in lines})
    picks = _picks(db, [ln.id for ln in lines])
    holder = _holder(db, note.id) if note.status != "draft" else None
    applied = credit_left = None
    if holder is not None:
        sums = dict(
            db.execute(
                select(PaymentAllocation.target, func.sum(PaymentAllocation.amount))
                .where(
                    PaymentAllocation.payment_id == holder.id,
                    or_(
                        PaymentAllocation.target == "credit",
                        PaymentAllocation.sales_invoice_id == inv.id,
                    ),
                )
                .group_by(PaymentAllocation.target)
            ).all()
        )
        applied = Decimal(sums.get("invoice") or 0).quantize(ZERO)
        credit_left = Decimal(sums.get("credit") or 0).quantize(ZERO)
    elif note.status != "draft":
        applied = credit_left = ZERO
    entry = original_entry(db, "credit_note", note.id)
    sold_all = _sold_units(db, list(ilines))
    return CreditNoteOut(
        id=note.id,
        number=note.number,
        status=note.status,  # type: ignore[arg-type]
        invoice=CreditNoteInvoice(
            id=inv.id,
            number=inv.number,
            invoice_date=inv.invoice_date,
            grand_total=inv.grand_total,
            status=inv.status,
        ),
        customer_id=note.customer_id,
        customer_name=customer_name(c) if c else "",
        note_date=note.note_date,
        reason=note.reason,  # type: ignore[arg-type]
        reason_label=REASON_LABELS[note.reason],
        notes=note.notes,
        taxable_total=note.taxable_total,
        cgst=note.cgst,
        sgst=note.sgst,
        igst=note.igst,
        cess=note.cess,
        round_off=note.round_off,
        total=note.total,
        payment_id=holder.id if holder else None,
        applied=applied,
        credit_left=credit_left,
        journal_entry_id=entry.id if entry else None,
        reversal_entry_id=entry.reversed_by_id if entry else None,
        lines=[
            CreditNoteLineOut(
                id=ln.id,
                line_no=ln.position,
                invoice_line_id=ln.invoice_line_id,
                invoice_line_no=ilines[ln.invoice_line_id].line_no,
                product=_product_ref(prods[ln.product_id]),
                description=ilines[ln.invoice_line_id].description,
                hsn_code=ilines[ln.invoice_line_id].hsn_code,
                unit=ilines[ln.invoice_line_id].unit,
                qty=ln.qty,
                back_in_stock=ln.back_in_stock,
                unit_taxable=ln.unit_taxable,
                gst_rate=ln.gst_rate,
                taxable=ln.taxable,
                cgst=ln.cgst,
                sgst=ln.sgst,
                igst=ln.igst,
                cess=ln.cess,
                total=ln.total,
                stock_value=ln.stock_value,
                serials=[_serial_ref(u) for u in picks.get(ln.id, [])],
                serials_required=bool(sold_all.get(ln.invoice_line_id)),
            )
            for ln in lines
        ],
        warnings=_warnings(db, inv, lines, ilines, picks)
        if note.status == "draft"
        else [],
        created_at=note.created_at,
        created_by=note.created_by,
        confirmed_at=note.confirmed_at,
        confirmed_by=note.confirmed_by,
        cancelled_at=note.cancelled_at,
        cancelled_by=note.cancelled_by,
        cancel_reason=note.cancel_reason,
    )


def list_notes(
    db: Session,
    *,
    status: str | None,
    customer_id: uuid.UUID | None,
    invoice_id: uuid.UUID | None,
    date_from: date | None,
    date_to: date | None,
    q: str | None,
    limit: int,
    offset: int,
) -> tuple[list[CreditNoteRow], int]:
    """Newest first (drafts by date too). `q` matches the note number, the
    invoice number or the customer name, case-insensitively."""
    N = CreditNote
    name = customer_name_sql()
    conds: list[Any] = []
    if status is not None:
        conds.append(N.status == status)
    if customer_id is not None:
        conds.append(N.customer_id == customer_id)
    if invoice_id is not None:
        conds.append(N.invoice_id == invoice_id)
    if date_from is not None:
        conds.append(N.note_date >= date_from)
    if date_to is not None:
        conds.append(N.note_date <= date_to)
    term = (q or "").strip()
    if term:
        pat = f"%{escape_like(term)}%"
        conds.append(
            or_(
                N.number.ilike(pat, escape="\\"),
                SalesInvoice.number.ilike(pat, escape="\\"),
                name.ilike(pat, escape="\\"),
            )
        )
    base = (
        select(N, SalesInvoice.number, name)
        .join(SalesInvoice, SalesInvoice.id == N.invoice_id)
        .join(Customer, Customer.id == N.customer_id)
        .where(*conds)
    )
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = db.execute(
        base.order_by(N.note_date.desc(), N.created_at.desc(), N.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return [
        CreditNoteRow(
            id=n.id,
            number=n.number,
            status=n.status,  # type: ignore[arg-type]
            note_date=n.note_date,
            invoice_id=n.invoice_id,
            invoice_number=inv_no,
            customer_id=n.customer_id,
            customer_name=cname or "",
            reason=n.reason,  # type: ignore[arg-type]
            total=n.total,
            created_at=n.created_at,
        )
        for n, inv_no, cname in rows
    ], total


def returnable(db: Session, invoice_id: uuid.UUID) -> InvoiceReturnable:
    """Per invoice line: invoiced, returned on confirmed credit notes, what
    can still come back (0 unless the invoice is issued) and the serials
    that can."""
    inv = db.get(SalesInvoice, invoice_id)
    if inv is None:
        raise CreditNoteError("Invoice not found", 404)
    ilines = _invoice_lines(db, inv.id)
    prods = _products(db, {il.product_id for il in ilines.values()})
    returned = _returned(db, inv.id)
    sold, ok = _returnable_units(db, inv, list(ilines))
    issued = inv.status == "issued"
    c = db.get(Customer, inv.customer_id)
    out = []
    for il in ilines.values():
        got = returned.get(il.id, _Back()).qty
        left = max(il.qty - got, _QTY0) if issued else _QTY0
        out.append(
            InvoiceReturnableLine(
                invoice_line_id=il.id,
                line_no=il.line_no,
                product=_product_ref(prods[il.product_id]),
                description=il.description,
                hsn_code=il.hsn_code,
                unit=il.unit,
                unit_price=il.unit_price,
                unit_taxable=(il.taxable_value / il.qty).quantize(_UNIT),
                gst_rate=il.gst_rate,
                invoiced_qty=il.qty,
                returned_qty=Decimal(got).quantize(_QTY0),
                returnable_qty=Decimal(left).quantize(_QTY0),
                serials_returnable=[_serial_ref(u) for u in ok.get(il.id, [])]
                if issued
                else [],
                serials_required=bool(sold.get(il.id)),
            )
        )
    return InvoiceReturnable(
        invoice_id=inv.id,
        invoice_number=inv.number,
        invoice_date=inv.invoice_date,
        status=inv.status,
        customer_id=inv.customer_id,
        customer_name=customer_name(c) if c else "",
        lines=out,
    )
