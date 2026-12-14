# GST Ledger + Cash In/Out Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Accounts → GST (monthly summary per head, documents, record GST payment) and Accounts → Cash & bank (period cash/bank book with running balance).

**Architecture:** New `app/gst` module (report service + `GstPayment` document with journal) and `app/cash_report` read-only module, both computing from `journal_lines`; Business summary extended with GST payments; two CRM pages under Accounts.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, pytest + testcontainers; React 19/TS, TanStack, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-14-gst-ledger-cash-report-design.md`

## Global Constraints
- Worktrees `erp-api-rounds` / `erp-crm-rounds` only (branch `feat/accounting-rounds`); never the main trees; never alembic/scripts against the shared dev DB.
- Migration `0029_gst_payments.py`, revision "0029", down_revision "0028".
- GST payment number `GSTP/26-27/00001` (doc type `gst_payment`); journal `source_type='gst_payment'`: Dr 2100/2101/2102 (+ cess output account if seeded) / Cr 1000 (mode cash) or 1010 (other modes); cancel reverses dated IST today.
- Permissions: GST page and Cash & bank page `reports.view`; record GST payment `gst.create`; cancel `gst.delete`; `gst` joins IN_USE_MODULES.
- Heads: CGST 2100/1300, SGST 2101/1301, IGST 2102/1302, Cess (output if seeded)/1303.
- Rule: available = collected − paid on purchases − credit in − paid to government (pooled across heads); to_pay = max(0, available); credit carried = max(0, −available). Business summary uses the same function.
- Labels exactly: "Collected on sales", "Paid on purchases", "Paid to government", "Credit brought forward", "To pay", "Credit carried forward", "Opening balance", "Money in", "Money out", "Closing balance", "Running balance".
- Commit trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`; never stage `.env`, `.env.example`, `.claude/`, `.superpowers/`, `docs/STATUS.md`.
- API checks: `STORAGE_BACKEND=local uv run pytest -q`, ruff, export openapi. CRM: `OPENAPI_PATH=../erp-api-rounds/openapi.json pnpm gen:api`; vitest, build, lint.

## Review Focus
1. A GST payment for November recorded in December reduces November's to-pay (by `for_month`, not payment date) and the carry into December.
2. Quarter/FY periods add months correctly; credit brought forward is the carry into the period's first month.
3. Cash report opening balance = Σ all lines before `from`; closing = opening + in − out = account balance at `to`.
4. Reversed (cancelled) documents appear as opposite rows in the period they were reversed, and the running balance stays right.
5. Credit / debit notes appear in the GST document list as negative collected / paid.

---

### Task 1: GST payments — schema 0029, service, API, journal
**Files:** `alembic/versions/0029_gst_payments.py`, `app/gst/{__init__,models,service,schemas,router}.py`, posting (+backfill), labels, rbac, numbering, `openapi.json`. Test `tests/test_gst_payments.py`.
**Produces:** `GstPayment` (number, for_month 'YYYY-MM' as date first-of-month, paid_on, mode, reference, cgst, sgst, igst, cess, total, status confirmed|cancelled, cancel fields, audit). `POST /gst-payments`, `POST /gst-payments/{id}/cancel`, `GET /gst-payments` (from, to, status), `GET /gst-payments/{id}`.
- [ ] Tests: create posts journal per head; cancel reverses; bank vs cash; future date refused; for_month after paid_on month refused? (no — allowed only ≤ current month); permissions; backfill → commit `feat(api): gst payments`.

### Task 2: GST report API + Business summary update
**Files:** `app/gst/report.py` (pure month-walk function shared with business summary), `app/gst/router.py` (`GET /gst-report?period=month|quarter|fy&month=YYYY-MM`, `GET /gst-report.csv`), `app/business_summary/service.py` (use shared function; add `paid_to_govt` per month). Tests `tests/test_gst_report.py`, update `tests/test_business_summary.py`.
**Produces:** `{period {from,to,label}, heads [{head, collected, paid, paid_to_govt}], credit_in, available, to_pay, credit_carried, months [...], documents [{date, kind, label, source_type, source_id, party, gstin, taxable, cgst, sgst, igst, cess, total, group}]}`.
- [ ] Tests RF1, RF2, RF5, CSV, permission → commit `feat(api): gst report`.

### Task 3: Cash in/out report API
**Files:** `app/cash_report/{__init__,service,schemas,router}.py` (`GET /cash-report?from&to&account=cash|bank|both`, `.csv`). Test `tests/test_cash_report.py`.
**Produces:** `{from, to, account, opening, money_in, money_out, closing, by_kind [{kind, label, money_in, money_out}], rows [{date, label, source_type, source_id, party, account, money_in, money_out, balance}]}`.
- [ ] Tests RF3, RF4, by_kind, CSV, permission → commit `feat(api): cash in/out report`.

### Task 4: CRM — GST page + record GST payment
**Files:** `src/api/gst.ts`, `src/routes/accounts/gst.tsx` (+ record dialog, payments list section) + tests; nav Accounts → GST (`reports.view`); business summary GST table adds "Paid to government"; journals `sourceHref` for `gst_payment` (to the GST page).
- [ ] → commit `feat(crm): gst page`.

### Task 5: CRM — Cash & bank page
**Files:** `src/api/cashReport.ts`, `src/routes/accounts/cash.tsx` + tests; nav Accounts → Cash & bank (`reports.view`); business summary "See all" link.
- [ ] → commit `feat(crm): cash and bank report`.

### Final
- [ ] Whole-branch review; one fix wave; verify on `erp_rounds`.

## Execution notes
- API: 09f6445 GST payments (0029, GSTP numbering, journal Dr 2100/2101/2102 / Cr 1000 or 1010) · 6e2f16c GST report + b4b6bc4 fix (one month-walk shared with Business summary; period header follows the months; future-dated non-payment entries ignored) · db0dd10 cash in/out report · a259c14 final-review fixes (walk from the earliest GST month so March credit reaches April; payments list by for_month; "Cancelled:" labels on reversal rows; cash `to` clamped to today; schema names Gst*/RecentCashRow/CashReportRow; line order by line_no). Full suite 1319 passed.
- CRM: e0668c4 GST page · ffa680c Cash & bank page · 6ad3905 final fixes (payments card only with gst.view; payments by for_month; "Collected on sales"; To max today). Vitest 765.
- My calls: GST payment counts in its for_month; output cess always 0 (no output cess account); credit pooled across heads, set-off order left to filing; overpaying a month is allowed and becomes credit; cash report capped at 5,000 rows with totals still complete; journal link for a GST payment opens the GST page without a month.
- Verified on copy DB `erp_rounds` (0029; backfill dry run balanced 163,946.20): Dec to pay 132.10 → GSTP/26-27/00001 ₹100 cash → to pay 32.10, cash closing 12,700 → 12,600 with a "GST paid" row; cancel restored both with a "Cancelled:" row.

## Follow-ups
- Per-bank-account balances (receipts/payments don't record which bank account yet).
- CSV marker when the cash report is cut at 5,000 rows.
- Head-wise set-off (IGST first, etc.) if the owner wants filing-ready figures.
