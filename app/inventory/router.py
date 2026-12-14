import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import Date, cast, func, select
from sqlalchemy.orm import Session

from app.auth.models import User
from app.credit_notes.models import CreditNote
from app.db import get_db
from app.debit_notes.models import DebitNote
from app.inventory.models import Product, StockBalance, StockMovement
from app.inventory.schemas import (
    HsnRef,
    OpenOrderRow,
    ProductCreate,
    ProductDetail,
    ProductMovementRow,
    ProductUpdate,
    Ref,
)
from app.inventory.service import (
    ProductError,
    create_product_from_form,
    delete_or_deactivate_product,
    product_in_use,
    update_product,
)
from app.invoices.models import SalesInvoice
from app.masters.hsn import current_rate
from app.masters.models import Brand, Category, HsnCode
from app.opening_stock.models import OpeningStockEntry
from app.purchases.models import PurchaseInvoice
from app.rbac.deps import require, require_any
from app.sales.models import OPEN_ORDER_STATUSES, SalesOrder, SalesOrderLine
from app.serials.models import SerialUnit
from app.serials.service import (
    product_serials_pending,
    serials_pending_by_product,
)
from app.stock_adjustments.models import StockAdjustment
from app.vendors.models import Vendor

MOVEMENTS_RANGE_CAP = 500  # rows shown when the history is date-filtered

router = APIRouter(prefix="/api/crm/stock", tags=["inventory"])


class StockRow(BaseModel):
    product_id: uuid.UUID
    name: str
    part_code: str | None
    on_hand: Decimal
    reserved: Decimal
    available: Decimal
    avg_cost: Decimal
    selling_price: Decimal | None
    last_vendor_name: str | None
    brand_name: str | None
    category_name: str | None
    status: str
    tracking_type: str
    serials_pending: int


