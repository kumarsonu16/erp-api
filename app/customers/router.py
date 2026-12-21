import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.deps import CurrentUser
from app.auth.models import User
from app.customers.gst import (
    STATES,
    ExistingCustomer,
    GstinLookupProvider,
    GstinLookupResult,
    get_gstin_lookup,
)
from app.customers.models import Customer
from app.customers.schemas import (
    CustomerCreate,
    CustomerDetail,
    CustomerOut,
    CustomerPage,
    CustomerUpdate,
    StateOut,
)
from app.customers.service import (
    CustomerError,
    create_customer,
    delete_or_deactivate_customer,
    list_customers,
    update_customer,
)
from app.db import get_db
from app.openings.service import opening_view
from app.rbac.deps import require, require_any
from app.vendors.gstin import is_valid_gstin, normalise_gstin

router = APIRouter(prefix="/api/crm/customers", tags=["customers"])
gstin_router = APIRouter(prefix="/api/crm/gstin", tags=["customers"])
meta_router = APIRouter(prefix="/api/crm/meta", tags=["meta"])

_ERRORS = {
    409: {"description": "A customer with this GSTIN already exists (CL-…)"},
    422: {"description": "Invalid input; field errors carry loc ['body', field]"},
}


def _http(e: CustomerError) -> HTTPException:
    if e.field is not None:
        detail = [{"type": "value_error", "loc": ["body", e.field], "msg": str(e)}]
        return HTTPException(e.status_code, detail)
    return HTTPException(e.status_code, str(e))


def _get(db: Session, customer_id: uuid.UUID) -> Customer:
    c = db.get(Customer, customer_id)
    if c is None:
        raise HTTPException(404, "Customer not found")
    return c


@meta_router.get("/states", response_model=list[StateOut])
def list_states(_: CurrentUser) -> list[StateOut]:
    """Indian GST state codes (plus 97 Other Territory), in code order."""
    return [StateOut(code=c, name=n) for c, n in STATES.items()]


@router.get("", response_model=CustomerPage)
def get_customers(
    _: Annotated[User, Depends(require("customers.view"))],
    db: Annotated[Session, Depends(get_db)],
    q: Annotated[str | None, Query(max_length=200)] = None,
    type: Annotated[Literal["individual", "company", "all"], Query()] = "all",
    status: Annotated[Literal["active", "inactive", "all"], Query()] = "active",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> CustomerPage:
    """Customers, newest first; `total` counts every match."""
    rows, total = list_customers(
        db, q=q, type=type, status=status, limit=limit, offset=offset
    )
    return CustomerPage(
        items=[CustomerOut.model_validate(r) for r in rows], total=total
    )


@router.get("/{customer_id}", response_model=CustomerDetail)
def get_customer(
    customer_id: uuid.UUID,
    _: Annotated[User, Depends(require("customers.view"))],
    db: Annotated[Session, Depends(get_db)],
) -> CustomerDetail:
    c = _get(db, customer_id)
    opening = opening_view(db, "customer", c.id)
    return CustomerDetail(
        **CustomerOut.model_validate(c).model_dump(),
        opening_balance=opening,
        opening_warning=bool(opening and opening["warning"]),
    )


@router.post("", response_model=CustomerOut, status_code=201, responses=_ERRORS)
def post_customer(
    body: CustomerCreate,
    user: Annotated[User, Depends(require("customers.create"))],
    db: Annotated[Session, Depends(get_db)],
) -> Customer:
    try:
        c = create_customer(db, user, body)
        db.commit()
    except CustomerError as e:
        db.rollback()
        raise _http(e) from e
    return c


@router.patch("/{customer_id}", response_model=CustomerOut, responses=_ERRORS)
def patch_customer(
    customer_id: uuid.UUID,
    body: CustomerUpdate,
    user: Annotated[User, Depends(require("customers.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> Customer:
    c = _get(db, customer_id)
    try:
        update_customer(db, c, body, user)
        db.commit()
    except CustomerError as e:
        db.rollback()
        raise _http(e) from e
    return c


@router.delete("/{customer_id}")
def delete_customer(
    customer_id: uuid.UUID,
    user: Annotated[User, Depends(require("customers.delete"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, str]:
    c = _get(db, customer_id)
    result = delete_or_deactivate_customer(db, c, user)
    db.commit()
    return {"result": result}


@gstin_router.get(
    "/{gstin}/lookup",
    response_model=GstinLookupResult,
    responses={422: {"description": "Not a valid GSTIN"}},
)
def lookup_gstin(
    gstin: str,
    _: Annotated[
        User,
        Depends(require_any("customers.create", "customers.edit", "vendors.create")),
    ],
    db: Annotated[Session, Depends(get_db)],
    provider: Annotated[GstinLookupProvider, Depends(get_gstin_lookup)],
) -> GstinLookupResult:
    """Details derivable from a GSTIN, plus the customer already holding it."""
    g = normalise_gstin(gstin)
    if not g or not is_valid_gstin(g):
        raise HTTPException(422, "Invalid GSTIN")
    result = provider.lookup(g)
    row = db.execute(
        select(
            Customer.id,
            Customer.client_id,
            Customer.company_name,
            Customer.contact_name,
        ).where(Customer.gstin == g)
    ).first()
    if row is not None:
        result.existing_customer = ExistingCustomer(
            id=str(row.id),
            client_id=row.client_id,
            name=row.company_name or row.contact_name or row.client_id,
        )
    return result
