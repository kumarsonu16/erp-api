# Brands, Categories, HSN/SAC Masters Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Managed Brands, two-level Categories and HSN/SAC codes with dated GST rates, linked from Products and from purchase invoice lines (unknown HSN auto-created for review at confirm).

**Architecture:** New `app/masters` module (models, schemas, `hsn.py` helpers, service, one router file per master) in erp-api; migration 0015 creates the master tables + seed, migration 0016 links products/lines, backfills and drops `products.hsn`. Invoice intake gains DB-aware HSN warnings and find-or-create at confirm. erp-crm gets `src/routes/masters/` pages and pickers on the product detail.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, pytest + testcontainers; React 19 + TS, TanStack Router/Query, react-hook-form + zod, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-04-masters-brands-categories-hsn-design.md`

## Global Constraints

- HSN normalisation: strip spaces, dots, dashes; valid = digits only, length 4, 6 or 8. `kind` = `sac` when code starts with `99`, else `hsn` (editable). Code immutable after create.
- Statuses `active|inactive`; `hsn_codes.source` ∈ `manual|invoice|backfill`; `needs_review` bool.
- Rates: `gst_rate` 0–100 Numeric(5,2); no overlapping periods per code (service, under `SELECT … FOR UPDATE` on the `hsn_codes` row); a new rate starting after the open rate's start closes it at `effective_from − 1 day`; other overlap → 422 `"Overlaps the 18% rate from 2024-04-01"` (format: `Overlaps the {rate:g}% rate from {from}`).
- Line GST % *known* iff any of `igst_pct`, `cgst_pct`, `sgst_pct` non-null; rate = IGST % if set else CGST % + SGST %; explicit 0 is a real rate.
- Confirm never modifies an existing `hsn_codes` row (no rate, no re-flag, no status) and never changes an existing product's `gst_rate`.
- Backfill rate start date `2017-07-01`; backfill ignores product `gst_rate = 0`.
- Delete = hard delete when unused, else deactivate → `{"result":"deleted"|"deactivated"}`; duplicates → 409; format/length → 422 naming the field; every mutation audited (`brand.*`, `category.*`, `hsn_code.*`, `hsn_rate.*`).
- Exact warning copy: `hsn_not_in_master` "Line {n}: HSN {code} is not in the HSN master; it will be added for review on confirm"; `hsn_rate_mismatch` "Line {n}: GST {x}% differs from the HSN master rate {y}% on {date}"; `hsn_inactive` "Line {n}: HSN {code} is inactive in the master"; `invalid_hsn` "Line {n}: HSN/SAC '{raw}' is not 4, 6 or 8 digits; it will be kept as text and not linked to the master". Category delete with children → 409 "Delete or move its subcategories first".
- CRM labels: nav group "Masters" → "Brands", "Categories", "HSN / SAC"; buttons "Add brand", "Add category", "Add subcategory", "Add rate", "Mark reviewed"; badge "Needs review"; review-line tag "new".
- No float in `app/`; regenerate `openapi.json` (`STORAGE_BACKEND=local uv run python scripts/export_openapi.py openapi.json`) after API changes and `pnpm gen:api` in erp-crm.
- Commits on `feat/invoice-intake`, ending `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage `erp-crm/.env.example` or `erp-api/docs/STATUS.md`; don't edit `erp-api/.env`; tests hermetic (`STORAGE_BACKEND=local`).

## Review Focus

1. **Two invoices confirmed at once with the same new HSN** → one code row, both lines linked (ON CONFLICT path). Test: Task 3 `test_ensure_code_on_conflict_returns_existing` (row already present when `ensure_code` inserts → returns it, no duplicate, no audit row).
2. **Vendor prints "8471 30 10" or "8471.30"** → normalised to `84713010` / `847130`, linked; `"84713"` → warning, kept as text, unlinked, confirm succeeds. Test: Task 4 `test_hsn_with_spaces_normalised_and_linked`, `test_invalid_hsn_warns_and_confirms_unlinked`.
3. **Product edit sets a subcategory belonging to a different category** → 422; subcategory without category fills category. Test: Task 3 `test_subcategory_must_match_category`, `test_subcategory_fills_category`.
4. **Line with no GST % at all** → no mismatch warning, new code created without a rate. Test: Task 4 `test_unknown_gst_no_mismatch_no_rate`.
5. **Brand renamed to an existing name with different case ("hp" vs "HP")** → 409. Test: Task 1 `test_brand_duplicate_case_insensitive_409`.

