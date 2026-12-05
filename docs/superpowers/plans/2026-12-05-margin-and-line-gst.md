# Selling price ↔ margin, editable line GST % Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let staff set a product's selling price or margin % (linked, margin on selling price) in Inventory, and override the GST % per quote/order line (default from the HSN rate).

**Architecture:** Margin is CRM-only: computed from `selling_price` and `avg_cost` (both already in the stock list and product detail); only `selling_price` is saved. Line GST override is a new optional `gst_rate` on line input plus a stored `gst_rate_manual` flag; `resolve_lines` in `app/sales/quotations.py` stays the one place rates are decided, so preview, save, convert, duplicate and PDFs all follow.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, pytest + testcontainers; React 19/TS, TanStack, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-05-margin-and-line-gst-design.md`

## Global Constraints
- Margin % = (selling price − cost) ÷ selling price × 100, 2 dp, half-up (away from zero for negatives) — same as `margin_pct` in `app/sales/quotations.py`.
- Price from margin = cost ÷ (1 − margin ÷ 100), 2 dp half-up. Margin must be < 100: copy "Margin must be below 100%".
- No cost (avg_cost 0 or missing): Margin % disabled, hint "Margin appears once the product has a purchase cost".
- Line `gst_rate`: optional Decimal, 0–100, max 2 decimal places; suggestions 0, 0.25, 3, 5, 12, 18, 28, 40.
- Warning copy: `GST 12% differs from HSN 8471 rate 18%` (rates with trailing zeros stripped: 12.00 → 12, 0.25 → 0.25); for a product without HSN: `GST 12% differs from product rate 18%`. Code `rate_mismatch`. Not blocking.
- Migration `0021` (down_revision `0020`). Never run alembic on the dev DB.
- Commands: API `STORAGE_BACKEND=local uv run pytest -q`, `uv run ruff check . && uv run ruff format --check .`, `STORAGE_BACKEND=local uv run python scripts/export_openapi.py openapi.json`; CRM `pnpm gen:api`, `pnpm test && pnpm build && pnpm lint` (lint baseline 8 warnings).
- Commit trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage erp-api `docs/STATUS.md`, `.superpowers/`, erp-crm `.env.example`. Don't touch `erp-api/.env`.

## Review Focus
- A manual rate on an order line with a reservation: editing the rate must not touch the reservation (line matched in place). Test in Task 1.
- Reset (null) on a manual line of an old quote re-resolves on the document date, not today. Test in Task 1.
- include_gst off: manual rates still stored and carried to the order (orders always add GST). Test in Task 1.
- Typing in Margin then Price then Margin must not loop or jitter (the field the user is typing in is never overwritten). Test in Task 3.
- A product whose cost changes after the page loaded: margin shown from the loaded cost; saving sends only the price. Covered by Task 3's "saves only selling_price" test.

---

### Task 1: API — per-line GST override

**Files:**
- Create: `alembic/versions/0021_line_gst_rate_manual.py`
- Modify: `app/sales/models.py` (QuotationLine, SalesOrderLine), `app/sales/schemas.py` (`QuotationLineIn`, line output schemas at the two `gst_rate: Decimal` fields), `app/sales/quotations.py` (`ResolvedLine`, `resolve_lines`, `fill_line`, `line_views`, `duplicate`), `app/sales/orders.py` (`convert_quotation`), `openapi.json`
- Test: `tests/test_sales_line_gst.py` (new), migration test alongside existing migration tests

**Interfaces:**
- Produces: line input field `gst_rate: Decimal | None = None` (inherits to `SalesOrderLineIn`); line output field `gst_rate_manual: bool`; `ResolvedLine.gst_rate_manual: bool = False`; warning `{"code": "rate_mismatch", "line_no": int, "message": str}`.

Rate rule in `resolve_lines` (per incoming line):
- `gst_rate` given → that rate, manual = True. HSN snapshot as today (matched line keeps its `hsn_code`; new line resolves it).
- `gst_rate` null, matched stored line not manual → stored rate (unchanged behaviour), manual = False.
- `gst_rate` null, matched stored line manual → re-resolve from the HSN master on `doc_date` (fallback product rate), manual = False.
- `gst_rate` null, no match → resolve as today, manual = False.
`fill_line` sets `ln.gst_rate_manual`. `duplicate` and `convert_quotation` pass `gst_rate=ln.gst_rate if ln.gst_rate_manual else None` when building line inputs. `rate_mismatch` is emitted wherever `no_hsn` warnings are (stored-document views and previews) for manual lines whose rate differs from the HSN rate on the document date (or product rate when no HSN).

- [ ] **Step 1: Write failing tests** in `tests/test_sales_line_gst.py` (reuse fixtures from `tests/helpers_sales.py`):
  - `test_manual_rate_used_in_totals_intra_and_inter`: product HSN 18%, line `gst_rate: "12"`, unit 1000 qty 1 → intra CGST 60.00 / SGST 60.00; inter IGST 120.00; line `gst_rate == "12.00"`, `gst_rate_manual is True`.
  - `test_omitted_rate_uses_hsn_and_is_not_manual`.
  - `test_null_on_manual_line_resets_to_hsn_rate_on_document_date`: quote dated before an HSN rate change; set manual 12, then PUT with `id` and `gst_rate: null` → the HSN rate effective on the quote date, manual False.
  - `test_manual_rate_kept_on_put_and_through_convert_even_without_gst`: include_gst False quote with manual 5 → accept → convert → order line 5.00, manual True, GST added.
  - `test_duplicate_keeps_manual_rate`.
  - `test_rate_mismatch_warning`: message exactly `GST 12% differs from HSN <code> rate 18%`; no-HSN product → `GST 12% differs from product rate 18%`; equal manual rate → no warning.
  - `test_gst_rate_bounds`: `-1`, `100.01`, `12.345` → 422; `0` and `100` accepted.
  - `test_manual_rate_edit_keeps_reservation`: confirmed order line reserved 1; PUT same line id with `gst_rate: "5"` → reserved_qty still 1, `assert_reservation_invariant` holds.
  - Migration up/down/up for 0021 (column present with default false after up, absent after down).
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest -q tests/test_sales_line_gst.py` — expected FAIL (unknown field `gst_rate`).
- [ ] **Step 3: Implement** migration 0021 (`gst_rate_manual BOOLEAN NOT NULL DEFAULT false` on `quotation_lines` and `sales_order_lines`, `server_default=sa.false()`), models, schemas (`gst_rate: Annotated[Decimal | None, Field(ge=0, le=100, max_digits=5, decimal_places=2)] = None`), the rate rule, warnings, duplicate/convert. Regenerate openapi.
- [ ] **Step 4: Run** full suite + ruff — expected all pass, clean.
- [ ] **Step 5: Commit** `feat(api): editable GST % per quote and order line`.

