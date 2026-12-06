# Customer Payments Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record customer payments (cash/UPI/bank/cheque, with proof) against orders, invoices or credit; auto-apply order advances at invoice issue; refunds from credit; show paid/due/advance/credit everywhere.

**Architecture:** New `app/payments` module: `customer_payments` (receipts and refunds), `payment_allocations` (where each rupee sits: order / invoice / credit), `payment_allocation_moves` (immutable history), `refund_sources`. One allocation service owns every money move; invoice issue/cancel and order close/cancel/fully-invoiced call it inside their existing transactions. Figures (paid, due, advance, credit) are computed by queries, never stored. CRM adds Sales → Payments and payment cards on order, invoice and customer pages.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic (0023), pytest + testcontainers, Jinja2 + WeasyPrint; React 19/TS, TanStack Router/Query, Vitest, redesign primitives in `src/components/app/`.

**Spec:** `docs/superpowers/specs/2026-12-06-customer-payments-design.md`

## Global Constraints
- Branch `feat/customer-payments` in erp-api and erp-crm. Commit trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage `erp-api/.env`, `erp-crm/.env.example`, `docs/STATUS.md`, `.superpowers/`, `.claude/`.
- API commands: `STORAGE_BACKEND=local uv run pytest -q`, `uv run ruff check . && uv run ruff format --check .`; after schema changes `STORAGE_BACKEND=local uv run python scripts/export_openapi.py openapi.json` then `pnpm gen:api` in erp-crm. Never run alembic against the dev DB.
- CRM commands: `pnpm exec vitest run --dir src --testTimeout=30000 && pnpm build && pnpm lint` (0 errors).
- Money: `Decimal`, 2 dp, `amount > 0`; the CRM never computes money, it shows server figures with `formatInr`.
- Numbers: receipts `next_number(db, "payment_received", payment_date)` → `RCPT/26-27/00001`; refunds new doc type `customer_refund` → prefix `RFND`. Taken inside the create transaction.
- Modes exactly: `cash`, `upi`, `bank_transfer`, `cheque` (labels Cash, UPI, Bank transfer, Cheque). Kinds: `receipt`, `refund`. Status: `active`, `cancelled`.
- Allocation targets: `order`, `invoice`, `credit`. Sources: `manual`, `auto_issue`, `invoice_cancel`, `order_close`, `order_cancel`, `apply_credit`, `reallocate`.
- `proof_missing` = mode ≠ `cash` and no proof file. Saving without proof is allowed.
- Permissions: `payments.view` (list/detail/summaries), `payments.create` (record, proof, apply credit, re-allocate, refund), `payments.delete` (cancel payment/refund), `payments.download` (PDF). Automatic moves need no payments permission.
- Invariant: active receipt ⇒ Σ allocations = amount; cancelled receipt ⇒ no allocations. Invoice allocations ≤ invoice due; order allocations ≤ order balance (grand total − received on the order).
- Order advance only pays invoices of the same order; credit pays any issued invoice of the customer or becomes advance on any open order of the customer.
- Payment date: not in the future, within the current or previous FY (reuse `_check_fy_bound` rules from invoices); may be before an invoice date.
- Lock order everywhere: order row → invoice row → payment rows (sorted by id) → allocation rows. Inside invoice issue/cancel, after the existing locks.
- Every create/cancel/move/proof change is audited.
- CRM screens use the redesign primitives (PageHeader, DetailGrid, TableStateRows, RowActions, filter bar like SalesListFilters). Screens 1–5 need owner approval of mockups before Tasks 6–7.

## Review Focus
1. Cancelling an invoice whose order is already closed — money must go to credit, not to a closed order (test in Task 3).
2. Two payments recorded concurrently on one invoice must not overpay it (test in Task 2).
3. Advance larger than the invoice total — only the invoice total moves, the rest stays on the order (test in Task 3).
4. Cancel a payment whose money was partly refunded — refused with 409 until the refund is cancelled (test in Task 4).
5. Proof upload of a non-image/non-PDF or oversize file — 422 with the purchase upload limits, payment unchanged (test in Task 2).

