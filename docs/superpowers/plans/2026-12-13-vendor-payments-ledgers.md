# Vendor Payments and Party Ledgers Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record vendor payments tied to bills (advance, part, full), settle bills/invoices for less, optional opening balances, and give every vendor and customer a ledger with a PDF statement plus Payables/Receivables summaries — all read from the journal lines.

**Architecture:** New `app/vendor_payments` module mirroring `app/payments` (payments, allocations, append-only moves, hooks into purchase confirm/cancel) and posting through `app/accounting/posting.py` with the round-1 rules (money leaves via Vendor Advances 1400; Payable 2000 changes only when money lands on/leaves a bill or opening balance). New `app/ledgers` module computes statements and summaries from `journal_lines`. Settlements and opening balances are small modules posting their own journals. CRM adds Purchases → Vendor payments / Payables, Sales → Receivables, ledger tabs and bill/invoice payment cards.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic (0025), pytest + testcontainers, Jinja2 + WeasyPrint; React 19/TS, TanStack Router/Query, Vitest, redesign primitives in `src/components/app/`.

**Spec:** `docs/superpowers/specs/2026-12-13-vendor-payments-ledgers-design.md` (read with `2026-12-13-journal-posting-design.md` and `2026-12-06-customer-payments-design.md`, which it mirrors).

## Global Constraints
- Branch `feat/accounting` in erp-api and erp-crm. Commit trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage `erp-api/.env`, `erp-crm/.env.example`, `docs/STATUS.md`, `.superpowers/`, `.claude/`.
- API commands: `STORAGE_BACKEND=local uv run pytest -q`, `uv run ruff check . && uv run ruff format --check .`; after schema changes `STORAGE_BACKEND=local uv run python scripts/export_openapi.py openapi.json` then `pnpm gen:api` in erp-crm. Never run alembic, the backfill or any script against the dev DB inside a task.
- CRM commands: `pnpm exec vitest run --dir src --testTimeout=30000 && pnpm build && pnpm lint` (0 errors).
- Money: `Decimal`, 2 dp, server-side only; the CRM shows server figures with `formatInr`.
- Vendor payment numbers: doc type `vendor_payment` → prefix `VPAY` (`VPAY/26-27/00001`), taken in the create transaction. Opening-balance holder records: doc type `opening_balance` → prefix `OB`.
- Modes exactly `cash`, `upi`, `bank_transfer`, `cheque`; `cash` → account 1000, others → 1010.
- Vendor allocation targets `bill`, `opening`, `advance`; sources `manual`, `auto_confirm`, `bill_cancel`, `apply_advance`, `reallocate`, `payment_cancel`. Customer allocation targets gain `opening`.
- New accounts: `4200` Discount Received (income), `5300` Discount Allowed (expense).
- New `source_type`s: `vendor_payment`, `vendor_payment_move`, `party_opening`, `settlement`. Journals screen labels: "Vendor payment", "Vendor advance move", "Opening balance", "Settlement".
- Journal rules: vendor payment Dr 1400 (vendor) / Cr cash|bank; move to bill|opening Dr 2000 / Cr 1400; from bill|opening Dr 1400 / Cr 2000; advance↔advance and bill↔bill nothing. Settlement: vendor Dr 2000 / Cr 4200; customer Dr 5300 / Cr 1100. Opening: vendor we_owe Dr 3200 / Cr 2000; vendor advance Dr 1400 / Cr 3200; customer they_owe Dr 1100 / Cr 3200; customer credit Dr 3200 / Cr 2300. Lines on 1100/2300 carry the customer, on 2000/1400 the vendor.
- Move dates: `auto_confirm` → the bill's invoice date; allocated while recording the payment → payment date; else IST today. Reversals and settlements: IST today.
- Due: bill/invoice `due = grand_total − paid − settled`; status `unpaid` / `partly_paid` / `paid`; overdue = due > 0 and `due_date < today` (IST). Bill `due_date` at confirm = entered/extracted due date, else `invoice_date + vendor.payment_terms_days`, else null; invoice `due_date` at issue = `invoice_date + customer.payment_terms_days`, else null.
- Auto-pay at bill confirm uses ANY vendor advance, oldest payment first (payment_date, created_at, number). Customer credit stays manual. Opening dues are never auto-paid.
- Lock order: document row → payment rows sorted by id → allocation rows; journal posting after all row locks (journal counter last).
- Permissions: new module `vendor_payments` (view, create, delete, download) in IN_USE_MODULES; Purchase Manager and Accountant get all four. Vendor ledger / Payables / vendor PDFs need `vendor_payments.view` (+ `.download` for PDF); customer ledger / Receivables need `payments.view` (+ `payments.download`). Opening balances and settlements need `vendor_payments.create` / `payments.create`.
- Owner-facing wording: no Debit/Credit on statements, summaries or bill/invoice cards — "Bill", "Invoice", "Paid", "Received", "You owe", "Owes you", "Advance", "Settled for less".
- Every create/cancel/move/settle/opening change is audited.

