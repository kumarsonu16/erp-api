from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.accounting.router import router as accounting_router
from app.audit.router import router as audit_router
from app.auth.router import router as auth_router
from app.config import get_settings
from app.files.router import router as files_router
from app.inventory.router import products_router
from app.inventory.router import router as inventory_router
from app.purchases.router import router as purchases_router
from app.rbac.router import router as rbac_router
from app.vendors.router import router as vendors_router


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
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app