---

### Task 1: Data model, migration 0023, permissions

**Files:**
- Create: `app/payments/__init__.py`, `app/payments/models.py`, `alembic/versions/0023_customer_payments.py`
- Modify: `app/models_registry.py`, `app/numbering/service.py` (DOC_PREFIXES `customer_refund: "RFND"`), `app/rbac/permissions.py` (`payments` into IN_USE_MODULES), `app/rbac/seed.py` (Sales Executive gets `payments.view`, `payments.create`)
- Test: `tests/test_payments_schema.py`

**Interfaces:**
- Produces: models `CustomerPayment` (id, number, kind, customer_id, payment_date, mode, reference ≤100, cheque_date, bank_name, amount Numeric(14,2), notes, proof_file_id FK stored_files nullable, status, cancel_reason, cancelled_at, cancelled_by, created_by/at, updated_at), `PaymentAllocation` (id, payment_id, target, sales_order_id, sales_invoice_id, amount, source, created_at, created_by), `PaymentAllocationMove` (id, payment_id, from_target, from_order_id, from_invoice_id, to_target, to_order_id, to_invoice_id, amount, source, created_at, created_by), `RefundSource` (refund_id, payment_id, amount). Constants `PAYMENT_MODES`, `PAYMENT_KINDS`, `ALLOC_TARGETS`, `ALLOC_SOURCES`.

- [ ] **Step 1: Write failing tests** `test_payment_tables_and_checks` (insert valid rows; amount ≤ 0 → IntegrityError; target `order` with null `sales_order_id` → IntegrityError; target `credit` with an order id → IntegrityError; mode `card` → IntegrityError; unique `number`), `test_refund_doc_prefix` (`next_number(db, "customer_refund", date(2026,12,6)) == "RFND/26-27/00001"`), `test_migration_0023_up_down_up`, `test_sales_executive_gets_payment_grants_on_existing_db` (migration grants to an existing Sales Executive role).
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_payments_schema.py -q` → FAIL.
- [ ] **Step 3: Implement** models with CHECK constraints (target ↔ FK columns, amount > 0, mode/kind/status/source in lists, refund ⇒ no allocations is service-enforced), indexes on (customer_id, payment_date), allocations (payment_id), (sales_order_id), (sales_invoice_id); migration 0023 creates tables and inserts grants for the existing `Sales Executive` system role (idempotent).
- [ ] **Step 4: Run** the tests → PASS; full suite green.
- [ ] **Step 5: Commit** `feat(api): customer payment tables (0023)`.

### Task 2: Allocation service, record payment, proof, list/detail

**Files:**
- Create: `app/payments/allocations.py`, `app/payments/service.py`, `app/payments/schemas.py`, `app/payments/router.py`
- Modify: `app/main.py` (include router)
- Test: `tests/test_payments_record.py`

**Interfaces:**
- Consumes: Task 1 models; `invoices.service.get_invoice`, `sales.orders.get_order`, `files.service.save_upload` (purpose `document`), `next_number`.
- Produces (used by Tasks 3–5):
  - `allocations.move(db, actor, alloc: PaymentAllocation, amount: Decimal, to_target: str, *, order_id=None, invoice_id=None, source: str) -> None` — splits/merges rows, writes a `PaymentAllocationMove`, audits.
  - `allocations.invoice_paid(db, invoice_id) -> Decimal`, `invoice_due(db, inv) -> Decimal`, `order_advance(db, order_id) -> Decimal`, `order_received(db, order) -> Decimal`, `customer_credit(db, customer_id) -> Decimal`, `customer_outstanding(db, customer_id) -> Decimal`, `payment_status(inv) -> Literal["unpaid","partly_paid","paid"] | None`.
  - `allocations.lock_rows(db, *, order_id=None, invoice_id=None, customer_credit_of=None) -> list[PaymentAllocation]` (FOR UPDATE, sorted by id).
  - `service.record_receipt(db, actor, data: ReceiptIn) -> CustomerPayment`; `service.payment_view(db, p) -> dict`.
  - Schemas `ReceiptIn{customer_id, payment_date, mode, reference?, cheque_date?, bank_name?, amount, notes?, allocations: list[AllocIn{target: "order"|"invoice", id, amount}]}` (remainder → credit), `PaymentOut` (incl. `proof_missing`, `allocations` with order/invoice numbers, `moves`), `PaymentPage`.
- Routes: `POST /api/crm/customer-payments` (201), `GET /api/crm/customer-payments` (filters kind, mode, customer_id, date_from, date_to, proof_missing, status, q on number/reference/customer; limit/offset), `GET /api/crm/customer-payments/{id}`, `PUT /api/crm/customer-payments/{id}/proof` (multipart, active only), `DELETE /api/crm/customer-payments/{id}/proof`.

- [ ] **Step 1: Write failing tests** `test_record_against_order_invoice_and_credit` (₹10,000: 4,000 → order, 3,000 → invoice with due 5,000, 3,000 → credit; number `RCPT/26-27/00001`; Σ allocations = 10,000), `test_invoice_allocation_over_due_422` (loc `["body","allocations",0,"amount"]`), `test_order_allocation_over_balance_422`, `test_allocations_over_amount_422`, `test_targets_must_belong_to_customer_and_be_open_422` (other customer's invoice, draft/cancelled invoice, draft/cancelled/closed/invoiced order), `test_payment_date_future_or_old_fy_422`, `test_proof_missing_flag` (cash without proof → False; upi without → True; after `PUT proof` → False), `test_proof_bad_type_or_too_big_422_payment_unchanged`, `test_concurrent_payments_cannot_overpay_invoice` (two threads paying full due → one 201, one 422), `test_list_filters_and_search`, `test_permissions` (no `payments.create` → 403 on POST/proof; no `payments.view` → 403 on GET).
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_payments_record.py -q` → FAIL.
- [ ] **Step 3: Implement** — record locks targets in global lock order, validates caps against live figures under lock, creates payment + allocation rows (+ a `manual` move from nothing for history), remainder to credit; proof via `save_upload` with the purchase upload limits.
- [ ] **Step 4: Run** → PASS; full suite, ruff.
- [ ] **Step 5: Commit** `feat(api): record customer payments with proof`.