## Review Focus
1. Cancel & correct a partly paid bill — the money goes to advance and auto-pays the corrected bill up to its due; any leftover stays advance; identities hold (test in Task 3).
2. Two payments recorded concurrently on one bill can't overpay it, with posting on (test in Task 2).
3. Settle then pay / pay then settle — allocation caps use due after settlement; settle > due refused; cancelling a settled bill or invoice undoes the settlement first (test in Task 4).
4. Statement for a period starting mid-history — opening balance equals everything before `from`; an empty period renders on screen and as PDF (test in Task 6).
5. A vendor advance larger than a new bill — the bill becomes Paid, the rest stays advance; a bill dated in the previous FY gets its auto-pay move dated the bill date in that FY's JV series (test in Task 3).

---

### Task 1: Schema, migration 0025, terms/bank fields, due dates

**Files:**
- Create: `alembic/versions/0025_vendor_payments_ledgers.py`, `app/vendor_payments/__init__.py`, `app/vendor_payments/models.py`, `app/settlements/__init__.py`, `app/settlements/models.py`, `app/openings/__init__.py`, `app/openings/models.py`
- Modify: `app/vendors/models.py`, `app/vendors/schemas.py` (+ router if needed), `app/customers/models.py`, `app/customers/schemas.py`, `app/purchases/models.py` + confirm (`due_date`), `app/invoices/models.py` + `issue` (`due_date`), invoice PDF template (print due date when set), `app/accounting/seed.py` (4200, 5300), `app/numbering/service.py` (`vendor_payment: "VPAY"`, `opening_balance: "OB"`), `app/rbac/permissions.py`, `app/rbac/seed.py`, `app/models_registry.py`, `app/accounting/posting.py` (`SOURCE_TYPES` += the four new)
- Test: `tests/test_round2_schema.py`

**Interfaces:**
- Produces models: `VendorPayment` (as `CustomerPayment` incl. `kind` `payment`|`opening`, `mode` nullable only for `opening`), `VendorPaymentAllocation` (payment_id, target, purchase_invoice_id, amount, source, created_at/by), `VendorPaymentMove` (seq, payment_id, from_target/from_bill_id, to_target/to_bill_id, amount, source, created_at/by), `PartyOpeningBalance` (party_type, party_id unique per party, as_of, amount, direction `we_owe`|`advance`|`they_owe`|`credit`, holder_payment_id nullable), `DocumentSettlement` (doc_type `purchase_invoice`|`sales_invoice`, doc_id, amount, reason, status `active`|`reversed`, created/reversed at/by). `CustomerPayment.kind` gains `opening`; customer `ALLOC_TARGETS` gains `opening`.
- Columns: vendors `payment_terms_days`, `bank_account_name`, `bank_account_number`, `bank_ifsc`, `bank_name`, `bank_upi`; customers `payment_terms_days`; `purchase_invoices.due_date`; `sales_invoices.due_date`.
- Ruling recorded here: an advance/credit opening balance is held by a payment row of kind `opening` (number from `OB` series, no cash journal — its journal is the `party_opening` entry) so Apply credit, refunds, auto-pay and moves treat it like any other money.