@router.get("", response_model=list[StockRow])
def list_stock(
    user: Annotated[User, Depends(require("inventory.view"))],
    db: Annotated[Session, Depends(get_db)],
    include_inactive: bool = False,
) -> list[StockRow]:
    totals = (
        select(
            StockBalance.product_id,
            func.sum(StockBalance.on_hand).label("on_hand"),
            func.sum(StockBalance.reserved).label("reserved"),
            func.sum(StockBalance.damaged).label("damaged"),
            func.coalesce(
                func.sum(StockBalance.on_hand * StockBalance.avg_cost)
                / func.nullif(func.sum(StockBalance.on_hand), 0),
                0,
            ).label("avg_cost"),
        )
        .group_by(StockBalance.product_id)
        .subquery()
    )
    last_vendor = (
        select(Vendor.name)
        .join(StockMovement, StockMovement.vendor_id == Vendor.id)
        .where(StockMovement.product_id == Product.id)
        .order_by(StockMovement.created_at.desc(), StockMovement.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    q = (
        select(
            Product.id,
            Product.name,
            Product.part_code,
            func.coalesce(totals.c.on_hand, 0),
            func.coalesce(totals.c.avg_cost, 0),
            last_vendor,
            Product.status,
            Brand.name,
            Category.name,
            Product.tracking_type,
            Product.selling_price,
            func.coalesce(totals.c.reserved, 0),
            func.coalesce(totals.c.damaged, 0),
        )
        .outerjoin(totals, totals.c.product_id == Product.id)
        .outerjoin(Brand, Brand.id == Product.brand_id)
        .outerjoin(Category, Category.id == Product.category_id)
        .order_by(Product.name)
    )
    if not include_inactive:
        q = q.where(Product.status != "inactive")
    rows = db.execute(q).all()
    pending = serials_pending_by_product(db, [r[0] for r in rows])
    return [
        StockRow(
            product_id=r[0],
            name=r[1],
            part_code=r[2],
            on_hand=r[3],
            reserved=r[11],
            available=r[3] - r[11] - r[12],
            avg_cost=Decimal(r[4]).quantize(Decimal("0.0001")),
            last_vendor_name=r[5],
            status=r[6],
            brand_name=r[7],
            category_name=r[8],
            tracking_type=r[9],
            selling_price=r[10],
            serials_pending=pending[r[0]],
        )
        for r in rows
    ]


products_router = APIRouter(prefix="/api/crm/products", tags=["inventory"])


class ProductHit(BaseModel):
    id: uuid.UUID
    name: str
    part_code: str | None
    tracking_type: str
    status: str


def _like_escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@products_router.get("", response_model=list[ProductHit])
def search_products(
    user: Annotated[
        User,
        Depends(require_any("products.view", "inventory.view", "inventory.create")),
    ],
    db: Annotated[Session, Depends(get_db)],
    q: str | None = None,
    status: Literal["active", "inactive", "all"] = "active",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[ProductHit]:
    stmt = select(
        Product.id,
        Product.name,
        Product.part_code,
        Product.tracking_type,
        Product.status,
    )
    if status != "all":
        stmt = stmt.where(Product.status == status)
    term = (q or "").strip()
    if term:
        like = f"%{_like_escape(term)}%"
        stmt = stmt.where(
            Product.name.ilike(like, escape="\\")
            | Product.part_code.ilike(like, escape="\\")
        )
    rows = db.execute(stmt.order_by(Product.name, Product.id).limit(limit)).all()
    return [
        ProductHit(id=r[0], name=r[1], part_code=r[2], tracking_type=r[3], status=r[4])
        for r in rows
    ]


def _get(db: Session, product_id: uuid.UUID) -> Product:
    p = db.get(Product, product_id)
    if p is None:
        raise HTTPException(404, "Product not found")
    return p


def _ref(db: Session, model: type[Brand] | type[Category], row_id) -> Ref | None:
    row = db.get(model, row_id) if row_id is not None else None
    return Ref(id=row.id, name=row.name) if row is not None else None


def _hsn_ref(db: Session, hsn_code_id: uuid.UUID | None) -> HsnRef | None:
    row = db.get(HsnCode, hsn_code_id) if hsn_code_id is not None else None
    if row is None:
        return None
    return HsnRef(id=row.id, code=row.code, current_rate=current_rate(db, row.id))


def _detail(
    db: Session,
    p: Product,
    date_from: date | None = None,
    date_to: date | None = None,
) -> ProductDetail:
    on_hand, reserved, damaged, avg_cost = db.execute(
        select(
            func.coalesce(func.sum(StockBalance.on_hand), 0),
            func.coalesce(func.sum(StockBalance.reserved), 0),
            func.coalesce(func.sum(StockBalance.damaged), 0),
            func.coalesce(
                func.sum(StockBalance.on_hand * StockBalance.avg_cost)
                / func.nullif(func.sum(StockBalance.on_hand), 0),
                0,
            ),
        ).where(StockBalance.product_id == p.id)
    ).one()
    mv_q = (
        select(
            StockMovement,
            Vendor.name,
            PurchaseInvoice.number,
            OpeningStockEntry.number,
            SalesInvoice.number,
            StockAdjustment.number,
            CreditNote.number,
            DebitNote.number,
        )
        .outerjoin(Vendor, Vendor.id == StockMovement.vendor_id)
        .outerjoin(
            PurchaseInvoice, PurchaseInvoice.id == StockMovement.purchase_invoice_id
        )
        .outerjoin(
            OpeningStockEntry,
            OpeningStockEntry.id == StockMovement.opening_stock_entry_id,
        )
        .outerjoin(SalesInvoice, SalesInvoice.id == StockMovement.sales_invoice_id)
        .outerjoin(
            StockAdjustment, StockAdjustment.id == StockMovement.stock_adjustment_id
        )
        .outerjoin(CreditNote, CreditNote.id == StockMovement.credit_note_id)
        .outerjoin(DebitNote, DebitNote.id == StockMovement.debit_note_id)
        .where(StockMovement.product_id == p.id)
    )
    if date_from is not None or date_to is not None:
        day = cast(func.timezone("Asia/Kolkata", StockMovement.created_at), Date)
        if date_from is not None:
            mv_q = mv_q.where(day >= date_from)
        if date_to is not None:
            mv_q = mv_q.where(day <= date_to)
    cap = MOVEMENTS_RANGE_CAP if (date_from or date_to) else 20
    rows = db.execute(
        mv_q.order_by(StockMovement.created_at.desc(), StockMovement.id.desc()).limit(
            cap + 1
        )
    ).all()
    truncated = len(rows) > cap and cap == MOVEMENTS_RANGE_CAP
    rows = rows[:cap]
    return ProductDetail(
        id=p.id,
        name=p.name,
        part_code=p.part_code,
        brand=_ref(db, Brand, p.brand_id),
        category=_ref(db, Category, p.category_id),
        subcategory=_ref(db, Category, p.subcategory_id),
        hsn=_hsn_ref(db, p.hsn_code_id),
        unit=p.unit,
        gst_rate=p.gst_rate,
        status=p.status,
        tracking_type=p.tracking_type,
        warranty_months=p.warranty_months,
        selling_price=p.selling_price,
        serials_pending=product_serials_pending(db, p.id),
        serial_count=db.scalar(
            select(func.count())
            .select_from(SerialUnit)
            .where(SerialUnit.product_id == p.id)
        )
        or 0,
        on_hand=Decimal(on_hand),
        reserved=Decimal(reserved),
        available=Decimal(on_hand) - Decimal(reserved) - Decimal(damaged),
        avg_cost=Decimal(avg_cost).quantize(Decimal("0.0001")),
        can_delete=not product_in_use(db, p.id),
        movements=[
            ProductMovementRow(
                created_at=m.created_at,
                type=m.type,
                qty=m.qty,
                unit_cost=m.unit_cost,
                vendor_name=vendor_name,
                invoice_id=m.purchase_invoice_id,
                invoice_number=number,
                opening_stock_entry_id=m.opening_stock_entry_id,
                opening_stock_number=os_number,
                sales_invoice_id=m.sales_invoice_id,
                sales_invoice_number=si_number,
                stock_adjustment_id=m.stock_adjustment_id,
                stock_adjustment_number=sa_number,
                credit_note_id=m.credit_note_id,
                credit_note_number=cn_number,
                debit_note_id=m.debit_note_id,
                debit_note_number=dn_number,
            )
            for (
                m,
                vendor_name,
                number,
                os_number,
                si_number,
                sa_number,
                cn_number,
                dn_number,
            ) in rows
        ],
        movements_truncated=truncated,
        open_orders=_open_orders(db, p.id),
    )


def _open_orders(db: Session, product_id: uuid.UUID) -> list[OpenOrderRow]:
    """Open orders (confirmed / partly invoiced) with lines for the product,
    oldest first; `qty` is what's still to invoice (qty - invoiced)."""
    remaining = func.sum(SalesOrderLine.qty - SalesOrderLine.invoiced_qty)
    rows = db.execute(
        select(
            SalesOrder.id,
            SalesOrder.number,
            SalesOrder.customer_snapshot["name"].astext,
            remaining,
            func.sum(SalesOrderLine.reserved_qty),
        )
        .join(SalesOrderLine, SalesOrderLine.sales_order_id == SalesOrder.id)
        .where(
            SalesOrder.status.in_(OPEN_ORDER_STATUSES),
            SalesOrderLine.product_id == product_id,
        )
        .group_by(SalesOrder.id)
        .having(remaining > 0)
        .order_by(SalesOrder.order_date, SalesOrder.number)
    ).all()
    return [
        OpenOrderRow(
            id=r[0], number=r[1], customer_name=r[2] or "", qty=r[3], reserved_qty=r[4]
        )
        for r in rows
    ]


def _product_error(e: ProductError) -> HTTPException:
    if e.field is not None:
        detail = [{"type": "value_error", "loc": ["body", e.field], "msg": str(e)}]
        return HTTPException(e.status_code, detail)
    return HTTPException(e.status_code, str(e))


@products_router.post("", response_model=ProductDetail, status_code=201)
def post_product(
    body: ProductCreate,
    user: Annotated[User, Depends(require("products.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> ProductDetail:
    try:
        p = create_product_from_form(db, user, body)
        db.commit()
    except ProductError as e:
        db.rollback()
        raise _product_error(e) from e
    return _detail(db, p)


@products_router.get("/{product_id}", response_model=ProductDetail)
def get_product(
    product_id: uuid.UUID,
    user: Annotated[User, Depends(require_any("products.view", "inventory.view"))],
    db: Annotated[Session, Depends(get_db)],
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
) -> ProductDetail:
    """`from` / `to` (IST days, inclusive) limit the movement history, which
    then returns up to 500 rows instead of the latest 20."""
    return _detail(db, _get(db, product_id), date_from, date_to)


@products_router.patch("/{product_id}", response_model=ProductDetail)
def patch_product(
    product_id: uuid.UUID,
    body: ProductUpdate,
    user: Annotated[User, Depends(require("products.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> ProductDetail:
    p = _get(db, product_id)
    try:
        update_product(db, p, body, user)
        db.commit()
    except ProductError as e:
        db.rollback()
        raise _product_error(e) from e
    return _detail(db, p)


@products_router.delete("/{product_id}")
def delete_product(
    product_id: uuid.UUID,
    user: Annotated[User, Depends(require("products.delete"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, str]:
    p = _get(db, product_id)
    result = delete_or_deactivate_product(db, p, user)
    db.commit()
    return {"result": result}
