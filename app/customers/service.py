import re
from typing import Any, Literal

from sqlalchemy import String, cast, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.models import User
from app.customers.gst import STATES, derive_place_of_supply, suggest_registration_type
from app.customers.models import Customer
from app.customers.schemas import CustomerCreate, CustomerUpdate
from app.vendors.gstin import pan_from_gstin

# Columns the service computes and audits (everything but id/timestamps).
_COLUMNS = (
    "client_id",
    "customer_type",
    "contact_name",
    "company_name",
    "legal_name",
    "trade_name",
    "gstin",
    "pan",
    "gst_registration_type",
    "registration_type_manual",
    "gst_status",
    "registered_state_code",
    "contact_numbers",
    "company_numbers",
    "contact_email",
    "company_email",
    "billing_address",
    "shipping_address",
    "shipping_same_as_billing",
    "place_of_supply",
    "place_of_supply_manual",
    "other_details",
    "payment_terms_days",
    "status",
)


class CustomerError(Exception):
    """`field` set → a 422 tied to that body field; else a plain message."""

    def __init__(self, message: str, status_code: int, field: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.field = field


def _address(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """An address with no value in any field is stored as NULL."""
    if value is None or not any(v is not None for v in value.values()):
        return None
    return dict(value)


def _apply(customer: Customer, fields: dict[str, Any]) -> dict[str, Any]:
    """Merge the explicit `fields` over the customer's current values and
    re-derive the GST fields. Returns the full new column state; raises
    CustomerError (422) on a rule violation. Writes nothing."""
    s = {k: getattr(customer, k) for k in _COLUMNS}
    for k, v in fields.items():
        if k in ("gst_registration_type", "place_of_supply"):
            continue  # handled with their manual flags below
        s[k] = v
    s["contact_numbers"] = list(s["contact_numbers"] or [])
    s["company_numbers"] = list(s["company_numbers"] or [])
    s["billing_address"] = _address(s["billing_address"])
    s["shipping_address"] = _address(s["shipping_address"])

    if s["customer_type"] == "individual":
        if not s["contact_name"]:
            raise CustomerError("Contact Name is required", 422, "contact_name")
        if not s["contact_numbers"]:
            raise CustomerError(
                "At least one Contact Number is required", 422, "contact_numbers"
            )
    elif not s["company_name"]:
        raise CustomerError("Company Name is required", 422, "company_name")

    gstin = s["gstin"]
    if gstin:
        derived_pan = pan_from_gstin(gstin)
        if fields.get("pan") and fields["pan"] != derived_pan:
            raise CustomerError("PAN does not match GSTIN", 422, "pan")
        s["pan"] = derived_pan
        if gstin[:2] in STATES:
            if fields.get("registered_state_code") and (
                fields["registered_state_code"] != gstin[:2]
            ):
                raise CustomerError(
                    "Registered State does not match GSTIN",
                    422,
                    "registered_state_code",
                )
            s["registered_state_code"] = gstin[:2]
        elif "registered_state_code" not in fields:
            s["registered_state_code"] = None  # code not in the state list
    elif "gstin" in fields and "registered_state_code" not in fields:
        s["registered_state_code"] = None  # GSTIN removed: registration gone

    if "gst_registration_type" in fields:
        explicit = fields["gst_registration_type"]
        s["registration_type_manual"] = explicit is not None
        if explicit is not None:
            s["gst_registration_type"] = explicit
    if not s["registration_type_manual"]:
        s["gst_registration_type"] = suggest_registration_type(
            s["customer_type"], gstin
        )

    if s["shipping_same_as_billing"]:
        s["shipping_address"] = s["billing_address"]

    if "place_of_supply" in fields:
        explicit = fields["place_of_supply"]
        s["place_of_supply_manual"] = explicit is not None
        if explicit is not None:
            s["place_of_supply"] = explicit
    if not s["place_of_supply_manual"]:
        billing_state = (s["billing_address"] or {}).get("state_code")
        s["place_of_supply"] = derive_place_of_supply(
            gstin, billing_state, s["gst_registration_type"]
        )
    return s


def _gstin_owner(db: Session, gstin: str, exclude_id=None) -> str | None:
    q = select(Customer.client_id).where(Customer.gstin == gstin)
    if exclude_id is not None:
        q = q.where(Customer.id != exclude_id)
    return db.scalar(q)


def _clash(client_id: str) -> CustomerError:
    return CustomerError(
        f"A customer with this GSTIN already exists ({client_id})", 409
    )


def _check_gstin_free(db: Session, gstin: str | None, exclude_id=None) -> None:
    if gstin:
        owner = _gstin_owner(db, gstin, exclude_id)
        if owner is not None:
            raise _clash(owner)


def _flush(db: Session, customer: Customer, state: dict[str, Any]) -> None:
    """Write `state` in a savepoint; a concurrent GSTIN clash becomes 409."""
    try:
        with db.begin_nested():
            for k, v in state.items():
                setattr(customer, k, v)
            db.add(customer)
            db.flush()
    except IntegrityError as e:
        gstin = state.get("gstin")
        owner = gstin and _gstin_owner(db, gstin, customer.id)
        if owner:
            raise _clash(owner) from e
        raise


def create_customer(db: Session, actor: User, data: CustomerCreate) -> Customer:
    """Allocate the next client ID, derive GST fields, insert, audit. Flushes;
    the caller commits. Raises CustomerError (422 / 409)."""
    blank = Customer(
        customer_type=data.customer_type,
        contact_numbers=[],
        company_numbers=[],
        shipping_same_as_billing=False,
        registration_type_manual=False,
        place_of_supply_manual=False,
        status="active",
    )
    state = _apply(blank, data.model_dump(exclude_unset=True))
    _check_gstin_free(db, state["gstin"])
    n = db.scalar(text("SELECT nextval('customer_client_seq')"))
    state["client_id"] = f"CL-{n:05d}"
    _flush(db, blank, state)
    record(
        db,
        actor=actor,
        action="customer.created",
        entity_type="customer",
        entity_id=blank.id,
        after={k: v for k, v in state.items() if v not in (None, [], False)},
    )
    return blank


def update_customer(
    db: Session, customer: Customer, upd: CustomerUpdate, actor: User
) -> Customer:
    """Apply only the fields present in `upd`, re-derive, audit changed
    columns. Flushes; the caller commits. Raises CustomerError, writing
    nothing."""
    fields = upd.model_dump(exclude_unset=True)
    state = _apply(customer, fields)
    before = {
        k: getattr(customer, k) for k in _COLUMNS if getattr(customer, k) != state[k]
    }
    if not before:
        return customer
    after = {k: state[k] for k in before}
    if "gstin" in after:
        _check_gstin_free(db, state["gstin"], customer.id)
    _flush(db, customer, after)
    record(
        db,
        actor=actor,
        action="customer.updated",
        entity_type="customer",
        entity_id=customer.id,
        before=before,
        after=after,
    )
    return customer


def delete_or_deactivate_customer(
    db: Session, customer: Customer, actor: User
) -> Literal["deleted", "deactivated"]:
    """Hard-delete the customer, or mark it inactive when it is referenced.

    No sales documents exist yet, so nothing references customers; this is
    the single place to add usage checks when they arrive. Flushes only."""
    snap = {
        "client_id": customer.client_id,
        "name": customer.company_name or customer.contact_name,
        "gstin": customer.gstin,
    }
    cid = customer.id
    try:
        with db.begin_nested():
            db.delete(customer)
            db.flush()
    except IntegrityError:
        db.refresh(customer)
    else:
        record(
            db,
            actor=actor,
            action="customer.deleted",
            entity_type="customer",
            entity_id=cid,
            before=snap,
        )
        return "deleted"
    before_status = customer.status
    customer.status = "inactive"
    db.flush()
    record(
        db,
        actor=actor,
        action="customer.deactivated",
        entity_type="customer",
        entity_id=customer.id,
        before={"status": before_status},
        after={"status": "inactive"},
    )
    return "deactivated"


_DIGITS_ONLY = re.compile(r"[\s\-()]")


def _escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_customers(
    db: Session,
    *,
    q: str | None,
    type: Literal["individual", "company", "all"],
    status: Literal["active", "inactive", "all"],
    limit: int,
    offset: int,
) -> tuple[list[Customer], int]:
    """Newest first. `q` matches client ID, names, GSTIN, emails and phone
    numbers (also with spaces/dashes removed)."""
    base = select(Customer)
    if type != "all":
        base = base.where(Customer.customer_type == type)
    if status != "all":
        base = base.where(Customer.status == status)
    term = (q or "").strip()
    if term:
        like = f"%{_escape(term)}%"
        numbers = func.concat(
            cast(Customer.contact_numbers, String),
            cast(Customer.company_numbers, String),
        )
        conds = [
            col.ilike(like, escape="\\")
            for col in (
                Customer.client_id,
                Customer.contact_name,
                Customer.company_name,
                Customer.legal_name,
                Customer.trade_name,
                Customer.gstin,
                Customer.contact_email,
                Customer.company_email,
            )
        ]
        conds.append(numbers.ilike(like, escape="\\"))
        compact = _DIGITS_ONLY.sub("", term)
        if compact and compact != term:
            conds.append(numbers.ilike(f"%{_escape(compact)}%", escape="\\"))
        base = base.where(or_(*conds))
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    rows = db.scalars(
        base.order_by(Customer.created_at.desc(), Customer.client_id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return list(rows), int(total or 0)
