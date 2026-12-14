import calendar
import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import Select, delete, func, select
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.common.time import today_ist
from app.debit_notes.models import DebitNote, DebitNoteLine, DebitNoteLineSerial
from app.inventory.models import Product, StockBalance
from app.opening_stock.models import OpeningStockEntry, OpeningStockLine
from app.purchases.models import PurchaseInvoice, PurchaseInvoiceLine
from app.serials.models import SerialUnit
from app.serials.schemas import (
    Ref,
    SerialOut,
    SerialSource,
    SerialUpdate,
    SourceLineOut,
    SourceRef,
    UnitIn,
    normalise_serial,
)
from app.stock_adjustments.models import StockAdjustment, StockAdjustmentLine
from app.vendors.models import Vendor

__all__ = ["normalise_serial"]

# A unit still on the shelf; sold/returned units no longer count against stock.
HELD = ("in_stock", "defective")


_REMOVED_MESSAGE = (
    "Serial {} was taken out of stock by a stock adjustment; "
    "cancel that adjustment to bring it back"
)


class SerialError(Exception):
    """`field` set -> a 422 tied to that body field; else a plain message."""

    def __init__(
        self, message: str, status_code: int, field: str | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.field = field


def serials_pending_by_product(
    db: Session, product_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """Pending serials per product: max(0, on_hand - units held), 0 for
    quantity-tracked products. Every requested id is present in the result."""
    ids = list(product_ids)
    if not ids:
        return {}
    on_hand = dict(
        db.execute(
            select(StockBalance.product_id, func.sum(StockBalance.on_hand))
            .where(StockBalance.product_id.in_(ids))
            .group_by(StockBalance.product_id)
        ).all()
    )
    held = dict(
        db.execute(
            select(SerialUnit.product_id, func.count())
            .where(
                SerialUnit.product_id.in_(ids),
                SerialUnit.status.in_(HELD),
                # taken out of stock by a stock adjustment: not on the shelf
                SerialUnit.removed_by_adjustment_line_id.is_(None),
            )
            .group_by(SerialUnit.product_id)
        ).all()
    )
    serialized = set(
        db.scalars(
            select(Product.id).where(
                Product.id.in_(ids), Product.tracking_type == "serialized"
            )
        )
    )
    return {
        pid: (
            max(0, int(Decimal(on_hand.get(pid, 0))) - held.get(pid, 0))
            if pid in serialized
            else 0
        )
        for pid in ids
    }


def product_serials_pending(db: Session, product_id: uuid.UUID) -> int:
    return serials_pending_by_product(db, [product_id])[product_id]


def add_months(d: date, months: int) -> date:
    """`d` plus whole months, clamped to the target month's last day."""
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _is_whole(qty: Decimal) -> bool:
    return qty == qty.to_integral_value()


def _qty_text(qty: Decimal) -> str:
    return format(qty.normalize(), "f")


# --- Source lines -------------------------------------------------------------------


@dataclass
class _Source:
    type: str
    parent_id: uuid.UUID
    number: str | None
    line_id: uuid.UUID
    line_no: int
    qty: Decimal
    product_id: uuid.UUID
    vendor_id: uuid.UUID | None
    purchase_date: date | None

    def audit(self) -> dict[str, object]:
        return {
            "type": self.type,
            "id": str(self.parent_id),
            "line_id": str(self.line_id),
            "number": self.number,
            "line_no": self.line_no,
        }


def _lock_source(db: Session, source: SerialSource) -> _Source:
    """Resolve the source line and lock its parent row FOR UPDATE, so batches on
    the same invoice / entry count existing units one at a time."""
    if source.purchase_invoice_line_id is not None:
        pl = db.get(PurchaseInvoiceLine, source.purchase_invoice_line_id)
        if pl is None:
            raise SerialError("Source line not found", 404)
        inv = db.scalar(
            select(PurchaseInvoice)
            .where(PurchaseInvoice.id == pl.purchase_invoice_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        assert inv is not None
        if inv.status != "confirmed":
            raise SerialError("Serials can only be added to a confirmed invoice", 422)
        return _Source(
            "purchase_invoice",
            inv.id,
            inv.number,
            pl.id,
            pl.line_no,
            pl.qty,
            pl.product_id,
            inv.vendor_id,
            inv.invoice_date,
        )
    if source.stock_adjustment_line_id is not None:
        al = db.get(StockAdjustmentLine, source.stock_adjustment_line_id)
        if al is None:
            raise SerialError("Source line not found", 404)
        adj = db.scalar(
            select(StockAdjustment)
            .where(StockAdjustment.id == al.adjustment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        assert adj is not None
        if adj.status != "confirmed":
            raise SerialError(
                "Serials can only be added to a confirmed stock adjustment", 422
            )
        if al.direction != "in":
            raise SerialError(
                "Serials are added to lines that bring stock in; "
                "an out line takes the serials you picked at confirm",
                422,
            )
        return _Source(
            "stock_adjustment",
            adj.id,
            adj.number,
            al.id,
            al.position,
            al.qty,
            al.product_id,
            None,
            adj.adj_date,
        )
    assert source.opening_stock_line_id is not None
    ol = db.get(OpeningStockLine, source.opening_stock_line_id)
    if ol is None:
        raise SerialError("Source line not found", 404)
    entry = db.scalar(
        select(OpeningStockEntry)
        .where(OpeningStockEntry.id == ol.entry_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert entry is not None
    if entry.status != "confirmed":
        raise SerialError(
            "Serials can only be added to a confirmed opening stock entry", 422
        )
    return _Source(
        "opening_stock",
        entry.id,
        entry.number,
        ol.id,
        ol.line_no,
        ol.qty,
        ol.product_id,
        ol.vendor_id,
        entry.entry_date,
    )


def line_serial_counts(
    db: Session, line_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """Units entered per source line (purchase or opening stock), any status.
    Lines without units are absent."""
    ids = list(line_ids)
    if not ids:
        return {}
    lid = func.coalesce(
        SerialUnit.purchase_invoice_line_id,
        SerialUnit.opening_stock_line_id,
        SerialUnit.stock_adjustment_line_id,
    )
    return dict(
        db.execute(select(lid, func.count()).where(lid.in_(ids)).group_by(lid)).all()
    )


def source_lines_with_room(db: Session, product_id: uuid.UUID) -> list[SourceLineOut]:
    """Lines of confirmed invoices / opening stock entries for a serialized
    product with fewer units than their qty, oldest first."""
    p = db.get(Product, product_id)
    if p is None or p.tracking_type != "serialized":
        return []
    pcnt = (
        select(
            SerialUnit.purchase_invoice_line_id.label("lid"),
            func.count().label("n"),
        )
        .where(SerialUnit.purchase_invoice_line_id.is_not(None))
        .group_by(SerialUnit.purchase_invoice_line_id)
        .subquery()
    )
    pn = func.coalesce(pcnt.c.n, 0)
    purchase = db.execute(
        select(
            PurchaseInvoice.id,
            PurchaseInvoiceLine.id,
            PurchaseInvoiceLine.line_no,
            PurchaseInvoice.number,
            PurchaseInvoice.invoice_date,
            Vendor.name,
            PurchaseInvoiceLine.qty,
            pn,
        )
        .join(
            PurchaseInvoice,
            PurchaseInvoice.id == PurchaseInvoiceLine.purchase_invoice_id,
        )
        .outerjoin(Vendor, Vendor.id == PurchaseInvoice.vendor_id)
        .outerjoin(pcnt, pcnt.c.lid == PurchaseInvoiceLine.id)
        .where(
            PurchaseInvoiceLine.product_id == product_id,
            PurchaseInvoice.status == "confirmed",
            PurchaseInvoiceLine.qty > pn,
        )
    ).all()
    ocnt = (
        select(SerialUnit.opening_stock_line_id.label("lid"), func.count().label("n"))
        .where(SerialUnit.opening_stock_line_id.is_not(None))
        .group_by(SerialUnit.opening_stock_line_id)
        .subquery()
    )
    on = func.coalesce(ocnt.c.n, 0)
    opening = db.execute(
        select(
            OpeningStockEntry.id,
            OpeningStockLine.id,
            OpeningStockLine.line_no,
            OpeningStockEntry.number,
            OpeningStockEntry.entry_date,
            Vendor.name,
            OpeningStockLine.qty,
            on,
        )
        .join(OpeningStockEntry, OpeningStockEntry.id == OpeningStockLine.entry_id)
        .outerjoin(Vendor, Vendor.id == OpeningStockLine.vendor_id)
        .outerjoin(ocnt, ocnt.c.lid == OpeningStockLine.id)
        .where(
            OpeningStockLine.product_id == product_id,
            OpeningStockEntry.status == "confirmed",
            OpeningStockLine.qty > on,
        )
    ).all()
    rows = [("purchase_invoice", r) for r in purchase] + [
        ("opening_stock", r) for r in opening
    ]
    out = [
        SourceLineOut(
            type=t,
            id=r[0],
            line_id=r[1],
            line_no=r[2],
            number=r[3],
            date=r[4],
            vendor=r[5],
            qty=r[6],
            entered=r[7],
        )
        for t, r in rows
    ]
    out.sort(key=lambda s: (s.date or date.min, s.number or "", s.line_no))
    return out


# --- Output -------------------------------------------------------------------------


def _out_query() -> Select:
    return (
        select(
            SerialUnit,
            Product.name,
            Vendor.name,
            PurchaseInvoiceLine.line_no,
            PurchaseInvoice.id,
            PurchaseInvoice.number,
            OpeningStockLine.line_no,
            OpeningStockEntry.id,
            OpeningStockEntry.number,
            StockAdjustmentLine.position,
            StockAdjustment.id,
            StockAdjustment.number,
        )
        .join(Product, Product.id == SerialUnit.product_id)
        .outerjoin(Vendor, Vendor.id == SerialUnit.vendor_id)
        .outerjoin(
            PurchaseInvoiceLine,
            PurchaseInvoiceLine.id == SerialUnit.purchase_invoice_line_id,
        )
        .outerjoin(
            PurchaseInvoice,
            PurchaseInvoice.id == PurchaseInvoiceLine.purchase_invoice_id,
        )
        .outerjoin(
            OpeningStockLine, OpeningStockLine.id == SerialUnit.opening_stock_line_id
        )
        .outerjoin(OpeningStockEntry, OpeningStockEntry.id == OpeningStockLine.entry_id)
        .outerjoin(
            StockAdjustmentLine,
            StockAdjustmentLine.id == SerialUnit.stock_adjustment_line_id,
        )
        .outerjoin(
            StockAdjustment, StockAdjustment.id == StockAdjustmentLine.adjustment_id
        )
    )


def _to_out(row, today: date) -> SerialOut:
    u: SerialUnit = row[0]
    if u.purchase_invoice_line_id is not None:
        source = SourceRef(
            type="purchase_invoice",
            id=row[4],
            line_id=u.purchase_invoice_line_id,
            number=row[5],
            line_no=row[3],
        )
    elif u.stock_adjustment_line_id is not None:
        source = SourceRef(
            type="stock_adjustment",
            id=row[10],
            line_id=u.stock_adjustment_line_id,
            number=row[11],
            line_no=row[9],
        )
    else:
        assert u.opening_stock_line_id is not None
        source = SourceRef(
            type="opening_stock",
            id=row[7],
            line_id=u.opening_stock_line_id,
            number=row[8],
            line_no=row[6],
        )
    return SerialOut(
        id=u.id,
        serial=u.serial,
        imei=u.imei,
        product=Ref(id=u.product_id, name=row[1]),
        status=u.status,  # type: ignore[arg-type]
        vendor_id=u.vendor_id,
        vendor_name=row[2],
        purchase_date=u.purchase_date,
        vendor_warranty_until=u.vendor_warranty_until,
        warranty_active=(
            u.vendor_warranty_until is not None and u.vendor_warranty_until >= today
        ),
        source=source,
        customer_id=u.customer_id,
        sold_at=u.sold_at,
        notes=u.notes,
        written_off_by_adjustment=u.removed_by_adjustment_line_id is not None,
        created_at=u.created_at,
    )


def units_out(db: Session, unit_ids: Sequence[uuid.UUID]) -> list[SerialOut]:
    """SerialOut for the given ids, in the given order."""
    if not unit_ids:
        return []
    today = today_ist()
    rows = db.execute(
        _out_query()
        .where(SerialUnit.id.in_(unit_ids))
        .execution_options(populate_existing=True)
    ).all()
    by_id = {r[0].id: _to_out(r, today) for r in rows}
    return [by_id[i] for i in unit_ids if i in by_id]


def unit_out(db: Session, unit_id: uuid.UUID) -> SerialOut:
    out = units_out(db, [unit_id])
    if not out:
        raise SerialError("Serial not found", 404)
    return out[0]


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_units(
    db: Session,
    *,
    q: str | None,
    product_id: uuid.UUID | None,
    status: str | None,
    source_type: str | None,
    limit: int,
    offset: int,
) -> tuple[list[SerialOut], int]:
    """`q` matches serial or IMEI by prefix (case-insensitive, whitespace
    ignored); `total` counts every match."""
    conds = []
    term = normalise_serial(q)
    if term is not None:
        like = _escape_like(term) + "%"
        conds.append(
            SerialUnit.serial.like(like, escape="\\")
            | SerialUnit.imei.like(like, escape="\\")
        )
    if product_id is not None:
        conds.append(SerialUnit.product_id == product_id)
    if status is not None:
        conds.append(SerialUnit.status == status)
    if source_type == "purchase_invoice":
        conds.append(SerialUnit.purchase_invoice_line_id.is_not(None))
    elif source_type == "opening_stock":
        conds.append(SerialUnit.opening_stock_line_id.is_not(None))
    elif source_type == "stock_adjustment":
        conds.append(SerialUnit.stock_adjustment_line_id.is_not(None))
    total = db.scalar(select(func.count()).select_from(SerialUnit).where(*conds))
    today = today_ist()
    rows = db.execute(
        _out_query()
        .where(*conds)
        .order_by(SerialUnit.serial, Product.name, SerialUnit.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return [_to_out(r, today) for r in rows], total or 0


# --- Create / edit / delete ---------------------------------------------------------


def _clash_message(items: list[str]) -> str:
    return "Already on file: " + ", ".join(items)


def create_units(
    db: Session, actor: User, source: SerialSource, units: list[UnitIn]
) -> list[SerialUnit]:
    """All or nothing; flushed, not committed. Blank units are skipped. Raises
    SerialError (404 line, 422 rules/room, 409 duplicates)."""
    src = _lock_source(db, source)
    # FOR SHARE: a concurrent switch back to quantity (FOR UPDATE) waits for us.
    product = db.scalar(
        select(Product)
        .where(Product.id == src.product_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    assert product is not None
    if product.tracking_type != "serialized":
        raise SerialError(f"{product.name} is not tracked by serial number", 422)
    if not _is_whole(src.qty):
        raise SerialError(
            f"Line quantity {_qty_text(src.qty)} is not a whole number; "
            "correct the invoice first",
            422,
        )
    todo = [u for u in units if u.serial is not None]
    if not todo:
        raise SerialError("Enter at least one serial", 422, "units")
    lid_col = {
        "purchase_invoice": SerialUnit.purchase_invoice_line_id,
        "opening_stock": SerialUnit.opening_stock_line_id,
        "stock_adjustment": SerialUnit.stock_adjustment_line_id,
    }[src.type]
    entered = (
        db.scalar(
            select(func.count()).select_from(SerialUnit).where(lid_col == src.line_id)
        )
        or 0
    )
    qty = int(src.qty)
    if entered + len(todo) > qty:
        raise SerialError(
            f"Line {src.line_no} has {qty} units; {entered} serials already entered",
            422,
        )

    serials = [u.serial for u in todo]
    imeis = [u.imei for u in todo if u.imei is not None]
    on_file = set(
        db.scalars(
            select(SerialUnit.serial).where(
                SerialUnit.product_id == product.id, SerialUnit.serial.in_(serials)
            )
        )
    )
    imei_on_file = set(
        db.scalars(
            select(SerialUnit.imei).where(
                SerialUnit.product_id == product.id, SerialUnit.imei.in_(imeis)
            )
        )
        if imeis
        else []
    )
    seen: dict[str, None] = {}
    for s in serials:
        if s in on_file:
            seen.setdefault(f"{s} ({product.name})")
    for s, n in Counter(serials).items():
        if n > 1 and s not in on_file:
            seen.setdefault(s)
    for i in imeis:
        if i in imei_on_file:
            seen.setdefault(f"IMEI {i} ({product.name})")
    for i, n in Counter(imeis).items():
        if n > 1 and i not in imei_on_file:
            seen.setdefault(f"IMEI {i}")
    if seen:
        raise SerialError(_clash_message(list(seen)), 409)

    overrides = {u.vendor_id for u in todo if u.vendor_id is not None}
    if overrides:
        found = set(db.scalars(select(Vendor.id).where(Vendor.id.in_(overrides))))
        if overrides - found:
            raise SerialError("Vendor not found", 422, "units")

    default_until = (
        add_months(src.purchase_date, product.warranty_months)
        if src.purchase_date is not None and product.warranty_months is not None
        else None
    )
    rows = [
        SerialUnit(
            product_id=product.id,
            serial=u.serial,
            imei=u.imei,
            status="in_stock",
            purchase_invoice_line_id=(
                src.line_id if src.type == "purchase_invoice" else None
            ),
            opening_stock_line_id=src.line_id if src.type == "opening_stock" else None,
            stock_adjustment_line_id=(
                src.line_id if src.type == "stock_adjustment" else None
            ),
            vendor_id=u.vendor_id if u.vendor_id is not None else src.vendor_id,
            purchase_date=src.purchase_date,
            vendor_warranty_until=(
                u.vendor_warranty_until
                if u.vendor_warranty_until is not None
                else default_until
            ),
            notes=u.notes,
            created_by=actor.id,
        )
        for u in todo
    ]
    db.add_all(rows)
    db.flush()
    record(
        db,
        actor=actor,
        action="serial_unit.created",
        entity_type="serial_unit",
        entity_id=None,
        after={
            "count": len(rows),
            "product_id": str(product.id),
            "source": src.audit(),
            "serials": serials,
        },
    )
    return rows


def _lock_unit(db: Session, unit_id: uuid.UUID) -> SerialUnit:
    u = db.scalar(
        select(SerialUnit)
        .where(SerialUnit.id == unit_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if u is None:
        raise SerialError("Serial not found", 404)
    return u


def _snapshot(u: SerialUnit) -> dict[str, object]:
    return {
        "serial": u.serial,
        "imei": u.imei,
        "status": u.status,
        "product_id": str(u.product_id),
        "vendor_warranty_until": (
            u.vendor_warranty_until.isoformat() if u.vendor_warranty_until else None
        ),
        "notes": u.notes,
    }


def update_unit(
    db: Session, actor: User, unit_id: uuid.UUID, body: SerialUpdate
) -> SerialUnit:
    """Change the fields sent; flushed, not committed."""
    u = _lock_unit(db, unit_id)
    if u.removed_by_adjustment_line_id is not None:
        raise SerialError(_REMOVED_MESSAGE.format(u.serial), 409)
    sent = body.model_fields_set
    product = db.get(Product, u.product_id)
    assert product is not None
    if ("serial" in sent and body.serial != u.serial) or (
        "imei" in sent and body.imei != u.imei
    ):
        number = _issued_invoice_number(db, u.id)
        if number is not None:
            raise SerialError(
                f"Serial {u.serial} is on invoice {number} and can't be changed", 409
            )
    changes: dict[str, object] = {}
    if "status" in sent and body.status is not None and body.status != u.status:
        if u.status not in HELD:
            raise SerialError(
                f"A {u.status} unit's status cannot be changed by hand", 409
            )
        changes["status"] = body.status
    if "serial" in sent and body.serial != u.serial:
        if body.serial is None:
            raise SerialError("Serial cannot be blank", 422, "serial")
        clash = db.scalar(
            select(SerialUnit.id).where(
                SerialUnit.product_id == u.product_id,
                SerialUnit.serial == body.serial,
                SerialUnit.id != u.id,
            )
        )
        if clash is not None:
            raise SerialError(_clash_message([f"{body.serial} ({product.name})"]), 409)
        changes["serial"] = body.serial
    if "imei" in sent and body.imei != u.imei:
        if body.imei is not None:
            clash = db.scalar(
                select(SerialUnit.id).where(
                    SerialUnit.product_id == u.product_id,
                    SerialUnit.imei == body.imei,
                    SerialUnit.id != u.id,
                )
            )
            if clash is not None:
                raise SerialError(
                    _clash_message([f"IMEI {body.imei} ({product.name})"]), 409
                )
        changes["imei"] = body.imei
    if (
        "vendor_warranty_until" in sent
        and body.vendor_warranty_until != u.vendor_warranty_until
    ):
        changes["vendor_warranty_until"] = body.vendor_warranty_until
    if "notes" in sent and body.notes != u.notes:
        changes["notes"] = body.notes
    if not changes:
        return u
    before = _snapshot(u)
    for k, v in changes.items():
        setattr(u, k, v)
    db.flush()
    after = _snapshot(u)
    record(
        db,
        actor=actor,
        action="serial_unit.updated",
        entity_type="serial_unit",
        entity_id=u.id,
        before={k: before[k] for k in changes},
        after={k: after[k] for k in changes},
    )
    return u


def _issued_invoice_number(db: Session, unit_id: uuid.UUID) -> str | None:
    """Number of an issued sales invoice the unit is on (its serial / IMEI
    are printed there), or None."""
    from app.invoices.models import (
        SalesInvoice,
        SalesInvoiceLine,
        SalesInvoiceLineSerial,
    )

    return db.scalar(
        select(SalesInvoice.number)
        .join(SalesInvoiceLine, SalesInvoiceLine.invoice_id == SalesInvoice.id)
        .join(
            SalesInvoiceLineSerial,
            SalesInvoiceLineSerial.line_id == SalesInvoiceLine.id,
        )
        .where(
            SalesInvoiceLineSerial.serial_unit_id == unit_id,
            SalesInvoice.status == "issued",
        )
        .order_by(SalesInvoice.number)
        .limit(1)
    )


def _deletable(u: SerialUnit) -> bool:
    return (
        u.status in HELD
        and u.customer_id is None
        and u.removed_by_adjustment_line_id is None
    )


def _debit_note_block(db: Session, u: SerialUnit) -> str | None:
    """Why the unit can't be deleted on its own: it is picked on a draft
    debit note (a confirmed one has it 'returned', not deletable)."""
    row = db.execute(
        select(PurchaseInvoice.number)
        .select_from(DebitNoteLineSerial)
        .join(DebitNoteLine, DebitNoteLine.id == DebitNoteLineSerial.debit_note_line_id)
        .join(DebitNote, DebitNote.id == DebitNoteLine.debit_note_id)
        .join(PurchaseInvoice, PurchaseInvoice.id == DebitNote.bill_id)
        .where(
            DebitNoteLineSerial.serial_unit_id == u.id,
            DebitNote.status == "draft",
        )
        .limit(1)
    ).first()
    if row is None:
        return None
    return (
        f"Serial {u.serial} is picked on a draft debit note for bill {row[0]}; "
        "remove it there first"
    )


def _delete(db: Session, actor: User | None, u: SerialUnit, reason: str | None):
    record(
        db,
        actor=actor,
        action="serial_unit.deleted",
        entity_type="serial_unit",
        entity_id=u.id,
        before=_snapshot(u),
        after={"reason": reason} if reason is not None else None,
    )
    # debit note records of the unit: draft picks (its bill is being
    # cancelled, so those drafts are dead) and cancelled notes' history
    db.execute(
        delete(DebitNoteLineSerial).where(DebitNoteLineSerial.serial_unit_id == u.id)
    )
    db.delete(u)


def _invoice_block(db: Session, units: Sequence[SerialUnit]) -> str | None:
    """Why the first of `units` picked on a sales invoice can't be deleted
    (the invoice line keeps a foreign key to it), or None."""
    from app.invoices.models import (
        SalesInvoice,
        SalesInvoiceLine,
        SalesInvoiceLineSerial,
    )
    from app.sales.models import SalesOrder

    if not units:
        return None
    by_id = {u.id: u for u in units}
    rows = db.execute(
        select(
            SalesInvoiceLineSerial.serial_unit_id,
            SalesInvoice.status,
            SalesInvoice.number,
            SalesOrder.number,
        )
        .join(SalesInvoiceLine, SalesInvoiceLine.id == SalesInvoiceLineSerial.line_id)
        .join(SalesInvoice, SalesInvoice.id == SalesInvoiceLine.invoice_id)
        .join(SalesOrder, SalesOrder.id == SalesInvoice.sales_order_id)
        .where(SalesInvoiceLineSerial.serial_unit_id.in_(by_id))
    ).all()
    if not rows:
        return None
    # drafts first: those the user can fix
    uid, status, inv_no, order_no = min(
        rows, key=lambda r: (r[1] != "draft", by_id[r[0]].serial)
    )
    serial = by_id[uid].serial
    if status == "draft":
        return (
            f"Serial {serial} is picked on a draft invoice for {order_no}; "
            "remove it there first"
        )
    return f"Serial {serial} is on invoice {inv_no} and can't be deleted"


def delete_unit(db: Session, actor: User, unit_id: uuid.UUID) -> None:
    """Hard delete; the unit goes back to pending. Flushed, not committed."""
    u = _lock_unit(db, unit_id)
    if u.removed_by_adjustment_line_id is not None:
        raise SerialError(_REMOVED_MESSAGE.format(u.serial), 409)
    if not _deletable(u):
        raise SerialError(
            "Only in-stock or defective units not sold to a customer can be deleted",
            409,
        )
    blocked = _invoice_block(db, [u]) or _debit_note_block(db, u)
    if blocked:
        raise SerialError(blocked, 409)
    _delete(db, actor, u, None)
    db.flush()


def _blocked_word(u: SerialUnit) -> str:
    if u.removed_by_adjustment_line_id is not None:
        return "written off by a stock adjustment"
    return u.status if u.status in ("sold", "returned") else "sold"


def _delete_held_units(
    db: Session, actor: User, units: Sequence[SerialUnit], reason: str
) -> int:
    """Delete locked units for a cancelled document, or raise CancelBlocked when
    one is no longer on the shelf. Flushed, not committed."""
    from app.purchases.service import CancelBlocked

    for u in units:
        if not _deletable(u):
            raise CancelBlocked(
                f"Cannot cancel: serial {u.serial} has been {_blocked_word(u)}"
            )
    blocked = _invoice_block(db, units)
    if blocked:
        raise CancelBlocked(blocked)
    for u in units:
        _delete(db, actor, u, reason)
    db.flush()
    return len(units)


def delete_units_for_invoice(
    db: Session, actor: User, invoice_id: uuid.UUID, reason: str
) -> int:
    """Delete the units entered against an invoice's lines (it is being
    cancelled); flushed, not committed. Raises CancelBlocked when a unit is no
    longer on the shelf. Returns the number deleted."""
    units = db.scalars(
        select(SerialUnit)
        .join(
            PurchaseInvoiceLine,
            PurchaseInvoiceLine.id == SerialUnit.purchase_invoice_line_id,
        )
        .where(PurchaseInvoiceLine.purchase_invoice_id == invoice_id)
        .order_by(SerialUnit.serial, SerialUnit.id)
        .with_for_update(of=SerialUnit)
        .execution_options(populate_existing=True)
    ).all()
    return _delete_held_units(db, actor, units, reason)


def delete_units_for_opening_entry(
    db: Session, actor: User, entry_id: uuid.UUID, reason: str
) -> int:
    """Same as delete_units_for_invoice, for an opening stock entry's lines."""
    units = db.scalars(
        select(SerialUnit)
        .join(
            OpeningStockLine,
            OpeningStockLine.id == SerialUnit.opening_stock_line_id,
        )
        .where(OpeningStockLine.entry_id == entry_id)
        .order_by(SerialUnit.serial, SerialUnit.id)
        .with_for_update(of=SerialUnit)
        .execution_options(populate_existing=True)
    ).all()
    return _delete_held_units(db, actor, units, reason)
