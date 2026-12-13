# Journal Posting Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every existing money event (purchase, opening stock, sales invoice, customer receipt/refund and every advance↔invoice move) posts a balanced journal in the same transaction, every cancel posts a reversal, history is backfilled, and the entries are visible in the CRM.

**Architecture:** New `app/accounting/posting.py` holds one function per business event, built on the existing `post_journal` / `reverse_journal`. Existing service functions call it at the end of their state change, after all their row locks (the journal counter is always the last lock). Customer money uses Customer Advances (2300): receipts and refunds post at document level; `allocations.add`/`move` post a 2300↔1100 entry when money lands on or leaves an invoice. A re-runnable backfill script replays history. The CRM gets Accounts → Journals and an "Accounting entries" panel.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic (0024), pytest + testcontainers; React 19/TS, TanStack Router/Query, Vitest, redesign primitives in `src/components/app/`.

**Spec:** `docs/superpowers/specs/2026-12-13-journal-posting-design.md`

## Global Constraints
- Branch `feat/journal-posting` in erp-api and erp-crm (from `r1a-foundation`). Commit trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage `erp-api/.env`, `erp-crm/.env.example`, `docs/STATUS.md`, `.superpowers/`, `.claude/`.
- API commands: `STORAGE_BACKEND=local uv run pytest -q`, `uv run ruff check . && uv run ruff format --check .`; after schema changes `STORAGE_BACKEND=local uv run python scripts/export_openapi.py openapi.json` then `pnpm gen:api` in erp-crm. Never run alembic or the backfill against the dev DB inside a task (final step only, after a backup).
- CRM commands: `pnpm exec vitest run --dir src --testTimeout=30000 && pnpm build && pnpm lint` (0 errors).
- Money: `Decimal`, 2 dp. Every entry balances (the engine refuses otherwise).
- Accounts (codes exactly): 1000 Cash in Hand, 1010 Bank Accounts, 1100 Accounts Receivable, 1200 Inventory, 1300/1301/1302 Input CGST/SGST/IGST, **1303 Input Cess (new, asset)**, 2000 Accounts Payable, 2100/2101/2102 Output CGST/SGST/IGST, 2300 Customer Advances, 3200 Opening Balance Equity, 4000 Sales, 4900 Round Off, 5000 Cost of Goods Sold, **5210 Purchase Charges (new, expense)**.
- Mode → account: `cash` → 1000; `upi`, `bank_transfer`, `cheque` → 1010.
- Party: lines on 1100 and 2300 carry `party_type='customer'`; lines on 2000 carry `party_type='vendor'`; no party on other lines.
- `source_type` values exactly: `purchase_invoice`, `opening_stock`, `sales_invoice`, `sales_invoice_cost`, `customer_payment`, `customer_refund`, `payment_move`.
- Dates: originals take the document date; reversals the cancel date (IST today; backfill: `cancelled_at` as IST date); moves per the spec rule (`auto_issue` → invoice date, applied with a new receipt → `payment_date`, else IST today).
- Lock order: posting happens after the business function has taken all its row locks. In `invoices.issue`/`cancel` post after the payment hooks.
- `posted_by`: the actor, or when the actor is `None` the oldest active superadmin (`system_actor`).
- Posting is in the caller's transaction: if posting raises, the business action rolls back.
- Narrations name the document number and party, e.g. `Purchase PI/26-27/00003 — Acme Traders (bill 1234)`, `Sales invoice INV/26-27/00004 — Ravi Kumar`, `Cost of goods INV/26-27/00004`, `Receipt RCPT/26-27/00002 — Ravi Kumar`, `Advance applied to INV/26-27/00004 (RCPT/26-27/00002)`.
- CRM screens use the redesign primitives (PageHeader, filter bar like SalesListFilters, TableStateRows, sheet). `journals.view` gates everything.