- [ ] **Step 1: Write failing tests** `test_tables_and_checks` (valid inserts; vendor allocation target `bill` without bill id → IntegrityError; `advance` with a bill id → IntegrityError; amount ≤ 0 → IntegrityError; settlement doc_type `x` → IntegrityError; one opening per party), `test_doc_prefixes` (`VPAY/26-27/00001`, `OB/26-27/00001`), `test_new_accounts` (4200 income, 5300 expense), `test_bill_due_date_from_terms` (vendor terms 30, bill 2026-12-01 → due 2026-12-31; extracted due date wins), `test_invoice_due_date_from_terms`, `test_vendor_and_customer_fields_api` (PATCH terms + bank round-trip), `test_migration_0025_up_down_up` (incl. grants for existing Purchase Manager / Accountant), `test_vendor_payments_in_use_module`.
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_round2_schema.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS; full suite green (update count/expectation tests as Task 1 of round 1 did).
- [ ] **Step 5: Commit** `feat(api): round 2 schema, terms, bank, due dates (0025)`.

### Task 2: Vendor payments — allocations, record, journals, list/detail, proof

**Files:**
- Create: `app/vendor_payments/allocations.py`, `app/vendor_payments/service.py`, `app/vendor_payments/schemas.py`, `app/vendor_payments/router.py`
- Modify: `app/main.py`, `app/accounting/posting.py`
- Test: `tests/test_vendor_payments_record.py`

**Interfaces:**
- Consumes: Task 1 models; round-1 `post`, `reverse_source`, `cash_account`.
- Produces: in `allocations.py` — `bill_paid(db, bill_id) -> Decimal`, `bill_settled(db, bill_id) -> Decimal` (Σ active settlements; Task 4 writes them), `bill_due(db, bill) -> Decimal`, `bill_payment_status(...)`, `vendor_advance(db, vendor_id)`, `vendor_due(db, vendor_id)`, `vendor_overdue(db, vendor_id, today)`, `lock_payments`, `lock_for(db, *, bill_ids=(), advance_of=None)`, `add(db, actor, payment, amount, target, *, bill_id=None, source, entry_date=None)`, `move(db, actor, alloc, amount, to_target, *, bill_id=None, source, entry_date=None)`, `spill(...)` — same contracts as `app/payments/allocations.py`. In `posting.py` — `post_vendor_payment(db, p, actor)`, `post_vendor_move(db, mv, *, vendor_id, entry_date, actor)`.
- API: `POST /vendor-payments` (body: vendor_id, payment_date, mode, reference, cheque_date, bank_name, amount, notes, allocations `[{target: "bill"|"opening", id, amount}]`; remainder → advance), `GET /vendor-payments` (filters: vendor, mode, date range, proof missing, status, search; limit/offset), `GET /vendor-payments/{id}` (with allocations, move history, user names), `PUT/DELETE /vendor-payments/{id}/proof`, `GET /vendor-payments/{id}/proof`; bill detail (`GET /purchase-invoices/{id}`) gains `paid`, `settled`, `due`, `payment_status`, `due_date`, `overdue`, `vendor_advance`, `payments` (null without `vendor_payments.view`); purchases list gains `payment_status` filter + column (`unpaid` | `partly_paid` | `paid` | `overdue`). `PATCH /purchase-invoices/{id}/due-date` (body `due_date` nullable; confirmed bills only; audited; `purchases.edit`).

