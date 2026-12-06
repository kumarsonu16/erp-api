import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.auth.models import User
from app.db import get_db
from app.rbac.deps import require, require_any
from app.rbac.service import user_permissions
from app.sales import orders as order_svc
from app.sales import pdf as pdf_svc
from app.sales import quotations as svc
from app.sales.http import KNOWN_ERRORS, http_error
from app.sales.schemas import (
    QuotationFilter,
    QuotationIn,
    QuotationOut,
    QuotationPage,
    QuotationPreview,
    QuotationPreviewIn,
    SalesOrderOut,
)

router = APIRouter(prefix="/api/crm/quotations", tags=["quotations"])

_ERRORS = {
    404: {"description": "Quotation not found"},
    409: {"description": "Quotation status doesn't allow this"},
    422: {"description": "Invalid lines, expired quotation or company not set up"},
}


Db = Annotated[Session, Depends(get_db)]

_PDF_RESPONSES = {
    200: {"content": {"application/pdf": {}}},
    401: {"description": "Not signed in"},
    403: {"description": "Missing permission"},
    404: {"description": "Quotation not found"},
    503: {"description": "PDF engine is not available on this server"},
}


def _out(db: Session, q) -> QuotationOut:
    return QuotationOut.model_validate(svc.quotation_view(db, q))


@router.get("", response_model=QuotationPage)
def get_quotations(
    _: Annotated[User, Depends(require("quotations.view"))],
    db: Db,
    status: QuotationFilter | None = None,
    customer_id: uuid.UUID | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> QuotationPage:
    items, total = svc.list_quotations(
        db,
        status=status,
        customer_id=customer_id,
        q=q,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
    )
    return QuotationPage.model_validate({"items": items, "total": total})


@router.post("/preview", response_model=QuotationPreview, responses=_ERRORS)
def post_preview(
    body: QuotationPreviewIn,
    _: Annotated[User, Depends(require_any("quotations.create", "quotations.edit"))],
    db: Db,
) -> QuotationPreview:
    """Price a document without saving it or taking a number."""
    try:
        view = svc.preview(db, body, body.quotation_id)
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return QuotationPreview.model_validate(view)


@router.post("", response_model=QuotationOut, status_code=201, responses=_ERRORS)
def post_quotation(
    body: QuotationIn,
    user: Annotated[User, Depends(require("quotations.create"))],
    db: Db,
) -> QuotationOut:
    try:
        q = svc.create_quotation(db, user, body)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, q)


@router.get("/{quotation_id}", response_model=QuotationOut, responses=_ERRORS)
def get_one(
    quotation_id: uuid.UUID,
    _: Annotated[User, Depends(require("quotations.view"))],
    db: Db,
) -> QuotationOut:
    try:
        return _out(db, svc.get_quotation(db, quotation_id))
    except svc.QuotationError as e:
        raise http_error(e) from e


@router.get(
    "/{quotation_id}/pdf",
    responses=_PDF_RESPONSES,
    response_class=Response,
)
def get_pdf(
    quotation_id: uuid.UUID,
    _: Annotated[User, Depends(require("quotations.download"))],
    db: Db,
) -> Response:
    """Customer-facing quotation PDF (never shows cost, margin or bank)."""
    try:
        q = svc.get_quotation(db, quotation_id)
    except svc.QuotationError as e:
        raise http_error(e) from e
    name = pdf_svc.filename(q.number)
    try:
        body = pdf_svc.render_quotation_pdf(db, q)
    except pdf_svc.PdfEngineUnavailable as e:
        raise HTTPException(503, "PDF engine is not available on this server") from e
    return Response(
        body,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.put("/{quotation_id}", response_model=QuotationOut, responses=_ERRORS)
def put_quotation(
    quotation_id: uuid.UUID,
    body: QuotationIn,
    user: Annotated[User, Depends(require("quotations.edit"))],
    db: Db,
) -> QuotationOut:
    """Replace the whole document (draft or sent only)."""
    try:
        q = svc.get_quotation(db, quotation_id, lock=True)
        svc.update_quotation(db, user, q, body)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, q)


def _action(name: svc.Action):
    def endpoint(
        quotation_id: uuid.UUID,
        user: Annotated[User, Depends(require("quotations.edit"))],
        db: Db,
    ) -> QuotationOut:
        try:
            q = svc.get_quotation(db, quotation_id, lock=True)
            svc.transition(db, user, q, name)
            db.commit()
        except KNOWN_ERRORS as e:
            db.rollback()
            raise http_error(e) from e
        return _out(db, q)

    endpoint.__name__ = f"post_{name}"
    return endpoint


for _name in ("send", "accept", "reject", "cancel"):
    router.add_api_route(
        f"/{{quotation_id}}/{_name}",
        _action(_name),  # type: ignore[arg-type]
        methods=["POST"],
        response_model=QuotationOut,
        responses=_ERRORS,
    )


@router.post(
    "/{quotation_id}/duplicate",
    response_model=QuotationOut,
    status_code=201,
    responses=_ERRORS,
)
def post_duplicate(
    quotation_id: uuid.UUID,
    user: Annotated[User, Depends(require("quotations.create"))],
    db: Db,
) -> QuotationOut:
    try:
        src = svc.get_quotation(db, quotation_id)
        q = svc.duplicate(db, user, src)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    return _out(db, q)


@router.post(
    "/{quotation_id}/convert",
    response_model=SalesOrderOut,
    status_code=201,
    responses=_ERRORS,
)
def post_convert(
    quotation_id: uuid.UUID,
    user: Annotated[User, Depends(require("quotations.edit"))],
    _: Annotated[User, Depends(require("sales.create"))],
    db: Db,
) -> SalesOrderOut:
    """Accepted quote -> draft sales order (needs quotations.edit and
    sales.create). Prices and GST rates are copied; GST is always included."""
    try:
        q = svc.get_quotation(db, quotation_id, lock=True)
        o = order_svc.convert_quotation(db, user, q)
        db.commit()
    except KNOWN_ERRORS as e:
        db.rollback()
        raise http_error(e) from e
    sees = "payments.view" in user_permissions(db, user)
    return SalesOrderOut.model_validate(order_svc.order_view(db, o, payments=sees))
