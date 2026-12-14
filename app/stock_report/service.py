"""Stock in/out report: per product opening, in, out and closing quantities
for a period, with the in/out split by kind of movement.

Movements have no business-date column, so a movement falls in the period of
the IST date of its created_at (documents confirmed late bucket by when they
were confirmed)."""

import csv
import io
import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import Date, case, cast, func, or_, select
from sqlalchemy.orm import Session

from app.inventory.models import Product, StockBalance, StockMovement
from app.stock_report.schemas import (
    KINDS,
    KindQty,
    ReportRow,
    ReportTotals,
    StockReport,
)

ZERO = Decimal(0)
Q3 = Decimal("0.001")
Q2 = Decimal("0.01")


def _kind_expr():
    t, m = StockMovement.type, StockMovement
    return case(
        (t == "opening_stock", "opening"),
        (t == "manual_adjustment", "adjustment"),
        (t.in_(("sales_dispatch", "sales_cancel")), "sale"),
        (t == "sales_return", "sale_return"),
        (t == "purchase_receipt", "purchase"),
        (
            (t == "purchase_return") & m.purchase_invoice_id.is_not(None),
            "purchase",
        ),
        (t == "purchase_return", "purchase_return"),
        (t.in_(("warehouse_transfer", "pc_assembly", "pc_disassembly")), "adjustment"),
    )


def build_report(
    db: Session,
    *,
    date_from: date | None,
    date_to: date | None,
    q: str | None,
    category_id: uuid.UUID | None,
    limit: int | None,
    offset: int,
) -> StockReport:
    day = cast(func.timezone("Asia/Kolkata", StockMovement.created_at), Date)
    kind = _kind_expr()
    qty = StockMovement.qty
    cols = [StockMovement.product_id]
    if date_from is not None:
        cols.append(func.coalesce(func.sum(case((day < date_from, qty), else_=0)), 0))
    else:
        cols.append(func.cast(0, qty.type))
    in_period = True if date_from is None else day >= date_from
    # kind columns: sum of positive / negative qty inside the period
    kind_cols = []
    for k in KINDS:
        for sign in (1, -1):
            cond = (kind == k) & (qty > 0 if sign == 1 else qty < 0)
            if date_from is not None:
                cond = cond & in_period
            kind_cols.append(
                func.coalesce(func.sum(case((cond, sign * qty), else_=0)), 0)
            )
    stmt = select(StockMovement.product_id, *cols[1:], *kind_cols).group_by(
        StockMovement.product_id
    )
    if date_to is not None:
        stmt = stmt.where(day <= date_to)
    sums = {r[0]: r[1:] for r in db.execute(stmt).all()}

    pq = select(Product).where(Product.id.in_(list(sums)))
    if q:
        term = q.strip()
        pq = pq.where(
            or_(
                Product.name.icontains(term, autoescape=True),
                Product.part_code.icontains(term, autoescape=True),
            )
        )
    if category_id is not None:
        pq = pq.where(Product.category_id == category_id)
    products = db.scalars(pq.order_by(Product.name, Product.id)).all()

    ids = [p.id for p in products]
    avg = {
        pid: (Decimal(v) if v is not None else ZERO)
        for pid, v in db.execute(
            select(
                StockBalance.product_id,
                func.sum(StockBalance.on_hand * StockBalance.avg_cost)
                / func.nullif(func.sum(StockBalance.on_hand), 0),
            )
            .where(StockBalance.product_id.in_(ids))
            .group_by(StockBalance.product_id)
        ).all()
    }

    rows: list[ReportRow] = []
    for p in products:
        before, *rest = sums[p.id]
        before = Decimal(before) if date_from is not None else ZERO
        ins = {k: Decimal(rest[2 * i]) for i, k in enumerate(KINDS)}
        outs = {k: Decimal(rest[2 * i + 1]) for i, k in enumerate(KINDS)}
        in_q, out_q = sum(ins.values(), ZERO), sum(outs.values(), ZERO)
        closing = before + in_q - out_q
        rows.append(
            ReportRow(
                product_id=p.id,
                name=p.name,
                part_code=p.part_code,
                opening_qty=before,
                in_qty=in_q,
                out_qty=out_q,
                closing_qty=closing,
                closing_value=(closing * avg.get(p.id, ZERO)).quantize(Q2),
                in_by_kind=KindQty(**ins),
                out_by_kind=KindQty(**outs),
            )
        )

    def tot(f):
        return sum((f(r) for r in rows), ZERO)

    def kind_tot(side: str, k: str) -> Decimal:
        return sum((getattr(getattr(r, side), k) for r in rows), ZERO)

    totals = ReportTotals(
        opening_qty=tot(lambda r: r.opening_qty),
        in_qty=tot(lambda r: r.in_qty),
        out_qty=tot(lambda r: r.out_qty),
        closing_qty=tot(lambda r: r.closing_qty),
        closing_value=tot(lambda r: r.closing_value),
        in_by_kind=KindQty(**{k: kind_tot("in_by_kind", k) for k in KINDS}),
        out_by_kind=KindQty(**{k: kind_tot("out_by_kind", k) for k in KINDS}),
    )
    page = rows[offset:] if limit is None else rows[offset : offset + limit]
    return StockReport(items=page, totals=totals, total=len(rows))


CSV_HEAD = [
    "Product",
    "Part code",
    "Opening",
    "In",
    "Out",
    "Closing",
    "Closing value",
]


def _safe(v: str) -> str:
    """Stop spreadsheets reading a text cell as a formula (CSV injection)."""
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def report_csv(rep: StockReport) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    head = CSV_HEAD + [f"In: {k}" for k in KINDS] + [f"Out: {k}" for k in KINDS]
    w.writerow(head)
    for r in rep.items:
        w.writerow(
            [
                _safe(r.name),
                _safe(r.part_code or ""),
                r.opening_qty,
                r.in_qty,
                r.out_qty,
            ]
            + [r.closing_qty, r.closing_value]
            + [getattr(r.in_by_kind, k) for k in KINDS]
            + [getattr(r.out_by_kind, k) for k in KINDS]
        )
    return buf.getvalue()