## Review Focus
1. A purchase whose stored grand total doesn't equal the sum of its parts (extracted bill) — entry still balances, difference on 4900 (test in Task 2).
2. An invoice issued with a back-dated `invoice_date` in the previous FY with an order advance — sale, cost and the advance move all dated the invoice date and numbered in that FY's JV series (test in Task 3).
3. Invoice cancel on an order that was already closed (money goes to credit) — 1100/2300 identities still hold per customer (test in Task 4).
4. Posting fails (e.g. account 1200 deactivated) — the confirm/issue/receipt rolls back: no stock movement, no allocation, no number consumed (test in Task 2, Task 4).
5. Cancelling a document that has no journal (dev data before backfill) — cancel succeeds, no reversal, a warning is logged (test in Task 2).

---

### Task 1: Accounts, migration 0024, posting core

**Files:**
- Create: `app/accounting/posting.py`, `alembic/versions/0024_journal_posting.py`
- Modify: `app/accounting/seed.py` (add 1303, 5210 to `CHART`), `app/rbac/permissions.py` (`journals` into `IN_USE_MODULES`)
- Test: `tests/test_posting_core.py`

**Interfaces:**
- Produces (in `app/accounting/posting.py`):
  - `SOURCE_TYPES: tuple[str, ...]` (the seven values above)
  - `cash_account(mode: str) -> str`
  - `system_actor(db: Session) -> User` (oldest active superadmin; `RuntimeError` if none)
  - `post(db, *, entry_date: date, narration: str, lines: list[LineIn], actor: User | None, source_type: str, source_id: uuid.UUID) -> JournalEntry` — drops zero lines, resolves the actor, calls `post_journal`
  - `original_entry(db, source_type: str, source_id: uuid.UUID) -> JournalEntry | None` (the non-reversal entry)
  - `reverse_source(db, source_type: str, source_id: uuid.UUID, *, actor: User | None, reason: str, entry_date: date | None = None) -> JournalEntry | None` — reverses the original if present and not yet reversed; returns `None` and logs a warning when there is none
- Migration 0024: inserts accounts 1303/5210 if missing (`is_system=true`), index `ix_journal_entries_source (source_type, source_id)`.

- [ ] **Step 1: Write failing tests** `test_new_accounts_seeded` (codes 1303 asset, 5210 expense exist after `seed_chart_of_accounts`), `test_cash_account` (`cash`→`1000`, `upi`/`bank_transfer`/`cheque`→`1010`, unknown → `ValueError`), `test_post_drops_zero_lines_and_uses_system_actor` (actor `None` → `posted_by_id` = superadmin id; a zero line is not stored), `test_reverse_source_once` (second call returns `None`, no new entry), `test_reverse_source_missing_logs_warning` (`caplog` has a warning, returns `None`), `test_migration_0024_up_down_up`, `test_journals_in_use_module`.
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_posting_core.py -q` → FAIL.
- [ ] **Step 3: Implement** the above. `reverse_source` skips an already-reversed original (idempotent).
- [ ] **Step 4: Run** the tests → PASS; full suite green.
- [ ] **Step 5: Commit** `feat(api): journal posting core and accounts 1303/5210 (0024)`.

### Task 2: Purchase invoice and opening stock posting

**Files:**
- Modify: `app/accounting/posting.py`, `app/purchases/service.py` (`_apply_confirm` end; `cancel_invoice`; check `cancel_and_correct` reverses exactly once), `app/opening_stock/service.py` (`confirm_entry`, `cancel_entry`)
- Test: `tests/test_posting_purchases.py`

**Interfaces:**
- Consumes: Task 1 `post`, `reverse_source`.
- Produces: `post_purchase_invoice(db, inv: PurchaseInvoice, actor: User | None) -> JournalEntry`; `post_opening_stock(db, entry: OpeningStockEntry, actor: User | None) -> JournalEntry`.

Purchase entry (date `invoice_date`): Dr 1200 = Σ line `taxable`; Dr 1300/1301/1302 = header `cgst`/`sgst`/`igst`; Dr 1303 = Σ line `cess`; Dr 5210 = header `other_charges`; Cr 2000 (vendor) = `grand_total`; 4900 takes `grand_total − (all debits)`: positive → Dr, negative → Cr. Opening stock (date `entry_date`): Dr 1200 / Cr 3200, value = Σ line qty × unit_cost rounded to paise. Cancels: `reverse_source(..., reason=cancel reason)`.

- [ ] **Step 1: Write failing tests** using `tests/purchase_fixtures.py`: `test_confirm_posts_purchase_entry` (intra-state bill: lines 1200 10000.00, 1300 900.00, 1301 900.00, 2000 Cr 11800.00 with vendor party, dated invoice date), `test_igst_cess_other_charges` (1302, 1303, 5210 lines present), `test_round_off_signs` (round_off +0.40 → Dr 4900 0.40; −0.40 → Cr 4900 0.40), `test_header_total_mismatch_balances_via_round_off` (Review Focus 1), `test_cancel_reverses_purchase` (reversal dated today, `reversed_by_id` set, Σ 1200 = 0), `test_cancel_and_correct_one_reversal_one_new_entry`, `test_cancel_without_journal_succeeds_and_warns` (Review Focus 5), `test_posting_failure_rolls_back_confirm` (deactivate 1200 → confirm raises, invoice still draft, no stock movement, no PI number used — Review Focus 4), `test_opening_stock_confirm_and_cancel`.
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_posting_purchases.py -q` → FAIL.
- [ ] **Step 3: Implement** the two functions and the four call sites (post after stock/number writes; reversal after stock removal).
- [ ] **Step 4: Run** the tests → PASS; full suite green (existing purchase/opening-stock tests unchanged).
- [ ] **Step 5: Commit** `feat(api): post purchase and opening stock journals`.