- [ ] **Step 1: Write failing tests** `test_record_payment_full_bill` (bill ₹3,500; pay ₹3,500 cash → Paid; entries: Dr 1400 / Cr 1000 3,500 dated payment date; Dr 2000 / Cr 1400 3,500 dated payment date; vendor party on 2000/1400 lines), `test_part_payment_and_advance_remainder` (pay ₹5,000 with ₹3,000 on the bill → due 500, advance 2,000), `test_overpay_bill_refused` (422), `test_pay_cancelled_or_draft_bill_refused`, `test_bill_of_other_vendor_refused`, `test_identities` (Σ2000 Cr−Dr = Σ bill dues; Σ1400 Dr−Cr = advance), `test_concurrent_payments_cannot_overpay_bill` (committed DB, accounts + superadmin seeded, posting on — Review Focus 2), `test_posting_failure_rolls_back` (deactivate 1400 → no payment, no VPAY number), `test_proof_upload_rules` (as customer payments), `test_list_filters_and_permissions` (403 without `vendor_payments.view`), `test_bill_detail_payment_fields`, `test_edit_bill_due_date` (confirmed only; draft → 422; audit row).
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_vendor_payments_record.py -q` → FAIL.
- [ ] **Step 3: Implement** mirroring `app/payments` (reuse shared helpers where they are generic — e.g. proof handling, date checks — rather than copying).
- [ ] **Step 4: Run** → PASS; full suite green; export openapi.
- [ ] **Step 5: Commit** `feat(api): vendor payments with bill allocations and journals`.

### Task 3: Vendor payment hooks, apply advance, re-allocate, cancel, voucher PDF

**Files:**
- Create: `app/vendor_payments/hooks.py`, `app/vendor_payments/pdf.py`, `app/vendor_payments/templates/vendor_payment_voucher.html`
- Modify: `app/vendor_payments/service.py`, `app/vendor_payments/router.py`, `app/purchases/service.py` (confirm: stock + numbering, then post the purchase journal, then `on_bill_confirmed` — its move entries are dated the bill date and must come after the payable they reduce), `app/purchases/service.py` (`_apply_cancel` → `on_bill_cancelled` before reversing the purchase entry)
- Test: `tests/test_vendor_payments_flows.py`

**Interfaces:**
- Consumes: Task 2.
- Produces: `on_bill_confirmed(db, actor, bill)` (spill all vendor advance rows, oldest payment first, onto the bill up to its due, source `auto_confirm`, entry_date = bill.invoice_date); `on_bill_cancelled(db, actor, bill)` (all bill allocations → advance, source `bill_cancel`); `apply_advance(db, actor, bill_id) -> Decimal`; `reallocate(db, actor, payment_id, moves)`; `cancel_payment(db, actor, payment_id, reason)` (moves out with `payment_cancel`, then `reverse_source("vendor_payment", …)`); `GET /vendor-payments/{id}/pdf` (`vendor_payments.download`) — "Payment Voucher", company header, number, date, vendor (name, GSTIN, address, bank details if set), amount + words, mode/reference/cheque, applied to (bill numbers + vendor bill nos, or "Advance"), notes, signatory; CANCELLED banner.

- [ ] **Step 1: Write failing tests** `test_advance_auto_pays_confirmed_bill` (advance ₹2,000, confirm bill ₹1,500 → Paid, advance 500 — Review Focus 5 first half), `test_auto_pay_move_dated_bill_date_previous_fy` (Review Focus 5 second half: JV/25-26 series), `test_bill_cancel_returns_money_to_advance`, `test_cancel_and_correct_partly_paid_bill` (Review Focus 1), `test_apply_advance`, `test_reallocate_rules` (advance→bill ok; bill→advance refused), `test_cancel_payment` (bill back to unpaid; entries: Dr 1400 / Cr 2000 move then receipt reversal; identities), `test_voucher_pdf_renders` (incl. cancelled), `test_flow_identities_every_step` (payment advance → confirm → part pay → cancel & correct → apply advance → cancel payment; identities + Σ Dr = Σ Cr after each).
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_vendor_payments_flows.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS; full suite green.
- [ ] **Step 5: Commit** `feat(api): vendor advance auto-pay, cancel, voucher PDF`.

### Task 4: Settle for less (bills and invoices)

**Files:**
- Create: `app/settlements/service.py`, `app/settlements/router.py`, `app/settlements/schemas.py`
- Modify: `app/payments/allocations.py` (`invoice_due` subtracts active settlements), `app/vendor_payments/allocations.py` (`bill_settled`), `app/purchases/service.py` and `app/invoices/service.py` cancel paths (undo settlement first, same transaction), `app/accounting/posting.py` (`post_settlement`)
- Test: `tests/test_settlements.py`

**Interfaces:**
- Produces: `settle(db, actor, doc_type, doc_id, amount: Decimal, reason: str) -> DocumentSettlement`; `undo_settlement(db, actor, settlement_id, reason) -> DocumentSettlement`; `POST /purchase-invoices/{id}/settle`, `POST /sales-invoices/{id}/settle` (body amount, reason), `POST /settlements/{id}/undo`; bill/invoice detail lists active settlements. Journal `source_type='settlement'`, `source_id` = settlement id.

- [ ] **Step 1: Write failing tests** `test_settle_bill_after_part_payment` (bill 3,500, paid 3,450, settle 50 → Paid; Dr 2000 / Cr 4200 50.00), `test_settle_invoice` (Dr 5300 / Cr 1100), `test_settle_more_than_due_refused`, `test_pay_after_settle_capped` (Review Focus 3), `test_undo_settlement_restores_due`, `test_cancel_settled_bill_undoes_first` and `test_cancel_settled_invoice_undoes_first` (Review Focus 3), `test_settlement_permissions`, `test_settled_not_overdue`.
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_settlements.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS; full suite green (existing payments tests unchanged).
- [ ] **Step 5: Commit** `feat(api): settle bills and invoices for less`.

### Task 5: Opening balances (vendors and customers)

**Files:**
- Create: `app/openings/service.py`, `app/openings/router.py`, `app/openings/schemas.py`
- Modify: `app/vendor_payments/service.py` (allocation target `opening`), `app/payments/service.py` + `app/payments/allocations.py` (customer target `opening`; move journal rule for it in `post_move`), `app/accounting/posting.py` (`post_party_opening`)
- Test: `tests/test_openings.py`

**Interfaces:**
- Produces: `set_opening(db, actor, party_type, party_id, as_of: date, amount: Decimal, direction: str) -> PartyOpeningBalance` (creates or replaces: refused 409 if any money is applied to its due or drawn from its holder; replace reverses the old `party_opening` entry and posts the new one); `delete_opening(...)`; `opening_due(db, party_type, party_id) -> Decimal`; `PUT/DELETE /vendors/{id}/opening-balance`, `PUT/DELETE /customers/{id}/opening-balance`; vendor/customer detail gain `opening_balance` and `opening_warning` (true when the party has bills/invoices dated before `as_of`).

- [ ] **Step 1: Write failing tests** one per direction (journal lines and parties exact), `test_pay_vendor_opening_due` (payment allocation target `opening` → due 0; Dr 2000 / Cr 1400), `test_receive_customer_opening_due`, `test_vendor_opening_advance_auto_pays_bill` (holder payment of kind `opening` spills at confirm), `test_customer_opening_credit_apply_and_refund` (Apply credit and refund work on it), `test_change_refused_once_used`, `test_replace_reverses_old_entry`, `test_opening_warning_flag`, `test_opening_permissions`.
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_openings.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS; full suite green.
- [ ] **Step 5: Commit** `feat(api): optional opening balances for vendors and customers`.

### Task 6: Ledgers, statement PDFs, Payables / Receivables

**Files:**
- Create: `app/ledgers/__init__.py`, `app/ledgers/service.py`, `app/ledgers/router.py`, `app/ledgers/schemas.py`, `app/ledgers/pdf.py`, `app/ledgers/templates/statement.html`
- Modify: `app/main.py`
- Test: `tests/test_ledgers.py`

**Interfaces:**
- Produces: `ledger(db, party_type, party_id, date_from: date, date_to: date) -> Ledger` where `Ledger` = party (name, GSTIN, address), period, `opening_balance`, `rows: [LedgerRow(date, doc_type, doc_number, doc_id, narration, increase, decrease, balance)]`, `closing_balance`, `current: {due, overdue, advance}`, `open_documents: [(number, date, due_date, due, overdue)]`. Balance sign: positive = the party is owed (vendor) / owes you (customer). Built from `journal_lines` on 2000+1400 (vendor) or 1100+2300 (customer) for the party; entries of source type `payment_move` / `vendor_payment_move` excluded from rows (they net to zero); rows grouped per entry; default period = current FY start to today (IST).
  - `GET /vendors/{id}/ledger?from&to`, `GET /vendors/{id}/ledger/pdf?from&to`, `GET /customers/{id}/ledger?from&to`, `GET /customers/{id}/ledger/pdf?from&to`.
  - `GET /payables` / `GET /receivables` (limit/offset, `only` = `due` | `overdue`, `q`): party, due, overdue, advance (customers: advance + credit), oldest unpaid date; plus `totals`.
- Row wording: vendor document types "Opening balance", "Bill", "Bill cancelled", "Payment", "Payment cancelled", "Settled for less"; customer "Opening balance", "Invoice", "Invoice cancelled", "Receipt", "Receipt cancelled", "Refund", "Refund cancelled", "Settled for less". PDF footer exactly "You owe {name} ₹{x}" / "{name} owes you ₹{x}" (vendor positive / negative) and "{name} owes you ₹{x}" / "You hold ₹{x} for {name}" (customer).

- [ ] **Step 1: Write failing tests** `test_vendor_ledger_rows_and_balances` (opening 40,000 we_owe, bill 3,500, payment 20,000 → 40,000 / 43,500 / 23,500; footer "You owe SHRI INFOTECH ₹23,500.00" in PDF text), `test_moves_hidden`, `test_cancelled_bill_two_rows`, `test_period_opening_balance` (Review Focus 4: `from` mid-history equals Σ before), `test_empty_period_screen_and_pdf` (Review Focus 4), `test_rahul_example_closes_at_zero` (spec's example: order ₹16,000 + 18% IGST, ₹18,880 cash receipt as advance, invoice issued → rows invoice +18,880, receipt −18,880, closing 0), `test_closing_equals_current_due_minus_advance`, `test_payables_receivables_totals_and_filters`, `test_permissions` (vendor side needs `vendor_payments.view`, customer side `payments.view`, PDFs need `.download`).
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_ledgers.py -q` → FAIL.
- [ ] **Step 3: Implement**; one query for lines in the period, one for the opening sum; no per-row queries.
- [ ] **Step 4: Run** → PASS; full suite green; export openapi.
- [ ] **Step 5: Commit** `feat(api): vendor and customer ledgers, statements, payables and receivables`.

