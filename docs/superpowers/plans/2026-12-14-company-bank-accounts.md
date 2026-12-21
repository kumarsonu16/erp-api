# Company bank accounts — plan (small round)

Spec: `../specs/2026-12-14-company-bank-accounts-design.md`. Built 2026-12-14 overnight on `feat/accounting` (owner asleep; asked to "do all changes by yourself").

## Tasks
1. Models `CompanyBankAccount` / `CompanyBankUpi`; `SalesInvoice.bank_account_id`; drop bank columns from `CompanyProfile`.
2. Migration 0026: create tables (one-default partial unique index, IFSC/type checks, unique UPI id, one primary UPI per account), copy the profile's bank details into a default "current" account, drop profile columns; downgrade copies the default back.
3. Service `app/company/bank_accounts.py` + routes under `/api/crm/company/bank-accounts` (list/get: any user; create/update/make-default/deactivate/activate/delete: `settings.edit`), audit rows `bank_account.*`.
4. Invoices: `InvoiceIn.bank_account_id` (must be active), view gives `bank_account_id` + `bank_account_label`; issue checks the pick early, falls back to the default, stores the used id and freezes bank fields (+ `bank_account_type`) in `seller_snapshot`; draft PDF uses the pick/default; PDF prints "(Current)/(Savings)" after the account number.
5. CRM: Settings → Bank accounts page (list, add/edit dialog with confirm account number and UPI list + "Print on invoices" radio, make default, deactivate/reactivate, delete when unused); Company profile loses bank fields (link to the new page); invoice editor bank picker; invoice detail shows the account.
6. Tests: `tests/test_company_bank_accounts.py` (API rules, invoice pick, migration up/down); existing PDF/snapshot/schema tests moved to accounts; CRM `bankAccounts.test.tsx`, company page and invoice editor tests.

## Execution notes
- Built inline (not subagent-per-task: small round), then one independent review pass.
- Review fixes: advisory lock for writes (also covers the first account), FOR SHARE on invoice reads, issued invoices never show today's default, draft bank choice audited, per-UPI 422s shown inline, editor fallback option, migration normalises the account number and links old issued invoices to the copied account.
- API 1163 passed / 2 skipped (one roles-catalog test failed once while another session committed mid-run; passes on rerun); CRM 675 passed, build ok, lint 0 errors.
- Dev DB backed up to `var/backups/erp-before-0026-2026-12-14.dump`, migrated to 0026. The dev profile had no bank details, so no account was created — add them in Settings → Bank accounts.

## Follow-ups
- Per-account money tracking (which account a receipt/payment used, ledger account per bank under 1010, balances) — planned with the Business summary round.
- Proforma (later) should reuse the same picker.
