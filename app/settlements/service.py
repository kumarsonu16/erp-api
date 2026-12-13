"""Settle for less: close the small remainder of a confirmed vendor bill or an
issued customer invoice that won't be paid, booked as a discount (vendor: Dr
2000 / Cr 4200; customer: Dr 5300 / Cr 1100). A settlement lowers the
document's due (`grand total - paid - settled`) and can be undone while the
document is active; cancelling the document undoes its settlements first.

Lock order: sales order row (invoices only) -> the bill / invoice row -> the
settlement row; the journal (counter) last. Payments and receipts lock the
document row first, so a settlement and a payment on the same document
serialise on it. Functions flush; routers commit."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounting.posting import post_settlement, reverse_source
from app.audit.service import record
from app.auth.models import User
from app.common.time import today_ist
from app.invoices.models import SalesInvoice
from app.payments import allocations as palloc
from app.purchases.models import PurchaseInvoice
from app.sales.models import SalesOrder
from app.sales.quotations import QuotationError
from app.settlements.models import DocumentSettlement
from app.vendor_payments import allocations as valloc

ZERO = Decimal("0.00")
DOC_TYPES = ("purchase_invoice", "sales_invoice")


class SettlementError(QuotationError):
    """Same shape as QuotationError (status code, optional body loc)."""


def active_settlements(
    db: Session, doc_type: str, doc_id: uuid.UUID
) -> list[DocumentSettlement]:
    return list(
        db.scalars(
            select(DocumentSettlement)
            .where(
                DocumentSettlement.doc_type == doc_type,
                DocumentSettlement.doc_id == doc_id,
                DocumentSettlement.status == "active",
            )
            .order_by(DocumentSettlement.created_at, DocumentSettlement.id)
        )
    )


def _lock_doc(db: Session, doc_type: str, doc_id: uuid.UUID) -> Any:
    """The bill / invoice FOR UPDATE (an invoice's order row first, as
    everywhere else). Raises 404 when missing."""
    if doc_type == "purchase_invoice":
        bill = db.get(
            PurchaseInvoice, doc_id, with_for_update=True, populate_existing=True
        )
        if bill is None:
            raise SettlementError("Purchase invoice not found", 404)
        return bill
    inv = db.get(SalesInvoice, doc_id)
    if inv is None:
        raise SettlementError("Invoice not found", 404)
    db.get(SalesOrder, inv.sales_order_id, with_for_update=True, populate_existing=True)
    inv = db.get(SalesInvoice, doc_id, with_for_update=True, populate_existing=True)
    assert inv is not None
    return inv


def _number(doc: Any) -> str:
    return doc.number or "?"


def settle(
    db: Session,
    actor: User,
    doc_type: str,
    doc_id: uuid.UUID,
    amount: Decimal,
    reason: str,
) -> DocumentSettlement:
    """Forgive `amount` (> 0, at most the due) of a confirmed bill / issued
    invoice. The due is read under the document's row lock."""
    if doc_type not in DOC_TYPES:
        raise ValueError(f"unknown doc_type {doc_type!r}")
    reason = (reason or "").strip()
    if not reason:
        raise SettlementError("Give a reason", 422, ["body", "reason"])
    amount = Decimal(amount).quantize(ZERO)
    if amount <= 0:
        raise SettlementError("Amount must be above zero", 422, ["body", "amount"])
    doc = _lock_doc(db, doc_type, doc_id)
    if doc_type == "purchase_invoice":
        if doc.status != "confirmed":
            raise SettlementError("Only a confirmed bill can be settled", 409)
        due = valloc.bill_due(db, doc)
        party = ("vendor", doc.vendor_id)
    else:
        if doc.status != "issued":
            raise SettlementError("Only an issued invoice can be settled", 409)
        due = palloc.invoice_due(db, doc)
        party = ("customer", doc.customer_id)
    if due <= 0:
        raise SettlementError("Nothing is due on it", 422)
    if amount > due:
        raise SettlementError(f"More than the due of ₹{due}", 422, ["body", "amount"])
    row = DocumentSettlement(
        doc_type=doc_type,
        doc_id=doc_id,
        amount=amount,
        reason=reason,
        status="active",
        created_by=actor.id,
    )
    db.add(row)
    db.flush()
    record(
        db,
        actor=actor,
        action="settlement.created",
        entity_type=doc_type,
        entity_id=doc_id,
        after={
            "settlement_id": str(row.id),
            "number": doc.number,
            "amount": str(amount),
            "reason": reason,
            "due_before": str(due),
        },
    )
    post_settlement(
        db,
        row,
        party_type=party[0],
        party_id=party[1],
        number=_number(doc),
        actor=actor,
    )  # journal counter: the last lock
    return row


def _reverse(
    db: Session, actor: User | None, row: DocumentSettlement, reason: str
) -> None:
    row.status = "reversed"
    row.reversed_at = datetime.now(UTC)
    row.reversed_by = actor.id if actor else None
    db.flush()
    record(
        db,
        actor=actor,
        action="settlement.undone",
        entity_type=row.doc_type,
        entity_id=row.doc_id,
        before={"settlement_id": str(row.id), "amount": str(row.amount)},
        after={"status": "reversed", "reason": reason},
    )
    reverse_source(
        db, "settlement", row.id, actor=actor, reason=reason, entry_date=today_ist()
    )


def undo_settlement(
    db: Session, actor: User, settlement_id: uuid.UUID, reason: str | None
) -> DocumentSettlement:
    """Reverse an active settlement while its bill / invoice is still active:
    the entry is reversed and the due returns. 404 / 409 otherwise."""
    row = db.get(DocumentSettlement, settlement_id)
    if row is None:
        raise SettlementError("Settlement not found", 404)
    doc = _lock_doc(db, row.doc_type, row.doc_id)
    row = db.get(
        DocumentSettlement, settlement_id, with_for_update=True, populate_existing=True
    )
    assert row is not None
    if row.status != "active":
        raise SettlementError("Settlement is already undone", 409)
    live = "confirmed" if row.doc_type == "purchase_invoice" else "issued"
    if doc.status != live:
        raise SettlementError("The document is no longer active", 409)
    _reverse(db, actor, row, (reason or "").strip() or "Settlement undone")
    return row


def undo_all_for(
    db: Session,
    actor: User | None,
    doc_type: str,
    doc_id: uuid.UUID,
    reason: str,
) -> int:
    """Undo every active settlement of a document being cancelled (the caller
    holds its row lock). Call after the money hooks, just before the
    document's own journal is reversed: the journal counter is the last
    lock. Returns how many were undone."""
    rows = list(
        db.scalars(
            select(DocumentSettlement)
            .where(
                DocumentSettlement.doc_type == doc_type,
                DocumentSettlement.doc_id == doc_id,
                DocumentSettlement.status == "active",
            )
            .order_by(DocumentSettlement.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    for row in rows:
        _reverse(db, actor, row, f"Document cancelled: {reason}")
    return len(rows)