### Task 7: Backfill and Journals API for the new sources

**Files:**
- Modify: `app/accounting/posting.py` (`backfill`), `app/accounting/router.py` (labels for new source types; `vendor_payment_id` filter = its payment entry + its move entries; `bill_id` filter = purchase entry + vendor move entries touching it + its settlements; `invoice_id` filter gains settlements), `openapi.json`
- Test: `tests/test_backfill_round2.py`, `tests/test_journals_api.py`

**Interfaces:**
- Produces: backfill posts `vendor_payment`, `vendor_payment_move` (same dating rule), `party_opening`, `settlement` (+ reversals for cancelled/undone ones), per-source skip as before; `GET /journals` accepts `vendor_payment_id`, `bill_id`; `source_label` for the new types (payment number, opening "Opening balance {party}", settlement "Settlement {doc number}").

- [ ] **Step 1: Write failing tests** `test_backfill_round2_matches_live` (history with posting patched off → backfill → per-party balances equal live), `test_backfill_round2_idempotent`, `test_journal_filters_vendor_payment_and_bill`, `test_new_source_labels`.
- [ ] **Step 2: Run** the two files → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS; full suite green; export openapi.
- [ ] **Step 5: Commit** `feat(api): backfill and journals for vendor payments, openings, settlements`.

