import uuid
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.accounting.posting import post_opening_stock, reverse_source
from app.audit.service import record
from app.auth.models import User
from app.common.time import today_ist
from app.inventory.models import Product, StockBalance, StockMovement, Warehouse
from app.inventory.service import (
    InsufficientStock,
    main_warehouse,
    receive_stock,
    remove_stock,
)
from app.numbering.service import next_number
from app.opening_stock.models import OpeningStockEntry, OpeningStockLine
from app.opening_stock.schemas import (
    EntryIn,
    EntryOut,
    EntryRow,
    LineOut,
    ProductRef,
    VendorRef,
    Warning,
)
from app.purchases.service import CancelBlocked
from app.serials.service import delete_units_for_opening_entry, line_serial_counts
from app.vendors.models import Vendor

CANCEL_SERIALS_REASON = "opening stock cancelled"


class OpeningError(Exception):
    """`loc` set -> a 422 tied to that body path; else a plain message."""

    def __init__(
        self, message: str, status_code: int, loc: list[str | int] | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.loc = loc


def _qty_text(qty: Decimal) -> str:
    return format(qty.normalize(), "f")


def _money(d: Decimal) -> str:
    return str(d)


def _value(d: Decimal) -> Decimal:
    return d.quantize(Decimal("0.0001"))


def _is_whole(qty: Decimal) -> bool:
    return qty == qty.to_integral_value()


# --- Validation ---------------------------------------------------------------------


def _check_lines(
    db: Session, lines: list[tuple[uuid.UUID, Decimal, uuid.UUID | None]], prefix
) -> None:
    """Product exists and is active, whole qty for serialized, vendor exists.
    `lines` is (product_id, qty, vendor_id) in line order; `prefix` is the loc
    path before the line index."""
    pids = {p for p, _, _ in lines}
    products = {
        p.id: p for p in db.scalars(select(Product).where(Product.id.in_(pids)))
    }
    vids = {v for _, _, v in lines if v is not None}
    found = (
        set(db.scalars(select(Vendor.id).where(Vendor.id.in_(vids)))) if vids else set()
    )
    for i, (pid, qty, vid) in enumerate(lines):
        p = products.get(pid)
        if p is None:
            raise OpeningError("Product not found", 422, [*prefix, i, "product_id"])
        if p.status != "active":
            raise OpeningError(f"{p.name} is inactive", 422, [*prefix, i, "product_id"])
        if p.tracking_type == "serialized" and not _is_whole(qty):
            raise OpeningError(
                f"{p.name} is tracked by serial number; quantity must be a whole number",
                422,
                [*prefix, i, "qty"],
            )
        if vid is not None and vid not in found:
            raise OpeningError("Vendor not found", 422, [*prefix, i, "vendor_id"])


def _replace_lines(
    db: Session, entry: OpeningStockEntry, data: EntryIn
) -> list[OpeningStockLine]:
    _check_lines(
        db,
        [(ln.product_id, ln.qty, ln.vendor_id) for ln in data.lines],
        ["body", "lines"],
    )
    db.execute(delete(OpeningStockLine).where(OpeningStockLine.entry_id == entry.id))
    db.flush()
    rows = [
        OpeningStockLine(
            entry_id=entry.id,
            line_no=i,
            product_id=ln.product_id,
            qty=ln.qty,
            unit_cost=ln.unit_cost,
            vendor_id=ln.vendor_id,
            notes=ln.notes,
        )
        for i, ln in enumerate(data.lines, start=1)
    ]
    db.add_all(rows)
    db.flush()
    return rows


def _lines_audit(lines: list[OpeningStockLine]) -> list[dict[str, object]]:
    return [
        {
            "line_no": ln.line_no,
            "product_id": str(ln.product_id),
            "qty": _money(ln.qty),
            "unit_cost": _money(ln.unit_cost),
            "vendor_id": str(ln.vendor_id) if ln.vendor_id else None,
        }
        for ln in lines
    ]


def _lines(db: Session, entry_id: uuid.UUID) -> list[OpeningStockLine]:
    return list(
        db.scalars(
            select(OpeningStockLine)
            .where(OpeningStockLine.entry_id == entry_id)
            .order_by(OpeningStockLine.line_no)
            .execution_options(populate_existing=True)
        )
    )


def _lock(db: Session, entry_id: uuid.UUID) -> OpeningStockEntry:
    entry = db.scalar(
        select(OpeningStockEntry)
        .where(OpeningStockEntry.id == entry_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if entry is None:
        db.rollback()
        raise OpeningError("Opening stock entry not found", 404)
    return entry


def get_entry(db: Session, entry_id: uuid.UUID) -> OpeningStockEntry:
    entry = db.get(OpeningStockEntry, entry_id)
    if entry is None:
        raise OpeningError("Opening stock entry not found", 404)
    return entry


# --- Draft CRUD ---------------------------------------------------------------------


def create_entry(db: Session, actor: User, data: EntryIn) -> OpeningStockEntry:
    """New draft with its lines; flushed, not committed."""
    entry = OpeningStockEntry(
        status="draft",
        entry_date=data.entry_date or today_ist(),
        notes=data.notes,
        created_by=actor.id,
    )
    db.add(entry)
    db.flush()
    lines = _replace_lines(db, entry, data)
    record(
        db,
        actor=actor,
        action="opening_stock.created",
        entity_type="opening_stock_entry",
        entity_id=entry.id,
        after={
            "entry_date": entry.entry_date.isoformat(),
            "lines": _lines_audit(lines),
        },
    )
    return entry


def update_draft(
    db: Session, actor: User, entry: OpeningStockEntry, data: EntryIn
) -> OpeningStockEntry:
    """Replace date, notes and all lines of a draft; flushed, not committed."""
    entry = _lock(db, entry.id)
    if entry.status != "draft":
        db.rollback()
        raise OpeningError("Only a draft can be edited", 409)
    before = {
        "entry_date": entry.entry_date.isoformat(),
        "lines": _lines_audit(_lines(db, entry.id)),
    }
    if data.entry_date is not None:
        entry.entry_date = data.entry_date
    entry.notes = data.notes
    lines = _replace_lines(db, entry, data)
    record(
        db,
        actor=actor,
        action="opening_stock.updated",
        entity_type="opening_stock_entry",
        entity_id=entry.id,
        before=before,
        after={
            "entry_date": entry.entry_date.isoformat(),
            "lines": _lines_audit(lines),
        },
    )
    db.flush()
    return entry


def delete_draft(db: Session, actor: User, entry_id: uuid.UUID) -> None:
    """Hard delete a draft (lines cascade); flushed, not committed."""
    entry = _lock(db, entry_id)
    if entry.status != "draft":
        db.rollback()
        raise OpeningError("Only a draft can be deleted", 409)
    record(
        db,
        actor=actor,
        action="opening_stock.deleted",
        entity_type="opening_stock_entry",
        entity_id=entry.id,
        before={
            "entry_date": entry.entry_date.isoformat(),
            "lines": _lines_audit(_lines(db, entry.id)),
        },
    )
    db.delete(entry)
    db.flush()


# --- Confirm / cancel ---------------------------------------------------------------


def confirm_entry(db: Session, actor: User, entry_id: uuid.UUID) -> OpeningStockEntry:
    """Number the entry and receive every line as `opening_stock` movements, one
    transaction (committed here). Raises OpeningError (404, 409 not a draft, 422
    invalid lines); on any failure nothing is written."""
    entry = _lock(db, entry_id)
    try:
        if entry.status != "draft":
            raise OpeningError(f"Opening stock is already {entry.status}", 409)
        lines = _lines(db, entry.id)
        if not lines:
            raise OpeningError("Add at least one line before confirming", 422)
        _check_lines(
            db, [(ln.product_id, ln.qty, ln.vendor_id) for ln in lines], ["lines"]
        )
        entry.number = next_number(db, "opening_stock", entry.entry_date)
        wh = main_warehouse(db)
        # Fixed lock order across balances, so concurrent confirms sharing
        # products cannot deadlock each other.
        for ln in sorted(lines, key=lambda x: (str(x.product_id), x.line_no)):
            product = db.get(Product, ln.product_id)
            assert product is not None
            receive_stock(
                db,
                actor=actor,
                product=product,
                warehouse=wh,
                qty=ln.qty,
                unit_cost=ln.unit_cost,
                vendor_id=ln.vendor_id,
                purchase_invoice_id=None,
                movement_type="opening_stock",
                opening_stock_entry_id=entry.id,
            )
        entry.status = "confirmed"
        entry.confirmed_by = actor.id
        entry.confirmed_at = datetime.now(UTC)
        record(
            db,
            actor=actor,
            action="opening_stock.confirmed",
            entity_type="opening_stock_entry",
            entity_id=entry.id,
            before={"status": "draft"},
            after={
                "status": "confirmed",
                "number": entry.number,
                "lines": _lines_audit(lines),
            },
        )
        db.flush()
        post_opening_stock(db, entry, actor)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return entry


def cancel_entry(
    db: Session, actor: User, entry_id: uuid.UUID, reason: str | None
) -> OpeningStockEntry:
    """Reverse a confirmed entry's stock and delete its serial units, one
    transaction (committed here). Raises OpeningError (404, 409 not confirmed)
    and CancelBlocked (stock too low, or a unit has left the shelf)."""
    entry = _lock(db, entry_id)
    try:
        if entry.status != "confirmed":
            raise OpeningError("Only a confirmed entry can be cancelled", 409)
        # Serial units are locked before balances here (sales invoices lock
        # balances first). Safe only because _invoice_block inside aborts
        # when any unit is on a sales invoice, before a balance is locked.
        serials_removed = delete_units_for_opening_entry(
            db, actor, entry.id, CANCEL_SERIALS_REASON
        )
        receipts = db.scalars(
            select(StockMovement)
            .where(
                StockMovement.opening_stock_entry_id == entry.id,
                StockMovement.type == "opening_stock",
                StockMovement.qty > 0,
            )
            .order_by(StockMovement.product_id, StockMovement.warehouse_id)
        ).all()
        returned = []
        for mv in receipts:
            product = db.get(Product, mv.product_id)
            warehouse = db.get(Warehouse, mv.warehouse_id)
            assert product is not None and warehouse is not None
            try:
                remove_stock(
                    db,
                    actor=actor,
                    product=product,
                    warehouse=warehouse,
                    qty=mv.qty,
                    unit_cost=mv.unit_cost,
                    vendor_id=mv.vendor_id,
                    purchase_invoice_id=None,
                    movement_type="opening_stock",
                    opening_stock_entry_id=entry.id,
                )
            except InsufficientStock as e:
                raise CancelBlocked(
                    f"Cannot cancel: stock for {e.product_name} "
                    "is lower than this opening stock added"
                ) from e
            returned.append({"product_id": str(product.id), "qty": _money(mv.qty)})
        entry.status = "cancelled"
        entry.cancelled_by = actor.id
        entry.cancelled_at = datetime.now(UTC)
        entry.cancel_reason = (reason or "").strip() or None
        record(
            db,
            actor=actor,
            action="opening_stock.cancelled",
            entity_type="opening_stock_entry",
            entity_id=entry.id,
            before={"status": "confirmed", "number": entry.number},
            after={
                "status": "cancelled",
                "reason": entry.cancel_reason,
                "returned": returned,
                "serials_removed": serials_removed,
            },
        )
        db.flush()
        reverse_source(
            db,
            "opening_stock",
            entry.id,
            actor=actor,
            reason=entry.cancel_reason or "Cancelled",
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return entry


# --- Output -------------------------------------------------------------------------


def entry_warnings(db: Session, entry: OpeningStockEntry) -> list[Warning]:
    """Draft only: a line whose product already has stock."""
    if entry.status != "draft":
        return []
    lines = _lines(db, entry.id)
    pids = {ln.product_id for ln in lines}
    if not pids:
        return []
    on_hand = dict(
        db.execute(
            select(StockBalance.product_id, func.sum(StockBalance.on_hand))
            .where(StockBalance.product_id.in_(pids))
            .group_by(StockBalance.product_id)
        ).all()
    )
    names = dict(
        db.execute(select(Product.id, Product.name).where(Product.id.in_(pids))).all()
    )
    out = []
    for ln in lines:
        have = on_hand.get(ln.product_id) or Decimal(0)
        if have > 0:
            out.append(
                Warning(
                    code="existing_stock",
                    line_no=ln.line_no,
                    message=(
                        f"{names[ln.product_id]} already has stock "
                        f"({_qty_text(have)}); this adds {_qty_text(ln.qty)} more"
                    ),
                )
            )
    return out


def entry_out(db: Session, entry: OpeningStockEntry) -> EntryOut:
    lines = _lines(db, entry.id)
    products = {
        p.id: p
        for p in db.scalars(
            select(Product).where(Product.id.in_({ln.product_id for ln in lines}))
        )
    }
    vids = {ln.vendor_id for ln in lines if ln.vendor_id is not None}
    vendors = (
        dict(
            db.execute(select(Vendor.id, Vendor.name).where(Vendor.id.in_(vids))).all()
        )
        if vids
        else {}
    )
    confirmed = entry.status == "confirmed"
    counts = line_serial_counts(db, [ln.id for ln in lines]) if confirmed else {}
    out = []
    for ln in lines:
        p = products[ln.product_id]
        entered = counts.get(ln.id, 0) if confirmed else None
        pending = None
        if confirmed:
            pending = (
                max(0, int(ln.qty) - (entered or 0))
                if p.tracking_type == "serialized"
                else 0
            )
        out.append(
            LineOut(
                id=ln.id,
                line_no=ln.line_no,
                product=ProductRef(id=p.id, name=p.name, tracking_type=p.tracking_type),
                qty=ln.qty,
                unit_cost=ln.unit_cost,
                vendor=(
                    VendorRef(id=ln.vendor_id, name=vendors[ln.vendor_id])
                    if ln.vendor_id is not None
                    else None
                ),
                notes=ln.notes,
                serials_entered=entered,
                serials_pending=pending,
            )
        )
    return EntryOut(
        id=entry.id,
        number=entry.number,
        status=entry.status,  # type: ignore[arg-type]
        entry_date=entry.entry_date,
        notes=entry.notes,
        value=_value(sum((ln.qty * ln.unit_cost for ln in lines), Decimal(0))),
        line_count=len(lines),
        lines=out,
        warnings=entry_warnings(db, entry),
        created_at=entry.created_at,
        confirmed_at=entry.confirmed_at,
        cancelled_at=entry.cancelled_at,
        cancel_reason=entry.cancel_reason,
    )


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_entries(
    db: Session,
    *,
    status: str | None,
    q: str | None,
    limit: int,
    offset: int,
) -> tuple[list[EntryRow], int]:
    """`q` matches the number case-insensitively anywhere; `total` counts all."""
    conds = []
    if status is not None:
        conds.append(OpeningStockEntry.status == status)
    term = (q or "").strip()
    if term:
        conds.append(
            OpeningStockEntry.number.ilike(f"%{_escape_like(term)}%", escape="\\")
        )
    total = db.scalar(select(func.count()).select_from(OpeningStockEntry).where(*conds))
    agg = (
        select(
            OpeningStockLine.entry_id.label("eid"),
            func.count().label("n"),
            func.sum(OpeningStockLine.qty * OpeningStockLine.unit_cost).label("v"),
        )
        .group_by(OpeningStockLine.entry_id)
        .subquery()
    )
    rows = db.execute(
        select(OpeningStockEntry, agg.c.n, agg.c.v)
        .outerjoin(agg, agg.c.eid == OpeningStockEntry.id)
        .where(*conds)
        .order_by(
            OpeningStockEntry.entry_date.desc(),
            OpeningStockEntry.created_at.desc(),
            OpeningStockEntry.id,
        )
        .limit(limit)
        .offset(offset)
    ).all()
    return [
        EntryRow(
            id=e.id,
            number=e.number,
            status=e.status,  # type: ignore[arg-type]
            entry_date=e.entry_date,
            notes=e.notes,
            line_count=n or 0,
            value=_value(v or Decimal(0)),
            created_at=e.created_at,
        )
        for e, n, v in rows
    ], total or 0
