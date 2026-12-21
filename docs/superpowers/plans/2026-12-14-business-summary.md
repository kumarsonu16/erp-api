# Business Summary Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A plain-language Accounts → Business summary page: customers owe you, you owe suppliers, GST this month, cash & bank, GST by month, recent cash & bank entries — all from the books.

**Architecture:** One read-only API endpoint in a new `app/business_summary` module computing from `journal_lines` and reusing the Payables/Receivables `summary` helper; one CRM page under Accounts.

**Tech Stack:** FastAPI, SQLAlchemy 2, pytest + testcontainers; React 19/TS, TanStack Router/Query, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-14-business-summary-design.md`

## Global Constraints
- Branch `feat/accounting` (erp-api, erp-crm). Trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage `docs/STATUS.md`, `.superpowers/`, `.claude/`, `.env`, `erp-crm/.env.example`. Never run alembic/scripts against the dev DB.
- API: `STORAGE_BACKEND=local uv run pytest -q`, `uv run ruff check . && uv run ruff format --check .`, re-export `STORAGE_BACKEND=local uv run python scripts/export_openapi.py openapi.json`. CRM: `pnpm gen:api`, `pnpm exec vitest run --dir src --testTimeout=30000 && pnpm build && pnpm lint`.
- Money as Decimal 2 dp server-side; CRM shows server figures (`formatInr`/existing formatters).
- No Debit/Credit wording. Labels exactly: "Customers owe you", "You owe suppliers", "GST this month", "Cash & bank", "GST by month", "Cash & bank — recent", "to pay", "credit carried forward", "Collected", "Paid on purchases", "In", "Out".
- Accounts: cash 1000, bank 1010; output GST 2100/2101/2102; input GST 1300/1301/1302/1303. FY = Apr–Mar; "today" = IST.
- Permission `reports.view`; `reports` added to IN_USE_MODULES.

## Review Focus
1. Credit carried in from before the FY start (input exceeded output last FY) is used against this FY's first months.
2. A cancelled sales invoice in a later month makes that month's collected negative — to pay never negative; credit grows.
3. Receivables/Payables tile figures equal the Receivables/Payables totals endpoints exactly.
4. A month with no GST lines still appears in GST by month (zeros), from April to the current month.
5. Recent cash rows for reversed receipts/payments show as Out/In correctly and the list is newest first, max 20.

---

### Task 1: API — `GET /api/crm/business-summary`

**Files:**
- Create: `app/business_summary/__init__.py`, `service.py`, `schemas.py`, `router.py`
- Modify: `app/main.py`, `app/rbac/permissions.py` (`reports` into IN_USE_MODULES), `app/accounting/router.py` (make `_source_labels` public as `source_labels` for reuse — update its callers), `openapi.json`
- Test: `tests/test_business_summary.py`

**Interfaces:**
- Consumes: `app.ledgers.service.summary(db, party_type, ...)` totals (`due`, `overdue`); `source_labels(db, entries)`.
- Produces: `business_summary(db, today: date) -> dict` with keys `as_of`, `receivables {due, overdue}`, `payables {due, overdue}`, `gst {month (YYYY-MM), collected, paid, to_pay, credit_carried}`, `cash {cash, bank}`, `gst_months [ {month, collected, paid, to_pay, credit_carried} ]` (April → current month), `recent_cash [ {date, label, source_type, source_id, account ("cash"|"bank"), money_in, money_out} ]` (newest first by entry_date then entry number, max 20). Route `GET /api/crm/business-summary` (`reports.view`).
- GST rule: per month collected = Σ(credit−debit) on 2100–2102; paid = Σ(debit−credit) on 1300–1303; credit_in for April = max(0, −Σ(all GST lines before FY start, output as credit−debit minus input as debit−credit)); available = collected − paid − credit_in; to_pay = max(0, available); credit_carried = max(0, −available); next month's credit_in = this credit_carried.
- Label: document number from `source_labels` prefixed by a plain word per source type — customer_payment "Receipt", customer_refund "Refund", vendor_payment "Payment", sales_invoice "Invoice", purchase_invoice "Bill", payment_move/vendor_payment_move "Advance applied", other → the narration.

- [ ] **Step 1: Write failing tests** `test_tiles_match_receivables_payables` (Review Focus 3), `test_cash_and_bank_balances` (cash receipt → cash, UPI vendor payment → bank negative), `test_gst_month_to_pay` (sale 18% IGST 1,800 collected, purchase input 900 → to_pay 900), `test_gst_credit_carried_forward` (input > output → credit, next month uses it), `test_gst_credit_from_previous_fy` (Review Focus 1), `test_cancel_in_later_month` (Review Focus 2), `test_all_months_listed` (Review Focus 4), `test_recent_cash_order_and_reversals` (Review Focus 5), `test_permission` (403 without `reports.view`; Accountant allowed).
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_business_summary.py -q` → FAIL.
- [ ] **Step 3: Implement** — at most one query per section; no per-row queries.
- [ ] **Step 4: Run** → PASS; full suite green; ruff; export openapi.
- [ ] **Step 5: Commit** `feat(api): business summary endpoint`.