### Task 8: CRM — vendor payments and bill payment card

**Files:**
- Create: `src/api/vendorPayments.ts`, `src/routes/purchases/payments/{index,detail,search}.tsx|ts`, `src/routes/purchases/payments/RecordVendorPaymentDialog.tsx`, `src/components/app/SettleDialog.tsx`, tests beside them
- Modify: `src/api/schema.d.ts` (`pnpm gen:api`), `src/router.tsx`, `src/layout/nav.ts` (Purchases group items "Vendor payments" `/purchases/payments` `vendor_payments.view`), breadcrumbs/command palette, `src/routes/purchases/review.tsx` (confirmed bill: Paid / Due / status chip, due date (editable), payments list, **Record payment**, **Use advance ₹X**, **Settle for less**, accounting entries panel with `bill_id`), `src/routes/purchases/index.tsx` (Payment status column + filter incl. Overdue), `src/api/journals.ts` (labels + `sourceHref` for the new types)

**Interfaces:**
- Consumes: Tasks 2–4, 7 endpoints.
- Produces: `useVendorPayments`, `useVendorPayment`, `invalidateVendorPayments(qc)` (also invalidates purchases, vendors, `journals`, payables); `RecordVendorPaymentDialog({ vendorId, billId? })` (bill prefill: amount = due; vendor mode: open bills + opening due oldest first, "Fill oldest first", live "Unallocated → advance ₹X"); `SettleDialog({ docType, docId, due })` reused by Task 9.