### Task 3: Hooks in invoicing and orders; figures on existing views

**Files:**
- Modify: `app/invoices/service.py` (`issue`, `cancel`, `_view`, `list_invoices`), `app/invoices/schemas.py`, `app/invoices/router.py` (list filter `payment_status`), `app/sales/orders.py` (`cancel`, `close_order`, order view), `app/sales/schemas.py`
- Create: `app/payments/hooks.py`
- Test: `tests/test_payments_hooks.py`

**Interfaces:**
- Produces: `hooks.on_invoice_issued(db, actor, inv)`, `hooks.on_invoice_cancelled(db, actor, inv, order)`, `hooks.on_order_closed_or_done(db, actor, order, source: Literal["order_close","order_cancel"])`. Invoice view gains `paid`, `due`, `payment_status`, `payments: [{id, number, payment_date, mode, amount}]`; order view gains `advance`, `received`, `payments`; invoice list rows gain `due`, `payment_status`.

- [ ] **Step 1: Write failing tests** `test_issue_applies_order_advance_oldest_first` (advances 50,000 (older) + 100,000; invoice 120,360 → older fully, newer 70,360; source `auto_issue`; invoice `paid`), `test_advance_bigger_than_invoice_rest_stays_on_order`, `test_advance_smaller_than_invoice_partly_paid`, `test_cancel_invoice_returns_money_to_order` (source `invoice_cancel`), `test_cancel_invoice_on_closed_order_goes_to_credit`, `test_close_remaining_moves_advance_to_credit`, `test_cancel_confirmed_order_moves_advance_to_credit` (`order_cancel`), `test_fully_invoiced_order_leftover_advance_to_credit`, `test_rolled_back_issue_moves_nothing`, `test_invoice_and_order_views_show_figures`, `test_invoice_list_payment_status_filter`, `test_invariant_after_every_flow` (helper asserting Σ allocations = amount for all active receipts).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** hooks via `allocations.move`; call them at the end of `issue`/`cancel`/`close_order`/order `cancel` and wherever `recompute_status` sets `invoiced`, inside the same transaction after existing locks.
- [ ] **Step 4: Run** → PASS; full suite (existing invoice/order tests unchanged), ruff.
- [ ] **Step 5: Commit** `feat(api): order advances follow invoices, leftovers become credit`.