### Task 2: CRM — GST % input on quote/order lines

**Files:**
- Modify: `src/components/sales/LinesEditor.tsx`, `src/routes/sales/quotations/editor.tsx`, `src/routes/sales/quotations/detail.tsx` (convert-dialog preview body), `src/routes/sales/orders/editor.tsx`, `src/routes/sales/orders/toEditorLines.ts`, `src/api/schema.d.ts` (via `pnpm gen:api`)
- Test: `src/routes/sales/quotations/quotations.test.tsx`, `src/routes/sales/orders/orders.test.tsx`, LinesEditor tests if present

**Interfaces:**
- Consumes: Task 1 `gst_rate` input / `gst_rate_manual` output.
- Produces: editor line field `gstRate: string` ('' = use HSN rate). Line body sends `gst_rate: line.gstRate.trim() || null`. Loading a stored line: `gstRate = l.gst_rate_manual ? l.gst_rate : ''`.

- [ ] **Step 1: Write failing tests:**
  - GST % column is an input when `showGst` (aria-label `GST % line N`), showing `gstRate` if set, else the priced line's `gst_rate`; hidden when GST is off.
  - Typing `12` sends `gst_rate: "12"` in the preview and save bodies; a "Use HSN rate" button (aria-label `Use HSN rate line N`) appears only when `gstRate` is set and clicking it sends `gst_rate: null`.
  - Values outside 0–100 or with >2 decimals show `GST % must be 0–100 with up to 2 decimals` and block Save.
  - Input offers a datalist with 0, 0.25, 3, 5, 12, 18, 28, 40.
  - Editing an order loads a manual line's rate into the input and resends it on save; non-manual lines send `null`.
  - `rate_mismatch` warnings render via the existing WarningsList.