### Task 2: CRM — Accounts → Business summary

**Files:**
- Create: `src/api/businessSummary.ts`, `src/routes/accounts/summary.tsx`, `src/routes/accounts/summary.test.tsx`
- Modify: `src/api/schema.d.ts` (`pnpm gen:api`), `src/router.tsx`, `src/layout/nav.ts` (Accounts group: "Business summary" `/accounts/summary` above Journals, perm `reports.view`; breadcrumb label; command palette entry)

**Interfaces:**
- Consumes: Task 1 endpoint.
- Produces: page with PageHeader "Business summary" (description "As of {date}"), StatGrid of four StatTiles (Receivables tile → `/sales/receivables`, Payables tile → `/purchases/payables`; GST tile shows "₹X to pay" or "₹X credit carried forward"; Cash & bank tile shows cash with "Bank ₹Y" hint), a "GST by month" table (Month · Collected · Paid on purchases · To pay · Credit carried forward), a note "GST payments to the government aren't recorded yet — 'to pay' is before any payment.", and "Cash & bank — recent" table (Date · What · Cash/Bank · In · Out) with rows linking via the Journals `sourceHref` mapping in `src/api/journals.ts` where available. Tiles hidden-link when the user lacks `payments.view` / `vendor_payments.view`.

- [ ] **Step 1: Write failing tests**: renders tiles with server figures and exact labels; GST tile wording for to-pay vs credit; tile links and their permission gating; tables render rows; nav item gated by `reports.view`; no "Debit"/"Credit " column wording.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** on redesign primitives (PageHeader, StatGrid/StatTile, table primitives, TableStateRows).
- [ ] **Step 4: Run** CRM commands → green.
- [ ] **Step 5: Commit** `feat(crm): business summary page`.

### Final
- [ ] Whole-branch review of both tasks; one fix wave if needed.
- [ ] Check the endpoint once against the dev DB read-only (no writes) and compare with Journals totals for 1000/1010/21xx/13xx.
- [ ] Update `docs/STATUS.md` (uncommitted), fill Execution notes.

## Execution notes
- API d5ef99c (10 tests), CRM d829ba7 (6 tests); both task reviews approved, no Important findings.
- Built on branch `feat/accounting-rounds` (worktrees erp-api-rounds / erp-crm-rounds) because another session had uncommitted bank-accounts work (0026) in the main trees.
- Checked on verification DB `erp_rounds` (restored from the pre-0026 backup): cash 12,700 / bank 0 match account balances; GST Nov input 3,905.70 → credit carried; Dec collected 3,330, paid −707.80 (a cancelled bill) → to pay 132.10 — matches journal sums by month.

## Follow-ups
- `business_summary(today)` doesn't pass `today` into the ledger summary (overdue always uses real today).
- Tiles show "—" without a message when the request fails (tables show the error).
- GST payments to the government need an entry screen (round 6).
