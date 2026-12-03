import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.inventory.models import Product, StockBalance, StockMovement
from app.rbac.deps import require
from app.vendors.models import Vendor

router = APIRouter(prefix="/api/crm/stock", tags=["inventory"])


class StockRow(BaseModel):
    product_id: uuid.UUID
    name: str
    part_code: str | None
    on_hand: Decimal
    avg_cost: Decimal
    last_vendor_name: str | None


@router.get("", response_model=list[StockRow])
def list_stock(
    user: Annotated[User, Depends(require("inventory.view"))],
    db: Annotated[Session, Depends(get_db)],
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
    rows = db.execute(
        select(
            Product.id,
            Product.name,
            Product.part_code,
            totals.c.on_hand,
            totals.c.avg_cost,
            last_vendor,
        )
        .join(totals, totals.c.product_id == Product.id)
        .order_by(Product.name)
    ).all()
    return [
        StockRow(
            product_id=r[0],
            name=r[1],
            part_code=r[2],
            on_hand=r[3],
            avg_cost=Decimal(r[4]).quantize(Decimal("0.0001")),
            last_vendor_name=r[5],
        )
        for r in rows
    ]