### Task 4: Apply credit, re-allocate, cancel, refunds, customer summary

**Files:**
- Modify: `app/payments/service.py`, `app/payments/schemas.py`, `app/payments/router.py`, `app/customers/router.py` or new route in payments router
- Test: `tests/test_payments_credit_refund.py`

**Interfaces:**
- Routes: `POST /api/crm/sales-invoices/{id}/apply-credit` `{amount?}` (default min(credit, due)); `POST /api/crm/sales-orders/{id}/apply-credit` `{amount?}` (default min(credit, balance)); `POST /api/crm/customer-payments/{id}/reallocate` `{from_allocation_id, amount, target: "order"|"invoice"|"credit", id?}` (from credit/order only; invoice → elsewhere 422); `POST /api/crm/customer-payments/{id}/cancel` `{reason}`; `POST /api/crm/customer-refunds` `{customer_id, payment_date, mode, reference?, amount, notes?}` (+ proof via the same proof routes on its id); `POST /api/crm/customer-refunds/{id}/cancel` `{reason}`; `GET /api/crm/customers/{id}/payment-summary` → `{outstanding, advance_on_orders, credit, open_invoices: [...], history: [...]}`.
- Produces: `service.apply_credit(...)`, `service.reallocate(...)`, `service.cancel_payment(...)`, `service.record_refund(...)`, `service.cancel_refund(...)`, `service.customer_summary(db, customer_id) -> dict`.

- [ ] **Step 1: Write failing tests** `test_apply_credit_to_invoice_oldest_credit_first`, `test_apply_credit_to_order_as_advance`, `test_apply_credit_more_than_available_422`, `test_reallocate_credit_to_other_open_invoice`, `test_reallocate_from_invoice_422`, `test_cancel_payment_restores_invoice_due` (number stays used; status `cancelled`; history kept, `allocations` empty, `moves` intact), `test_cancel_payment_reason_required_422`, `test_cancel_partly_refunded_payment_409`, `test_refund_up_to_credit` (`RFND/26-27/00001`; credit reduced oldest first; `refund_sources` rows), `test_refund_over_credit_422`, `test_cancel_refund_restores_credit_on_same_payments`, `test_customer_summary_figures`, `test_permissions_create_vs_delete`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** with the global lock order; every move through `allocations.move`.
- [ ] **Step 4: Run** → PASS; full suite, ruff.
- [ ] **Step 5: Commit** `feat(api): apply credit, reallocate, cancel and refund payments`.

### Task 5: Receipt PDF, dashboard figure, OpenAPI

**Files:**
- Create: `app/payments/pdf.py`, `app/payments/templates/payment_receipt.html`
- Modify: `app/payments/router.py`, `openapi.json` (new route `GET /api/crm/customer-payments/summary` → `{outstanding_receivables, credit_total, receipts_this_month}`, `payments.view`; the CRM dashboard has no summary endpoint of its own)
- Test: `tests/test_payments_pdf.py`

**Interfaces:**
- Routes: `GET /api/crm/customer-payments/{id}/pdf` (`payments.download`), `GET /api/crm/customer-refunds/{id}/pdf`. Filename `RCPT-26-27-00001.pdf` style (reuse `sales.pdf.filename`).
- Content: company header (logo, GSTIN, address), title `Payment Receipt` / `Refund Voucher`, number, date, customer name/GSTIN/address, amount, amount in words (`sales.words`), mode + reference (+ cheque date/bank), applied-to table (number + amount, or `Advance on SO/…` / `Credit`), notes, `Received with thanks` (receipts only), `Authorised Signatory`; `CANCELLED` banner with "Applied before cancel" from moves.

