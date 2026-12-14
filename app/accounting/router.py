import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, field_serializer
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.accounting.labels import source_labels
from app.accounting.models import Account, JournalEntry, JournalLine
from app.auth.models import User
from app.credit_notes.models import CreditNote
from app.customers.models import Customer
from app.db import get_db
from app.debit_notes.models import DebitNote
from app.gst.models import GstPayment  # noqa: F401
from app.payments.models import CustomerPayment, PaymentAllocationMove
from app.payments.service import customer_name_sql
from app.rbac.deps import require
from app.settlements.models import DocumentSettlement
from app.vendor_payments.models import VendorPayment, VendorPaymentMove
from app.vendors.models import Vendor

router = APIRouter(prefix="/api/crm", tags=["accounting"])


class AccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    type: str
    parent_id: uuid.UUID | None
    is_system: bool
    is_active: bool


class JournalLineOut(BaseModel):
    account_code: str
    account_name: str
    debit: Decimal
    credit: Decimal
    party_type: str | None
    party_id: uuid.UUID | None
    party_name: str | None = None

    @field_serializer("debit", "credit")
    def _money(self, v: Decimal) -> str:
        return f"{v:.2f}"


class JournalEntryOut(BaseModel):
    id: uuid.UUID
    number: str
    entry_date: date
    narration: str
    source_type: str | None
    source_id: uuid.UUID | None
    source_label: str | None = None
    reverses_id: uuid.UUID | None
    reversed_by_id: uuid.UUID | None
    posted_by_id: uuid.UUID
    posted_at: datetime
    total: Decimal
    lines: list[JournalLineOut]

    @field_serializer("total")
    def _money(self, v: Decimal) -> str:
        return f"{v:.2f}"


@router.get("/accounts", response_model=list[AccountOut])
def list_accounts(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(require("accounts.view"))],
) -> list[Account]:
    return list(db.scalars(select(Account).order_by(Account.code)))


class JournalSummary(BaseModel):
    id: uuid.UUID
    number: str
    entry_date: date
    narration: str
    source_type: str | None
    source_id: uuid.UUID | None
    source_label: str | None
    total: Decimal
    reverses_id: uuid.UUID | None
    reversed_by_id: uuid.UUID | None

    @field_serializer("total")
    def _money(self, v: Decimal) -> str:
        return f"{v:.2f}"


class JournalPage(BaseModel):
    items: list[JournalSummary]
    total: int


_SALES_SOURCES = ("sales_invoice", "sales_invoice_cost")
_PAYMENT_SOURCES = ("customer_payment", "customer_refund")


def _pairs(result) -> dict:
    return {a: b for a, b in result}


def _party_names(db: Session, lines: list[JournalLine]) -> dict[uuid.UUID, str]:
    cust = {ln.party_id for ln in lines if ln.party_type == "customer" and ln.party_id}
    vend = {ln.party_id for ln in lines if ln.party_type == "vendor" and ln.party_id}
    out: dict[uuid.UUID, str] = {}
    if cust:
        out.update(
            _pairs(
                db.execute(
                    select(Customer.id, customer_name_sql()).where(
                        Customer.id.in_(cust)
                    )
                )
            )
        )
    if vend:
        out.update(
            _pairs(
                db.execute(select(Vendor.id, Vendor.name).where(Vendor.id.in_(vend)))
            )
        )
    return out


def _move_ids(*conds):
    return select(PaymentAllocationMove.id).where(*conds)


def _settlement_ids(doc_type: str, doc_id: uuid.UUID):
    return select(DocumentSettlement.id).where(
        DocumentSettlement.doc_type == doc_type, DocumentSettlement.doc_id == doc_id
    )


