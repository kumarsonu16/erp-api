MODULES: tuple[str, ...] = (
    "users", "roles", "audit", "settings", "vendors", "customers", "brands",
    "categories", "hsn", "products", "warehouses", "inventory", "purchases",
    "invoice_ai", "sales", "quotations", "invoices", "payments", "accounts",
    "journals", "expenses", "gst", "tds", "shipping", "leads", "reports", "files",
    "vendor_payments", "stock_adjustments", "credit_notes", "debit_notes",
)  # fmt: skip
ACTIONS: tuple[str, ...] = (
    "view", "create", "edit", "delete", "approve", "export", "download",
)  # fmt: skip
ALL_CODES: tuple[str, ...] = tuple(f"{m}.{a}" for m in MODULES for a in ACTIONS)

ACTION_LABELS: dict[str, str] = {
    "view": "View", "create": "Create", "edit": "Edit", "delete": "Delete",
    "approve": "Approve", "export": "Export", "download": "Download",
}  # fmt: skip
MODULE_LABELS: dict[str, str] = {
    "users": "Users", "roles": "Roles & Permissions", "audit": "Audit Log",
    "settings": "Settings", "vendors": "Vendors", "customers": "Customers",
    "brands": "Brands", "categories": "Categories", "hsn": "HSN / SAC",
    "products": "Products", "warehouses": "Warehouses", "inventory": "Inventory",
    "purchases": "Purchases", "invoice_ai": "Invoice Upload & AI", "sales": "Sales",
    "quotations": "Quotations", "invoices": "Sales Invoices", "payments": "Payments",
    "accounts": "Accounts", "journals": "Journals", "expenses": "Expenses",
    "gst": "GST", "tds": "TDS", "shipping": "Shipping", "leads": "Leads",
    "reports": "Reports", "files": "Files", "vendor_payments": "Vendor Payments",
    "stock_adjustments": "Stock Adjustments", "credit_notes": "Credit Notes",
    "debit_notes": "Debit Notes",
}  # fmt: skip
IN_USE_MODULES: frozenset[str] = frozenset(
    {"users", "roles", "audit", "vendors", "customers", "brands", "categories",
     "hsn", "products", "inventory", "purchases", "invoice_ai", "files",
     "settings", "quotations", "sales", "invoices", "payments", "journals",
     "vendor_payments", "reports", "stock_adjustments", "credit_notes",
     "debit_notes", "gst"}
)  # fmt: skip
