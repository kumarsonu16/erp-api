from sqlalchemy import select
from sqlalchemy.orm import Session

from app.rbac.models import Permission, Role
from app.rbac.permissions import ACTIONS, ALL_CODES


def _m(*modules: str) -> list[str]:
    return [f"{m}.{a}" for m in modules for a in ACTIONS]


def _c(module: str, *actions: str) -> list[str]:
    return [f"{module}.{a}" for a in actions]


VENDOR_PAYMENT_ACTIONS = ("view", "create", "delete", "download")
STOCK_ADJUSTMENT_ACTIONS = ("view", "create", "edit")

DEFAULT_ROLES: dict[str, list[str]] = {
    "Super Admin": list(ALL_CODES),
    "Admin": [c for c in ALL_CODES if c != "roles.delete"],
    "Sales Manager": [
        *_m("customers", "sales", "quotations", "invoices", "shipping", "leads"),
        *_m("credit_notes"),
        "products.view",
        "inventory.view",
        *_c("payments", "view", "create"),
        *_c("reports", "view", "export"),
    ],
    "Sales Executive": [
        *_c("customers", "view", "create", "edit"),
        "products.view",
        "inventory.view",
        *_c("quotations", "view", "create", "edit", "download"),
        *_c("sales", "view", "create"),
        *_c("payments", "view", "create"),
        *_c("leads", "view", "create", "edit"),
    ],
    "Purchase Manager": [
        *_m("vendors", "brands", "categories", "purchases", "invoice_ai"),
        *_m("debit_notes"),
        *_c("vendor_payments", *VENDOR_PAYMENT_ACTIONS),
        *_c("products", "view", "create", "edit"),
        "hsn.view",
        *_c("inventory", "view", "create", "edit"),
        *_c("stock_adjustments", *STOCK_ADJUSTMENT_ACTIONS),
        *_c("shipping", "view", "edit"),
    ],
    "Inventory Manager": [
        *_c("products", "view", "edit"),
        *_m("warehouses", "inventory", "shipping"),
        "purchases.view",
        *_c("stock_adjustments", *STOCK_ADJUSTMENT_ACTIONS),
    ],
    "Accountant": [
        *_m("accounts", "journals", "payments", "expenses", "gst", "tds", "reports"),
        *_c("invoices", "view", "download"),
        *_c("purchases", "view", "approve"),
        *_c("vendor_payments", *VENDOR_PAYMENT_ACTIONS),
        "stock_adjustments.view",
        *_c("credit_notes", "view", "create"),
        *_c("debit_notes", "view", "create"),
        "vendors.view",
        "customers.view",
    ],
    "Employee": ["products.view", "inventory.view"],
}


def seed_rbac(db: Session) -> None:
    """Idempotent: create missing permissions/roles and sync system role grants."""
    existing = {p.code: p for p in db.scalars(select(Permission))}
    for code in ALL_CODES:
        if code not in existing:
            existing[code] = Permission(code=code)
            db.add(existing[code])
    roles = {r.name: r for r in db.scalars(select(Role))}
    for name, codes in DEFAULT_ROLES.items():
        role = roles.get(name)
        if role is None:
            role = Role(name=name, is_system=True)
            db.add(role)
            role.permissions = [existing[c] for c in codes]
        elif name == "Super Admin":
            role.permissions = [existing[c] for c in codes]
        # Other existing roles keep their (possibly admin-edited) grants.
    db.flush()