- [ ] **Step 1: Write failing tests** mirroring `src/routes/sales/payments/*.test.tsx`: list filters → query, record dialog allocation + remainder line, bill card figures and buttons hidden without permission, settle dialog validation (≤ due, reason required), detail actions (voucher download, re-allocate, cancel), journals labels.
- [ ] **Step 2: Run** the new tests → FAIL.
- [ ] **Step 3: Implement** following the Sales → Payments screens.
- [ ] **Step 4: Run** the CRM commands → green.
- [ ] **Step 5: Commit** `feat(crm): vendor payments and bill payment card`.

### Task 9: CRM — vendor/customer pages, ledger tabs, invoice settle and due date

**Files:**
- Create: `src/components/app/LedgerTab.tsx`, `src/components/app/OpeningBalanceCard.tsx`, tests
- Modify: `src/routes/vendors/detail.tsx` (terms + bank fields, tiles Due / Overdue / Advance, **Pay vendor**, payments history, opening balance card, **Ledger** tab), `src/routes/customers/detail.tsx` + `CustomerForm.tsx` (terms, opening balance card, Ledger tab), `src/routes/sales/invoices/detail.tsx` (due date, **Settle for less**), `src/routes/sales/invoices/index.tsx` (Overdue filter)

**Interfaces:**
- Consumes: Tasks 5–6 endpoints; Task 8 `SettleDialog`, `RecordVendorPaymentDialog`.
- Produces: `LedgerTab({ partyType: 'vendor' | 'customer', partyId })` — period picker (This FY default, This month, Last month, Custom), table Date · Document · Bill|Invoice · Paid|Received · Balance with document links, closing line in the spec's words, open documents with overdue marked, **Download PDF** (`…/ledger/pdf?from&to`); `OpeningBalanceCard({ partyType, partyId })` — set/replace/delete, direction labels "You owed them" / "They owed you"… per side, shows the double-count warning when `opening_warning`.

- [ ] **Step 1: Write failing tests**: ledger tab renders rows/balances from the API and wording, period changes the query, PDF link carries from/to, hidden without permission; opening card validation and warning; vendor terms/bank save; invoice settle and due date; Overdue filter.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the CRM commands → green.
- [ ] **Step 5: Commit** `feat(crm): ledgers, opening balances, terms and invoice settlement`.

### Task 10: CRM — Payables and Receivables

**Files:**
- Create: `src/routes/purchases/payables.tsx`, `src/routes/sales/receivables.tsx`, `src/api/ledgers.ts`, tests
- Modify: `src/router.tsx`, `src/layout/nav.ts` (Purchases "Payables" `vendor_payments.view`; Sales "Receivables" `payments.view`), breadcrumbs/command palette

