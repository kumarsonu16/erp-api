import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.accounting.posting import post_stock_adjustment, reverse_source
from app.audit.service import record
from app.auth.models import User
from app.common.time import today_ist
from app.inventory.models import Product, StockBalance, StockMovement, Warehouse
from app.inventory.service import fmt_qty, main_warehouse, receive_stock, remove_stock
from app.invoices.service import _fy_bounds
from app.numbering.service import next_number
from app.purchases.service import CancelBlocked
from app.serials.models import SerialUnit
from app.serials.schemas import SerialSource, UnitIn
from app.serials.service import (
    _delete,
    _invoice_block,
    create_units,
    line_serial_counts,
)
from app.stock_adjustments.models import StockAdjustment, StockAdjustmentLine
from app.stock_adjustments.schemas import (
    AdjustmentIn,
    AdjustmentOut,
    AdjustmentRow,
    LineOut,
    ProductRef,
    SerialRef,
    Warning,
)

_PAISE = Decimal("0.01")
_COST = Decimal("0.0001")
CANCEL_SERIALS_REASON = "stock adjustment cancelled"


class AdjustmentError(Exception):
    """`loc` set -> a 422 tied to that body path; else a plain message."""

    def __init__(
        self, message: str, status_code: int, loc: list[str | int] | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.loc = loc


def _money(d: Decimal) -> str:
    return str(d)


def _is_whole(qty: Decimal) -> bool:
    return qty == qty.to_integral_value()


# --- Validation ---------------------------------------------------------------------


def _check_lines(db: Session, lines: list[tuple[uuid.UUID, Decimal]], prefix) -> None:
    """Product exists and is active; whole qty for serial-tracked ones."""
    pids = {p for p, _ in lines}
    products = {
        p.id: p for p in db.scalars(select(Product).where(Product.id.in_(pids)))
    }
    for i, (pid, qty) in enumerate(lines):
        p = products.get(pid)
        if p is None:
            raise AdjustmentError("Product not found", 422, [*prefix, i, "product_id"])
        if p.status != "active":
            raise AdjustmentError(
                f"{p.name} is inactive", 422, [*prefix, i, "product_id"]
            )
        if p.tracking_type == "serialized" and not _is_whole(qty):
            raise AdjustmentError(
                f"{p.name} is tracked by serial number; quantity must be a whole number",
                422,
                [*prefix, i, "qty"],
            )


FY_BOUND = "Adjustment date must be in this or the previous financial year"


def _check_date(d: date, loc: list[str | int]) -> None:
    """Not in the future, and not before the start of the previous fiscal year."""
    today = today_ist()
    if d > today:
        raise AdjustmentError("Adjustment date can't be in the future", 422, loc)
    this_start, _ = _fy_bounds(today)
    if d < date(this_start.year - 1, 4, 1):
        raise AdjustmentError(FY_BOUND, 422, loc)


def _check_body(db: Session, data: AdjustmentIn) -> None:
    if data.adj_date is not None:
        _check_date(data.adj_date, ["body", "adj_date"])
    for i, ln in enumerate(data.lines):
        loc = ["body", "lines", i, "unit_cost"]
        if ln.direction == "in" and ln.unit_cost is None:
            raise AdjustmentError("Enter the unit cost for stock coming in", 422, loc)
        if ln.direction == "out" and ln.unit_cost is not None:
            raise AdjustmentError(
                "Stock going out leaves at the average cost; leave this blank",
                422,
                loc,
            )
    _check_lines(db, [(ln.product_id, ln.qty) for ln in data.lines], ["body", "lines"])


def _replace_lines(
    db: Session, adj: StockAdjustment, data: AdjustmentIn
) -> list[StockAdjustmentLine]:
    _check_body(db, data)
    db.execute(
        delete(StockAdjustmentLine).where(StockAdjustmentLine.adjustment_id == adj.id)
    )
    db.flush()
    rows = [
        StockAdjustmentLine(
            adjustment_id=adj.id,
            position=i,
            product_id=ln.product_id,
            direction=ln.direction,
            qty=ln.qty,
            unit_cost=ln.unit_cost,
            note=ln.note,
        )
        for i, ln in enumerate(data.lines, start=1)
    ]
    db.add_all(rows)
    db.flush()
    return rows


def _lines_audit(lines: list[StockAdjustmentLine]) -> list[dict[str, object]]:
    return [
        {
            "line_no": ln.position,
            "product_id": str(ln.product_id),
            "direction": ln.direction,
            "qty": _money(ln.qty),
            "unit_cost": _money(ln.unit_cost) if ln.unit_cost is not None else None,
            "value": _money(ln.value) if ln.value is not None else None,
        }
        for ln in lines
    ]


def _lines(db: Session, adj_id: uuid.UUID) -> list[StockAdjustmentLine]:
    return list(
        db.scalars(
            select(StockAdjustmentLine)
            .where(StockAdjustmentLine.adjustment_id == adj_id)
            .order_by(StockAdjustmentLine.position)
            .execution_options(populate_existing=True)
        )
    )


def _lock(db: Session, adj_id: uuid.UUID) -> StockAdjustment:
    adj = db.scalar(
        select(StockAdjustment)
        .where(StockAdjustment.id == adj_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if adj is None:
        db.rollback()
        raise AdjustmentError("Stock adjustment not found", 404)
    return adj


def get_adjustment(db: Session, adj_id: uuid.UUID) -> StockAdjustment:
    adj = db.get(StockAdjustment, adj_id)
    if adj is None:
        raise AdjustmentError("Stock adjustment not found", 404)
    return adj


def _head_audit(adj: StockAdjustment, lines) -> dict[str, object]:
    return {
        "adj_date": adj.adj_date.isoformat(),
        "reason": adj.reason,
        "lines": _lines_audit(lines),
    }


# --- Draft CRUD ---------------------------------------------------------------------


def create_adjustment(db: Session, actor: User, data: AdjustmentIn) -> StockAdjustment:
    """New draft with its lines; flushed, not committed."""
    adj = StockAdjustment(
        status="draft",
        adj_date=data.adj_date or today_ist(),
        reason=data.reason,
        notes=data.notes,
        created_by=actor.id,
    )
    db.add(adj)
    db.flush()
    lines = _replace_lines(db, adj, data)
    record(
        db,
        actor=actor,
        action="stock_adjustment.created",
        entity_type="stock_adjustment",
        entity_id=adj.id,
        after=_head_audit(adj, lines),
    )
    return adj


def update_draft(
    db: Session, actor: User, adj: StockAdjustment, data: AdjustmentIn
) -> StockAdjustment:
    """Replace date, reason, notes and all lines of a draft; flushed."""
    adj = _lock(db, adj.id)
    if adj.status != "draft":
        db.rollback()
        raise AdjustmentError("Only a draft can be edited", 409)
    before = _head_audit(adj, _lines(db, adj.id))
    if data.adj_date is not None:
        adj.adj_date = data.adj_date
    adj.reason = data.reason
    adj.notes = data.notes
    lines = _replace_lines(db, adj, data)
    record(
        db,
        actor=actor,
        action="stock_adjustment.updated",
        entity_type="stock_adjustment",
        entity_id=adj.id,
        before=before,
        after=_head_audit(adj, lines),
    )
    db.flush()
    return adj


def delete_draft(db: Session, actor: User, adj_id: uuid.UUID) -> None:
    """Hard delete a draft (lines cascade); flushed, not committed."""
    adj = _lock(db, adj_id)
    if adj.status != "draft":
        db.rollback()
        raise AdjustmentError("Only a draft can be deleted", 409)
    record(
        db,
        actor=actor,
        action="stock_adjustment.deleted",
        entity_type="stock_adjustment",
        entity_id=adj.id,
        before=_head_audit(adj, _lines(db, adj.id)),
    )
    db.delete(adj)
    db.flush()


# --- Confirm / cancel ---------------------------------------------------------------


def _lock_balances(
    db: Session, product_ids: set[uuid.UUID], warehouse: Warehouse
) -> dict[uuid.UUID, StockBalance]:
    """Lock the stock balance rows in a fixed order, so concurrent documents
    sharing products cannot deadlock each other or oversell."""
    if not product_ids:
        return {}
    rows = db.scalars(
        select(StockBalance)
        .where(
            StockBalance.product_id.in_(product_ids),
            StockBalance.warehouse_id == warehouse.id,
        )
        .order_by(StockBalance.product_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {b.product_id: b for b in rows}


def _free(bal: StockBalance | None) -> Decimal:
    """On hand that is neither damaged nor reserved for sales orders."""
    if bal is None:
        return Decimal(0)
    return max(bal.on_hand - bal.damaged - bal.reserved, Decimal(0))


def _short_message(product: Product, bal: StockBalance | None, qty: Decimal) -> str:
    on_hand = bal.on_hand if bal else Decimal(0)
    if on_hand < qty:
        return (
            f"Only {fmt_qty(on_hand)} of {product.name} on hand; "
            f"cannot take out {fmt_qty(qty)}"
        )
    held = []
    if bal and bal.reserved > 0:
        held.append(f"{fmt_qty(bal.reserved)} reserved for sales orders")
    if bal and bal.damaged > 0:
        held.append(f"{fmt_qty(bal.damaged)} damaged")
    return (
        f"Only {fmt_qty(_free(bal))} of {product.name} is free to take out "
        f"({', '.join(held)}); cannot take out {fmt_qty(qty)}"
    )


def _serial_picks(
    lines: list[StockAdjustmentLine],
    products: dict[uuid.UUID, Product],
    serials: dict[uuid.UUID, list[uuid.UUID]],
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Validate the shape of the serial picks: exactly qty ids, distinct, for
    every out line of a serial-tracked product and no other line."""
    by_id = {ln.id: ln for ln in lines}
    for lid in serials:
        ln = by_id.get(lid)
        if ln is None or ln.direction != "out":
            raise AdjustmentError(
                "Serials can only be picked for an out line of this adjustment",
                422,
                ["body", "serials", str(lid)],
            )
        if products[ln.product_id].tracking_type != "serialized":
            raise AdjustmentError(
                f"{products[ln.product_id].name} is not tracked by serial number",
                422,
                ["body", "serials", str(lid)],
            )
    seen: set[uuid.UUID] = set()
    for ln in lines:
        p = products[ln.product_id]
        if ln.direction != "out" or p.tracking_type != "serialized":
            continue
        picked = serials.get(ln.id, [])
        loc = ["body", "serials", str(ln.id)]
        if len(picked) != int(ln.qty):
            raise AdjustmentError(
                f"Pick exactly {int(ln.qty)} serials for {p.name} "
                f"(line {ln.position}); {len(picked)} given",
                422,
                loc,
            )
        if len(set(picked)) != len(picked) or seen & set(picked):
            raise AdjustmentError("A serial is picked twice", 422, loc)
        seen |= set(picked)
    return serials


def _take_serials(
    db: Session,
    actor: User,
    adj: StockAdjustment,
    ln: StockAdjustmentLine,
    product: Product,
    picked: list[uuid.UUID],
) -> None:
    units = {
        u.id: u
        for u in db.scalars(
            select(SerialUnit)
            .where(SerialUnit.id.in_(picked))
            .order_by(SerialUnit.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    loc = ["body", "serials", str(ln.id)]
    new_status = "defective" if adj.reason == "damaged" else "written_off"
    for uid in picked:
        u = units.get(uid)
        if u is None:
            raise AdjustmentError("Serial not found", 422, loc)
        if u.product_id != product.id:
            raise AdjustmentError(
                f"Serial {u.serial} is not a {product.name}", 422, loc
            )
        if u.status != "in_stock":
            raise AdjustmentError(f"Serial {u.serial} is not in stock", 422, loc)
    blocked = _invoice_block(db, list(units.values()))
    if blocked:
        raise AdjustmentError(blocked, 409)
    for uid in picked:
        u = units[uid]
        u.status = new_status
        u.removed_by_adjustment_line_id = ln.id
        record(
            db,
            actor=actor,
            action="serial_unit.updated",
            entity_type="serial_unit",
            entity_id=u.id,
            before={"status": "in_stock"},
            after={"status": new_status, "stock_adjustment_id": str(adj.id)},
        )
    db.flush()


def confirm_adjustment(
    db: Session,
    actor: User,
    adj_id: uuid.UUID,
    serials: dict[uuid.UUID, list[uuid.UUID]] | None = None,
) -> StockAdjustment:
    """Number the adjustment and move every line's stock as `manual_adjustment`
    movements, one transaction (committed here). Raises AdjustmentError (404,
    409 not a draft or stock short, 422 invalid lines or serial picks); on any
    failure nothing is written."""
    adj = _lock(db, adj_id)
    try:
        if adj.status != "draft":
            raise AdjustmentError(f"Stock adjustment is already {adj.status}", 409)
        lines = _lines(db, adj.id)
        if not lines:
            raise AdjustmentError("Add at least one line before confirming", 422)
        _check_date(adj.adj_date, ["adj_date"])
        _check_lines(db, [(ln.product_id, ln.qty) for ln in lines], ["lines"])
        products = {
            p.id: p
            for p in db.scalars(
                select(Product).where(Product.id.in_({ln.product_id for ln in lines}))
            )
        }
        picks = _serial_picks(lines, products, serials or {})
        adj.number = next_number(db, "stock_adjustment", adj.adj_date)
        wh = main_warehouse(db)
        balances = _lock_balances(db, set(products), wh)
        # Products in id order, the order the balances were locked in above.
        for ln in sorted(lines, key=lambda x: (str(x.product_id), x.position)):
            product = products[ln.product_id]
            if ln.direction == "in":
                assert ln.unit_cost is not None
                cost = ln.unit_cost
                receive_stock(
                    db,
                    actor=actor,
                    product=product,
                    warehouse=wh,
                    qty=ln.qty,
                    unit_cost=cost,
                    vendor_id=None,
                    purchase_invoice_id=None,
                    movement_type="manual_adjustment",
                    stock_adjustment_id=adj.id,
                )
            else:
                bal = balances.get(ln.product_id)
                if bal is None or ln.qty > _free(bal):
                    raise AdjustmentError(_short_message(product, bal, ln.qty), 409)
                cost = bal.avg_cost
                remove_stock(
                    db,
                    actor=actor,
                    product=product,
                    warehouse=wh,
                    qty=ln.qty,
                    unit_cost=cost,
                    vendor_id=None,
                    purchase_invoice_id=None,
                    movement_type="manual_adjustment",
                    stock_adjustment_id=adj.id,
                )
                ln.unit_cost = cost.quantize(_COST)
                if ln.id in picks:
                    _take_serials(db, actor, adj, ln, product, picks[ln.id])
            ln.value = (ln.qty * cost).quantize(_PAISE)
        adj.status = "confirmed"
        adj.confirmed_by = actor.id
        adj.confirmed_at = datetime.now(UTC)
        record(
            db,
            actor=actor,
            action="stock_adjustment.confirmed",
            entity_type="stock_adjustment",
            entity_id=adj.id,
            before={"status": "draft"},
            after={
                "status": "confirmed",
                "number": adj.number,
                **_head_audit(adj, lines),
            },
        )
        db.flush()
        post_stock_adjustment(db, adj, actor)  # journal counter locked last
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return adj


def cancel_adjustment(
    db: Session, actor: User, adj_id: uuid.UUID, reason: str | None
) -> StockAdjustment:
    """Put back what went out (at the cost it left at), take out what came in,
    and reverse the journal, one transaction (committed here). Raises
    AdjustmentError (404, 409 not confirmed) and CancelBlocked (stock for an
    in line is gone or reserved, or one of its serials has left the shelf)."""
    adj = _lock(db, adj_id)
    try:
        if adj.status != "confirmed":
            raise AdjustmentError("Only a confirmed adjustment can be cancelled", 409)
        lines = _lines(db, adj.id)
        movements = list(
            db.scalars(
                select(StockMovement)
                .where(StockMovement.stock_adjustment_id == adj.id)
                .order_by(StockMovement.created_at, StockMovement.id)
            )
        )
        products = {
            p.id: p
            for p in db.scalars(
                select(Product).where(Product.id.in_({m.product_id for m in movements}))
            )
        }
        wh = main_warehouse(db)
        # Balances first, then serial units (the order sales invoices use).
        _lock_balances(db, set(products), wh)
        in_line_ids = [ln.id for ln in lines if ln.direction == "in"]
        out_line_ids = [ln.id for ln in lines if ln.direction == "out"]
        serials_removed = _remove_in_serials(db, actor, in_line_ids)
        restored = _restore_out_serials(db, actor, out_line_ids, adj.reason)

        # Restore what went out first, so the checks on what came in see it.
        returned = []
        for mv in sorted(movements, key=lambda m: (m.qty > 0, str(m.product_id))):
            product = products[mv.product_id]
            warehouse = db.get(Warehouse, mv.warehouse_id)
            assert warehouse is not None
            if mv.qty < 0:
                receive_stock(
                    db,
                    actor=actor,
                    product=product,
                    warehouse=warehouse,
                    qty=-mv.qty,
                    unit_cost=mv.unit_cost,
                    vendor_id=None,
                    purchase_invoice_id=None,
                    movement_type="manual_adjustment",
                    stock_adjustment_id=adj.id,
                )
            else:
                bal = db.scalar(
                    select(StockBalance)
                    .where(
                        StockBalance.product_id == mv.product_id,
                        StockBalance.warehouse_id == mv.warehouse_id,
                    )
                    .execution_options(populate_existing=True)
                )
                if bal is None or mv.qty > _free(bal):
                    raise CancelBlocked(
                        f"Cannot cancel: only {fmt_qty(_free(bal))} of "
                        f"{product.name} is free to take back out; this "
                        f"adjustment added {fmt_qty(mv.qty)}"
                    )
                remove_stock(
                    db,
                    actor=actor,
                    product=product,
                    warehouse=warehouse,
                    qty=mv.qty,
                    unit_cost=mv.unit_cost,
                    vendor_id=None,
                    purchase_invoice_id=None,
                    movement_type="manual_adjustment",
                    stock_adjustment_id=adj.id,
                )
            returned.append(
                {
                    "product_id": str(product.id),
                    "qty": _money(-mv.qty),
                    "unit_cost": _money(mv.unit_cost),
                }
            )
        adj.status = "cancelled"
        adj.cancelled_by = actor.id
        adj.cancelled_at = datetime.now(UTC)
        adj.cancel_reason = (reason or "").strip() or None
        record(
            db,
            actor=actor,
            action="stock_adjustment.cancelled",
            entity_type="stock_adjustment",
            entity_id=adj.id,
            before={"status": "confirmed", "number": adj.number},
            after={
                "status": "cancelled",
                "reason": adj.cancel_reason,
                "reversed": returned,
                "serials_removed": serials_removed,
                "serials_restored": restored,
            },
        )
        db.flush()
        reverse_source(
            db,
            "stock_adjustment",
            adj.id,
            actor=actor,
            reason=adj.cancel_reason or "Cancelled",
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return adj


def _remove_in_serials(db: Session, actor: User, line_ids: list[uuid.UUID]) -> int:
    """Delete the serials entered against in lines; refuse when one is no
    longer in stock. Flushed, not committed."""
    if not line_ids:
        return 0
    units = db.scalars(
        select(SerialUnit)
        .where(SerialUnit.stock_adjustment_line_id.in_(line_ids))
        .order_by(SerialUnit.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    for u in units:
        if u.status != "in_stock" or u.customer_id is not None:
            raise CancelBlocked(
                f"Cannot cancel: serial {u.serial} is no longer in stock "
                f"({u.status.replace('_', ' ')})"
            )
    blocked = _invoice_block(db, units)
    if blocked:
        raise CancelBlocked(blocked)
    for u in units:
        _delete(db, actor, u, CANCEL_SERIALS_REASON)
    db.flush()
    return len(units)


def _restore_out_serials(
    db: Session, actor: User, line_ids: list[uuid.UUID], reason: str
) -> int:
    """Units an out line took off the shelf go back to in stock; refused when
    one no longer has the status the adjustment gave it."""
    if not line_ids:
        return 0
    units = db.scalars(
        select(SerialUnit)
        .where(SerialUnit.removed_by_adjustment_line_id.in_(line_ids))
        .order_by(SerialUnit.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    expected = "defective" if reason == "damaged" else "written_off"
    for u in units:
        if u.status != expected:
            raise CancelBlocked(
                f"Cannot cancel: serial {u.serial} is now {u.status.replace('_', ' ')}"
            )
    for u in units:
        before = u.status
        u.status = "in_stock"
        u.removed_by_adjustment_line_id = None
        record(
            db,
            actor=actor,
            action="serial_unit.updated",
            entity_type="serial_unit",
            entity_id=u.id,
            before={"status": before},
            after={"status": "in_stock"},
        )
    db.flush()
    return len(units)


# --- Serials on in lines ------------------------------------------------------------


def add_serials(
    db: Session,
    actor: User,
    adj_id: uuid.UUID,
    line_id: uuid.UUID,
    units: list[UnitIn],
) -> list[SerialUnit]:
    """Add serial units to a confirmed in line; flushed, not committed. Raises
    AdjustmentError 404 for an unknown line and SerialError for the rest."""
    line = db.get(StockAdjustmentLine, line_id)
    if line is None or line.adjustment_id != adj_id:
        raise AdjustmentError("Line not found", 404)
    return create_units(
        db, actor, SerialSource(stock_adjustment_line_id=line_id), units
    )


# --- Output -------------------------------------------------------------------------


def adjustment_warnings(db: Session, adj: StockAdjustment) -> list[Warning]:
    """Draft only: an out line larger than the free stock right now."""
    if adj.status != "draft":
        return []
    lines = [ln for ln in _lines(db, adj.id) if ln.direction == "out"]
    if not lines:
        return []
    pids = {ln.product_id for ln in lines}
    free = {
        b.product_id: _free(b)
        for b in db.scalars(
            select(StockBalance)
            .where(StockBalance.product_id.in_(pids))
            .execution_options(populate_existing=True)
        )
    }
    names = dict(
        db.execute(select(Product.id, Product.name).where(Product.id.in_(pids))).all()
    )
    taken: dict[uuid.UUID, Decimal] = {}
    out = []
    for ln in lines:
        have = free.get(ln.product_id, Decimal(0))
        taken[ln.product_id] = taken.get(ln.product_id, Decimal(0)) + ln.qty
        if taken[ln.product_id] > have:
            out.append(
                Warning(
                    code="insufficient_stock",
                    line_no=ln.position,
                    message=(
                        f"Only {fmt_qty(have)} of {names[ln.product_id]} is free "
                        f"to take out; this takes {fmt_qty(taken[ln.product_id])}"
                    ),
                )
            )
    return out


def _line_value(ln: StockAdjustmentLine) -> Decimal:
    """Stored value once confirmed; a draft in line's qty x cost; else 0."""
    if ln.value is not None:
        return ln.value
    if ln.direction == "in" and ln.unit_cost is not None:
        return (ln.qty * ln.unit_cost).quantize(_PAISE)
    return Decimal(0)


def adjustment_out(db: Session, adj: StockAdjustment) -> AdjustmentOut:
    lines = _lines(db, adj.id)
    products = {
        p.id: p
        for p in db.scalars(
            select(Product).where(Product.id.in_({ln.product_id for ln in lines}))
        )
    }
    confirmed = adj.status != "draft"
    counts = line_serial_counts(db, [ln.id for ln in lines]) if confirmed else {}
    units: dict[uuid.UUID, list[SerialUnit]] = {}
    if confirmed and lines:
        for u in db.scalars(
            select(SerialUnit)
            .where(
                SerialUnit.stock_adjustment_line_id.in_([ln.id for ln in lines])
                | SerialUnit.removed_by_adjustment_line_id.in_([ln.id for ln in lines])
            )
            .order_by(SerialUnit.serial)
            .execution_options(populate_existing=True)
        ):
            units.setdefault(
                u.stock_adjustment_line_id or u.removed_by_adjustment_line_id,  # type: ignore[arg-type]
                [],
            ).append(u)
    out = []
    for ln in lines:
        p = products[ln.product_id]
        entered = pending = None
        if ln.direction == "in" and p.tracking_type == "serialized" and confirmed:
            entered = counts.get(ln.id, 0)
            pending = max(0, int(ln.qty) - entered)
        out.append(
            LineOut(
                id=ln.id,
                line_no=ln.position,
                product=ProductRef(id=p.id, name=p.name, tracking_type=p.tracking_type),
                direction=ln.direction,  # type: ignore[arg-type]
                qty=ln.qty,
                unit_cost=ln.unit_cost,
                value=ln.value,
                note=ln.note,
                serials=[
                    SerialRef(id=u.id, serial=u.serial, imei=u.imei, status=u.status)
                    for u in units.get(ln.id, [])
                ],
                serials_entered=entered,
                serials_pending=pending,
            )
        )
    return AdjustmentOut(
        id=adj.id,
        number=adj.number,
        status=adj.status,  # type: ignore[arg-type]
        adj_date=adj.adj_date,
        reason=adj.reason,  # type: ignore[arg-type]
        notes=adj.notes,
        value_in=sum(
            (_line_value(ln) for ln in lines if ln.direction == "in"), Decimal(0)
        ).quantize(_PAISE),
        value_out=sum(
            (_line_value(ln) for ln in lines if ln.direction == "out"), Decimal(0)
        ).quantize(_PAISE),
        line_count=len(lines),
        lines=out,
        warnings=adjustment_warnings(db, adj),
        created_at=adj.created_at,
        confirmed_at=adj.confirmed_at,
        cancelled_at=adj.cancelled_at,
        cancel_reason=adj.cancel_reason,
    )


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_adjustments(
    db: Session,
    *,
    status: str | None,
    reason: str | None,
    date_from: date | None,
    date_to: date | None,
    q: str | None,
    limit: int,
    offset: int,
) -> tuple[list[AdjustmentRow], int]:
    """`q` matches the number case-insensitively anywhere; `total` counts all."""
    A = StockAdjustment
    conds = []
    if status is not None:
        conds.append(A.status == status)
    if reason is not None:
        conds.append(A.reason == reason)
    if date_from is not None:
        conds.append(A.adj_date >= date_from)
    if date_to is not None:
        conds.append(A.adj_date <= date_to)
    term = (q or "").strip()
    if term:
        conds.append(A.number.ilike(f"%{_escape_like(term)}%", escape="\\"))
    total = db.scalar(select(func.count()).select_from(A).where(*conds))
    L = StockAdjustmentLine
    val = func.coalesce(L.value, func.round(func.coalesce(L.qty * L.unit_cost, 0), 2))
    drafted_out = (L.direction == "out") & L.value.is_(None)
    agg = (
        select(
            L.adjustment_id.label("aid"),
            func.count().label("n"),
            func.sum(val).filter(L.direction == "in").label("vin"),
            func.sum(val).filter((L.direction == "out") & ~drafted_out).label("vout"),
        )
        .group_by(L.adjustment_id)
        .subquery()
    )
    rows = db.execute(
        select(A, agg.c.n, agg.c.vin, agg.c.vout)
        .outerjoin(agg, agg.c.aid == A.id)
        .where(*conds)
        .order_by(A.adj_date.desc(), A.created_at.desc(), A.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return [
        AdjustmentRow(
            id=a.id,
            number=a.number,
            status=a.status,  # type: ignore[arg-type]
            adj_date=a.adj_date,
            reason=a.reason,  # type: ignore[arg-type]
            notes=a.notes,
            line_count=n or 0,
            value_in=(vin or Decimal(0)).quantize(_PAISE),
            value_out=(vout or Decimal(0)).quantize(_PAISE),
            created_at=a.created_at,
        )
        for a, n, vin, vout in rows
    ], total or 0