- [ ] **Step 1: Write failing tests** `test_receipt_pdf_contents` (extract text: number, `Payment Receipt`, amount in words, `Received with thanks`, invoice number), `test_refund_pdf_title`, `test_cancelled_receipt_pdf_banner_and_applied_before_cancel`, `test_pdf_needs_download_permission`, `test_dashboard_outstanding_receivables`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** using the invoice PDF machinery (lazy WeasyPrint HTML, company logo URI).
- [ ] **Step 4: Run** → PASS; full suite, ruff; export openapi.json.
- [ ] **Step 5: Commit** `feat(api): payment receipt and refund PDFs`.

**Owner gate:** after Task 5, show the owner text mockups of screens 1–5 (Payments list; Record payment; Payment detail; Order/Invoice payment cards with Apply credit; Customer payments + Refund) and get approval before Task 6. Save the approved mockups to the SDD workspace as `approved-screens.md`.

### Task 6: CRM — Payments list, record payment, payment detail

**Files:**
- Create: `src/api/payments.ts`, `src/routes/sales/payments/{index.tsx,search.ts,detail.tsx,RecordPaymentDialog.tsx,RefundDialog.tsx,ProofField.tsx,StatusBadge.tsx,payments.test.tsx}`
- Modify: `src/router.tsx` (`/sales/payments`, `/sales/payments/$id`), `src/layout/nav.ts` (Sales → Payments, `payments.view`, icon `Wallet`; SEARCHABLE entry; breadcrumb `payments: 'Payments'`), `src/api/schema.d.ts` (`pnpm gen:api`)

**Interfaces:**
- Produces: `RecordPaymentDialog({ customerId?, orderId?, invoiceId?, open, onOpenChange })` — prefills target and default amount from server figures (order balance / invoice due); without a target, shows the customer's open invoices (oldest first) and open orders with Apply amounts, "Fill oldest first", and a live "Unallocated → credit ₹X" line computed as `amount − Σ entered` with `parseFixed` BigInt math (display only; the server is authoritative). `ProofField` (drag-drop/file/camera `accept="image/*,application/pdf"`, shows "Proof missing" hint for non-cash). `PaymentStatusBadge` (Active/Cancelled) and `ProofMissingChip`. `invalidatePayments(qc)` refreshes payments, sales-invoices, sales-orders, customers.

- [ ] **Step 1: Write failing tests** `list_filters_kind_mode_customer_dates_proof_missing`, `record_from_payments_new_allocates_and_sends_remainder_to_credit`, `over_allocation_blocked_before_submit`, `422_field_errors_shown_next_to_fields`, `proof_required_hint_for_upi_not_cash`, `detail_shows_applied_rows_and_move_history`, `cancel_requires_reason_and_permission`, `reallocate_credit_to_open_invoice`, `download_receipt_needs_permission`.
- [ ] **Step 2: Run** `pnpm exec vitest run --dir src src/routes/sales/payments` → FAIL.
- [ ] **Step 3: Implement** to the approved mockups on the redesign primitives.
- [ ] **Step 4: Run** full CRM checks → PASS.
- [ ] **Step 5: Commit** `feat(crm): payments list, record payment, payment detail`.

### Task 7: CRM — order, invoice, customer and dashboard integration

**Files:**
- Modify: `src/routes/sales/orders/detail.tsx`, `src/routes/sales/invoices/{detail.tsx,index.tsx,search.ts}`, `src/routes/customers/detail.tsx`, `src/routes/dashboard.tsx`, tests beside each

**Interfaces:**
- Consumes: Task 6 `RecordPaymentDialog`, `RefundDialog`, `invalidatePayments`; API figures from Task 3/4.

