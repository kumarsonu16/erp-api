# Company bank accounts — design (short)

Approved by owner 2026-12-14 ("sounds good … do all changes by yourself").

## Intent
The company will hold several bank accounts. Settings needs a **Bank accounts**
section: many accounts, each Savings or Current, exactly one Default, and any
number of UPI IDs per account. Today one account + one UPI live on the company
profile and print on every tax invoice.

## Goals
- Settings → Bank accounts: list (name, bank, ••last 4, type, UPI IDs, Default badge,
  Inactive), add / edit / make default / deactivate / reactivate / delete-if-unused.
- Account: holder name, bank, account number (confirm field in the form), IFSC
  (validated), branch, type savings|current, optional nickname, UPI list with one
  marked "print on invoice".
- Rules: one active default; first account becomes default; making another default
  moves the badge; the default cannot be deactivated (make another default first).
- Company profile bank fields move into this section (migration copies them).
- Tax invoices: new drafts use the default account; the invoice editor can pick
  another active account; issue freezes the chosen account in `seller_snapshot`
  (same keys as before + `bank_account_type`). Issued invoices never change.

## Non-goals (later round)
Tracking which account each receipt/payment uses, per-account ledger accounts
under 1010, per-account balances.

## Approaches
1. **Printing only (picked)** — accounts are master data; invoices reference one.
2. Per-account money tracking — each account a ledger account, payments pick one.
   Bigger; deferred, fits the Business summary round.

## Builder's calls
- Tables `company_bank_accounts`, `company_bank_upis` (migration 0026); partial
  unique index = one default; unique UPI id; company_profile bank columns dropped
  after copying (downgrade copies the default back).
- API under `/api/crm/company/bank-accounts`; read = any signed-in user (the
  invoice editor needs the list; the profile was readable the same way), write =
  `settings.edit`. Delete refused once any invoice references the account.
- `sales_invoices.bank_account_id` (nullable FK). Null on a draft = use the default
  at issue. A deactivated chosen account blocks issue with a clear message.
- Migrated account gets type "current" (unknown before) — owner to check.
