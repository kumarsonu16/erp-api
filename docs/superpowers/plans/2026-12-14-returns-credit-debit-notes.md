# Returns — Credit Notes & Debit Notes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Sales returns (credit notes) and purchase returns (debit notes) with stock, serials, GST journals, money applied to the invoice/bill, PDFs and CRM screens.

**Architecture:** New `app/credit_notes` and `app/debit_notes` modules (draft → confirm → cancel), each creating a note-kind customer/vendor payment that the existing allocation/move logic applies to the original document; stock through `receive_stock` / `remove_stock`; journals in `app/accounting/posting.py`.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, pytest + testcontainers, WeasyPrint templates; React 19/TS, TanStack, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-14-returns-credit-debit-notes-design.md`

## Global Constraints
- Worktrees `erp-api-rounds` / `erp-crm-rounds` only (branch `feat/accounting-rounds`); never the main `erp-api` / `erp-crm` trees; never alembic/scripts against the shared dev DB.
- Migration `0028_credit_debit_notes.py`, revision "0028", down_revision "0027".
- Numbers `CN/26-27/00001` (doc type `credit_note`), `DN/26-27/00001` (doc type `debit_note`), taken at confirm.
- Reasons — credit: `returned` "Goods returned", `damaged` "Damaged in transit", `wrong_item` "Wrong item sent", `other` "Other"; debit: `returned` "Goods returned", `damaged` "Damaged / defective", `excess` "Excess quantity", `other` "Other".
- Payment kinds: customer `credit_note`, vendor `debit_note` (mode NULL). Journal source types `credit_note`, `debit_note`.
- Credit note journal: Dr 4000 taxable, Dr 2100/2101/2102 GST, ± 4900 / Cr 2300 (party customer); restock Dr 1200 / Cr 5000 at the sale's movement cost. Debit note: Dr 1400 (party vendor) / Cr 1200 stock value, Cr 1300–1303 GST, difference to 5200, ± 4900. Cancel reverses dated IST today; journal counter last lock.
- Amounts per unit from the source line (taxable ÷ qty, same GST rate and split); total rounded like the source document; full-return rule: last note = source total − earlier notes.
- Permissions: `credit_notes` / `debit_notes` (view, create, delete) — Admin all; Sales Manager credit all; Purchase Manager debit all; Accountant view+create on both.
- Commit trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`; never stage `.env`, `.env.example`, `.claude/`, `.superpowers/`, `docs/STATUS.md`.
- API checks: `STORAGE_BACKEND=local uv run pytest -q`, ruff check + format check, `STORAGE_BACKEND=local uv run python scripts/export_openapi.py openapi.json`. CRM: `OPENAPI_PATH=../erp-api-rounds/openapi.json pnpm gen:api`; `pnpm exec vitest run --dir src --testTimeout=30000 && pnpm build && pnpm lint`.

## Review Focus
1. Invoice already fully paid → credit note leaves the whole amount as customer credit; invoice still "paid"; customer ledger shows the credit.
2. Two credit notes on the same invoice racing → can't return more than invoiced (lock the invoice row).
3. Cancelling a credit note whose credit was refunded / used elsewhere → refused with a clear message.
4. Returning the last units of a 3-line invoice → total equals invoice total − earlier notes to the paisa; journal balances.
5. Debit note on a bill whose goods were partly sold → can't return more than free stock; serial already sold → refused.

---

### Task 1: Schema 0028, models, permissions, numbering, payment kinds
**Files:** Create `alembic/versions/0028_credit_debit_notes.py`, `app/credit_notes/{__init__,models}.py`, `app/debit_notes/{__init__,models}.py`; Modify `app/payments/models.py` (kind `credit_note`, `credit_note_id`), `app/vendor_payments/models.py` (kind `debit_note`, `debit_note_id`), `app/inventory/models.py`, `app/serials/models.py`, numbering, rbac permissions + seed, models registry, posting SOURCE_TYPES. Test `tests/test_credit_debit_notes_schema.py`.
**Produces:** `CreditNote` (number, invoice_id, customer_id, note_date, reason, notes, status draft|confirmed|cancelled, taxable_total, cgst, sgst, igst, cess, round_off, total, cancel fields, audit), `CreditNoteLine` (credit_note_id, invoice_line_id, product_id, qty, back_in_stock bool, unit_taxable, gst_rate, taxable, cgst, sgst, igst, cess, total, stock_value, position); `DebitNote` / `DebitNoteLine` mirror with bill_id, vendor_id, bill_line_id, stock_value.
- [ ] Failing tests (constraints, prefixes, migration up/down/up, grants, payment kind CHECKs) → implement → full suite → commit `feat(api): credit and debit note schema (0028)`.

