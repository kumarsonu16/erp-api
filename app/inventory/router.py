import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.inventory.models import Product, StockBalance, StockMovement
from app.inventory.schemas import ProductDetail, ProductMovementRow, ProductUpdate
from app.inventory.service import (
    ProductError,
    delete_or_deactivate_product,
    product_in_use,
    update_product,
)
from app.purchases.models import PurchaseInvoice
from app.rbac.deps import require, require_any
from app.vendors.models import Vendor

router = APIRouter(prefix="/api/crm/stock", tags=["inventory"])


class StockRow(BaseModel):
    product_id: uuid.UUID
    name: str
    part_code: str | None
    on_hand: Decimal
    avg_cost: Decimal
    last_vendor_name: str | None
    status: str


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
            totals.c.on_hand,
            totals.c.avg_cost,
            last_vendor,
            Product.status,
        )
        .join(totals, totals.c.product_id == Product.id)
        .order_by(Product.name)
    )
    if not include_inactive:
        q = q.where(Product.status != "inactive")
    rows = db.execute(q).all()
    return [
        StockRow(
            product_id=r[0],
            name=r[1],
            part_code=r[2],
            on_hand=r[3],
            avg_cost=Decimal(r[4]).quantize(Decimal("0.0001")),
            last_vendor_name=r[5],
            status=r[6],
        )
        for r in rows
    ]


products_router = APIRouter(prefix="/api/crm/products", tags=["inventory"])


def _get(db: Session, product_id: uuid.UUID) -> Product:
    p = db.get(Product, product_id)
    if p is None:
        raise HTTPException(404, "Product not found")
    return p


def _detail(db: Session, p: Product) -> ProductDetail:
    on_hand, avg_cost = db.execute(
        select(
            func.coalesce(func.sum(StockBalance.on_hand), 0),
            func.coalesce(
                func.sum(StockBalance.on_hand * StockBalance.avg_cost)
                / func.nullif(func.sum(StockBalance.on_hand), 0),
                0,
            ),
        ).where(StockBalance.product_id == p.id)
    ).one()
    rows = db.execute(
        select(StockMovement, Vendor.name, PurchaseInvoice.number)
        .outerjoin(Vendor, Vendor.id == StockMovement.vendor_id)
        .outerjoin(
            PurchaseInvoice, PurchaseInvoice.id == StockMovement.purchase_invoice_id
        )
        .where(StockMovement.product_id == p.id)
        .order_by(StockMovement.created_at.desc(), StockMovement.id.desc())
        .limit(20)
    ).all()
    return ProductDetail(
        id=p.id,
        name=p.name,
        part_code=p.part_code,
        hsn=p.hsn,
        unit=p.unit,
        gst_rate=p.gst_rate,
        status=p.status,
        on_hand=Decimal(on_hand),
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
            )
            for m, vendor_name, number in rows
        ],
    )


@products_router.get("/{product_id}", response_model=ProductDetail)
def get_product(
    product_id: uuid.UUID,
    user: Annotated[User, Depends(require_any("products.view", "inventory.view"))],
    db: Annotated[Session, Depends(get_db)],
) -> ProductDetail:
    return _detail(db, _get(db, product_id))


@products_router.patch("/{product_id}", response_model=ProductDetail)
def patch_product(
    product_id: uuid.UUID,
    body: ProductUpdate,
    request: Request,
    user: Annotated[User, Depends(require("products.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> ProductDetail:
    p = _get(db, product_id)
    try:
        update_product(db, p, body, user)
        db.commit()
    except ProductError as e:
        db.rollback()
        raise HTTPException(e.status_code, str(e)) from e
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