- [ ] **Step 1: Write failing tests** `order_payments_card_shows_received_applied_advance` + `record_payment_from_order_prefills_balance` + `use_credit_as_advance_when_customer_has_credit`; `invoice_shows_paid_due_and_status_chip` + `apply_credit_button_amount_and_call` + `record_payment_from_invoice_prefills_due`; `invoices_list_payment_status_column_and_filter`; `customer_tiles_outstanding_advance_credit` + `refund_from_credit_up_to_credit`; `dashboard_outstanding_receivables_tile`; each hidden without `payments.view` / action hidden without `payments.create`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** to the approved mockups.
- [ ] **Step 4: Run** full CRM checks → PASS.
- [ ] **Step 5: Commit** `feat(crm): payment figures on orders, invoices, customers and dashboard`.

### Finish
- Whole-branch review per side (API then CRM + seams), one fix wave each, scoped re-reviews.
- Manual check on a copy of the dev DB: ₹1,82,900 paid up front on a 3-laptop + 10-mouse order (UPI with proof), two partial invoices auto-paid, Close remaining → credit ₹59,000 applied to a new order's invoice, a refund, receipt PDFs; drop the copy.
- Back up the dev DB, then migrate it to 0023. Update `docs/STATUS.md` (uncommitted), fill Execution notes and Follow-ups below.

## Execution notes
- Built subagent-driven, 2026-12-06: API Tasks 1–5 (586fac2..53ac9e7), CRM Tasks 6–7 (d7dabd3..143368f), each task reviewed; review fix rounds on Tasks 2, 3, 4, 6, 7.
- Owner waived the screen-mockup gate ("once backend is done then do the frontend as well"); the controller wrote the screen layouts from the spec and the CRM followed them.
- Final API review (owner scenario walked end to end, every figure reconciled) → fix wave 274c638: oldest-first is (payment_date, created_at, number), not the random uuid; payment fields on invoice/order views are null without `payments.view` (and the invoice `payment_status` filter is 403 without it); system Purchase Manager loses `payments.view` in 0023 (customer receipts aren't theirs; vendor payments get their own codes in R1c); `test_owner_scenario`; API additions for the screens: customer summary `open_orders` with `room_for_advance` (history capped at 50 + `history_total`), order `room_for_advance` / `unpaid_invoices_due` / `customer_credit`, invoice `customer_credit`, apply-credit responses with the new due/advance, user names on payments and moves, `refunds_this_month`, refund cheque fields; PDF view+download.
- Final CRM review → fix wave b82ef5b (API) + 3f62c7f (CRM): `GET /customer-payments/{id}/proof` behind `payments.view` (files.download is admin-only), applied-to rows ordered invoices → advances → credit, dashboard tile clickable only with `invoices.view`, payment queries refreshed after invoice/order actions, Record payment blocks Save if open items fail to load, cheque fields on refunds, Use credit behind a confirm.
- Rulings: ₹1 round-off between order and invoice totals accepted (shows as ₹1 due or ₹1 credit); invoice cancel on a closed order goes to credit, per the spec, and the order's Use credit puts it back; the Payments list shows refunds as "Refund of credit" (detail lists the receipts drawn from).
- Manual check on a copy of the dev DB: the owner scenario (₹1,82,900 UPI advance, two invoices auto-paid, Close remaining → ₹59,000 credit, credit applied to a new order's invoice, refund, invoice cancel, refused payment cancel, refund cancel, payment cancel) matched at every step; receipt, cancelled receipt and refund voucher PDFs checked by eye. Dev DB backed up and migrated to 0023.
- Final: API 984 passed / 2 skipped, CRM 577 passed.

## Follow-ups
- ₹1 round-off: a customer who paid the exact order total can end with ₹1 due or ₹1 credit; consider letting the last invoice of a fully paid order absorb it.
- Proof and file reads return 500 on a Drive error (writes map to 502/503); map `StorageError` via `storage_http_error` on `/customer-payments/{id}/proof` and `/files/{id}/content`.
- Customer payment summary runs 2 queries per open order; batch them if customers get many open orders.
- A merged credit row keeps its first `source`; the move history is the true record (the CRM doesn't show the row source).
- No journals yet: receipts/refunds don't post to accounts (Option A); journals and ledgers come in a later round.
- Vendor payments (R1c) need their own permission codes, not `payments.*`.
- The customer summary history shows the newest 50; "View all" goes to the Payments list filtered by customer.
