from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounting.models import Account

CHART: list[tuple[str, str, str]] = [
    ("1000", "Cash in Hand", "asset"),
    ("1010", "Bank Accounts", "asset"),
    ("1100", "Accounts Receivable", "asset"),
    ("1200", "Inventory", "asset"),
    ("1300", "Input CGST", "asset"),
    ("1301", "Input SGST", "asset"),
    ("1302", "Input IGST", "asset"),
    ("1303", "Input Cess", "asset"),
    ("1310", "TDS Receivable", "asset"),
    ("1400", "Vendor Advances", "asset"),
    ("2000", "Accounts Payable", "liability"),
    ("2100", "Output CGST", "liability"),
    ("2101", "Output SGST", "liability"),
    ("2102", "Output IGST", "liability"),
    ("2200", "TDS Payable", "liability"),
    ("2300", "Customer Advances", "liability"),
    ("3000", "Owner's Capital", "equity"),
    ("3100", "Retained Earnings", "equity"),
    ("3200", "Opening Balance Equity", "equity"),
    ("4000", "Sales", "income"),
    ("4100", "Shipping Income", "income"),
    ("4200", "Discount Received", "income"),
    ("4900", "Round Off", "income"),
    ("5000", "Cost of Goods Sold", "expense"),
    ("5100", "Rent", "expense"),
    ("5110", "Salaries", "expense"),
    ("5120", "Electricity", "expense"),
    ("5130", "Internet", "expense"),
    ("5140", "Transportation", "expense"),
    ("5150", "Office Expenses", "expense"),
    ("5160", "Repairs", "expense"),
    ("5170", "Marketing", "expense"),
    ("5190", "Other Expenses", "expense"),
    ("5200", "Inventory Adjustments", "expense"),
    ("5210", "Purchase Charges", "expense"),
    ("5300", "Discount Allowed", "expense"),
]


def seed_chart_of_accounts(db: Session) -> None:
    """Idempotent: creates missing system accounts, never overwrites existing."""
    existing = set(db.scalars(select(Account.code)))
    for code, name, type_ in CHART:
        if code not in existing:
            db.add(Account(code=code, name=name, type=type_, is_system=True))
    db.flush()
