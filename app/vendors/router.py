import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.openings.service import opening_view as svc_opening_view
from app.purchases.models import PurchaseInvoice
from app.rbac.deps import require
from app.vendors.models import Vendor
from app.vendors.schemas import (
    VendorDetail,
    VendorInvoiceRow,
    VendorOut,
    VendorUpdate,
)
from app.vendors.service import (
    VendorError,
    delete_or_deactivate_vendor,
    update_vendor,
    vendor_usage,
)

router = APIRouter(prefix="/api/crm/vendors", tags=["vendors"])


def _get(db: Session, vendor_id: uuid.UUID) -> Vendor:
    v = db.get(Vendor, vendor_id)
    if v is None:
        raise HTTPException(404, "Vendor not found")
    return v


def _detail(db: Session, v: Vendor) -> VendorDetail:
    count, has_movements = vendor_usage(db, v.id)
    confirmed = len(
        db.scalars(
            select(PurchaseInvoice.id).where(
                PurchaseInvoice.vendor_id == v.id,
                PurchaseInvoice.status == "confirmed",
            )
        ).all()
    )
    rows = db.scalars(
        select(PurchaseInvoice)
        .where(PurchaseInvoice.vendor_id == v.id)
        .order_by(PurchaseInvoice.created_at.desc(), PurchaseInvoice.id)
        .limit(10)
    ).all()
    out = VendorOut.model_validate(v).model_dump()
    opening = svc_opening_view(db, "vendor", v.id)
    return VendorDetail(
        **out,
        opening_balance=opening,
        opening_warning=bool(opening and opening["warning"]),
        confirmed_invoice_count=confirmed,
        can_delete=count == 0 and not has_movements,
        recent_invoices=[
            VendorInvoiceRow(
                id=i.id,
                number=i.number,
                status=i.status,
                vendor_invoice_no=i.vendor_invoice_no,
                invoice_date=i.invoice_date,
                grand_total=i.grand_total,
            )
            for i in rows
        ],
    )


@router.get("", response_model=list[VendorOut])
def list_vendors(
    user: Annotated[User, Depends(require("vendors.view"))],
    db: Annotated[Session, Depends(get_db)],
) -> list[Vendor]:
    return list(db.scalars(select(Vendor).order_by(Vendor.name)))


@router.get("/{vendor_id}", response_model=VendorDetail)
def get_vendor(
    vendor_id: uuid.UUID,
    user: Annotated[User, Depends(require("vendors.view"))],
    db: Annotated[Session, Depends(get_db)],
) -> VendorDetail:
    return _detail(db, _get(db, vendor_id))


@router.patch("/{vendor_id}", response_model=VendorDetail)
def patch_vendor(
    vendor_id: uuid.UUID,
    body: VendorUpdate,
    request: Request,
    user: Annotated[User, Depends(require("vendors.edit"))],
    db: Annotated[Session, Depends(get_db)],
) -> VendorDetail:
    v = _get(db, vendor_id)
    try:
        update_vendor(db, v, body, user)
        db.commit()
    except VendorError as e:
        db.rollback()
        raise HTTPException(e.status_code, str(e)) from e
    return _detail(db, v)


@router.delete("/{vendor_id}")
def delete_vendor(
    vendor_id: uuid.UUID,
    user: Annotated[User, Depends(require("vendors.delete"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, str]:
    v = _get(db, vendor_id)
    result = delete_or_deactivate_vendor(db, v, user)
    db.commit()
    return {"result": result}
