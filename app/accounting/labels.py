import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounting.models import JournalEntry
from app.credit_notes.models import CreditNote
from app.customers.models import Customer
from app.debit_notes.models import DebitNote
from app.gst.models import GstPayment
from app.invoices.models import SalesInvoice
from app.opening_stock.models import OpeningStockEntry
from app.openings.models import PartyOpeningBalance
from app.payments.models import CustomerPayment, PaymentAllocationMove
from app.payments.service import customer_name_sql
from app.purchases.models import PurchaseInvoice
from app.settlements.models import DocumentSettlement
from app.stock_adjustments.models import StockAdjustment
from app.vendor_payments.models import VendorPayment, VendorPaymentMove
from app.vendors.models import Vendor

_LABEL_MODELS = {
    "purchase_invoice": PurchaseInvoice,
    "opening_stock": OpeningStockEntry,
    "sales_invoice": SalesInvoice,
    "sales_invoice_cost": SalesInvoice,
    "customer_payment": CustomerPayment,
    "customer_refund": CustomerPayment,
    "vendor_payment": VendorPayment,
    "stock_adjustment": StockAdjustment,
    "credit_note": CreditNote,
    "debit_note": DebitNote,
    "gst_payment": GstPayment,
}


def source_labels(
    db: Session, entries: list[JournalEntry]
) -> dict[tuple[str, uuid.UUID], str]:
    """(source_type, source_id) -> document number; one query per source kind."""
    ids: dict[str, set[uuid.UUID]] = {}
    for e in entries:
        if e.source_type and e.source_id:
            ids.setdefault(e.source_type, set()).add(e.source_id)
    out: dict[tuple[str, uuid.UUID], str] = {}
    for st, sids in ids.items():
        if st == "payment_move":
            rows = db.execute(
                select(PaymentAllocationMove.id, CustomerPayment.number)
                .join(
                    CustomerPayment,
                    CustomerPayment.id == PaymentAllocationMove.payment_id,
                )
                .where(PaymentAllocationMove.id.in_(sids))
            )
        elif st == "vendor_payment_move":
            rows = db.execute(
                select(VendorPaymentMove.id, VendorPayment.number)
                .join(VendorPayment, VendorPayment.id == VendorPaymentMove.payment_id)
                .where(VendorPaymentMove.id.in_(sids))
            )
        elif st == "party_opening":
            rows = _opening_labels(db, sids)
        elif st == "settlement":
            rows = _settlement_labels(db, sids)
        elif st in _LABEL_MODELS:
            m = _LABEL_MODELS[st]
            rows = db.execute(select(m.id, m.number).where(m.id.in_(sids)))
        else:
            continue
        for sid, number in rows:
            if number:
                out[(st, sid)] = number
    return out


def _opening_labels(db: Session, sids: set[uuid.UUID]) -> list[tuple[uuid.UUID, str]]:
    out = []
    for ptype, model, name in (
        ("vendor", Vendor, Vendor.name),
        ("customer", Customer, customer_name_sql()),
    ):
        rows = db.execute(
            select(PartyOpeningBalance.id, name)
            .join(model, model.id == PartyOpeningBalance.party_id)
            .where(
                PartyOpeningBalance.id.in_(sids),
                PartyOpeningBalance.party_type == ptype,
            )
        )
        out += [(i, f"Opening balance {n}") for i, n in rows]
    return out


def _settlement_labels(
    db: Session, sids: set[uuid.UUID]
) -> list[tuple[uuid.UUID, str]]:
    out = []
    for dtype, model in (
        ("purchase_invoice", PurchaseInvoice),
        ("sales_invoice", SalesInvoice),
    ):
        rows = db.execute(
            select(DocumentSettlement.id, model.number)
            .join(model, model.id == DocumentSettlement.doc_id)
            .where(
                DocumentSettlement.id.in_(sids), DocumentSettlement.doc_type == dtype
            )
        )
        out += [(i, f"Settlement {n}") for i, n in rows if n]
    return out
