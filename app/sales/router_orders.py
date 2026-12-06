import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.rbac.deps import require, require_any
from app.rbac.service import user_permissions
from app.sales import orders as svc
from app.sales import pdf as pdf_svc
from app.sales.http import KNOWN_ERRORS, http_error
from app.sales.models import OPEN_ORDER_STATUSES
from app.sales.schemas import (
    OrderStatus,
    SalesOrderCancelIn,
    SalesOrderCloseIn,
    SalesOrderIn,
    SalesOrderOut,
    SalesOrderPage,
    SalesOrderPreview,
    SalesOrderPreviewIn,
)

router = APIRouter(prefix="/api/crm/sales-orders", tags=["sales-orders"])

_ERRORS = {
    403: {"description": "Missing permission"},
    404: {"description": "Sales order not found"},
    409: {"description": "Order status doesn't allow this"},
    422: {"description": "Invalid lines, inactive product or company not set up"},
}

Db = Annotated[Session, Depends(get_db)]

_PDF_RESPONSES = {
    200: {"content": {"application/pdf": {}}},
    401: {"description": "Not signed in"},
    403: {"description": "Missing permission"},
    404: {"description": "Sales order not found"},
    503: {"description": "PDF engine is not available on this server"},
}


def _out(db: Session, o, user: User) -> SalesOrderOut:
    """Payment figures only for callers with payments.view."""
    sees = "payments.view" in user_permissions(db, user)
    return SalesOrderOut.model_validate(svc.order_view(db, o, payments=sees))


@router.get("", response_model=SalesOrderPage)
def get_orders(
    _: Annotated[User, Depends(require("sales.view"))],
    db: Db,
    status: OrderStatus | None = None,
    customer_id: uuid.UUID | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    date_from: date | None = None,
    date_to: date | None = None,
    shortfall: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> SalesOrderPage:
    """`shortfall=true`: confirmed orders with a line not fully reserved."""
    items, total = svc.list_orders(
        db,
        status=status,
        customer_id=customer_id,
        q=q,
        date_from=date_from,
        date_to=date_to,
        shortfall=shortfall,
        limit=limit,
        offset=offset,
    )
    return SalesOrderPage.model_validate({"items": items, "total": total})


@router.post("/preview", response_model=SalesOrderPreview, responses=_ERRORS)
def post_preview(
    body: SalesOrderPreviewIn,
    _: Annotated[User, Depends(require_any("sales.create", "sales.edit"))],
    db: Db,
) -> SalesOrderPreview:
    """Price an order without saving it or taking a number."""
    try:
        view = svc.preview(db, body, body.sales_order_id)
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return SalesOrderPreview.model_validate(view)


@router.post("", response_model=SalesOrderOut, status_code=201, responses=_ERRORS)
def post_order(
    body: SalesOrderIn,
    user: Annotated[User, Depends(require("sales.create"))],
    db: Db,
) -> SalesOrderOut:
    try:
        o = svc.create_order(db, user, body)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, o, user)


@router.get("/{order_id}", response_model=SalesOrderOut, responses=_ERRORS)
def get_one(
    order_id: uuid.UUID,
    user: Annotated[User, Depends(require("sales.view"))],
    db: Db,
) -> SalesOrderOut:
    try:
        return _out(db, svc.get_order(db, order_id), user)
    except svc.OrderError as e:
        raise http_error(e) from e


@router.get(
    "/{order_id}/pdf",
    responses=_PDF_RESPONSES,
    response_class=Response,
)
def get_pdf(
    order_id: uuid.UUID,
    _: Annotated[User, Depends(require("sales.download"))],
    db: Db,
) -> Response:
    """Order confirmation PDF (never shows cost, margin or bank)."""
    try:
        o = svc.get_order(db, order_id)
    except svc.OrderError as e:
        raise http_error(e) from e
    name = pdf_svc.filename(o.number)
    try:
        body = pdf_svc.render_order_pdf(db, o)
    except pdf_svc.PdfEngineUnavailable as e:
        raise HTTPException(503, "PDF engine is not available on this server") from e
    return Response(
        body,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.put("/{order_id}", response_model=SalesOrderOut, responses=_ERRORS)
def put_order(
    order_id: uuid.UUID,
    body: SalesOrderIn,
    user: Annotated[User, Depends(require("sales.edit"))],
    db: Db,
) -> SalesOrderOut:
    """Replace lines (draft or confirmed). Confirmed: customer fixed; cutting a
    qty below what's reserved releases the excess."""
    try:
        o = svc.get_order(db, order_id, lock=True)
        svc.update_order(db, user, o, body)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, o, user)


@router.post("/{order_id}/confirm", response_model=SalesOrderOut, responses=_ERRORS)
def post_confirm(
    order_id: uuid.UUID,
    user: Annotated[User, Depends(require("sales.edit"))],
    db: Db,
) -> SalesOrderOut:
    """Confirm and reserve min(qty, available) per line."""
    try:
        o = svc.get_order(db, order_id, lock=True)
        svc.confirm(db, user, o)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, o, user)


@router.post("/{order_id}/reserve", response_model=SalesOrderOut, responses=_ERRORS)
def post_reserve(
    order_id: uuid.UUID,
    user: Annotated[User, Depends(require("sales.edit"))],
    db: Db,
) -> SalesOrderOut:
    """Reserve available: top up lines with a shortfall."""
    try:
        o = svc.get_order(db, order_id, lock=True)
        svc.reserve_available(db, user, o)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, o, user)


@router.post("/{order_id}/cancel", response_model=SalesOrderOut, responses=_ERRORS)
def post_cancel(
    order_id: uuid.UUID,
    user: Annotated[User, Depends(require_any("sales.edit", "sales.approve"))],
    db: Db,
    body: SalesOrderCancelIn | None = None,
) -> SalesOrderOut:
    """Draft: `sales.edit`. Confirmed: `sales.approve` and a reason. Releases
    all reservations."""
    try:
        o = svc.get_order(db, order_id, lock=True)
        need = "sales.approve" if o.status in OPEN_ORDER_STATUSES else "sales.edit"
        if need not in user_permissions(db, user):
            db.rollback()
            raise HTTPException(403, f"Missing permission: {need}")
        svc.cancel(db, user, o, body.reason if body else None)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, o, user)


@router.post("/{order_id}/close", response_model=SalesOrderOut, responses=_ERRORS)
def post_close(
    order_id: uuid.UUID,
    user: Annotated[User, Depends(require("sales.edit"))],
    db: Db,
    body: SalesOrderCloseIn | None = None,
) -> SalesOrderOut:
    """Close remaining (partly invoiced only, reason required): releases all
    reservations; line quantities and the order total are unchanged."""
    try:
        o = svc.get_order(db, order_id, lock=True)
        svc.close_order(db, user, o, body.reason if body else None)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, o, user)
