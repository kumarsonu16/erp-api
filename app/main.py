import logging
from typing import Annotated

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.accounting.router import router as accounting_router
from app.audit.router import router as audit_router
from app.auth.router import router as auth_router
from app.config import get_settings
from app.files.router import router as files_router
from app.files.storage import Storage, StorageError, get_storage
from app.inventory.router import products_router
from app.inventory.router import router as inventory_router
from app.purchases.router import router as purchases_router
from app.rbac.router import router as rbac_router
from app.vendors.router import router as vendors_router

log = logging.getLogger(__name__)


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

    @app.get("/api/health")
    def health(storage: Annotated[Storage, Depends(get_storage)]) -> dict[str, str]:
        """Liveness plus storage reachability ("ok" | "drive_disconnected").

        Only the Drive backend has a check (a cheap ``about.get``); any failure
        there means uploads will not work, so it is reported as disconnected.
        """
        status = "ok"
        check = getattr(storage, "check", None)
        if check is not None:
            try:
                check()
            except StorageError:
                log.warning("storage health check failed", exc_info=True)
                status = "drive_disconnected"
        return {"status": "ok", "storage": status}

    return app
