import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.common.time import today_ist
from app.company.models import CompanyProfile
from app.company.service import require_profile_ready
from app.customers.models import Customer
from app.inventory.models import Product, StockBalance
from app.inventory.service import main_warehouse
from app.masters.hsn import rate_on
from app.masters.models import HsnCode
from app.numbering.service import next_number
from app.sales import tax
from app.sales.models import Quotation, QuotationLine, SalesOrder, SalesOrderLine
from app.sales.schemas import QuotationIn, QuotationLineIn

Action = Literal["send", "accept", "reject", "cancel"]
EDITABLE = ("draft", "sent")
_TRANSITIONS: dict[str, tuple[tuple[str, ...], str, str]] = {
    # action: (allowed from, new status, past tense for the 409 copy)
    "send": (("draft",), "sent", "sent"),
    "accept": (("sent",), "accepted", "accepted"),
    "reject": (("sent",), "rejected", "rejected"),
    "cancel": (("draft", "sent", "accepted"), "cancelled", "cancelled"),
}
_NEEDS_VALID = ("send", "accept")


class QuotationError(Exception):
    """`loc` set -> a 422 tied to that body path; else a plain message."""

    def __init__(
        self, message: str, status_code: int, loc: list[str | int] | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.loc = loc


@dataclass
class ResolvedLine:
    product: Product
    description: str
    hsn_code: str | None
    qty: Decimal
    unit: str
    unit_price: Decimal
    discount_pct: Decimal
    gst_rate: Decimal
    gst_rate_manual: bool = False
    existing: Any | None = None  # matched stored line, kept in place


# --- shared with sales orders ----------------------------------------------


def customer_name(c: Customer) -> str:
    return c.company_name or c.contact_name or c.client_id


def customer_snapshot(c: Customer, place_of_supply: str) -> dict[str, Any]:
    return {
        "customer_id": str(c.id),
        "client_id": c.client_id,
        "name": customer_name(c),
        "gstin": c.gstin,
        "gst_registration_type": c.gst_registration_type,
        "billing_address": c.billing_address,
        "shipping_address": c.shipping_address,
        "place_of_supply": place_of_supply,
    }


def _whole(qty: Decimal) -> bool:
    return qty == qty.to_integral_value()


def _auto_rate(db: Session, p: Product, doc_date: date) -> tuple[str | None, Decimal]:
    """(HSN code, GST rate) from the HSN master on `doc_date`, falling back to
    the product's own rate."""
    hsn, rate = None, p.gst_rate
    if p.hsn_code_id is not None:
        code = db.get(HsnCode, p.hsn_code_id)
        hsn = code.code if code else None
        hr = rate_on(db, p.hsn_code_id, doc_date)
        if hr is not None:
            rate = hr.gst_rate
    return hsn, rate


def _pct(rate: Decimal) -> str:
    return format(rate.normalize(), "f")


def resolve_lines(
    db: Session,
    data_lines: Sequence[Any],
    existing_lines: Sequence[Any],
    doc_date: date,
) -> list[ResolvedLine]:
    """Products, snapshots and GST rates for each incoming line.

    An incoming line is matched to a stored line by its `id` first (it must
    belong to this document); lines without an id take the next unclaimed
    stored line of the same product. A matched line keeps its stored rate and
    HSN unless the incoming `gst_rate` overrides it (a manual rate; null on a
    manual line hands it back to the HSN master); new lines (or a changed
    product) resolve the rate from the HSN master on `doc_date`, falling back
    to the product's own rate.
    """
    ids = {ln.product_id for ln in data_lines}
    products = {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ids)))}
    by_id = {ex.id: ex for ex in existing_lines if getattr(ex, "id", None)}
    claimed: dict[int, Any] = {}  # incoming index -> stored line (by id)
    for i, ln in enumerate(data_lines):
        line_id = getattr(ln, "id", None)
        if line_id is None:
            continue
        ex = by_id.pop(line_id, None)
        if ex is None:
            raise QuotationError(
                "Line not found on this document", 422, ["body", "lines", i, "id"]
            )
        claimed[i] = ex
    taken = {id(ex) for ex in claimed.values()}
    spare: dict[uuid.UUID, list[Any]] = {}
    for ex in existing_lines:
        if id(ex) not in taken:
            spare.setdefault(ex.product_id, []).append(ex)
    out: list[ResolvedLine] = []
    for i, ln in enumerate(data_lines):
        loc: list[str | int] = ["body", "lines", i]
        p = products.get(ln.product_id)
        if p is None:
            raise QuotationError("Product not found", 422, [*loc, "product_id"])
        if p.tracking_type == "serialized" and not _whole(ln.qty):
            raise QuotationError(
                f"Quantity of {p.name} must be a whole number", 422, [*loc, "qty"]
            )
        matched = None
        if i in claimed:
            # Same line, changed product: it's replaced by a new line.
            if claimed[i].product_id == p.id:
                matched = claimed[i]
        elif getattr(ln, "id", None) is None and spare.get(p.id):
            matched = spare[p.id].pop(0)
        manual = ln.gst_rate is not None
        if matched is not None:
            hsn = matched.hsn_code
            rate = matched.gst_rate
        if matched is None or (not manual and matched.gst_rate_manual):
            # New line, or a manual rate handed back to automatic: both the
            # code and the rate come from the product's current HSN.
            hsn, rate = _auto_rate(db, p, doc_date)
        if manual:
            rate = ln.gst_rate
        out.append(
            ResolvedLine(
                product=p,
                description=ln.description or p.name,
                hsn_code=hsn,
                qty=ln.qty,
                unit=p.unit,
                unit_price=ln.unit_price,
                discount_pct=ln.discount_pct,
                gst_rate=rate,
                gst_rate_manual=manual,
                existing=matched,
            )
        )
    return out