- [ ] **Step 2: Run** `pnpm test` — expected FAIL.
- [ ] **Step 3: Implement.** Totals still come only from the server preview.
- [ ] **Step 4: Run** `pnpm test && pnpm build && pnpm lint` — pass, lint 8.
- [ ] **Step 5: Commit** `feat(crm): editable GST % on quote and order lines`.

### Task 3: CRM — selling price ↔ margin in Inventory

**Files:**
- Create: `src/routes/inventory/margin.ts`, `src/routes/inventory/margin.test.ts`
- Modify: `src/routes/inventory/ProductFields.tsx`, `src/routes/inventory/detail.tsx`, `src/routes/inventory/new.tsx`, `src/routes/inventory/index.tsx`
- Test: `src/routes/inventory/detail.test.tsx`, `src/routes/inventory/index.test.tsx`

**Interfaces:**
- Produces: `marginFromPrice(price: string, cost: string | null): string | null` and `priceFromMargin(margin: string, cost: string | null): string | null` — 2-dp strings; null when input not a decimal, cost missing/≤ 0, price ≤ 0, or margin ≥ 100. Use the BigInt fixed-point helpers in `src/routes/purchases/money.ts` (`parseFixed`) — no JS-number money math.

- [ ] **Step 1: Write failing tests:**
  - `margin.test.ts`: cost `2966.1000`: `priceFromMargin('20') === '3707.63'`, `marginFromPrice('3500') === '15.25'`, `marginFromPrice('2000') === '-48.31'`, `priceFromMargin('0') === '2966.10'`, `priceFromMargin('100') === null`, cost `0` → both null.
  - Detail: Selling price, Margin % and read-only Cost (`formatMoney(avg_cost)`) side by side; typing margin 20 sets price 3707.63; typing price 3500 sets margin 15.25; the field being typed is never rewritten; margin ≥ 100 shows `Margin must be below 100%` and blocks save; save PATCH body contains `selling_price` and no margin field.
  - Cost 0 (and the New product page): Margin % disabled with hint `Margin appears once the product has a purchase cost`.
  - List: "Margin %" column after Selling price; `—` when no price or cost 0; negative margin has a red text class.
- [ ] **Step 2: Run** `pnpm test` — expected FAIL.
- [ ] **Step 3: Implement** (Margin % is local form state, not in the zod schema's submitted fields).
- [ ] **Step 4: Run** `pnpm test && pnpm build && pnpm lint` — pass, lint 8.
- [ ] **Step 5: Commit** `feat(crm): selling price and margin linked in inventory`.

## Execution notes (2026-12-05)
- Built task by task with a review after each, then a whole-branch review (ready to merge) and one fix wave. erp-api `f9fc0d8..a68f0c5`, erp-crm `ab9edca..7f7c374`. Final: API 807 passed / 1 skipped, ruff clean; CRM 456 passed, build OK, lint at the 8-warning baseline. Dev DB migrated to 0021 after a rehearsal on a copy.
- Owner decisions: margin on selling price; selling prices set per product (no cost fallback); GST % per line defaults from HSN and is editable. Claude's call: price is stored, margin is calculated, so a cost change moves the margin, not the price.
- Decisions during the build: sending `gst_rate` makes a line manual; null on a manual line resets to the HSN rate (and current HSN code) on the document date, so the CRM resends manual rates on every save/preview; convert and duplicate carry manual rates; changing a line's product clears its manual rate; with GST off a manual rate stays visible with a reset; `margin_pct` is empty when cost ≤ 0 (matches the product page); the GST input shows the HSN rate as a placeholder.
- Dev data fix (owner): SO/26-27/00001's line moved from a duplicate "CIRCLE CABINET…" product (created by a cancelled bill) to the real one, now reserving its unit; the duplicate set inactive.

## Follow-ups
- Product page: typing a margin that reproduces the saved price can reformat the Margin % box mid-typing (e.g. "20" → "20.00"); reset on form submit/reset instead of the dirty flag.
- Product page margin uses the all-warehouse average cost; quote lines use the MAIN warehouse. Same today (one warehouse); revisit when a second warehouse is added.
- `_rate_mismatch` does one HSN rate lookup per manual line (fine at quote size).
