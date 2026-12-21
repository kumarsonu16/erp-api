"""Shared helpers for sales order / reservation tests."""

from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.company.service import get_profile
from app.inventory.models import StockBalance
from app.inventory.service import main_warehouse, receive_stock
from app.sales.models import (
    OPEN_ORDER_STATUSES,
    SalesOrder,
    SalesOrderLine,
    StockReservation,
)
from tests.test_rbac import _hdr, _make

D = Decimal
SO = "/api/crm/sales-orders"


def assert_reservation_invariant(db: Session) -> None:
    """Per product: Σ reserved_qty of confirmed order lines == MAIN balance
    reserved == Σ reservation log deltas, and reserved never exceeds on_hand."""
    db.expire_all()
    wh = main_warehouse(db)
    by_lines = dict(
        db.execute(
            select(SalesOrderLine.product_id, func.sum(SalesOrderLine.reserved_qty))
            .join(SalesOrder, SalesOrder.id == SalesOrderLine.sales_order_id)
            .where(SalesOrder.status.in_(OPEN_ORDER_STATUSES))
            .group_by(SalesOrderLine.product_id)
        ).all()
    )
    by_log = dict(
        db.execute(
            select(
                StockReservation.product_id, func.sum(StockReservation.qty_delta)
            ).group_by(StockReservation.product_id)
        ).all()
    )
    balances = {
        b.product_id: b
        for b in db.scalars(
            select(StockBalance).where(StockBalance.warehouse_id == wh.id)
        )
    }
    # Lines on draft/cancelled orders hold nothing.
    stray = db.scalar(
        select(func.count())
        .select_from(SalesOrderLine)
        .join(SalesOrder, SalesOrder.id == SalesOrderLine.sales_order_id)
        .where(
            SalesOrder.status.not_in(OPEN_ORDER_STATUSES),
            SalesOrderLine.reserved_qty != 0,
        )
    )
    assert stray == 0
    for pid in set(by_lines) | set(by_log) | set(balances):
        bal = balances.get(pid)
        reserved = bal.reserved if bal else D(0)
        assert D(by_lines.get(pid) or 0) == reserved, pid
        assert D(by_log.get(pid) or 0) == reserved, pid
        if bal is not None:
            assert bal.reserved <= bal.on_hand - bal.damaged, pid


def stock_in(db: Session, product, qty, cost="500") -> None:
    receive_stock(
        db,
        actor=None,
        product=product,
        warehouse=main_warehouse(db),
        qty=D(qty),
        unit_cost=D(cost),
        vendor_id=None,
        purchase_invoice_id=None,
    )
    db.commit()


def balance(db: Session, product_id) -> StockBalance | None:
    return db.scalar(
        select(StockBalance)
        .where(
            StockBalance.product_id == product_id,
            StockBalance.warehouse_id == main_warehouse(db).id,
        )
        .execution_options(populate_existing=True)
    )


def make_ctx(client, db: Session) -> SimpleNamespace:
    """Admin user + a ready company profile (state 27); needs RBAC seeded."""
    _make(db, "soadm@x.com", ["Admin"])
    prof = get_profile(db)
    prof.legal_name = "Acme Pvt Ltd"
    prof.state_code = "27"
    db.commit()
    return SimpleNamespace(hdr=_hdr(client, "soadm@x.com"), prof=prof)


def add_bank(
    db: Session,
    *,
    bank_name: str = "HDFC Bank",
    account_number: str = "50100012345678",
    ifsc: str = "HDFC0001234",
    account_name: str = "Acme Traders",
    branch: str | None = "Pune Main",
    account_type: str = "current",
    upis: tuple[str, ...] = ("acme@hdfc",),
    is_default: bool = True,
):
    """A company bank account straight in the DB (default unless told)."""
    from app.company.models import CompanyBankAccount, CompanyBankUpi

    if is_default:
        for a in db.scalars(
            select(CompanyBankAccount).where(CompanyBankAccount.is_default)
        ):
            a.is_default = False
        db.flush()
    acc = CompanyBankAccount(
        bank_name=bank_name,
        account_number=account_number,
        ifsc=ifsc,
        account_name=account_name,
        branch=branch,
        account_type=account_type,
        is_default=is_default,
        is_active=True,
        upis=[
            CompanyBankUpi(upi_id=u, is_primary=i == 0, position=i)
            for i, u in enumerate(upis)
        ],
    )
    db.add(acc)
    db.commit()
    return acc
