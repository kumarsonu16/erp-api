"""Debit notes (purchase returns): drafts against a confirmed bill, confirm
(number, stock out at the bill's cost, serials returned, journal, the amount
applied to the bill) and cancel.

Lock order, as taken:
- confirm: bill row -> debit note row -> DN number sequence -> MAIN stock
  balances of its products (product id order) -> the serial units on its
  lines (id order) -> the new holder payment (no wait) -> the journal counter
  (note entry, then the holder's move entry onto the bill).
- cancel: bill row -> debit note row -> MAIN balances of the products that
  went out (product id order) -> the serial units on its lines (id order) ->
  the holder payment -> its allocation rows -> the journal counter (reverse
  moves, then the note's reversal).
- draft create / update / delete: bill row -> debit note row -> the picked
  serial units (id order).
Locking the bill first serialises everything that returns goods from it (two
notes can't both take the last units) and the bill's own cancel. Balances
before payment rows matches bill confirm (balances -> the vendor's payments
-> counter), so the two can't deadlock. Serial provenance (draft picks and
units sent back) lives in debit_note_line_serials; a unit is on at most one
live note (draft or confirmed), checked under its lock.
The note's amount is held by a `VendorPayment` of kind 'debit_note' (mode
NULL, number = the note's number) that goes through the vendor allocation
moves like any payment: onto the bill up to its due (Dr 2000 / Cr 1400), the
rest stays the vendor's advance. Confirm and cancel commit; draft functions
flush."""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.accounting.posting import original_entry, post_debit_note, reverse_source
from app.audit.service import record
from app.auth.models import User
from app.common.time import now_utc, today_ist
from app.debit_notes.models import (
    REASON_LABELS,
    DebitNote,
    DebitNoteLine,
    DebitNoteLineSerial,
)
from app.debit_notes.schemas import (
    BillReturnable,
    BillReturnableLine,
    DebitNoteBill,
    DebitNoteIn,
    DebitNoteLineIn,
    DebitNoteLineOut,
    DebitNoteOut,
    DebitNoteProduct,
    DebitNoteRow,
    DebitNoteSerial,
    DebitNoteUpdateIn,
    DebitNoteWarning,
)
from app.inventory.models import Product, StockBalance, StockMovement, Warehouse
from app.inventory.service import fmt_qty, main_warehouse, receive_stock, remove_stock
from app.invoices.service import _fy_bounds
from app.numbering.service import next_number
from app.purchases.models import PurchaseInvoice, PurchaseInvoiceLine
from app.purchases.service import CancelBlocked
from app.sales.quotations import escape_like
from app.sales.tax import round2, round_rupee
from app.serials.models import SerialUnit
from app.vendor_payments import allocations as alloc
from app.vendor_payments.models import VendorPayment, VendorPaymentAllocation
from app.vendors.models import Vendor

ZERO = Decimal("0.00")
_QTY0 = Decimal("0.000")
_UNIT = Decimal("0.0001")  # unit taxable / unit cost, like the bill's receipt