### Task 3: Sales invoice posting

**Files:**
- Modify: `app/accounting/posting.py`, `app/invoices/service.py` (`issue`, `cancel` — after the payment hooks)
- Test: `tests/test_posting_sales.py`

**Interfaces:**
- Consumes: Task 1.
- Produces: `post_sales_invoice(db, inv: SalesInvoice, actor: User | None) -> tuple[JournalEntry, JournalEntry | None]` (sale, cost; cost `None` when Σ qty × `unit_cost` rounds to 0).

Sale (`sales_invoice`, date `invoice_date`): Dr 1100 (customer) = `grand_total`; Cr 4000 = `taxable_total`; Cr 2100/2101/2102 = `cgst_total`/`sgst_total`/`igst_total`; 4900 balances: positive round-off → Cr, negative → Dr. Cost (`sales_invoice_cost`, same date): Dr 5000 / Cr 1200 = Σ line qty × `unit_cost` rounded to paise. Cancel: `reverse_source` for both types.

- [ ] **Step 1: Write failing tests** using `tests/helpers_sales.py`: `test_issue_posts_sale_and_cost` (exact lines for a 2-line intra-state invoice; cost = Σ qty × unit_cost), `test_igst_invoice`, `test_round_off_signs`, `test_zero_cost_skips_cost_entry`, `test_cancel_reverses_both`, `test_backdated_previous_fy_issue` (invoice dated in FY 25-26 with an order advance: sale, cost and the advance move entry dated the invoice date, numbers `JV/25-26/…` — Review Focus 2; the move entry part goes green after Task 4, mark it `xfail(strict=True)` until then), `test_issue_failure_rolls_back` (deactivate 4000 → issue raises; invoice still draft, stock unchanged, no INV number used).
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_posting_sales.py -q` → FAIL.
- [ ] **Step 3: Implement** and call after `hooks.on_invoice_issued` / `hooks.on_invoice_cancelled`.
- [ ] **Step 4: Run** → PASS (except the strict xfail); full suite green.
- [ ] **Step 5: Commit** `feat(api): post sales invoice and cost of goods journals`.

### Task 4: Customer money — receipts, refunds, moves

**Files:**
- Modify: `app/accounting/posting.py`, `app/payments/allocations.py` (`add`, `move`, `spill` gain `entry_date: date | None = None`; post the move entry after the `PaymentAllocationMove` flush), `app/payments/service.py` (`record_receipt` passes `payment_date` to `add` and posts the receipt; `cancel_payment` reverses the receipt after its moves; `record_refund` posts after its moves; `cancel_refund` reverses), `app/payments/hooks.py` (`on_invoice_issued` passes `inv.invoice_date` to the spill onto the invoice)
- Test: `tests/test_posting_payments.py`

**Interfaces:**
- Consumes: Task 1; Task 3's sale entry for the flow tests.
- Produces: `post_receipt(db, p: CustomerPayment, actor) -> JournalEntry` (Dr cash/bank / Cr 2300, date `payment_date`); `post_refund(db, r: CustomerPayment, actor) -> JournalEntry` (Dr 2300 / Cr cash/bank by the refund's mode); `post_move(db, mv: PaymentAllocationMove, *, customer_id: uuid.UUID, entry_date: date, actor) -> JournalEntry | None`.

`post_move` rule (`from` → `to`): invoice on exactly one side posts; `to` = invoice → Dr 2300 / Cr 1100; `from` = invoice (to order, credit or NULL) → Dr 1100 / Cr 2300; everything else → `None`.

- [ ] **Step 1: Write failing tests** `test_receipt_cash_and_bank`, `test_receipt_applied_to_invoice_dated_payment_date` (receipt dated 3 days ago applied to an invoice: move entry dated the receipt date), `test_auto_issue_move_dated_invoice_date`, `test_order_credit_moves_post_nothing`, `test_refund_and_cancel_refund`, `test_cancel_payment_on_invoice` (move Dr 1100 / Cr 2300 then receipt reversal), `test_identities_through_owner_flow` (receipt advance → issue auto-pay → Close remaining → apply credit to new invoice → refund → cancel refund → invoice cancel on closed order (Review Focus 3) → cancel payment; after every step for the customer: Σ2300 credit − debit = `customer_advance` + `customer_credit`, Σ1100 debit − credit = `customer_outstanding`, and global Σ Dr = Σ Cr), `test_receipt_posting_failure_rolls_back` (deactivate 2300 → record raises; no payment, no RCPT number), `test_concurrent_issue_and_receipt_no_deadlock` (two threads/sessions: issue an invoice on an order with an advance while recording a receipt for the same customer applied to another invoice; both commit within 10 s). Remove the Task 3 xfail.
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_posting_payments.py tests/test_posting_sales.py -q` → FAIL.
- [ ] **Step 3: Implement.** In `add`/`move`, customer id comes from the locked payment; date = `entry_date or today_ist()`.
- [ ] **Step 4: Run** → PASS; full suite green (all existing payments tests unchanged).
- [ ] **Step 5: Commit** `feat(api): post customer receipt, refund and advance journals`.

