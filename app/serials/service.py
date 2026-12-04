import uuid
from collections.abc import Iterable
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.inventory.models import Product, StockBalance
from app.serials.models import SerialUnit

# A unit still on the shelf; sold/returned units no longer count against stock.
HELD = ("in_stock", "defective")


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
            .where(SerialUnit.product_id.in_(ids), SerialUnit.status.in_(HELD))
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