### Task 2: Credit notes — service, API, stock, serials, journal, money
**Files:** Create `app/credit_notes/{service,schemas,router}.py`; Modify `app/main.py`, `app/accounting/posting.py` (+backfill), `app/accounting/labels.py`, `app/invoices/service.py` (cancel guard; invoice view `credit_notes` list), `app/ledgers/service.py` labels if needed, `openapi.json`. Test `tests/test_credit_notes.py`.
**Produces:** `POST /credit-notes` (body invoice_id, note_date, reason, notes, lines [{invoice_line_id, qty, back_in_stock, serial_ids}]), `PUT/DELETE /credit-notes/{id}` (draft), `POST /credit-notes/{id}/confirm`, `POST /credit-notes/{id}/cancel` (reason), `GET /credit-notes` (status, customer_id, invoice_id, from, to, q, limit, offset), `GET /credit-notes/{id}` (lines, amounts, serials, applied amount, credit left, journal link), `GET /sales-invoices/{id}/returnable` (per line: invoiced, returned, returnable qty, serials returnable).
- [ ] Failing tests: RF1–RF4, `test_restock_cost_and_journal`, `test_not_back_in_stock_serial_defective`, `test_invoice_cancel_blocked`, `test_permissions`, `test_backfill_credit_note`, `test_ledger_row_label` → implement → full suite → commit `feat(api): credit notes for sales returns`.

### Task 3: Debit notes — service, API, stock, serials, journal, money
**Files:** Create `app/debit_notes/{service,schemas,router}.py`; Modify `app/main.py`, posting (+backfill), labels, `app/purchases/service.py` (cancel guard; bill view `debit_notes`), `openapi.json`. Test `tests/test_debit_notes.py`.
**Produces:** same shapes under `/debit-notes` and `GET /purchase-invoices/{id}/returnable`.
- [ ] Failing tests: RF5, `test_bill_due_reduced`, `test_paid_bill_leaves_advance`, `test_stock_value_difference_to_5200`, `test_cancel_restores_stock_and_serials`, `test_bill_cancel_blocked`, `test_full_return_rule`, `test_permissions`, `test_backfill_debit_note` → commit `feat(api): debit notes for purchase returns`.

### Task 4: PDFs
**Files:** Create `app/credit_notes/pdf.py` + `templates/credit_note.html`, `app/debit_notes/pdf.py` + `templates/debit_note.html`; routes `GET /credit-notes/{id}/pdf`, `GET /debit-notes/{id}/pdf` (confirmed or cancelled only; cancelled watermark). Mirror `app/invoices/pdf.py`. Test `tests/test_notes_pdf.py` (text extraction: title, number, original doc number/date, GSTINs, HSN, totals).
- [ ] → commit `feat(api): credit and debit note PDFs`.

### Task 5: CRM — Credit notes
**Files:** `src/api/creditNotes.ts`, `src/routes/sales/credit-notes/{index,editor,detail}.tsx` + tests; invoice detail "Return goods" button (perm `credit_notes.create`, invoice issued) and "Returns" card; nav Sales → Credit notes; breadcrumbs/palette; journals `sourceHref` for `credit_note`; ledger row links.
- [ ] Editor from invoice: lines with returnable qty, qty input, Back in stock toggle, serial picker; live totals from server preview or computed from unit values; Confirm/Cancel dialogs; Download PDF → commit `feat(crm): credit notes`.

### Task 6: CRM — Debit notes
**Files:** `src/api/debitNotes.ts`, `src/routes/purchases/debit-notes/*` + tests; bill detail "Return to supplier" + "Returns" card; nav Purchases → Debit notes; `sourceHref` for `debit_note`.
- [ ] Mirror Task 5 → commit `feat(crm): debit notes`.

### Final
- [ ] Whole-branch review; one fix wave. Verify on `erp_rounds` DB.

## Execution notes
- API: ea002c4 schema 0028 · 04506e8 credit notes · 31ef280 fix (serial provenance in `credit_note_line_serials` / `debit_note_line_serials` — 0028 amended before any DB applied it; honest cancel message; per-product stock check) · e0213d6 debit notes · c058467 PDFs · 2328acb final fixes (`serials_required`, debit PDF tax type from the bill, PDF tests, note links on payments and product history). Full suite 1264 passed.
- CRM: defcc9f credit notes · b3e7b2a debit notes (shared `src/routes/returns/shared.tsx`) · final fixes (PDF buttons, picks only when `serials_required`, note-holder rows on payments screens, wording). Vitest 743.
- My calls during the build: a note's money is held as a payment of kind `credit_note` / `debit_note` numbered like the note and applied to its invoice/bill; a credit note can't be cancelled once its credit is used on another invoice (plain message); a resold unit can be returned again (the earlier note's cancel is guarded instead); full-return total on a debit note excludes the bill's other charges (freight); rupee rounding on a debit note only when the bill total is whole rupees; draft totals on screen are an estimate, the saved draft shows exact amounts.
- Known limitation: goods a customer returned as damaged (not back in stock) can't go back to the supplier on a debit note — they never re-entered stock.
- Verified on copy DB `erp_rounds` (0028, backfill dry run balanced 154,866.20): full return of INV/26-27/00002 → CN/26-27/00001 ₹1,770 (taxable 1,500, CGST 135, SGST 135); invoice due 1,770 → 0; journal Dr 4000 1,500, Dr 2100 135, Dr 2101 135, Cr 2300 1,770, restock Dr 1200 / Cr 5000 1,000; cancel restored due 1,770.

## Follow-ups
- Return damaged / defective goods to the supplier (separate flow).
- Remove-at-bill-cost can leave Inventory (1200) different from stock value when the average has moved a lot (same pattern as bill cancel).
- `BillReturnable.invoice_date` field name; shared PDF template for both notes.