### Task 5: Backfill script

**Files:**
- Create: `scripts/backfill_journals.py`
- Modify: `app/accounting/posting.py` (`backfill(db, actor: User | None, *, dry_run: bool = False) -> BackfillReport`)
- Test: `tests/test_backfill_journals.py`

**Interfaces:**
- Consumes: Tasks 2–4 posting functions.
- Produces: `BackfillReport` dataclass (`posted: dict[str, int]`, `reversed: dict[str, int]`, `skipped: int`, `total_debit: Decimal`, `total_credit: Decimal`); CLI `uv run python scripts/backfill_journals.py [--dry-run] [--as EMAIL]` printing the report.

Walks, oldest first: confirmed/cancelled purchase invoices, confirmed/cancelled opening stock, issued/cancelled sales invoices, receipts/refunds (any status), then `PaymentAllocationMove` by `seq`; interleaved by date so reversals land after originals. Skips any source with an existing original entry. Cancelled documents get the reversal dated `cancelled_at` (IST). Move dates: `auto_issue` → the target invoice's `invoice_date`; `manual` from NULL → the payment's `payment_date`; else `created_at` (IST). One commit per document (`--dry-run` rolls back).

- [ ] **Step 1: Write failing tests**: build history with posting disabled (monkeypatch the posting functions to no-ops) covering every document type incl. cancelled ones and moves, then `test_backfill_matches_live_posting` (account balances per customer/vendor after backfill equal those from running the same history with posting on), `test_backfill_twice_posts_nothing`, `test_dry_run_writes_nothing`, `test_balanced_totals`.
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_backfill_journals.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS; full suite green.
- [ ] **Step 5: Commit** `feat(api): journal backfill script`.

