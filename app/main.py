import logging
import threading
import time
from typing import Annotated

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.accounting.router import router as accounting_router
from app.audit.router import router as audit_router
from app.auth.router import router as auth_router
from app.business_summary.router import router as business_summary_router
from app.cash_report.router import router as cash_report_router
from app.company.router import router as company_router
from app.config import get_settings
from app.credit_notes.router import invoice_router as credit_note_invoice_router
from app.credit_notes.router import router as credit_notes_router
from app.customers.router import gstin_router
from app.customers.router import meta_router as crm_meta_router
from app.customers.router import router as customers_router
from app.debit_notes.router import bill_router as debit_note_bill_router
from app.debit_notes.router import router as debit_notes_router
from app.files.router import router as files_router
from app.files.storage import Storage, get_storage
from app.gst.report_router import router as gst_report_router
from app.gst.router import router as gst_router
from app.inventory.router import products_router
from app.inventory.router import router as inventory_router
from app.invoices.router import router as invoices_router
from app.ledgers.router import router as ledgers_router
from app.masters.brands_router import router as brands_router
from app.masters.categories_router import router as categories_router
from app.masters.hsn_router import router as hsn_router
from app.opening_stock.router import router as opening_stock_router
from app.openings.router import router as openings_router
from app.payments.router import crm_router as payments_crm_router
from app.payments.router import router as payments_router
from app.purchases.router import router as purchases_router
from app.rbac.router import router as rbac_router
from app.sales.router_orders import router as sales_orders_router
from app.sales.router_quotations import router as quotations_router
from app.serials.router import router as serials_router
from app.settlements.router import router as settlements_router
from app.stock_adjustments.router import router as stock_adjustments_router
from app.stock_report.router import router as stock_report_router
from app.vendor_payments.router import crm_router as vendor_payments_crm_router
from app.vendor_payments.router import router as vendor_payments_router
from app.vendors.router import router as vendors_router

log = logging.getLogger(__name__)

# Health is polled by the platform; probe Drive at most once per TTL.
STORAGE_STATUS_TTL_S = 60.0
_storage_status: dict[str, float | str | None] = {"at": None, "value": None}
_storage_status_lock = threading.Lock()
_now = time.monotonic  # patched in tests


def reset_storage_status_cache() -> None:
    with _storage_status_lock:
        _storage_status.update(at=None, value=None)


def storage_status(storage: Storage) -> str:
    """ "ok" | "drive_disconnected". Only backends with ``check()`` (Drive) are
    probed; the probe is bounded (no retries, short timeout) and its result
    is cached for STORAGE_STATUS_TTL_S seconds. Never raises."""
    check = getattr(storage, "check", None)
    if check is None:
        return "ok"
    now = _now()
    with _storage_status_lock:
        at, value = _storage_status["at"], _storage_status["value"]
        fresh = isinstance(at, float) and now - at < STORAGE_STATUS_TTL_S
        if fresh and isinstance(value, str):
            return value
    try:
        check()
        value = "ok"
    except Exception:
        log.warning("storage health check failed", exc_info=True)
        value = "drive_disconnected"
    with _storage_status_lock:
        _storage_status.update(at=_now(), value=value)
    return value


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="ERP API")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(auth_router)
    app.include_router(rbac_router)
    app.include_router(audit_router)
    app.include_router(accounting_router)
    app.include_router(files_router)
    app.include_router(vendors_router)
    app.include_router(inventory_router)
    app.include_router(products_router)
    app.include_router(purchases_router)
    app.include_router(serials_router)
    app.include_router(opening_stock_router)
    app.include_router(stock_adjustments_router)
    app.include_router(gst_router)
    app.include_router(gst_report_router)
    app.include_router(stock_report_router)
    app.include_router(customers_router)
    app.include_router(company_router)
    app.include_router(quotations_router)
    app.include_router(sales_orders_router)
    app.include_router(invoices_router)
    app.include_router(credit_notes_router)
    app.include_router(credit_note_invoice_router)
    app.include_router(payments_router)
    app.include_router(payments_crm_router)
    app.include_router(vendor_payments_router)
    app.include_router(debit_notes_router)
    app.include_router(debit_note_bill_router)
    app.include_router(vendor_payments_crm_router)
    app.include_router(settlements_router)
    app.include_router(openings_router)
    app.include_router(ledgers_router)
    app.include_router(business_summary_router)
    app.include_router(cash_report_router)
    app.include_router(brands_router)
    app.include_router(categories_router)
    app.include_router(hsn_router)
    app.include_router(crm_meta_router)
    app.include_router(gstin_router)

    @app.get("/api/health")
    def health(storage: Annotated[Storage, Depends(get_storage)]) -> dict[str, str]:
        """Liveness plus storage reachability ("ok" | "drive_disconnected").

        Drive is probed with a cheap ``about.get`` (no retries, 3 s timeout),
        cached for 60 s; any probe failure is reported as disconnected.
        """
        status = storage_status(storage)
        return {"status": "ok", "storage": status}

    return app