@router.get("/journals", response_model=JournalPage)
def list_journals(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(require("journals.view"))],
    date_from: date | None = None,
    date_to: date | None = None,
    account_code: str | None = None,
    source_type: str | None = None,
    source_id: uuid.UUID | None = None,
    invoice_id: uuid.UUID | None = None,
    payment_id: uuid.UUID | None = None,
    vendor_payment_id: uuid.UUID | None = None,
    bill_id: uuid.UUID | None = None,
    stock_adjustment_id: uuid.UUID | None = None,
    credit_note_id: uuid.UUID | None = None,
    debit_note_id: uuid.UUID | None = None,
    gst_payment_id: uuid.UUID | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> JournalPage:
    """Newest first. `invoice_id` / `payment_id` return that document's entries
    (reversals included) and the entries of the allocation moves touching it;
    `invoice_id` / `bill_id` also its settlements. `vendor_payment_id` is a
    vendor payment's entry and its move entries; `bill_id` a bill's entry,
    the vendor moves touching it and its settlements. `invoice_id` / `bill_id`
    also return their credit / debit notes' entries; `credit_note_id` /
    `debit_note_id` is a note's entry (and reversal) and the moves of the
    payment holding its amount. `gst_payment_id` is a GST payment's entry
    (and its reversal)."""
    J = JournalEntry
    conds = []
    if date_from:
        conds.append(J.entry_date >= date_from)
    if date_to:
        conds.append(J.entry_date <= date_to)
    if account_code:
        conds.append(
            J.id.in_(
                select(JournalLine.entry_id)
                .join(Account, Account.id == JournalLine.account_id)
                .where(Account.code == account_code)
            )
        )
    if source_type:
        conds.append(J.source_type == source_type)
    if source_id:
        conds.append(J.source_id == source_id)
    if invoice_id:
        moves = _move_ids(
            or_(
                PaymentAllocationMove.from_invoice_id == invoice_id,
                PaymentAllocationMove.to_invoice_id == invoice_id,
            )
        )
        conds.append(
            or_(
                (J.source_type.in_(_SALES_SOURCES)) & (J.source_id == invoice_id),
                (J.source_type == "payment_move") & J.source_id.in_(moves),
                (J.source_type == "settlement")
                & J.source_id.in_(_settlement_ids("sales_invoice", invoice_id)),
                (J.source_type == "credit_note")
                & J.source_id.in_(
                    select(CreditNote.id).where(CreditNote.invoice_id == invoice_id)
                ),
            )
        )
    if bill_id:
        vmoves = select(VendorPaymentMove.id).where(
            or_(
                VendorPaymentMove.from_bill_id == bill_id,
                VendorPaymentMove.to_bill_id == bill_id,
            )
        )
        conds.append(
            or_(
                (J.source_type == "purchase_invoice") & (J.source_id == bill_id),
                (J.source_type == "vendor_payment_move") & J.source_id.in_(vmoves),
                (J.source_type == "settlement")
                & J.source_id.in_(_settlement_ids("purchase_invoice", bill_id)),
                (J.source_type == "debit_note")
                & J.source_id.in_(
                    select(DebitNote.id).where(DebitNote.bill_id == bill_id)
                ),
            )
        )
    if stock_adjustment_id:
        conds.append(
            (J.source_type == "stock_adjustment") & (J.source_id == stock_adjustment_id)
        )
    if gst_payment_id:
        conds.append((J.source_type == "gst_payment") & (J.source_id == gst_payment_id))
    if credit_note_id:
        holders = select(CustomerPayment.id).where(
            CustomerPayment.credit_note_id == credit_note_id
        )
        conds.append(
            or_(
                (J.source_type == "credit_note") & (J.source_id == credit_note_id),
                (J.source_type == "payment_move")
                & J.source_id.in_(
                    _move_ids(PaymentAllocationMove.payment_id.in_(holders))
                ),
            )
        )
    if debit_note_id:
        dholders = select(VendorPayment.id).where(
            VendorPayment.debit_note_id == debit_note_id
        )
        conds.append(
            or_(
                (J.source_type == "debit_note") & (J.source_id == debit_note_id),
                (J.source_type == "vendor_payment_move")
                & J.source_id.in_(
                    select(VendorPaymentMove.id).where(
                        VendorPaymentMove.payment_id.in_(dholders)
                    )
                ),
            )
        )
    if vendor_payment_id:
        vmoves = select(VendorPaymentMove.id).where(
            VendorPaymentMove.payment_id == vendor_payment_id
        )
        conds.append(
            or_(
                (J.source_type == "vendor_payment")
                & (J.source_id == vendor_payment_id),
                (J.source_type == "vendor_payment_move") & J.source_id.in_(vmoves),
            )
        )
    if payment_id:
        moves = _move_ids(PaymentAllocationMove.payment_id == payment_id)
        conds.append(
            or_(
                (J.source_type.in_(_PAYMENT_SOURCES)) & (J.source_id == payment_id),
                (J.source_type == "payment_move") & J.source_id.in_(moves),
            )
        )
    if q and q.strip():
        conds.append(
            or_(
                J.number.icontains(q.strip(), autoescape=True),
                J.narration.icontains(q.strip(), autoescape=True),
            )
        )
    total = db.scalar(select(func.count()).select_from(J).where(*conds)) or 0
    entries = list(
        db.scalars(
            select(J)
            .where(*conds)
            .order_by(J.entry_date.desc(), J.number.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    sums = _pairs(
        db.execute(
            select(JournalLine.entry_id, func.sum(JournalLine.debit))
            .where(JournalLine.entry_id.in_([e.id for e in entries]))
            .group_by(JournalLine.entry_id)
        )
    )
    labels = source_labels(db, entries)
    return JournalPage(
        items=[
            JournalSummary(
                id=e.id,
                number=e.number,
                entry_date=e.entry_date,
                narration=e.narration,
                source_type=e.source_type,
                source_id=e.source_id,
                source_label=labels.get((e.source_type or "", e.source_id))
                if e.source_id
                else None,
                total=sums.get(e.id, Decimal(0)),
                reverses_id=e.reverses_id,
                reversed_by_id=e.reversed_by_id,
            )
            for e in entries
        ],
        total=total,
    )


@router.get("/journals/{entry_id}", response_model=JournalEntryOut)
def get_journal(
    entry_id: uuid.UUID,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(require("journals.view"))],
) -> JournalEntryOut:
    e = db.get(JournalEntry, entry_id)
    if e is None:
        raise HTTPException(404, detail="Journal entry not found")
    names = _party_names(db, e.lines)
    labels = source_labels(db, [e])
    return JournalEntryOut(
        **{
            f: getattr(e, f)
            for f in [
                "id",
                "number",
                "entry_date",
                "narration",
                "source_type",
                "source_id",
                "reverses_id",
                "reversed_by_id",
                "posted_by_id",
                "posted_at",
            ]
        },
        source_label=labels.get((e.source_type or "", e.source_id))
        if e.source_id
        else None,
        total=sum((ln.debit for ln in e.lines), Decimal(0)),
        lines=[
            JournalLineOut(
                account_code=ln.account.code,
                account_name=ln.account.name,
                debit=ln.debit,
                credit=ln.credit,
                party_type=ln.party_type,
                party_id=ln.party_id,
                party_name=names.get(ln.party_id) if ln.party_id else None,
            )
            for ln in e.lines
        ],
    )