---

### Task 1: API — masters tables, seed, Brands + Categories CRUD

**Files:** Create `app/masters/{__init__,models,schemas,service,brands_router,categories_router}.py`, `alembic/versions/0015_masters.py`; modify `app/models_registry.py`, `app/main.py`, `app/rbac/permissions.py` (`IN_USE_MODULES` += `brands`, `categories`, `hsn`), `openapi.json`. Test `tests/test_masters_brands_categories.py`.

**Interfaces (produces):** models `Brand`, `Category`, `HsnCode`, `HsnRate` exactly per spec "Data" (all four tables created in 0015 so later tasks only alter products/lines). Seed in 0015: §3.3 categories/subcategories and §3.5 brands, skip existing names. Service: `create_brand`, `update_brand`, `delete_or_deactivate_brand`, `list_brands(db, *, q, status, limit, offset) -> tuple[list[Brand], int]`; `create_category(db, actor, name, parent_id)`, `update_category`, `delete_or_deactivate_category`, `category_tree(db, *, status) -> list[CategoryNode]` (`CategoryNode{id,name,status,product_count,children}`). Routes `/api/crm/brands` and `/api/crm/categories` per spec; list routes use `require_any("<module>.view", "products.edit")`. In-use helpers `brand_in_use(db, id) -> bool`, `category_in_use(db, id) -> bool`, `hsn_in_use(db, id) -> bool` live in `app/masters/service.py` and return False in Tasks 1–2; Task 3 makes them query the new product/line columns and tests the used → deactivate path.