### Task 6: Journals API

**Files:**
- Modify: `app/accounting/router.py` (+ schemas there or a new `app/accounting/schemas.py`), `openapi.json`
- Test: `tests/test_journals_api.py`

**Interfaces:**
- Produces:
  - `GET /journals` → `JournalPage { items: JournalSummary[], total: int }`; query `date_from`, `date_to`, `account_code`, `source_type`, `source_id`, `invoice_id`, `payment_id`, `q` (number/narration, case-insensitive), `page` (1-based), `page_size` (default 50, max 200); newest first (`entry_date desc, number desc`). `JournalSummary`: `id, number, entry_date, narration, source_type, source_id, source_label (document number or null), total (Σ debit, string money), reverses_id, reversed_by_id`.
  - `invoice_id` returns the invoice's `sales_invoice`/`sales_invoice_cost` entries + `payment_move` entries whose move touches it; `payment_id` returns its `customer_payment`/`customer_refund` entries + its moves' entries. Each includes reversals.
  - `GET /journals/{id}` lines gain `account_code, account_name, party_type, party_id, party_name`, plus top-level `source_label`.
  - Both behind `journals.view`.

- [ ] **Step 1: Write failing tests** `test_list_filters` (each filter alone), `test_invoice_and_payment_filters`, `test_paging_and_order`, `test_detail_has_names`, `test_requires_journals_view` (403 for Sales Executive).
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_journals_api.py -q` → FAIL.
- [ ] **Step 3: Implement**; resolve `source_label`/`party_name` in batched queries per page (no per-row queries).
- [ ] **Step 4: Run** → PASS; export `openapi.json`; full suite + ruff green.
- [ ] **Step 5: Commit** `feat(api): journals list and detail with names`.

### Task 7: CRM — Accounts → Journals

**Files:**
- Create: `src/api/journals.ts`, `src/routes/accounts/journals/index.tsx`, `src/routes/accounts/journals/search.ts`, `src/routes/accounts/journals/JournalSheet.tsx`, tests beside them
- Modify: `src/api/schema.d.ts` (`pnpm gen:api`), `src/router.tsx`, `src/layout/nav.ts` (new "Accounts" group, item Journals `/accounts/journals`, icon `BookOpen`, perm `journals.view`), `src/layout/CommandPalette.tsx` and breadcrumbs if they list routes

**Interfaces:**
- Consumes: Task 6 endpoints.
- Produces: `useJournals(params)`, `useJournal(id)`, `useJournalsFor({ sourceType, sourceId } | { invoiceId } | { paymentId })` in `src/api/journals.ts`; `JournalSheet({ id, onClose })`; `sourceHref(source_type, source_id)` → the document route (`payment_move` → none) and `SOURCE_LABELS` (`Purchase`, `Opening stock`, `Sales invoice`, `Cost of goods`, `Receipt`, `Refund`, `Advance move`).

- [ ] **Step 1: Write failing tests**: list renders rows (number, date, narration, source link, total with `formatInr`, "Reversed"/"Reversal" badges); filters write to the URL search; row click opens the sheet with lines (account `code name`, party, Dr, Cr, totals) and a link to the reversal/reversed entry; nav item hidden without `journals.view`.
- [ ] **Step 2: Run** `pnpm exec vitest run --dir src/routes/accounts` → FAIL.
- [ ] **Step 3: Implement** following `src/routes/sales/payments/` (list + search + filter bar).
- [ ] **Step 4: Run** the CRM commands → green.
- [ ] **Step 5: Commit** `feat(crm): Accounts → Journals list and entry sheet`.

### Task 8: CRM — "Accounting entries" panel on documents

**Files:**
- Create: `src/components/app/AccountingEntriesPanel.tsx` (+ test)
- Modify: purchase invoice detail (`src/routes/purchases/…`), opening stock detail, sales invoice detail, payment detail

**Interfaces:**
- Consumes: Task 7 `useJournalsFor`, `JournalSheet`.
- Produces: `AccountingEntriesPanel(props: { sourceType: string; sourceId: string } | { invoiceId: string } | { paymentId: string })` — collapsed by default, fetches only when opened, renders nothing without `journals.view`; rows open `JournalSheet`.

- [ ] **Step 1: Write failing tests**: hidden without permission; collapsed doesn't fetch; opened lists entries; on each of the four pages the panel appears with the right props.
- [ ] **Step 2: Run** the panel and page tests → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the CRM commands → green.
- [ ] **Step 5: Commit** `feat(crm): accounting entries panel on documents`.

### Final

- [ ] Whole-branch review (API + CRM).
- [ ] Manual check on a copy of the dev DB: migrate to 0024, `backfill_journals.py --dry-run` then for real; Journals list totals balance; open a purchase, an invoice and a receipt and check their panels; run the owner payment scenario once more and watch the entries appear; drop the copy.
- [ ] Back up the dev DB, migrate to 0024, run the backfill. Update `docs/STATUS.md` (uncommitted), fill Execution notes and Follow-ups below.

## Execution notes
- Built subagent-driven, 2026-12-13: API Tasks 1–6 (026e3fd..d328ee1), CRM Tasks 7–8 (21b25a8..aa9efe0), each task reviewed; review fix rounds on Tasks 2, 5, 6, 8.
- Rulings: a zero-value opening stock / purchase / invoice posts no journal (a zero entry can't balance) and still confirms/cancels; the journals list pages with `limit`/`offset` (default 50, max 200) like the other document lists, not `page`/`page_size`; `GET /journals/{id}` carries `total` so the entry sheet shows a server figure; `journals` added to the in-use modules (roles screen); a review finding that invoice cancel could post a "None" reversal reason was rejected (cancel already refuses an empty reason with 422).
- Receipts post their own entry before their allocation moves (the only locks after the journal counter are the new payment's own rows, so no deadlock); confirmed by the Task 4 review.
- Backfill orders events by (date, phase: originals → moves → reversals); reversals are dated the IST date of `cancelled_at`; skip is per source, so partly posted history is completed without doubling.
- Final review → fix wave 97d529d (API) + dc87b38 (CRM): every document action that posts or reverses entries refreshes the `journals` queries; purchase posting tolerates a missing grand total.
- Manual check on a copy of the dev DB: migrated to 0024, `--dry-run` then real backfill (9 posted, 2 reversed, Σ Dr = Σ Cr = ₹1,12,044.00), second run posted nothing; Customer Advances ₹10,000 = advance + credit held; Receivable ₹0 = issued invoices ₹18,880 − money on invoices ₹18,880; Inventory ₹2,966.10 = stock value. Copy dropped.
- Dev DB backed up to `var/backups/erp-before-0024-2026-12-13.dump`, migrated to 0024 and backfilled (same figures).
- Final: API 1039 passed / 2 skipped, CRM 603 passed.

## Follow-ups
- Purchase grand-total mismatch is posted to Round Off without a cap; consider blocking confirm when it exceeds ₹1.
- Stock cost is `taxable/qty` rounded to 4 dp, so Inventory (1200) can differ from stock value by paise over time; a reconciliation check belongs in round 4 (stock report).
- Other charges/freight go to 5210 and are not in stock cost; revisit if landed cost is wanted.
- One bank account (1010) for all non-cash modes; multiple banks come with account management.
- Advance-move journal rows can't be opened from the Journals list (`source_id` is the move id); return the payment id for move entries and link to the payment.
- Journals date filter reuses the sales ranges; add "This month" and "This FY" for accountants.
- The concurrency test covers invoice issue + receipt; add apply credit as the spec asked (same lock order by reading, low risk).
- Two older committed-DB race tests (payments overpay, credit lock) and the serial race test run with posting switched off; the new posting-on concurrency test covers the journal counter.
- Purchase mutations' journal refresh has no CRM test (the shared helpers do).
- No manual journal entry screen, vendor payments or ledgers yet — next rounds.
