"""Automatic money moves when a bill is confirmed or cancelled. Called inside
the purchase transaction, after the bill row is locked, so each hook's single
`lock_for` call continues the lock order (bill row -> payments by id ->
allocation rows) and the journals post last. They need no vendor_payments
permission; every move is audited by `allocations.move`. A rolled-back caller
moves nothing."""

from sqlalchemy.orm import Session

from app.auth.models import User
from app.purchases.models import PurchaseInvoice
from app.vendor_payments import allocations as alloc
from app.vendor_payments.models import VendorPaymentAllocation


def lock_bill_advance(
    db: Session, bill: PurchaseInvoice
) -> list[VendorPaymentAllocation]:
    """Lock the vendor's payments and advance rows (oldest payment first). Call
    it BEFORE the purchase journal is posted: payment-side code locks payment
    rows and then takes the journal counter, so this transaction must reach
    the payment rows before it holds the counter."""
    return alloc.lock_for(db, advance_of=bill.vendor_id).advance


def on_bill_confirmed(
    db: Session,
    actor: User | None,
    bill: PurchaseInvoice,
    rows: list[VendorPaymentAllocation],
) -> None:
    """The vendor's advance `rows` (from `lock_bill_advance`) pay the new bill,
    oldest payment first, up to its due (`auto_confirm`). The moves are dated
    the bill's invoice date (so a previous-FY bill uses that FY's journal
    series); call this after the purchase journal is posted, so the payable
    they reduce exists."""
    if not rows:
        return
    alloc.spill(
        db,
        actor,
        rows,
        alloc.bill_due(db, bill),
        "bill",
        bill_id=bill.id,
        source="auto_confirm",
        entry_date=bill.invoice_date,
    )


def on_bill_cancelled(db: Session, actor: User | None, bill: PurchaseInvoice) -> None:
    """Money on the bill goes back to the vendor's advance (`bill_cancel`).
    Call it before the purchase entry is reversed."""
    rows = alloc.lock_for(db, bill_ids=(bill.id,)).on_bill(bill.id)
    if rows:
        alloc.spill(db, actor, rows, None, "advance", source="bill_cancel")
