# Stock Adjustments + Stock In/Out Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Numbered stock adjustment documents (in/out with reason, serials, journal, cancel) and a Stock in/out report.

**Architecture:** New `app/stock_adjustments` module mirroring `app/opening_stock` (draft → confirm → cancel, lines, serial entry after confirm), using `receive_stock` / `remove_stock` with movement type `manual_adjustment`, and posting a journal via `app/accounting/posting.py`. New `app/stock_report` read-only module. CRM screens mirror Inventory → Opening stock.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, pytest + testcontainers; React 19/TS, TanStack, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-14-stock-adjustments-design.md`

## Global Constraints
- Work only in worktrees `erp-api-rounds` / `erp-crm-rounds` (branch `feat/accounting-rounds`). Never touch `erp-api` / `erp-crm` main trees (another session's uncommitted work). Never run alembic/scripts against the shared dev DB (port 5434, db `erp`).
- Migration `0027_stock_adjustments.py` with revision "0027", **down_revision "0025"** (the shared dev DB's 0026 belongs to another, uncommitted line; a merge revision joins them later).
- API: `STORAGE_BACKEND=local uv run pytest -q`, ruff check + format check, re-export openapi. CRM: `OPENAPI_PATH=../erp-api-rounds/openapi.json pnpm gen:api`; `pnpm exec vitest run --dir src --testTimeout=30000 && pnpm build && pnpm lint`.
- Commit trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage `.env`, `.env.example`, `.claude/`, `.superpowers/`, `docs/STATUS.md`.
- Number `SA/26-27/00001` (doc type `stock_adjustment`, prefix `SA`), taken at confirm (like opening stock). Movement type `manual_adjustment`.
- Reasons exactly: `count_correction` "Count correction", `damaged` "Damaged / written off", `lost` "Lost / stolen", `found` "Found", `other` "Other". Directions `in` | `out`.
- Journal `source_type='stock_adjustment'` (add to `SOURCE_TYPES`), dated the adjustment date; out Dr 5200 / Cr 1200, in Dr 1200 / Cr 5200, netted per document; zero value posts nothing; cancel reverses dated IST today; journal counter last.
- Serial statuses gain `written_off`; damaged outs → `defective`, other outs → `written_off`; cancel → `in_stock`.
- Permissions module `stock_adjustments` (view, create, edit, delete): Admin all; Inventory Manager + Purchase Manager view/create/edit; Accountant view. Report: `inventory.view`.
- No Debit/Credit wording on screens.

## Review Focus
1. Out line on a product with reserved stock → refused with free qty in the message.
2. Cancel after stock from an `in` line was sold → refused; after an `out` line → restores qty at the cost it left at; average cost and 1200 stay consistent.
3. Serial-tracked out without picking serials, or picking sold/other-product serials → refused.
4. Stock report closing qty equals current on-hand for a period ending today; opening = Σ movements before `from`.
5. Two confirms racing on the same product don't oversell (row lock on stock balance, as purchases/sales).

---

### Task 1: Schema, models, migration 0027, permissions, numbering

**Files:** Create `alembic/versions/0027_stock_adjustments.py`, `app/stock_adjustments/{__init__,models}.py`; Modify `app/inventory/models.py` (movement FK), `app/serials/models.py` (status `written_off`, `stock_adjustment_line_id`, `removed_by_adjustment_line_id`, one-source CHECK), `app/numbering/service.py`, `app/rbac/permissions.py`, `app/rbac/seed.py`, `app/models_registry.py`, `app/accounting/posting.py` (SOURCE_TYPES). Test `tests/test_stock_adjustments_schema.py`.

**Interfaces — Produces:** `StockAdjustment` (number nullable until confirm, adj_date, reason, notes, status draft|confirmed|cancelled, cancel_reason, cancelled_at/by, confirmed_at/by, created_by/at), `StockAdjustmentLine` (adjustment_id, product_id, direction, qty > 0, unit_cost nullable (in only), value (set at confirm), note, position).

- [ ] Step 1: failing tests — tables/checks (qty ≤ 0, bad direction/reason → IntegrityError), prefix `SA/26-27/00001`, migration up/down/up incl. grants, `stock_adjustments` in IN_USE_MODULES, serial `written_off` allowed.
- [ ] Step 2: run → FAIL. Step 3: implement. Step 4: run → PASS; full suite green. Step 5: commit `feat(api): stock adjustment schema (0027)`.

### Task 2: Adjustment service, API, journal, backfill

**Files:** Create `app/stock_adjustments/{service,schemas,router}.py`; Modify `app/main.py`, `app/accounting/posting.py` (`post_stock_adjustment`, backfill), `app/accounting/router.py` / `labels.py` (label `SA/…`, filter `stock_adjustment_id`), `openapi.json`. Test `tests/test_stock_adjustments.py`.

**Interfaces — Produces:** `POST /stock-adjustments` (draft), `PUT /stock-adjustments/{id}` (draft only), `DELETE /stock-adjustments/{id}` (draft only), `POST /stock-adjustments/{id}/confirm` (body `serials: {line_id: [serial_id]}` for serial-tracked out lines), `POST /stock-adjustments/{id}/cancel` (reason), `GET /stock-adjustments` (status, reason, date range, search; limit/offset), `GET /stock-adjustments/{id}` (lines with product, value, serials, pending serial counts for in lines), `POST /stock-adjustments/{id}/lines/{line_id}/serials` (add serials to a confirmed in line, like opening stock).

- [ ] Step 1: failing tests — `test_confirm_out_and_in` (qty, avg cost, movements typed manual_adjustment with link, journal lines and amounts), `test_reserved_stock_refused` (RF1), `test_cancel_rules` (RF2), `test_serial_out_rules` (RF3), `test_serial_in_after_confirm`, `test_concurrent_confirms` (RF5, committed DB), `test_zero_value_no_journal`, `test_backfill_stock_adjustment`, `test_permissions`, `test_journals_label_and_filter`.
- [ ] Steps 2–4 as usual; full suite green; export openapi. Step 5: commit `feat(api): stock adjustments with journals`.

### Task 3: Stock in/out report API + product history date filter

**Files:** Create `app/stock_report/{__init__,service,schemas,router}.py`; Modify `app/inventory/router.py` (movements: `from`/`to` filter, adjustment number/link in rows), `app/main.py`, `openapi.json`. Test `tests/test_stock_report.py`.

**Interfaces — Produces:** `GET /stock-report?from&to&q&category_id&limit&offset` → `{items:[{product_id, name, part_code, opening_qty, in_qty, out_qty, closing_qty, closing_value, in_by_kind{purchase, opening, sale_return, adjustment}, out_by_kind{sale, purchase_return, adjustment}}], totals, total}`; `GET /stock-report.csv` same filters. Kinds map movement types: purchase_receipt→purchase, opening stock (movement with opening_stock_entry_id)→opening, sales_dispatch→sale, manual_adjustment→adjustment, purchase_return/sales_return→their kinds (cancellations of a document net into the same kind).

- [ ] Step 1: failing tests — `test_report_rows` (purchase, sale, adjustments in/out), `test_opening_and_closing` (RF4), `test_filters_and_totals`, `test_csv`, `test_movements_date_filter`, `test_permission`.
- [ ] Steps 2–4; full suite green; export openapi. Step 5: commit `feat(api): stock in/out report`.

### Task 4: CRM — Adjustments screens

**Files:** Create `src/api/stockAdjustments.ts`, `src/routes/inventory/adjustments/{index,editor,detail,search}.tsx|ts` + tests; Modify `src/router.tsx`, `src/layout/nav.ts` (Inventory group "Adjustments"; perm `stock_adjustments.view`), breadcrumbs/palette, `src/routes/inventory/InventoryTabs.tsx` if tabs list sections, `src/api/journals.ts` (label + href for stock_adjustment).

**Interfaces:** Mirror `src/routes/inventory/opening/*` (list with filters, editor with product search lines, direction toggle In/Out, reason select with the exact labels, qty, unit cost for In (prefilled avg cost), confirm dialog with serial pickers for serial-tracked Out lines, detail with value, serials pending for In lines, Cancel with reason, AccountingEntriesPanel by `stock_adjustment_id`).

- [ ] Step 1: failing tests (list filters, editor validation, confirm serial picking, cancel, permissions). Steps 2–4; CRM commands green. Step 5: commit `feat(crm): stock adjustments`.

### Task 5: CRM — Stock in/out report + product history filter

**Files:** Create `src/api/stockReport.ts`, `src/routes/inventory/stock-report.tsx` + test; Modify router/nav ("Stock in/out", `inventory.view`), product detail movements (date filter; adjustment rows link to the adjustment).

**Interfaces:** Period picker (This month default, Last month, This FY, Custom), search, category filter; columns Product · Opening · In · Out · Closing · Value with an expandable breakdown by kind; totals row; Download CSV; row → product page movements with the period.

- [ ] Step 1: failing tests. Steps 2–4; CRM commands green. Step 5: commit `feat(crm): stock in/out report`.

### Final
- [ ] Whole-branch review; one fix wave. Verification DB `erp_rounds` (see the business summary plan's Final) migrated and backfilled; try an adjustment there.

## Execution notes
- API: 4b680ab schema 0027 · fa511a3 service/API/journal · 76c72c4 fix (serials written off no longer count as held; cancel reason required) · 693d4c7 stock report · 69df42b fix (CSV formula guard, from>to 422, wildcard escape, truncated flag) · 01552b8 final fixes (adjustment date rule, serial write-off flag, mapping tests). Full suite 1210 passed.
- CRM: b786396 adjustments screens · 9ac132a Stock in/out page + product history filter · 98facbc final fixes (no ₹0 cost prefill, date limits, serial table). Vitest 703.
- My calls during the build: In lines must send a unit cost (the screen prefills the average cost when it is above zero); confirm/edit/delete-draft use `stock_adjustments.create` like opening stock (the `.edit` permission is unused); report periods use the date stock actually moved (confirmation time); in/out breakdown keeps all six kinds and shows cancellations on the opposite side.
- Built on `feat/accounting-rounds`; migration 0027 chains to 0025 (another session's uncommitted 0026 is on the dev DB — a merge revision joins them later).
- Verified on the copy DB `erp_rounds` (migrated 0025→0028, backfill dry run balanced 148,934.00): "Found" adjustment SA/26-27/00001 +1 at ₹2,966.10 → stock 1→2, report shows it as Adjustment, journal Dr Inventory / Cr Inventory Adjustments 2,966.10, cancel restored stock 1.

## Follow-ups
- Cancelling an In line after the average cost fell can leave Inventory (1200) different from stock value (same pattern exists for purchase cancel).
- Report periods use confirmation time; the journal uses the adjustment date — a back-dated adjustment appears in different months.
- A serial-tracked Out line can't be written off until its serials are entered; add a hint.
- `stock_adjustments.edit` permission is unused (Roles screen checkbox has no effect).
