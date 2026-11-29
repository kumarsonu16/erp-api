MODULES: tuple[str, ...] = (
    "users", "roles", "audit", "settings", "vendors", "customers", "brands",
    "categories", "hsn", "products", "warehouses", "inventory", "purchases",
    "invoice_ai", "sales", "quotations", "invoices", "payments", "accounts",
    "journals", "expenses", "gst", "tds", "shipping", "leads", "reports", "files",
)  # fmt: skip
ACTIONS: tuple[str, ...] = (
    "view", "create", "edit", "delete", "approve", "export", "download",
)  # fmt: skip
ALL_CODES: tuple[str, ...] = tuple(f"{m}.{a}" for m in MODULES for a in ACTIONS)