class DebitNoteError(Exception):
    """`loc` set -> a 422 tied to that body path; else a plain message."""

    def __init__(
        self, message: str, status_code: int, loc: list[str | int] | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.loc = loc


# --- loading / locking -------------------------------------------------------------


def get_note(db: Session, note_id: uuid.UUID) -> DebitNote:
    note = db.get(DebitNote, note_id)
    if note is None:
        raise DebitNoteError("Debit note not found", 404)
    return note


def _lock_bill(db: Session, bill_id: uuid.UUID) -> PurchaseInvoice | None:
    return db.scalar(
        select(PurchaseInvoice)
        .where(PurchaseInvoice.id == bill_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _lock_note(db: Session, note_id: uuid.UUID) -> DebitNote:
    note = db.scalar(
        select(DebitNote)
        .where(DebitNote.id == note_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if note is None:
        raise DebitNoteError("Debit note not found", 404)
    return note


def _lock_for_change(
    db: Session, note_id: uuid.UUID
) -> tuple[PurchaseInvoice, DebitNote]:
    """The note's bill row, then the note row, both FOR UPDATE."""
    first = get_note(db, note_id)
    bill = _lock_bill(db, first.bill_id)
    note = _lock_note(db, note_id)
    assert bill is not None  # FK
    return bill, note


def _lines(db: Session, note_id: uuid.UUID) -> list[DebitNoteLine]:
    return list(
        db.scalars(
            select(DebitNoteLine)
            .where(DebitNoteLine.debit_note_id == note_id)
            .order_by(DebitNoteLine.position)
            .execution_options(populate_existing=True)
        )
    )


def _bill_lines(
    db: Session, bill_id: uuid.UUID
) -> dict[uuid.UUID, PurchaseInvoiceLine]:
    return {
        ln.id: ln
        for ln in db.scalars(
            select(PurchaseInvoiceLine)
            .where(PurchaseInvoiceLine.purchase_invoice_id == bill_id)
            .order_by(PurchaseInvoiceLine.line_no)
        )
    }


def _products(db: Session, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, Product]:
    want = set(ids)
    if not want:
        return {}
    return {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(want)))}


def _unit_cost(bl: PurchaseInvoiceLine) -> Decimal:
    """The bill line's unit cost: taxable / qty at 4 dp, the figure its
    purchase receipt took the goods in at."""
    return (bl.taxable / bl.qty).quantize(_UNIT)


def _gst_rate(bl: PurchaseInvoiceLine) -> Decimal:
    """The line's GST rate: IGST %, else CGST % + SGST %; derived from the
    amounts when the bill gave no percentages."""
    pcts = [bl.igst_pct, bl.cgst_pct, bl.sgst_pct]
    if any(p is not None for p in pcts):
        return sum((p or ZERO for p in pcts), ZERO)
    tax = (bl.cgst_amount or 0) + (bl.sgst_amount or 0) + (bl.igst_amount or 0)
    if not tax or not bl.taxable:
        return ZERO
    return round2(Decimal(tax) * 100 / bl.taxable)


# --- what has gone back already ----------------------------------------------------


@dataclass
class _Back:
    qty: Decimal = _QTY0
    taxable: Decimal = ZERO
    cgst: Decimal = ZERO
    sgst: Decimal = ZERO
    igst: Decimal = ZERO
    cess: Decimal = ZERO


def _returned(db: Session, bill_id: uuid.UUID) -> dict[uuid.UUID, _Back]:
    """Per bill line: Σ over the bill's confirmed debit notes (read fresh;
    callers hold the bill row, so no other note confirms meanwhile)."""
    L, N = DebitNoteLine, DebitNote
    rows = db.execute(
        select(
            L.bill_line_id,
            func.sum(L.qty),
            func.sum(L.taxable),
            func.sum(L.cgst),
            func.sum(L.sgst),
            func.sum(L.igst),
            func.sum(L.cess),
        )
        .join(N, N.id == L.debit_note_id)
        .where(N.bill_id == bill_id, N.status == "confirmed")
        .group_by(L.bill_line_id)
    ).all()
    return {lid: _Back(*(Decimal(v) for v in vals)) for lid, *vals in rows}


def _earlier_total(db: Session, bill_id: uuid.UUID) -> Decimal:
    total = db.scalar(
        select(func.sum(DebitNote.total)).where(
            DebitNote.bill_id == bill_id, DebitNote.status == "confirmed"
        )
    )
    return Decimal(total or 0).quantize(ZERO)


def _line_units(
    db: Session, line_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[SerialUnit]]:
    """Units received on each bill line (any status), by serial."""
    out: dict[uuid.UUID, list[SerialUnit]] = {lid: [] for lid in line_ids}
    if not line_ids:
        return out
    for u in db.scalars(
        select(SerialUnit)
        .where(SerialUnit.purchase_invoice_line_id.in_(list(line_ids)))
        .order_by(SerialUnit.serial)
        .execution_options(populate_existing=True)
    ):
        out[u.purchase_invoice_line_id].append(u)  # type: ignore[index]
    return out


def _can_go(u: SerialUnit) -> bool:
    return u.status == "in_stock" and u.customer_id is None


def _free(bal: StockBalance | None) -> Decimal:
    """On hand that is neither damaged nor reserved for sales orders."""
    if bal is None:
        return Decimal(0)
    return max(bal.on_hand - bal.damaged - bal.reserved, Decimal(0))


def _balances(
    db: Session, product_ids: Iterable[uuid.UUID], wh: Warehouse, *, lock: bool
) -> dict[uuid.UUID, StockBalance]:
    ids = set(product_ids)
    if not ids:
        return {}
    q = (
        select(StockBalance)
        .where(StockBalance.product_id.in_(ids), StockBalance.warehouse_id == wh.id)
        .order_by(StockBalance.product_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        q = q.with_for_update()
    return {b.product_id: b for b in db.scalars(q)}


def _short(p: Product, bal: StockBalance | None, qty: Decimal) -> str | None:
    """Why `qty` of the product can't go back to the vendor now, or None."""
    on_hand = bal.on_hand if bal else Decimal(0)
    if on_hand < qty:
        return (
            f"Only {fmt_qty(on_hand)} of {p.name} on hand; cannot return {fmt_qty(qty)}"
        )
    if _free(bal) >= qty:
        return None
    held = []
    if bal and bal.reserved > 0:
        held.append(f"{fmt_qty(bal.reserved)} reserved for sales orders")
    if bal and bal.damaged > 0:
        held.append(f"{fmt_qty(bal.damaged)} damaged")
    return (
        f"Only {fmt_qty(_free(bal))} of {p.name} is free to return "
        f"({', '.join(held)}); cannot return {fmt_qty(qty)}"
    )


def _per_product(lines: Sequence[DebitNoteLine]) -> dict[uuid.UUID, Decimal]:
    out: dict[uuid.UUID, Decimal] = {}
    for ln in lines:
        out[ln.product_id] = out.get(ln.product_id, _QTY0) + ln.qty
    return out


# --- validation --------------------------------------------------------------------


FY_BOUND = "Debit note date must be in this or the previous financial year"


def _check_date(d: date, bill_date: date | None, loc: list[str | int]) -> None:
    """Not in the future, not before the previous fiscal year, not before
    the bill."""
    today = today_ist()
    if d > today:
        raise DebitNoteError("Debit note date can't be in the future", 422, loc)
    this_start, _ = _fy_bounds(today)
    if d < date(this_start.year - 1, 4, 1):
        raise DebitNoteError(FY_BOUND, 422, loc)
    if bill_date is not None and d < bill_date:
        raise DebitNoteError(
            f"Debit note date can't be before the bill date ({bill_date:%d-%m-%Y})",
            422,
            loc,
        )


def _require_confirmed(
    bill: PurchaseInvoice | None, loc: list[str | int] | None
) -> PurchaseInvoice:
    if bill is None:
        raise DebitNoteError("Bill not found", 422, loc)
    if bill.status != "confirmed":
        raise DebitNoteError(
            f"Bill is {bill.status}; only a confirmed bill can take a debit note",
            422,
            loc,
        )
    return bill


def _left_message(left: Decimal) -> str:
    if left <= 0:
        return "nothing left to return"
    return f"only {fmt_qty(left)} left to return"


def _is_whole(q: Decimal) -> bool:
    return q == q.to_integral_value()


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
    db: Session, note_id: uuid.UUID | None, units: list[SerialUnit]
) -> None:
    """Callers hold the units' locks. A unit is on one live debit note at a
    time (draft or confirmed); a cancelled note's record doesn't count."""
    if not units:
        return
    by_id = {u.id: u for u in units}
    conds = [
        DebitNoteLineSerial.serial_unit_id.in_(list(by_id)),
        DebitNote.status != "cancelled",
    ]
    if note_id is not None:
        conds.append(DebitNote.id != note_id)
    row = db.execute(
        select(DebitNoteLineSerial.serial_unit_id, DebitNote.number)
        .join(DebitNoteLine, DebitNoteLine.id == DebitNoteLineSerial.debit_note_line_id)
        .join(DebitNote, DebitNote.id == DebitNoteLine.debit_note_id)
        .where(*conds)
        .order_by(DebitNoteLineSerial.serial_unit_id)
        .limit(1)
    ).first()
    if row is not None:
        uid, number = row
        where = f"debit note {number}" if number else "another draft debit note"
        raise DebitNoteError(f"Serial {by_id[uid].serial} is already on {where}", 422)


def _check_body(
    db: Session,
    bill: PurchaseInvoice,
    note_id: uuid.UUID | None,
    items: list[DebitNoteLineIn],
) -> tuple[dict[uuid.UUID, PurchaseInvoiceLine], dict[uuid.UUID, SerialUnit]]:
    """Lines are on the bill, once each, within what's left to return;
    serial picks are units received on that line, still in stock, and not on
    another live note. Returns the bill lines and the picked units."""
    # serial units FOR UPDATE (after the bill and note rows): pick conflicts
    # are checked under their locks
    _lock_unit_ids(db, {sid for ln in items for sid in ln.serial_ids})
    blines = _bill_lines(db, bill.id)
    prods = _products(db, {bl.product_id for bl in blines.values()})
    returned = _returned(db, bill.id)
    units = _line_units(db, list(blines))
    picked: dict[uuid.UUID, SerialUnit] = {}
    seen: set[uuid.UUID] = set()
    for i, ln in enumerate(items):
        loc: list[str | int] = ["body", "lines", i]
        bl = blines.get(ln.bill_line_id)
        if bl is None:
            raise DebitNoteError(
                "Line is not on this bill", 422, [*loc, "bill_line_id"]
            )
        if bl.id in seen:
            raise DebitNoteError("Line is listed twice", 422, [*loc, "bill_line_id"])
        seen.add(bl.id)
        p = prods[bl.product_id]
        serialized = p.tracking_type == "serialized"
        if serialized and not _is_whole(ln.qty):
            raise DebitNoteError(
                f"Quantity of {p.name} must be a whole number", 422, [*loc, "qty"]
            )
        left = bl.qty - returned.get(bl.id, _Back()).qty
        if ln.qty > left:
            msg = _left_message(left)
            raise DebitNoteError(msg[0].upper() + msg[1:], 422, [*loc, "qty"])
        sloc = [*loc, "serial_ids"]
        if ln.serial_ids and not serialized:
            raise DebitNoteError(f"{p.name} isn't serialized", 422, sloc)
        if len(set(ln.serial_ids)) != len(ln.serial_ids):
            raise DebitNoteError("Serial listed twice", 422, sloc)
        if len(ln.serial_ids) > ln.qty:
            raise DebitNoteError("More serials than quantity", 422, sloc)
        can = {u.id: u for u in units.get(bl.id, []) if _can_go(u)}
        for sid in ln.serial_ids:
            u = can.get(sid)
            if u is None:
                got = db.get(SerialUnit, sid)
                name = f"Serial {got.serial}" if got else "Serial"
                raise DebitNoteError(
                    f"{name} can't be returned on this line: it wasn't received "
                    "on it, or is no longer in stock",
                    422,
                    sloc,
                )
            picked[sid] = u
    try:
        _check_pick_conflicts(db, note_id, list(picked.values()))
    except DebitNoteError as e:
        raise DebitNoteError(str(e), 422, ["body", "lines"]) from e
    return blines, picked


# --- amounts -----------------------------------------------------------------------


def _tax(
    amount: Decimal | None,
    pct: Decimal | None,
    taxable: Decimal,
    qty: Decimal,
    bl: PurchaseInvoiceLine,
) -> Decimal:
    """One tax of a part of the line: at the line's rate when the bill gave
    it, else pro rata of the line's amount."""
    if not amount:
        return ZERO
    if pct:
        return round2(taxable * pct / 100)
    return round2(amount * qty / bl.qty)


def _price(
    db: Session,
    bill: PurchaseInvoice,
    note: DebitNote,
    lines: Sequence[DebitNoteLine],
    blines: dict[uuid.UUID, PurchaseInvoiceLine] | None = None,
) -> None:
    """Each line from its bill line: taxable pro rata, GST at the line's rate
    and split (CGST + SGST or IGST as billed), cess pro rata; a line returning
    the last of its bill line takes exactly what is left of it. The total is
    rounded like the bill: to the rupee when the bill's total is in whole
    rupees, else kept in paise. When every bill line is then fully returned
    it is the bill total less other charges (freight is not returned) less
    the earlier confirmed notes (no paise left behind)."""
    blines = blines if blines is not None else _bill_lines(db, bill.id)
    returned = _returned(db, bill.id)
    this: dict[uuid.UUID, Decimal] = {}
    for ln in lines:
        bl = blines[ln.bill_line_id]
        prev = returned.get(bl.id, _Back())
        ln.product_id = bl.product_id
        ln.gst_rate = _gst_rate(bl)
        ln.unit_taxable = (bl.taxable / bl.qty).quantize(_UNIT)
        if prev.qty + ln.qty == bl.qty:
            taxable = bl.taxable - prev.taxable
            cgst = (bl.cgst_amount or ZERO) - prev.cgst
            sgst = (bl.sgst_amount or ZERO) - prev.sgst
            igst = (bl.igst_amount or ZERO) - prev.igst
            cess = (bl.cess or ZERO) - prev.cess
        else:
            taxable = round2(bl.taxable * ln.qty / bl.qty)
            cgst = _tax(bl.cgst_amount, bl.cgst_pct, taxable, ln.qty, bl)
            sgst = _tax(bl.sgst_amount, bl.sgst_pct, taxable, ln.qty, bl)
            igst = _tax(bl.igst_amount, bl.igst_pct, taxable, ln.qty, bl)
            cess = round2((bl.cess or ZERO) * ln.qty / bl.qty)
        ln.taxable, ln.cgst, ln.sgst, ln.igst, ln.cess = taxable, cgst, sgst, igst, cess
        ln.total = taxable + cgst + sgst + igst + cess
        this[bl.id] = this.get(bl.id, _QTY0) + ln.qty
    note.taxable_total = sum((ln.taxable for ln in lines), ZERO)
    note.cgst = sum((ln.cgst for ln in lines), ZERO)
    note.sgst = sum((ln.sgst for ln in lines), ZERO)
    note.igst = sum((ln.igst for ln in lines), ZERO)
    note.cess = sum((ln.cess for ln in lines), ZERO)
    raw = sum((ln.total for ln in lines), ZERO)
    full = all(
        returned.get(bl.id, _Back()).qty + this.get(bl.id, _QTY0) == bl.qty
        for bl in blines.values()
    )
    grand = bill.grand_total or ZERO
    if full:
        total = grand - (bill.other_charges or ZERO) - _earlier_total(db, bill.id)
    elif grand == grand.to_integral_value():
        total = round_rupee(raw)
    else:
        total = raw
    total = max(total, ZERO)
    note.total = total
    note.round_off = total - raw


# --- drafts ------------------------------------------------------------------------


def _replace_lines(
    db: Session, bill: PurchaseInvoice, note: DebitNote, items: list[DebitNoteLineIn]
) -> list[DebitNoteLine]:
    blines, picked = _check_body(db, bill, note.id, items)
    for old in _lines(db, note.id):  # their picks go with them (cascade)
        db.delete(old)
    db.flush()
    rows = [
        DebitNoteLine(
            debit_note_id=note.id,
            position=i,
            bill_line_id=ln.bill_line_id,
            product_id=blines[ln.bill_line_id].product_id,
            qty=ln.qty,
            unit_taxable=ZERO,
        )
        for i, ln in enumerate(items, start=1)
    ]
    db.add_all(rows)
    db.flush()
    db.add_all(
        DebitNoteLineSerial(debit_note_line_id=row.id, serial_unit_id=sid)
        for row, ln in zip(rows, items, strict=True)
        for sid in ln.serial_ids
        if sid in picked
    )
    _price(db, bill, note, rows, blines)
    db.flush()
    return rows


def _picks(
    db: Session, line_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[SerialUnit]]:
    """Units on each note line (draft picks / sent back), by serial."""
    out: dict[uuid.UUID, list[SerialUnit]] = {lid: [] for lid in line_ids}
    if not line_ids:
        return out
    for lid, u in db.execute(
        select(DebitNoteLineSerial.debit_note_line_id, SerialUnit)
        .join(SerialUnit, SerialUnit.id == DebitNoteLineSerial.serial_unit_id)
        .where(DebitNoteLineSerial.debit_note_line_id.in_(list(line_ids)))
        .order_by(SerialUnit.serial)
        .execution_options(populate_existing=True)
    ).all():
        out[lid].append(u)
    return out


def _head_audit(note: DebitNote, lines: Sequence[DebitNoteLine]) -> dict[str, Any]:
    return {
        "bill_id": str(note.bill_id),
        "note_date": note.note_date.isoformat(),
        "reason": note.reason,
        "total": str(note.total),
        "lines": [
            {
                "line_no": ln.position,
                "bill_line_id": str(ln.bill_line_id),
                "qty": str(ln.qty),
                "total": str(ln.total),
            }
            for ln in lines
        ],
    }


def _audit(
    db: Session,
    actor: User | None,
    note: DebitNote,
    action: str,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    record(
        db,
        actor=actor,
        action=f"debit_note.{action}",
        entity_type="debit_note",
        entity_id=note.id,
        before=before,
        after=after,
    )


def create_note(db: Session, actor: User, data: DebitNoteIn) -> DebitNote:
    """A draft against a confirmed bill; flushed, not committed."""
    bill = _require_confirmed(_lock_bill(db, data.bill_id), ["body", "bill_id"])
    assert bill.vendor_id is not None  # confirmed bills have a vendor
    d = data.note_date or today_ist()
    _check_date(d, bill.invoice_date, ["body", "note_date"])
    note = DebitNote(
        bill_id=bill.id,
        vendor_id=bill.vendor_id,
        note_date=d,
        reason=data.reason,
        notes=data.notes,
        status="draft",
        created_by=actor.id,
    )
    db.add(note)
    db.flush()
    lines = _replace_lines(db, bill, note, data.lines)
    _audit(db, actor, note, "created", after=_head_audit(note, lines))
    return note


def update_note(
    db: Session, actor: User, note_id: uuid.UUID, data: DebitNoteUpdateIn
) -> DebitNote:
    """Replace date, reason, notes and all lines of a draft; flushed."""
    bill, note = _lock_for_change(db, note_id)
    if note.status != "draft":
        raise DebitNoteError("Only a draft can be edited", 409)
    _require_confirmed(bill, None)
    before = _head_audit(note, _lines(db, note.id))
    d = data.note_date or note.note_date
    _check_date(d, bill.invoice_date, ["body", "note_date"])
    note.note_date = d
    note.reason = data.reason
    note.notes = data.notes
    lines = _replace_lines(db, bill, note, data.lines)
    _audit(db, actor, note, "updated", before=before, after=_head_audit(note, lines))
    return note


def delete_note(db: Session, actor: User, note_id: uuid.UUID) -> None:
    """Hard delete a draft (lines cascade, picks let go); flushed."""
    _, note = _lock_for_change(db, note_id)
    if note.status != "draft":
        raise DebitNoteError("Only a draft can be deleted", 409)
    _audit(db, actor, note, "deleted", before=_head_audit(note, _lines(db, note.id)))
    db.delete(note)
    db.flush()


# --- confirm -----------------------------------------------------------------------


def _lock_units(
    db: Session, line_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[SerialUnit]]:
    """Units on the note's lines (from debit_note_line_serials), FOR UPDATE
    in id order; by line."""
    if not line_ids:
        return {}
    links = db.execute(
        select(
            DebitNoteLineSerial.debit_note_line_id,
            DebitNoteLineSerial.serial_unit_id,
        ).where(DebitNoteLineSerial.debit_note_line_id.in_(list(line_ids)))
    ).all()
    units = {u.id: u for u in _lock_unit_ids(db, [uid for _, uid in links])}
    out: dict[uuid.UUID, list[SerialUnit]] = {}
    for lid, uid in links:
        out.setdefault(lid, []).append(units[uid])
    return out


def _serial_audit(
    db: Session, actor: User | None, u: SerialUnit, before: str, note: DebitNote
) -> None:
    record(
        db,
        actor=actor,
        action="serial_unit.updated",
        entity_type="serial_unit",
        entity_id=u.id,
        before={"status": before},
        after={"status": u.status, "debit_note_id": str(note.id)},
    )


def confirm_note(db: Session, actor: User | None, note_id: uuid.UUID) -> DebitNote:
    """Number the note, send the goods out at the bill's unit cost, mark the
    serials returned, post the journal and apply the amount to the bill (the
    rest stays the vendor's advance). One transaction, committed here; on any
    failure nothing is written."""
    try:
        bill, note = _lock_for_change(db, note_id)
        if note.status != "draft":
            raise DebitNoteError(f"Debit note is already {note.status}", 409)
        if bill.status != "confirmed":
            raise DebitNoteError(
                f"Bill {bill.number} is {bill.status}; it can't take a debit note",
                409,
            )
        lines = _lines(db, note.id)
        if not lines:
            raise DebitNoteError("Add at least one line before confirming", 422)
        _check_date(note.note_date, bill.invoice_date, ["note_date"])
        blines = _bill_lines(db, bill.id)
        prods = _products(db, {ln.product_id for ln in lines})
        returned = _returned(db, bill.id)
        for ln in lines:
            bl = blines[ln.bill_line_id]
            left = bl.qty - returned.get(bl.id, _Back()).qty
            if ln.qty > left:
                raise DebitNoteError(f"Line {ln.position}: {_left_message(left)}", 422)
        _price(db, bill, note, lines, blines)
        note.number = next_number(db, "debit_note", note.note_date)
        wh = main_warehouse(db)
        bals = _balances(db, {ln.product_id for ln in lines}, wh, lock=True)
        by_line = _lock_units(db, [ln.id for ln in lines])
        _check_pick_conflicts(db, note.id, [u for us in by_line.values() for u in us])
        units = _line_units(db, list(blines))
        for ln in lines:
            p = prods[ln.product_id]
            picked = by_line.get(ln.id, [])
            need = int(ln.qty) if units.get(ln.bill_line_id) else 0
            if len(picked) != need:
                raise DebitNoteError(
                    f"Line {ln.position}: pick {need} serial number(s) for "
                    f"{p.name}; {len(picked)} picked",
                    422,
                )
            for u in picked:
                if u.purchase_invoice_line_id != ln.bill_line_id or not _can_go(u):
                    raise DebitNoteError(
                        f"Serial {u.serial} can't be returned now: it is "
                        f"{u.status.replace('_', ' ')}",
                        422,
                    )
        for pid, qty in sorted(_per_product(lines).items(), key=lambda x: str(x[0])):
            why = _short(prods[pid], bals.get(pid), qty)
            if why:
                raise DebitNoteError(why, 409)
        for ln in sorted(lines, key=lambda x: (str(x.product_id), x.position)):
            cost = _unit_cost(blines[ln.bill_line_id])
            remove_stock(
                db,
                actor=actor,
                product=prods[ln.product_id],
                warehouse=wh,
                qty=ln.qty,
                unit_cost=cost,
                vendor_id=bill.vendor_id,
                purchase_invoice_id=None,  # a return, not the bill's own reversal
                movement_type="purchase_return",
                debit_note_id=note.id,
            )
            ln.stock_value = round2(ln.qty * cost)
        for ln in lines:
            for u in by_line.get(ln.id, []):
                u.status = "returned"
                _serial_audit(db, actor, u, "in_stock", note)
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
        _apply_money(db, actor, note, bill)  # payment row, then the journals
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return note


def _apply_money(
    db: Session, actor: User | None, note: DebitNote, bill: PurchaseInvoice
) -> None:
    """The holder (a new 'debit_note' vendor payment, locked first: the
    journal counter is the last lock), the note's journal (Dr 1400), then the
    amount onto the bill up to its due (the usual move: Dr 2000 / Cr 1400)
    and the rest as vendor advance, all dated the note date."""
    holder = None
    if note.total > 0:
        holder = VendorPayment(
            number=note.number,
            kind="debit_note",
            vendor_id=note.vendor_id,
            payment_date=note.note_date,
            mode=None,  # no money moved
            amount=note.total,
            notes=f"Debit note {note.number}",
            status="active",
            debit_note_id=note.id,
            created_by=actor.id if actor else None,
        )
        db.add(holder)
        db.flush()
        alloc.lock_payments(db, [holder.id])  # new row: no wait
    post_debit_note(db, note, actor)
    if holder is None:
        return
    due = alloc.bill_due(db, bill)
    on_bill = min(max(due, ZERO), note.total)
    if on_bill > 0:
        alloc.add(
            db,
            actor,
            holder,
            on_bill,
            "bill",
            bill_id=bill.id,
            source="manual",
            entry_date=note.note_date,
        )
    if note.total > on_bill:
        alloc.add(
            db,
            actor,
            holder,
            note.total - on_bill,
            "advance",
            source="manual",
            entry_date=note.note_date,
        )
    record(
        db,
        actor=actor,
        action="vendor_payment.create",
        entity_type="vendor_payment",
        entity_id=holder.id,
        after={
            "number": holder.number,
            "kind": "debit_note",
            "vendor_id": str(holder.vendor_id),
            "payment_date": holder.payment_date.isoformat(),
            "amount": str(holder.amount),
            "debit_note_id": str(note.id),
            "on_bill": str(on_bill),
        },
    )


# --- cancel ------------------------------------------------------------------------


def _holder(db: Session, note_id: uuid.UUID) -> VendorPayment | None:
    return db.scalar(
        select(VendorPayment)
        .where(VendorPayment.debit_note_id == note_id)
        .order_by(VendorPayment.created_at.desc())
        .limit(1)
    )


def _used_elsewhere(
    db: Session, bill: PurchaseInvoice, rows: list[VendorPaymentAllocation]
) -> list[str]:
    """Where the holder's money sits besides the original bill and unapplied
    advance: other bills or the opening balance. Neither can be moved back
    from the payment side (only cancelling that bill frees it)."""
    used = []
    for r in rows:
        if r.target == "advance":
            continue
        if r.target == "bill" and r.purchase_invoice_id == bill.id:
            continue
        if r.target == "bill":
            other = db.get(PurchaseInvoice, r.purchase_invoice_id)
            used.append(f"₹{r.amount} on bill {other.number if other else '?'}")
        else:
            used.append(f"₹{r.amount} on the opening balance")
    return used


def cancel_note(
    db: Session, actor: User | None, note_id: uuid.UUID, reason: str
) -> DebitNote:
    """Undo a confirmed note: its amount leaves the bill / advance (the
    reverse move posts as usual), the goods come back in at the same cost,
    serials are in stock again, and the journal is reversed, dated IST
    today. Refused (409) while any of its advance is used on another bill or
    the opening balance, or a returned serial changed meanwhile. One
    transaction, committed here."""
    reason = reason.strip()
    try:
        bill, note = _lock_for_change(db, note_id)
        if note.status != "confirmed":
            raise DebitNoteError("Only a confirmed debit note can be cancelled", 409)
        lines = _lines(db, note.id)
        movements = list(
            db.scalars(
                select(StockMovement)
                .where(StockMovement.debit_note_id == note.id, StockMovement.qty < 0)
                .order_by(StockMovement.product_id, StockMovement.id)
            )
        )
        prods = _products(db, {m.product_id for m in movements})
        _balances(db, set(prods), main_warehouse(db), lock=True)
        by_line = _lock_units(db, [ln.id for ln in lines])
        units = [u for us in by_line.values() for u in us]
        for u in units:
            if u.status != "returned":
                raise CancelBlocked(
                    f"Cannot cancel: serial {u.serial} is {u.status.replace('_', ' ')}"
                )
        holder = _holder(db, note.id)
        rows: list[VendorPaymentAllocation] = []
        if holder is not None:
            holder = alloc.lock_payments(db, [holder.id])[holder.id]
            rows = list(
                db.scalars(
                    select(VendorPaymentAllocation)
                    .where(VendorPaymentAllocation.payment_id == holder.id)
                    .order_by(
                        VendorPaymentAllocation.created_at, VendorPaymentAllocation.id
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            used = _used_elsewhere(db, bill, rows)
            if used:
                first, *rest = used
                raise DebitNoteError(
                    "This debit note can't be cancelled: "
                    + first.replace(" on ", " of its advance is used on ", 1)
                    + "".join(f"; {x}" for x in rest),
                    409,
                )
        # --- every check passed: undo -------------------------------------
        for mv in movements:
            receive_stock(
                db,
                actor=actor,
                product=prods[mv.product_id],
                warehouse=db.get(Warehouse, mv.warehouse_id),  # type: ignore[arg-type]
                qty=-mv.qty,
                unit_cost=mv.unit_cost,
                vendor_id=mv.vendor_id,
                purchase_invoice_id=None,
                movement_type="purchase_return",
                debit_note_id=note.id,
            )
        for u in units:
            u.status = "in_stock"
            _serial_audit(db, actor, u, "returned", note)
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
                action="vendor_payment.cancel",
                entity_type="vendor_payment",
                entity_id=holder.id,
                before={"status": "active"},
                after={"status": "cancelled", "reason": reason},
            )
        reverse_source(
            db, "debit_note", note.id, actor=actor, reason=reason, entry_date=today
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
                "stock_in": [
                    {"product_id": str(m.product_id), "qty": str(-m.qty)}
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


def _product_ref(p: Product) -> DebitNoteProduct:
    return DebitNoteProduct(id=p.id, name=p.name, tracking_type=p.tracking_type)


def _serial_ref(u: SerialUnit) -> DebitNoteSerial:
    return DebitNoteSerial(id=u.id, serial=u.serial, imei=u.imei, status=u.status)


def _warnings(
    db: Session,
    bill: PurchaseInvoice,
    lines: Sequence[DebitNoteLine],
    blines: dict[uuid.UUID, PurchaseInvoiceLine],
    picks: dict[uuid.UUID, list[SerialUnit]],
    prods: dict[uuid.UUID, Product],
) -> list[DebitNoteWarning]:
    """Draft only: what would stop confirm now."""
    out: list[DebitNoteWarning] = []
    if bill.status != "confirmed":
        out.append(
            DebitNoteWarning(
                code="bill_not_confirmed",
                line_no=None,
                message=f"Bill {bill.number} is {bill.status}",
            )
        )
        return out
    returned = _returned(db, bill.id)
    units = _line_units(db, list(blines))
    for ln in lines:
        bl = blines[ln.bill_line_id]
        left = bl.qty - returned.get(bl.id, _Back()).qty
        if ln.qty > left:
            out.append(
                DebitNoteWarning(
                    code="over_return",
                    line_no=ln.position,
                    message=f"Line {ln.position}: {_left_message(left)}",
                )
            )
        if units.get(bl.id):
            got = picks.get(ln.id, [])
            if len(got) != ln.qty or any(not _can_go(u) for u in got):
                out.append(
                    DebitNoteWarning(
                        code="serials",
                        line_no=ln.position,
                        message=f"Line {ln.position}: pick {fmt_qty(ln.qty)} "
                        "serial number(s) in stock from this bill line",
                    )
                )
    bals = _balances(
        db, {ln.product_id for ln in lines}, main_warehouse(db), lock=False
    )
    for pid, qty in _per_product(lines).items():
        why = _short(prods[pid], bals.get(pid), qty)
        if why:
            out.append(DebitNoteWarning(code="stock", line_no=None, message=why))
    return out


def _vendor_name(db: Session, vendor_id: uuid.UUID | None) -> str:
    v = db.get(Vendor, vendor_id) if vendor_id else None
    return v.name if v else ""


def note_out(db: Session, note: DebitNote) -> DebitNoteOut:
    bill = db.get(PurchaseInvoice, note.bill_id)
    assert bill is not None
    lines = _lines(db, note.id)
    blines = _bill_lines(db, bill.id)
    prods = _products(db, {ln.product_id for ln in lines})
    picks = _picks(db, [ln.id for ln in lines])
    holder = _holder(db, note.id) if note.status != "draft" else None
    applied = advance_left = None
    if holder is not None:
        sums = dict(
            db.execute(
                select(
                    VendorPaymentAllocation.target,
                    func.sum(VendorPaymentAllocation.amount),
                )
                .where(
                    VendorPaymentAllocation.payment_id == holder.id,
                    or_(
                        VendorPaymentAllocation.target == "advance",
                        VendorPaymentAllocation.purchase_invoice_id == bill.id,
                    ),
                )
                .group_by(VendorPaymentAllocation.target)
            ).all()
        )
        applied = Decimal(sums.get("bill") or 0).quantize(ZERO)
        advance_left = Decimal(sums.get("advance") or 0).quantize(ZERO)
    elif note.status != "draft":
        applied = advance_left = ZERO
    entry = original_entry(db, "debit_note", note.id)
    units_all = _line_units(db, list(blines))
    return DebitNoteOut(
        id=note.id,
        number=note.number,
        status=note.status,  # type: ignore[arg-type]
        bill=DebitNoteBill(
            id=bill.id,
            number=bill.number,
            vendor_invoice_no=bill.vendor_invoice_no,
            invoice_date=bill.invoice_date,
            grand_total=bill.grand_total,
            status=bill.status,
        ),
        vendor_id=note.vendor_id,
        vendor_name=_vendor_name(db, note.vendor_id),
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
        advance_left=advance_left,
        journal_entry_id=entry.id if entry else None,
        reversal_entry_id=entry.reversed_by_id if entry else None,
        lines=[
            DebitNoteLineOut(
                id=ln.id,
                line_no=ln.position,
                bill_line_id=ln.bill_line_id,
                bill_line_no=blines[ln.bill_line_id].line_no,
                product=_product_ref(prods[ln.product_id]),
                description=blines[ln.bill_line_id].description,
                hsn_code=blines[ln.bill_line_id].hsn,
                unit=blines[ln.bill_line_id].unit,
                qty=ln.qty,
                unit_taxable=ln.unit_taxable,
                gst_rate=ln.gst_rate,
                taxable=ln.taxable,
                cgst=ln.cgst,
                sgst=ln.sgst,
                igst=ln.igst,
                cess=ln.cess,
                total=ln.total,
                unit_cost=_unit_cost(blines[ln.bill_line_id]),
                stock_value=ln.stock_value,
                serials=[_serial_ref(u) for u in picks.get(ln.id, [])],
                serials_required=bool(units_all.get(ln.bill_line_id)),
            )
            for ln in lines
        ],
        warnings=_warnings(db, bill, lines, blines, picks, prods)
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
    vendor_id: uuid.UUID | None,
    bill_id: uuid.UUID | None,
    date_from: date | None,
    date_to: date | None,
    q: str | None,
    limit: int,
    offset: int,
) -> tuple[list[DebitNoteRow], int]:
    """Newest first (drafts by date too). `q` matches the note number, the
    bill number, the vendor's bill number or the vendor name,
    case-insensitively."""
    N, B = DebitNote, PurchaseInvoice
    conds: list[Any] = []
    if status is not None:
        conds.append(N.status == status)
    if vendor_id is not None:
        conds.append(N.vendor_id == vendor_id)
    if bill_id is not None:
        conds.append(N.bill_id == bill_id)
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
                B.number.ilike(pat, escape="\\"),
                B.vendor_invoice_no.ilike(pat, escape="\\"),
                Vendor.name.ilike(pat, escape="\\"),
            )
        )
    base = (
        select(N, B.number, B.vendor_invoice_no, Vendor.name)
        .join(B, B.id == N.bill_id)
        .join(Vendor, Vendor.id == N.vendor_id)
        .where(*conds)
    )
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = db.execute(
        base.order_by(N.note_date.desc(), N.created_at.desc(), N.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return [
        DebitNoteRow(
            id=n.id,
            number=n.number,
            status=n.status,  # type: ignore[arg-type]
            note_date=n.note_date,
            bill_id=n.bill_id,
            bill_number=bill_no,
            vendor_invoice_no=vendor_no,
            vendor_id=n.vendor_id,
            vendor_name=vname or "",
            reason=n.reason,  # type: ignore[arg-type]
            total=n.total,
            created_at=n.created_at,
        )
        for n, bill_no, vendor_no, vname in rows
    ], total


def returnable(db: Session, bill_id: uuid.UUID) -> BillReturnable:
    """Per bill line: billed, returned on confirmed debit notes, what can
    still go back (0 unless the bill is confirmed), the product's free stock
    and the serials that can go (received on the line, still in stock)."""
    bill = db.get(PurchaseInvoice, bill_id)
    if bill is None or bill.status == "draft":
        raise DebitNoteError("Bill not found", 404)
    blines = _bill_lines(db, bill.id)
    prods = _products(db, {bl.product_id for bl in blines.values()})
    returned = _returned(db, bill.id)
    units = _line_units(db, list(blines))
    bals = _balances(db, set(prods), main_warehouse(db), lock=False)
    ok = bill.status == "confirmed"
    out = []
    for bl in blines.values():
        got = returned.get(bl.id, _Back()).qty
        left = max(bl.qty - got, _QTY0) if ok else _QTY0
        out.append(
            BillReturnableLine(
                bill_line_id=bl.id,
                line_no=bl.line_no,
                product=_product_ref(prods[bl.product_id]),
                description=bl.description,
                hsn_code=bl.hsn,
                unit=bl.unit,
                rate=bl.rate,
                unit_taxable=(bl.taxable / bl.qty).quantize(_UNIT),
                gst_rate=_gst_rate(bl),
                billed_qty=bl.qty,
                returned_qty=Decimal(got).quantize(_QTY0),
                returnable_qty=Decimal(left).quantize(_QTY0),
                free_qty=_free(bals.get(bl.product_id)).quantize(_QTY0),
                serials_returnable=[
                    _serial_ref(u) for u in units.get(bl.id, []) if _can_go(u)
                ]
                if ok
                else [],
                serials_required=bool(units.get(bl.id)),
            )
        )
    return BillReturnable(
        bill_id=bill.id,
        bill_number=bill.number,
        vendor_invoice_no=bill.vendor_invoice_no,
        invoice_date=bill.invoice_date,
        status=bill.status,
        vendor_id=bill.vendor_id,
        vendor_name=_vendor_name(db, bill.vendor_id),
        lines=out,
    )
