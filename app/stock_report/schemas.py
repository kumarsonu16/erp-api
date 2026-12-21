import uuid
from decimal import Decimal

from pydantic import BaseModel

KINDS = (
    "purchase",
    "opening",
    "sale",
    "sale_return",
    "purchase_return",
    "adjustment",
)


class KindQty(BaseModel):
    purchase: Decimal = Decimal(0)
    opening: Decimal = Decimal(0)
    sale: Decimal = Decimal(0)
    sale_return: Decimal = Decimal(0)
    purchase_return: Decimal = Decimal(0)
    adjustment: Decimal = Decimal(0)


class ReportRow(BaseModel):
    product_id: uuid.UUID
    name: str
    part_code: str | None
    opening_qty: Decimal
    in_qty: Decimal
    out_qty: Decimal
    closing_qty: Decimal
    closing_value: Decimal
    in_by_kind: KindQty
    out_by_kind: KindQty


class ReportTotals(BaseModel):
    opening_qty: Decimal
    in_qty: Decimal
    out_qty: Decimal
    closing_qty: Decimal
    closing_value: Decimal
    in_by_kind: KindQty
    out_by_kind: KindQty


class StockReport(BaseModel):
    items: list[ReportRow]
    totals: ReportTotals
    total: int