- [x] **Step 1: Failing tests:** `test_seed_categories_and_brands` (e.g. "Computer Components" has child "Processor"; brand "Cooler Master" exists); `test_brand_crud_and_audit`; `test_brand_duplicate_case_insensitive_409`; `test_brand_list_q_status_paging`; `test_category_tree_shape`; `test_subcategory_create_under_category`; `test_third_level_rejected_422`; `test_category_with_children_cannot_become_child_422`; `test_category_duplicate_name_same_parent_409` (same name under different parents allowed); `test_delete_category_with_children_409` (exact message); `test_brand_delete_unused_hard_deletes`; permissions (Employee 403 on create; user with only `products.edit` can GET lists); migration up/down/up green.
- [x] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_masters_brands_categories.py -q` → FAIL.
- [x] **Step 3: Implement** per Interfaces; unique indexes on `lower(name)` and `(coalesce(parent_id, '00000000-0000-0000-0000-000000000000'::uuid), lower(name))`; map IntegrityError on those to 409.
- [x] **Step 4: Run** full suite + `uv run ruff check .` → GREEN; regenerate openapi.
- [x] **Step 5: Commit** `feat(api): brand and category masters`.

### Task 2: API — HSN/SAC master and rate history

**Files:** Create `app/masters/hsn.py`, `app/masters/hsn_router.py`; modify `app/masters/{schemas,service}.py`, `app/main.py`, `openapi.json`. Test `tests/test_masters_hsn.py`.

**Interfaces (produces), in `app/masters/hsn.py`:**
- `normalise_hsn(raw: str | None) -> str | None` (stripped string or None when blank; does not validate).
- `is_valid_hsn(code: str) -> bool`; `infer_kind(code: str) -> Literal["hsn","sac"]`.
- `line_gst_rate(ln: InvoiceLine) -> Decimal | None` (None = unknown, per Global Constraints).
- `find_code(db, code: str) -> HsnCode | None` (by normalised code).
- `rate_on(db, hsn_code_id: uuid.UUID, on: date) -> HsnRate | None`; `current_rate(db, hsn_code_id) -> Decimal | None` (rate on today, `app.common.time` today helper).
- `add_rate(db, actor, code: HsnCode, gst_rate: Decimal, effective_from: date, effective_to: date | None) -> HsnRate` (locks code row, auto-close, overlap 422 via `MasterError(message, status_code)`).
- `ensure_code(db, actor, code: str, *, gst_rate: Decimal | None, effective_from: date | None, source: Literal["invoice","backfill"]) -> HsnCode` — `INSERT … ON CONFLICT (code) DO NOTHING RETURNING id`; when inserted: `needs_review=True`, `kind=infer_kind`, add a rate if `gst_rate` and `effective_from` given, audit `hsn_code.created` with `source`; when it existed: return it untouched.
Routes `/api/crm/hsn` per spec (list with `q` code-prefix/description ilike, `kind`, `status`, `needs_review`, `limit/offset` → `{items,total}` each with `current_rate`; detail with `rates[]` ordered by `effective_from`; POST with optional first rate, source `manual`, `needs_review=false`; PATCH; DELETE; rate sub-routes). Lists also accept `products.edit`.

- [x] **Step 1: Failing tests:** `test_normalise_and_validate` (`"8471 30 10"`→`"84713010"` valid; `"8471.30"`→`"847130"`; `"84713"` invalid; `"ABCD"` invalid); `test_infer_kind_sac`; `test_line_gst_rate_known_unknown_zero` (igst 18 → 18; cgst 9 + sgst 9 → 18; igst 0 → 0; all None → None); `test_create_code_with_first_rate`; `test_code_immutable` (PATCH `code` → 422 extra field); `test_duplicate_code_409`; `test_add_rate_auto_closes_open_rate` (18% from 2017-07-01 open, add 12% from 2025-10-01 → first closes 2025-09-30); `test_overlap_422_message`; `test_rate_on_boundaries`; `test_list_filters_needs_review_and_current_rate`; `test_mark_reviewed`; `test_delete_unused_code_hard_deletes` (cascade removes its rates); `test_ensure_code_creates_flagged_with_rate`; `test_ensure_code_existing_untouched` (existing reviewed code, different rate → no new rate, `needs_review` stays False); permissions.
- [x] **Step 2: Run** → FAIL.
- [x] **Step 3: Implement** per Interfaces.
- [x] **Step 4: Run** full suite + ruff → GREEN; regenerate openapi.
- [x] **Step 5: Commit** `feat(api): HSN/SAC master with dated GST rates`.

### Task 3: API — link products and invoice lines, backfill, confirm linking

**Files:** Create `alembic/versions/0016_master_links.py`; modify `app/inventory/{models,schemas,service,router}.py`, `app/purchases/{models,service}.py`, `app/masters/service.py` (real in-use checks), `openapi.json`. Tests `tests/test_product_links.py`, `tests/test_hsn_backfill.py`, extend `tests/test_purchase_confirm.py`.

**Interfaces:**
- Consumes: `ensure_code`, `normalise_hsn`, `is_valid_hsn`, `line_gst_rate`, `current_rate` (Task 2).
- Produces: `Product.brand_id/category_id/subcategory_id/hsn_code_id`; `PurchaseInvoiceLine.hsn_code_id`; `products.hsn` column removed. `create_product(db, *, actor, name, part_code, hsn_code_id: uuid.UUID | None, unit, gst_rate)`. `ProductDetail` adds `brand: Ref|None`, `category: Ref|None`, `subcategory: Ref|None`, `hsn: HsnRef|None` (`Ref{id,name}`, `HsnRef{id,code,current_rate}`) replacing `hsn: str|None`. `ProductUpdate` adds nullable `brand_id`, `category_id`, `subcategory_id`, `hsn_code_id`, drops `hsn`. `StockRow` adds `brand_name`, `category_name`.
- Migration 0016: add columns + indexes; backfill per spec "Backfill" (Python in migration using `sa.text`; normalise/validate inline — do not import app code); drop `products.hsn`; downgrade restores `products.hsn` from the linked code then drops columns.
- Confirm (`app/purchases/service.py` booking loop): for each line, `code = normalise_hsn(ln.hsn)`; if valid → `ensure_code(..., gst_rate=line_gst_rate(ln), effective_from=data.invoice_date, source="invoice")`, set `line.hsn_code_id`; store `line.hsn = code` (normalised) or the raw stripped text when invalid. New product: `hsn_code_id` from its line. Existing product with `hsn_code_id` NULL: set it (audit `product.updated`); different code: untouched; never touch `gst_rate`.

- [x] **Step 1: Failing tests:** product links: `test_patch_brand_category_subcategory_hsn`; `test_subcategory_must_match_category`; `test_subcategory_fills_category`; `test_inactive_master_rejected_unless_unchanged`; `test_detail_returns_refs_and_current_rate`; `test_stock_list_brand_category_names`; `test_brand_used_deactivates`, `test_category_used_deactivates`, `test_hsn_used_deactivates`. Confirm: `test_confirm_creates_code_with_rate_and_review_flag` (rate from invoice date, open); `test_confirm_links_existing_code_untouched`; `test_confirm_new_product_gets_hsn`; `test_confirm_fills_missing_product_hsn_keeps_gst_rate`; `test_confirm_does_not_replace_other_product_hsn`; `test_ensure_code_on_conflict_returns_existing`; `test_cancel_keeps_codes`. Backfill (`test_hsn_backfill.py`, own container like `test_migrations.py`: upgrade to 0015, insert products/vendor/invoice/lines via SQL, upgrade head): `test_backfill_agreeing_rate` (products 18 + line igst 18 → one rate from 2017-07-01, `needs_review`, source `backfill`, links set); `test_backfill_conflicting_rates_no_rate`; `test_backfill_ignores_product_zero`; `test_backfill_invalid_string_unlinked`; downgrade restores `products.hsn`.
- [x] **Step 2: Run** → FAIL.
- [x] **Step 3: Implement** per Interfaces; update existing tests that read/write `products.hsn` (`test_product_manage.py`, `test_inventory.py`, purchase tests) to the new shape.
- [x] **Step 4: Run** full suite + ruff → GREEN; regenerate openapi.
- [x] **Step 5: Commit** `feat(api): link products and invoice lines to masters`.

### Task 4: API — review-time HSN normalisation and warnings

**Files:** Modify `app/purchases/{validation,service,schemas}.py`, `openapi.json`. Test `tests/test_purchase_hsn_review.py`.

**Interfaces:** `validation.py` `_warnings` adds `invalid_hsn` (format only, no DB). `service.py` adds `_hsn_issues(db, data) -> list[Issue]` (warnings: `hsn_not_in_master`, `hsn_rate_mismatch` only when line rate known and `rate_on(invoice_date)` exists and differs, `hsn_inactive`), appended to the draft's `warnings` wherever `_confirm_issues` runs. `LineSuggestion` adds `hsn_in_master: bool | None` (None when blank/invalid). Draft save stores `lines[i].hsn` normalised.

- [x] **Step 1: Failing tests:** `test_hsn_with_spaces_normalised_and_linked` (save "8471 30 10" → draft shows `84713010`; confirm links); `test_invalid_hsn_warns_and_confirms_unlinked` (exact copy; confirm 200; line `hsn` = "84713", `hsn_code_id` NULL; not an error); `test_not_in_master_warning_and_flag` (`hsn_in_master` False, exact copy); `test_rate_mismatch_warning` (master 18% from 2017-07-01, line igst 12, date 2026-11-20 → exact copy); `test_unknown_gst_no_mismatch_no_rate`; `test_zero_gst_is_mismatch_when_master_18`; `test_inactive_code_warning`; `test_missing_hsn_still_warning_only`.
- [x] **Step 2: Run** → FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run** full suite + ruff → GREEN; regenerate openapi.
- [x] **Step 5: Commit** `feat(api): HSN master warnings on invoice review`.

### Task 5: CRM — Masters screens

**Files:** Create `src/routes/masters/{brands,categories,hsn,hsnDetail,search}.tsx|ts` (+ `.test.tsx`), `src/api/masters.ts` (query keys `['brands',…]`, `['categories',…]`, `['hsn',…]`); modify `src/router.tsx`, `src/layout/AppShell.tsx` (a "Masters" group label with the three links, each gated by `<module>.view`), `src/api/schema.d.ts` (`pnpm gen:api`).

- [x] **Step 1: Failing tests:** brands: `brands_list_search_status`, `add_brand_inline`, `rename_brand_inline`, `delete_brand_confirm_shows_deactivated_result`, `brand_409_message`, `brand_actions_gated`; categories: `tree_renders_children`, `add_category_and_subcategory`, `move_subcategory`, `delete_category_409_message`; hsn: `hsn_list_filters_in_url` (q, kind, status, needs review), `needs_review_badge`, `create_code_with_first_rate`, `detail_mark_reviewed`, `add_rate_and_overlap_error`, `edit_delete_rate`; nav: `masters_nav_by_permission`.
- [x] **Step 2–4:** RED → implement → `pnpm test && pnpm build && pnpm lint` (no new warnings) GREEN.
- [x] **Step 5: Commit** `feat(crm): brand, category and HSN master screens`.

### Task 6: CRM — product pickers, inventory columns, review tag

**Files:** Modify `src/routes/inventory/{detail,index}.tsx` (+ tests), `src/routes/purchases/review.tsx` (+ test), `src/api/stock.ts` if row types live there.

- [x] **Step 1: Failing tests:** `product_pickers_render_current_values`; `subcategory_options_filtered_by_category` (changing category clears an invalid subcategory); `choosing_hsn_prefills_gst_rate` (user can still edit; PATCH sends `hsn_code_id` and `gst_rate`); `patch_sends_changed_ids_only`; `clear_brand_sends_null`; `inventory_list_brand_category_columns`; review: `hsn_new_tag_when_not_in_master`, `hsn_warnings_render` (existing warning UI shows `hsn_rate_mismatch` copy). Update existing tests that use `hsn` text on products.
- [x] **Step 2–4:** RED → implement → `pnpm test && pnpm build && pnpm lint` GREEN.
- [x] **Step 5: Commit** `feat(crm): product master pickers and HSN review tag`.

### Task 7: Manual check
- [x] Migrate dev DB to 0016 (report backfill counts), restart API. Via API: list seeded categories/brands; create HSN 8471 with 18% from 2017-07-01; add 12% from 2027-01-01 (auto-close); set brand/category/HSN on a product; draft an invoice line with HSN "8473 30" and no master entry → warning; confirm → code created with `needs_review`. Report to the owner.

---

## Execution notes (2026-12-05)
- Done: erp-api 809b05c..fe309b3, erp-crm 9f17f80..65f1468 (624 API / 310 CRM tests). Dev DB migrated to 0016 after a rehearsal (up/down/up) on a copy: 2 codes backfilled at 18% from 2017-07-01 (needs review), 3 products + 3 lines linked. Manual API check passed; no invoice was confirmed on the dev DB.
- Rulings: PATCH changing only the category clears a mismatched subcategory (an explicit mismatched pair is still 422); a subcategory alone fills its category. A line GST % outside 0–100 (e.g. CGST 60 + SGST 60) is treated as unknown at confirm and in the backfill. Confirm takes HSN-code and product locks in sorted order (deadlock safety). Moving a category cascades product links (audited `product.updated` per product). Brands/categories have Activate/Deactivate actions; HSN detail has Delete. Migration 0016 rewrites old line HSN text to the normalised form; downgrade cannot restore the printed punctuation. A new code seen on several lines takes the first usable line rate. `hsn_rate_mismatch` points at `cgst_pct` when IGST is empty.

## Follow-ups (can wait)
- Draft read doesn't normalise HSN text on drafts saved before this change (display only; warnings/links use the normalised code).
- `delete_rate` takes no row lock; `update_code` stores "" vs create's None for description; hsn.py imports private service helpers; duplicate `source` in the create audit.
- A bounded rate added inside the open rate closes the open rate and leaves a gap after its end (spec-literal).
- Subcategory-alone PATCH fills the category without the inactive check on the parent.
- Brand picker/list capped at 200 with no paging; HSN picker label shows only the code until the list loads; HSN detail may flash a load error after a hard delete.
- Tests: patch-rate validation branches, out-of-range rate no-mismatch, permission gating on categories/HSN pages, HSN list paging, seed idempotency, inactive-current picker for category/HSN.
- Test JWT secret is 23 bytes → ~1300 InsecureKeyLengthWarning lines in pytest output (pre-existing).