def margin_pct(unit_price: Decimal, discount_pct: Decimal, cost: Decimal | None):
    """(net - cost) / net x 100 to 2 dp; None when net is 0 or cost unknown/not positive."""
    net = unit_price * (Decimal(100) - discount_pct) / 100
    if cost is None or cost <= 0 or net == 0:
        return None
    return ((net - cost) / net * 100).quantize(Decimal("0.01"), ROUND_HALF_UP)


def line_extras(
    db: Session, lines: Sequence[Any]
) -> tuple[dict[uuid.UUID, StockBalance], dict[uuid.UUID, Product]]:
    """MAIN warehouse balances and product rows for lines' products."""
    ids = {ln.product_id for ln in lines}
    if not ids:
        return {}, {}
    wh = main_warehouse(db)
    balances = {
        r.product_id: r
        for r in db.scalars(
            select(StockBalance).where(
                StockBalance.warehouse_id == wh.id, StockBalance.product_id.in_(ids)
            )
        )
    }
    prods = {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ids)))}
    return balances, prods


def _rate_mismatch(
    db: Session, ln: Any, p: Product, doc_date: date
) -> dict[str, Any] | None:
    """Warning for a manual rate that differs from the HSN rate on the
    document date (the product's rate when it has no HSN master rate)."""
    hsn_rate, code = None, None
    if p.hsn_code_id is not None:
        hr = rate_on(db, p.hsn_code_id, doc_date)
        hsn_rate = hr.gst_rate if hr is not None else None
        hc = db.get(HsnCode, p.hsn_code_id)
        code = hc.code if hc is not None else None
    if hsn_rate is not None and code is not None:
        ref, expected = f"HSN {code} rate", hsn_rate
    else:
        ref, expected = "product rate", p.gst_rate
    if ln.gst_rate == expected:
        return None
    return {
        "code": "rate_mismatch",
        "line_no": ln.line_no,
        "message": f"GST {_pct(ln.gst_rate)}% differs from {ref} {_pct(expected)}%",
    }


