"""HTTP mapping for sales (quotation / order) service errors."""

from fastapi import HTTPException

from app.company.service import CompanyError
from app.sales.quotations import QuotationError
from app.sales.tax import TaxError

# Errors the sales routers turn into HTTP responses (after a rollback).
KNOWN_ERRORS = (QuotationError, TaxError, CompanyError)


def http_error(e: Exception) -> HTTPException:
    """`loc` set -> a 422-style detail list tied to that body path; else the
    error's status code (default 422) with its message."""
    if isinstance(e, QuotationError) and e.loc is not None:
        detail = [{"type": "value_error", "loc": e.loc, "msg": str(e)}]
        return HTTPException(e.status_code, detail)
    code = getattr(e, "status_code", 422)
    return HTTPException(code, str(e))