**Interfaces:**
- Consumes: Task 6 `GET /payables`, `GET /receivables`.
- Produces: list screens — columns Party · Due · Overdue · Advance · Oldest unpaid; totals row; filters Only with dues / Overdue only / search; row opens the party's Ledger tab.

- [ ] **Step 1: Write failing tests**: rows and totals from API, filters → query, row link to ledger tab, nav gated.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the CRM commands → green.
- [ ] **Step 5: Commit** `feat(crm): payables and receivables summaries`.

### Final

- [ ] Whole-branch review (API + CRM).
- [ ] Manual check on a copy of the dev DB: migrate to 0025, backfill `--dry-run` then real; pay SHRI INFOTECH part of a bill, pay an advance, confirm a new bill (auto-pay), settle one bill for less; download both statements and a voucher; Payables/Receivables totals match the Journals totals of 2000/1400 and 1100/2300; drop the copy.
- [ ] Back up the dev DB, migrate to 0025, run the backfill. Update `docs/STATUS.md` (uncommitted), fill Execution notes and Follow-ups below.

## Execution notes
Built 2026-12-13/14, subagent-driven, each task reviewed; final whole-branch review → one fix wave (future opening dates refused; dashboard receivables include customer opening dues; wording; vacuous wait in the deadlock test; Payables/Receivables rows not clickable without the party view permission; bill due date editable without payments permission). API 1141 passed / 2 skipped; CRM 669 passed, build ok, lint 0 errors. Dev DB backed up (`var/backups/erp-before-0025-2026-12-14.dump`), trial on a copy (payments, advance, apply advance, settle, ledger PDF; 2000/1400/1100/2300 matched Payables/Receivables), then migrated to 0025 and backfilled (0 posted — no round-2 documents yet).

Decisions taken during the build:
- Customer `opening` allocation target and nullable `mode` (kind opening only) added in 0025; Admin gets all `vendor_payments.*`.
- List payment status `overdue` is its own value (unpaid / partly paid exclude it) on purchases and, later, sales invoices; detail keeps 3 statuses + overdue flag.
- Re-allocate takes one move at a time (mirrors customer payments).
- Deadlock found in review: bill confirm now locks the vendor's advance rows before posting the purchase journal, then auto-pays (`_post_and_auto_pay`); covered by a two-thread test.
- Cancel of a settled bill/invoice: settlements are undone after the money hooks and before the document reversal (journal counter stays last).
- Opening advance/credit held by an OB-numbered `kind='opening'` payment; normal cancel refuses it ("Use the opening balance screen"); voucher/receipt PDFs 404 for it.
- A replaced opening keeps its history live (old, reversal, new); backfill posts only the current state — balances equal.
- Ledger rows are one per journal entry (net of the party's lines); zero-net entries (moves) hidden; extra labels "Settlement undone", "Opening balance changed"; zero closing reads "Nothing owed either way with {name}"; vendor advance footer is "{name} owes you ₹x" (no "(advance)").
- CRM: open bills for the payment dialog come from the vendor ledger's `open_documents`; Vendor payments and Payables sit in the Main nav group; `?tab=ledger` opens the Ledger tab; dashboard receivables tile opens Sales → Receivables.

## Follow-ups
- Journals rows for vendor advance moves, settlements and openings don't link to their document (API returns the record's own id).
- Payables/Receivables aggregate in Python; sort is per page.
- MoveDialog amount not capped client-side (server validates); a few CRM tests missing (undo settlement, voucher toast, Journals links, Sales opening rendering).
- Invoice detail recomputes overdue client-side; OpeningBalanceCard shares a query key with the detail pages.
- Held→held opening replace logs its moves with source `payment_cancel`.
- Customer moves in backfill have no opening `as_of` sort floor (order only).
- Dev DB has two "SHRI INFOTECH" vendors (one without GSTIN, PI/26-27/00005) — merge or deactivate.
- Vendor refunds of an unused advance and purchase returns / debit notes — round 5.
- TDS on vendor payments — TDS round.
- Multiple bank accounts — account management.