def line_views(
    db: Session,
    lines: Sequence[Any],
    doc_date: date,
    balances: dict[uuid.UUID, StockBalance] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Detail rows (with cost/margin), no-HSN and rate-mismatch warnings."""
    found, prods = line_extras(db, lines)
    if balances is not None:
        balances.update(found)
    rows, warnings = [], []
    for ln in lines:
        bal = found.get(ln.product_id)
        cost = bal.avg_cost if bal is not None else None
        rows.append(
            {
                "id": ln.id,
                "line_no": ln.line_no,
                "product_id": ln.product_id,
                "description": ln.description,
                "hsn_code": ln.hsn_code,
                "qty": ln.qty,
                "unit": ln.unit,
                "unit_price": ln.unit_price,
                "discount_pct": ln.discount_pct,
                "taxable_value": ln.taxable_value,
                "gst_rate": ln.gst_rate,
                "gst_rate_manual": ln.gst_rate_manual,
                "cgst": ln.cgst,
                "sgst": ln.sgst,
                "igst": ln.igst,
                "line_total": ln.line_total,
                "cost": cost,
                "margin_pct": margin_pct(ln.unit_price, ln.discount_pct, cost),
            }
        )
        p = prods.get(ln.product_id)
        if p is not None and ln.hsn_code is None:
            warnings.append(
                {
                    "code": "no_hsn",
                    "line_no": ln.line_no,
                    "message": f"No HSN on {p.name}",
                }
            )
        if p is not None and ln.gst_rate_manual:
            warn = _rate_mismatch(db, ln, p, doc_date)
            if warn:
                warnings.append(warn)
    return rows, warnings


# --- building a document ----------------------------------------------------


@dataclass
class Built:
    customer: Customer
    place_of_supply: str
    seller: CompanyProfile
    seller_state_code: str
    resolved: list[ResolvedLine]
    taxes: list[tax.LineTax]
    totals: tax.Totals


def build(
    db: Session,
    customer_id: uuid.UUID,
    data_lines: Sequence[Any],
    existing: Sequence[Any],
    doc_date: date,
    *,
    include_gst: bool,
    place_of_supply: str | None = None,
    seller_state_code: str | None = None,
) -> Built:
    """Resolve and price a quote or order. `place_of_supply` and
    `seller_state_code` pin stored snapshots (a confirmed order); otherwise
    they come from the customer and the company profile."""
    seller = require_profile_ready(db)
    customer = db.get(Customer, customer_id)
    if customer is None:
        raise QuotationError("Customer not found", 422, ["body", "customer_id"])
    pos = place_of_supply or tax.place_of_supply_for(customer)
    seller_state = seller_state_code or seller.state_code
    assert seller_state is not None  # require_profile_ready
    resolved = resolve_lines(db, data_lines, existing, doc_date)
    taxes, totals = tax.compute(
        [tax.LineIn(r.qty, r.unit_price, r.discount_pct, r.gst_rate) for r in resolved],
        intra_state=pos == seller_state,
        include_gst=include_gst,
    )
    return Built(customer, pos, seller, seller_state, resolved, taxes, totals)


def _build(
    db: Session,
    data: QuotationIn,
    existing: Sequence[Any],
    doc_date: date,
    *,
    place_of_supply: str | None = None,
    seller_state_code: str | None = None,
) -> Built:
    return build(
        db,
        data.customer_id,
        data.lines,
        existing,
        doc_date,
        include_gst=data.include_gst,
        place_of_supply=place_of_supply,
        seller_state_code=seller_state_code,
    )


def _text_fields(
    data: QuotationIn, seller: CompanyProfile, cur: Quotation | None
) -> tuple[str | None, str | None]:
    """(notes, terms): a field left out keeps the stored value (`terms`
    defaults to the company's on a new quote); null or blank clears it."""
    fs = data.model_fields_set
    if "notes" in fs:
        notes = data.notes
    else:
        notes = cur.notes if cur else None
    if "terms" in fs:
        terms = data.terms
    else:
        terms = cur.terms if cur else (seller.quotation_terms or "").strip() or None
    return notes, terms


def _dates(
    data: QuotationIn, seller: CompanyProfile, cur: Quotation | None = None
) -> tuple[date, date]:
    quote_date = data.quote_date or (cur.quote_date if cur else today_ist())
    valid_until = data.valid_until or (
        cur.valid_until
        if cur
        else quote_date + timedelta(days=seller.quotation_validity_days)
    )
    if valid_until < quote_date:
        raise QuotationError(
            "Valid until can't be before the quote date", 422, ["body", "valid_until"]
        )
    return quote_date, valid_until


def fill_line[L: (QuotationLine, SalesOrderLine)](
    ln: L, line_no: int, r: ResolvedLine, t: tax.LineTax
) -> L:
    ln.line_no = line_no
    ln.product_id = r.product.id
    ln.description = r.description
    ln.hsn_code = r.hsn_code
    ln.qty = r.qty
    ln.unit = r.unit
    ln.unit_price = r.unit_price
    ln.discount_pct = r.discount_pct
    ln.taxable_value = t.taxable
    ln.gst_rate = r.gst_rate
    ln.gst_rate_manual = r.gst_rate_manual
    ln.cgst, ln.sgst, ln.igst, ln.line_total = t.cgst, t.sgst, t.igst, t.line_total
    return ln


def new_lines[L: (QuotationLine, SalesOrderLine)](b: Built, model: type[L]) -> list[L]:
    return [
        fill_line(model(), i, r, t)
        for i, (r, t) in enumerate(zip(b.resolved, b.taxes, strict=True), start=1)
    ]


def removed_lines[L: (QuotationLine, SalesOrderLine)](
    old: Sequence[L], b: Built
) -> list[L]:
    """Stored lines no incoming line matched (they'll be deleted on sync)."""
    keep = {id(r.existing) for r in b.resolved if r.existing is not None}
    return [ln for ln in old if id(ln) not in keep]


def sync_lines[L: (QuotationLine, SalesOrderLine)](
    db: Session, model: type[L], parent: dict[str, Any], old: list[L], b: Built
) -> list[L]:
    """Update matched lines in place (ids stay), delete the rest, add new.
    `parent` is the foreign key for new lines, e.g. {"quotation_id": q.id}."""
    gone = removed_lines(old, b)
    if gone:
        db.execute(delete(model).where(model.id.in_([ln.id for ln in gone])))  # type: ignore[attr-defined]
    gone_ids = {id(ln) for ln in gone}
    for i, ln in enumerate(x for x in old if id(x) not in gone_ids):
        ln.line_no = 10_000 + i  # step aside so reordering can't clash
    db.flush()
    out: list[L] = []
    for i, (r, t) in enumerate(zip(b.resolved, b.taxes, strict=True), start=1):
        if r.existing is not None:
            out.append(fill_line(r.existing, i, r, t))
        else:
            ln = fill_line(model(**parent), i, r, t)
            db.add(ln)
            out.append(ln)
    db.flush()
    return out


def set_totals(doc: Any, t: tax.Totals) -> None:
    doc.taxable_total, doc.cgst_total, doc.sgst_total = (
        t.taxable_total,
        t.cgst_total,
        t.sgst_total,
    )
    doc.igst_total, doc.round_off, doc.grand_total = (
        t.igst_total,
        t.round_off,
        t.grand_total,
    )


def set_party(doc: Any, b: Built) -> None:
    """Customer, its snapshot and the GST states on a quote or order."""
    doc.customer_id = b.customer.id
    doc.customer_snapshot = customer_snapshot(b.customer, b.place_of_supply)
    doc.place_of_supply = b.place_of_supply
    doc.seller_state_code = b.seller_state_code


def _set_header(
    q: Quotation,
    data: QuotationIn,
    b: Built,
    seller: CompanyProfile,
    cur: Quotation | None = None,
) -> None:
    set_party(q, b)
    q.include_gst = data.include_gst
    q.notes, q.terms = _text_fields(data, seller, cur)
    set_totals(q, b.totals)


def _audit_state(q: Quotation, lines: Sequence[QuotationLine]) -> dict[str, Any]:
    return {
        "number": q.number,
        "status": q.status,
        "customer_id": str(q.customer_id),
        "quote_date": q.quote_date.isoformat(),
        "valid_until": q.valid_until.isoformat(),
        "include_gst": q.include_gst,
        "grand_total": str(q.grand_total),
        "lines": [
            {
                "line_no": ln.line_no,
                "product_id": str(ln.product_id),
                "qty": str(ln.qty),
                "unit_price": str(ln.unit_price),
                "discount_pct": str(ln.discount_pct),
                "gst_rate": str(ln.gst_rate),
                "gst_rate_manual": ln.gst_rate_manual,
            }
            for ln in lines
        ],
    }


def get_quotation(db: Session, qid: uuid.UUID, *, lock: bool = False) -> Quotation:
    q = db.get(Quotation, qid, with_for_update=lock, populate_existing=lock)
    if q is None:
        raise QuotationError("Quotation not found", 404)
    return q


def get_lines(db: Session, qid: uuid.UUID) -> list[QuotationLine]:
    return list(
        db.scalars(
            select(QuotationLine)
            .where(QuotationLine.quotation_id == qid)
            .order_by(QuotationLine.line_no)
        )
    )


def is_expired(q: Quotation) -> bool:
    return q.status in EDITABLE and q.valid_until < today_ist()


def _create(
    db: Session,
    actor: User,
    data: QuotationIn,
    existing: Sequence[Any],
    action: str,
    extra: dict[str, Any] | None = None,
) -> Quotation:
    seller = require_profile_ready(db)
    quote_date, valid_until = _dates(data, seller)
    b = _build(db, data, existing, quote_date)
    try:
        with db.begin_nested():
            q = Quotation(
                number=next_number(db, "quotation", quote_date),
                status="draft",
                quote_date=quote_date,
                valid_until=valid_until,
                created_by=actor.id,
            )
            _set_header(q, data, b, seller)
            db.add(q)
            db.flush()
            lines = new_lines(b, QuotationLine)
            for ln in lines:
                ln.quotation_id = q.id
            db.add_all(lines)
            db.flush()
    except IntegrityError as e:
        raise QuotationError("Could not save the quotation; please retry", 409) from e
    record(
        db,
        actor=actor,
        action=action,
        entity_type="quotation",
        entity_id=q.id,
        after={**_audit_state(q, lines), **(extra or {})},
    )
    return q


def create_quotation(db: Session, actor: User, data: QuotationIn) -> Quotation:
    return _create(db, actor, data, [], "quotation.created")


def update_quotation(
    db: Session, actor: User, q: Quotation, data: QuotationIn
) -> Quotation:
    if q.status not in EDITABLE:
        raise QuotationError(f"Quotation is {q.status} and can't be edited", 409)
    old_lines = get_lines(db, q.id)
    before = _audit_state(q, old_lines)
    seller = require_profile_ready(db)
    quote_date, valid_until = _dates(data, seller, q)
    b = _build(db, data, old_lines, quote_date)
    q.quote_date, q.valid_until = quote_date, valid_until
    _set_header(q, data, b, seller, q)
    lines = sync_lines(db, QuotationLine, {"quotation_id": q.id}, old_lines, b)
    record(
        db,
        actor=actor,
        action="quotation.updated",
        entity_type="quotation",
        entity_id=q.id,
        before=before,
        after=_audit_state(q, lines),
    )
    return q


def transition(db: Session, actor: User, q: Quotation, action: Action) -> Quotation:
    allowed, new, past = _TRANSITIONS[action]
    if q.status not in allowed:
        raise QuotationError(f"Quotation is {q.status} and can't be {past}", 409)
    if action in _NEEDS_VALID and is_expired(q):
        raise QuotationError(
            f"Quotation expired on {q.valid_until:%d-%m-%Y}; extend Valid until first",
            422,
        )
    old = q.status
    q.status = new
    db.flush()
    record(
        db,
        actor=actor,
        action=f"quotation.{past}",
        entity_type="quotation",
        entity_id=q.id,
        before={"status": old},
        after={"status": new, "number": q.number},
    )
    return q


def duplicate(db: Session, actor: User, q: Quotation) -> Quotation:
    """New draft dated today; lines copied with their prices as-is, GST rates
    re-resolved on the new date."""
    src = get_lines(db, q.id)
    data = QuotationIn(
        customer_id=q.customer_id,
        include_gst=q.include_gst,
        notes=q.notes,
        terms=q.terms,
        lines=[
            QuotationLineIn(
                product_id=ln.product_id,
                description=ln.description,
                qty=ln.qty,
                unit_price=ln.unit_price,
                discount_pct=ln.discount_pct,
                gst_rate=ln.gst_rate if ln.gst_rate_manual else None,
            )
            for ln in src
        ],
    )
    return _create(
        db,
        actor,
        data,
        [],  # rates re-resolve on today's date; prices stay as copied
        "quotation.duplicated",
        {"source_id": str(q.id), "source_number": q.number},
    )


# --- views ------------------------------------------------------------------


def _view(db: Session, q: Quotation, lines: Sequence[Any]) -> dict[str, Any]:
    rows, warnings = line_views(db, lines, doc_date=q.quote_date)
    snap = q.customer_snapshot or {}
    return {
        "quote_date": q.quote_date,
        "valid_until": q.valid_until,
        "include_gst": q.include_gst,
        "customer_id": q.customer_id,
        "customer_name": snap.get("name", ""),
        "customer_snapshot": q.customer_snapshot,
        "place_of_supply": q.place_of_supply,
        "seller_state_code": q.seller_state_code,
        "notes": q.notes,
        "terms": q.terms,
        "taxable_total": q.taxable_total,
        "cgst_total": q.cgst_total,
        "sgst_total": q.sgst_total,
        "igst_total": q.igst_total,
        "round_off": q.round_off,
        "grand_total": q.grand_total,
        "lines": rows,
        "warnings": warnings,
    }


def quotation_view(db: Session, q: Quotation) -> dict[str, Any]:
    order = None
    if q.sales_order_id is not None:
        so = db.get(SalesOrder, q.sales_order_id)
        if so is not None:
            order = {"id": so.id, "number": so.number}
    return {
        **_view(db, q, get_lines(db, q.id)),
        "id": q.id,
        "number": q.number,
        "status": q.status,
        "is_expired": is_expired(q),
        "sales_order": order,
        "created_by": q.created_by,
        "created_at": q.created_at,
        "updated_at": q.updated_at,
    }


def preview(
    db: Session, data: QuotationIn, quotation_id: uuid.UUID | None = None
) -> dict[str, Any]:
    """Priced document without saving or taking a number. With `quotation_id`
    the stored lines' rates, notes and terms are kept as a save would. An
    editable (draft/sent) quote re-reads the customer exactly as PUT does; a
    non-editable one (accepted: the convert dialog) pins its stored place of
    supply / seller state as conversion does, so each preview matches the
    action it stands for."""
    seller = require_profile_ready(db)
    cur = get_quotation(db, quotation_id) if quotation_id else None
    existing = get_lines(db, cur.id) if cur else []
    quote_date, valid_until = _dates(data, seller, cur)
    pin = (
        cur is not None
        and cur.status not in EDITABLE
        and cur.customer_id == data.customer_id
    )
    b = _build(
        db,
        data,
        existing,
        quote_date,
        place_of_supply=cur.place_of_supply if pin and cur else None,
        seller_state_code=cur.seller_state_code if pin and cur else None,
    )
    q = Quotation(quote_date=quote_date, valid_until=valid_until)
    _set_header(q, data, b, seller, cur)
    lines = new_lines(b, QuotationLine)
    return _view(db, q, lines)


# --- list -------------------------------------------------------------------


def escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_quotations(
    db: Session,
    *,
    status: str | None,
    customer_id: uuid.UUID | None,
    q: str | None,
    date_from: date | None,
    date_to: date | None,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    name = Quotation.customer_snapshot["name"].astext
    conds = []
    if status == "expired":
        conds += [
            Quotation.status.in_(EDITABLE),
            Quotation.valid_until < today_ist(),
        ]
    elif status is not None:
        conds.append(Quotation.status == status)
    if customer_id is not None:
        conds.append(Quotation.customer_id == customer_id)
    term = (q or "").strip()
    if term:
        pat = f"%{escape_like(term)}%"
        conds.append(
            or_(
                Quotation.number.ilike(pat, escape="\\"),
                name.ilike(pat, escape="\\"),
            )
        )
    if date_from is not None:
        conds.append(Quotation.quote_date >= date_from)
    if date_to is not None:
        conds.append(Quotation.quote_date <= date_to)
    total = db.scalar(select(func.count()).select_from(Quotation).where(*conds)) or 0
    rows = db.scalars(
        select(Quotation)
        .where(*conds)
        .order_by(Quotation.quote_date.desc(), Quotation.number.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return [
        {
            "id": r.id,
            "number": r.number,
            "quote_date": r.quote_date,
            "valid_until": r.valid_until,
            "customer_id": r.customer_id,
            "customer_name": (r.customer_snapshot or {}).get("name", ""),
            "status": r.status,
            "is_expired": is_expired(r),
            "include_gst": r.include_gst,
            "grand_total": r.grand_total,
        }
        for r in rows
    ], total
