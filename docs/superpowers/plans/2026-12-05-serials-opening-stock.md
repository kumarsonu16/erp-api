# Serialized Products and Opening Stock Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Serial numbers per unit (added after invoice confirm, with vendor warranty trail and serial lookup), a New product form, and opening stock documents that post `opening_stock` ledger movements.

**Architecture:** erp-api: migration 0017 adds `serial_units`, `opening_stock_entries/lines`, product `warranty_months`, and the `opening_stock` movement type. New modules are `app/serials` (service, router) and `app/opening_stock` (service, router). `app/inventory` gains product POST and the tracking fields; purchase cancel deletes or guards units. erp-crm: new product page, serials UI on product and invoice detail, serial lookup, opening stock screens.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, pytest + testcontainers; React 19 + TS, TanStack Router/Query, react-hook-form + zod, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-05-serials-opening-stock-design.md`

## Global Constraints

- Migration `0017`, down_revision `0016`. Movement types gain `opening_stock`, and an opening stock cancel writes negative `opening_stock` movements linked via `stock_movements.opening_stock_entry_id`.
- Serial normalisation: trim, remove all whitespace, upper-case. IMEI is optional and exactly 15 digits. Uniqueness: `(product_id, serial)`, and `(product_id, imei)` where imei is not null.
- Unit status ∈ `in_stock|sold|returned|defective`. Only `in_stock`↔`defective` can be set by hand. Delete is allowed only when the status is `in_stock|defective` and `customer_id` is null.
- A unit's source is exactly one of `purchase_invoice_line_id` or `opening_stock_line_id`, and the parent must be **confirmed**. Room = `entered < qty`, and qty must be a whole number (else 422 "Line quantity 2.5 is not a whole number; correct the invoice first"). Over capacity → 422 "Line 2 has 20 units; 20 serials already entered".
- Per-product pending = `max(0, on_hand − count(units in_stock|defective))`, and is 0 for quantity-tracked products. `vendor_warranty_until` default = `purchase_date + warranty_months` (`purchase_date` = invoice `invoice_date` / opening `entry_date`). It is not rewritten when `warranty_months` changes.
- Duplicate serials (within a batch or already on file) → 409 "Already on file: ABC123 (SSD 1TB), XYZ9". Serialized→quantity with units → 409 "Remove this product's serial numbers first".
- Purchase cancel (and cancel & correct) deletes the invoice's units in the same transaction (audit `serial_unit.deleted`, reason "invoice cancelled"). A unit that is not `in_stock|defective` blocks the cancel: "Cannot cancel: serial ABC123 has been sold". Serials are not carried to the correction draft.
- Opening stock: number prefix `OS` (`DOC_PREFIXES["opening_stock"]`, allocated at confirm). Statuses `draft|confirmed|cancelled`. Confirm receives lines in sorted product-id order. Draft warnings `[{code:"existing_stock", line_no, message:"SSD 1TB already has stock (5); this adds 10 more"}]`.
- Permissions: serial list/get `inventory.view`; serial create/edit/delete `inventory.edit`; opening stock view `inventory.view`, draft create/edit/delete `inventory.create`, confirm `inventory.approve`, cancel `inventory.delete`; product POST `products.create`. The seed role "Purchase Manager" gains `inventory.create`, `inventory.edit`.
- CRM labels: "New product", "Opening stock", "Serial lookup", "Serials pending", "Serial numbers", "Add serials", "Warranty (months)", Tracking options "Quantity" / "Serial numbers", "x of y serials", "N serials will be removed", "+ New product", "Save draft", "Confirm", "Delete draft", "Cancel".
- No float in `app/`. Every mutation is audited. Length and format errors → 422 (never 500). Regenerate `openapi.json` (`STORAGE_BACKEND=local uv run python scripts/export_openapi.py openapi.json`) after API changes, and `pnpm gen:api` in erp-crm.
- Commits on `feat/invoice-intake`, each ending `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage `erp-crm/.env.example` or `erp-api/docs/STATUS.md`. Don't edit `erp-api/.env`. Tests are hermetic (`STORAGE_BACKEND=local`). Use the Edit tool, not sed, for multi-line edits.

## Review Focus

1. **A scanner pastes "abc 123\n\nABC123\n"** → normalised, the blank line ignored, and the duplicate within the batch reported as a 409 listing `ABC123`. Test: Task 2 `test_batch_normalises_and_rejects_dupes_in_batch`; Task 4 `parses_scanner_input`.
2. **Serials entered against a line of an invoice that was later cancelled** → the line has no room / is excluded from `source-lines`. Test: Task 2 `test_cancelled_invoice_lines_excluded`.
3. **Two people add serials to the same line at once, together exceeding qty** → one fails with the capacity 422 (lock the source line's parent row). Test: Task 2 `test_capacity_checked_under_lock` (the second batch in the same test, after the first commits, gets 422).
4. **Opening stock confirmed, then cancelled after some of its stock was received elsewhere** → cancel works when stock is sufficient, and gives 409 `InsufficientStock` when not. Test: Task 3 `test_cancel_insufficient_stock_409`.
5. **Product switched to serialized after 5 units were bought** → product pending 5, and the old invoice line accepts 5 serials. Test: Task 2 `test_switch_after_stock_pending_and_old_line_room`.

---

### Task 1: API — migration 0017, product tracking/warranty, New product

**Files:** Create `alembic/versions/0017_serials_opening_stock.py`, `app/serials/{__init__,models}.py`, `app/opening_stock/{__init__,models}.py`. Modify `app/inventory/{models,schemas,service,router}.py`, `app/numbering/service.py` (`"opening_stock": "OS"`), `app/rbac/seed.py`, `app/models_registry.py`, `openapi.json`. Test `tests/test_product_create_tracking.py`.

**Interfaces (produces):**
- Models `SerialUnit`, `OpeningStockEntry`, `OpeningStockLine`, exactly per spec "Data". `StockMovement.opening_stock_entry_id`. `Product.warranty_months`. CHECK on `tracking_type`.
- `create_product` stays as the invoice-confirm helper.
- New `create_product_from_form(db, actor, data: ProductCreate) -> Product` reuses `_check_links` and the part-code 409.
- `POST /api/crm/products` → 201 `ProductDetail`.
- `ProductDetail` adds `tracking_type`, `warranty_months`, `serials_pending`, `serial_count`. `ProductUpdate` adds `tracking_type: Literal["quantity","serialized"]` and `warranty_months: int|None` (0–120). `StockRow` adds `tracking_type`, `serials_pending`.
- Helper `product_serials_pending(db, product_id) -> int` and a grouped variant for the list, `serials_pending_by_product(db, ids) -> dict[uuid, int]`, in `app/serials/service.py` (created here with just these).

- [ ] **Step 1: Failing tests:**
  - `test_post_product_minimal_and_full` (links, tracking, warranty; audit `product.created`)
  - `test_post_product_part_code_409`
  - `test_post_product_permission` (Employee 403; Purchase Manager 201)
  - `test_switch_to_serialized_pending_equals_on_hand`
  - `test_switch_back_blocked_with_units` (insert a unit directly; exact 409 copy)
  - `test_warranty_months_bounds_422`
  - `test_stock_row_tracking_and_pending`
  - `test_purchase_manager_has_inventory_create_edit`
  - `test_os_prefix_registered`
  - migration up/down/up green
- [ ] **Step 2: Run** `STORAGE_BACKEND=local uv run pytest tests/test_product_create_tracking.py -q` → FAIL.
- [ ] **Step 3: Implement** per Interfaces.
- [ ] **Step 4: Run** the full suite + `uv run ruff check .` → GREEN; regenerate openapi.
- [ ] **Step 5: Commit** `feat(api): product tracking, warranty and create; serials/opening stock schema`.

### Task 2: API — serial units, pending, purchase cancel rules

**Files:** Create `app/serials/{schemas,router}.py`. Modify `app/serials/service.py`, `app/purchases/{service,schemas}.py`, `app/main.py`, `openapi.json`. Tests `tests/test_serials.py`, extend `tests/test_purchase_cancel.py`, `tests/test_purchase_correct.py`.

**Interfaces:**
- Consumes: Task 1 models and pending helpers.
- `normalise_serial(raw: str) -> str | None` (None when blank).
- `create_units(db, actor, source: SerialSource, units: list[UnitIn]) -> list[SerialUnit]`. It locks the source's parent row (`purchase_invoices` / `opening_stock_entries`) `FOR UPDATE`, then checks confirmed, serialized, whole qty, room, and duplicates.
- `update_unit`, `delete_unit`.
- `source_lines_with_room(db, product_id) -> list[SourceLineOut]` covers both source types. Opening lines are included once Task 3 confirms entries, but the query is written here.
- `line_serial_counts(db, line_ids) -> dict[uuid, int]`.
- `delete_units_for_invoice(db, actor, invoice_id, reason) -> int` raises `CancelBlocked` for units that are not in_stock or defective.
- Routes per spec: `POST /api/crm/serials/batch`, `PATCH|DELETE|GET /api/crm/serials/{id}`, `GET /api/crm/serials` (q prefix on serial/imei, product_id, status, source_type, limit, offset), `GET /api/crm/serials/source-lines?product_id=`.
- `DraftOut` lines (confirmed invoices): `serialized`, `serials_entered`, `serials_pending`.
- `cancel_invoice` and `cancel_and_correct` call `delete_units_for_invoice` inside their transaction, before reversing stock.

- [ ] **Step 1: Failing tests:**
  - `test_normalise_serial`
  - `test_imei_validation_422`
  - `test_batch_create_and_audit`
  - `test_batch_normalises_and_rejects_dupes_in_batch`
  - `test_batch_dupes_on_file_409_lists_serials`
  - `test_same_serial_other_product_ok`
  - `test_source_must_be_confirmed`
  - `test_product_must_be_serialized`
  - `test_fractional_line_422`
  - `test_capacity_422` (exact copy)
  - `test_capacity_checked_under_lock`
  - `test_switch_after_stock_pending_and_old_line_room`
  - `test_warranty_default_and_override`
  - `test_vendor_override_in_batch`
  - `test_update_status_only_in_stock_defective`
  - `test_delete_rules`
  - `test_list_q_prefix_status_filters`
  - `test_source_lines_with_room`
  - `test_cancelled_invoice_lines_excluded`
  - `test_draft_out_line_serial_counts`
  - `test_cancel_deletes_units` (audit reason)
  - `test_cancel_blocked_by_sold_unit` (status set via SQL; exact copy)
  - `test_cancel_and_correct_deletes_units`
  - permissions
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the full suite + ruff → GREEN; regenerate openapi.
- [ ] **Step 5: Commit** `feat(api): serial units with pending counts and lookup`.

### Task 3: API — opening stock documents

**Files:** Create `app/opening_stock/{schemas,service,router}.py`. Modify `app/inventory/service.py` (`receive_stock` gains `movement_type: str = "purchase_receipt"` and `opening_stock_entry_id: uuid.UUID | None = None`; `remove_stock` gains `opening_stock_entry_id: uuid.UUID | None = None`), `app/main.py`, `openapi.json`. Test `tests/test_opening_stock.py`.

**Interfaces:**
- Consumes: Task 2 `create_units`, `line_serial_counts`, and the unit-deletion helper pattern (add `delete_units_for_opening_entry(db, actor, entry_id, reason) -> int` in `app/serials/service.py`).
- Service:
  - `create_entry(db, actor, data) -> OpeningStockEntry`
  - `update_draft(db, actor, entry, data)`, which replaces lines
  - `delete_draft`
  - `confirm_entry(db, actor, entry_id) -> OpeningStockEntry`
  - `cancel_entry(db, actor, entry_id, reason) -> OpeningStockEntry`
  - `entry_warnings(db, entry) -> list[Warning]`
  - `list_entries(db, *, status, q, limit, offset)`
- Routes per spec under `/api/crm/opening-stock`. Detail lines include product {id,name,tracking_type}, vendor {id,name}|null, and `serials_entered`/`serials_pending` when confirmed. List rows include `line_count` and `value` (Σ qty × unit_cost).

- [ ] **Step 1: Failing tests:**
  - `test_create_and_update_draft_lines`
  - `test_validation_qty_cost_whole_for_serialized_422`
  - `test_inactive_product_422`
  - `test_existing_stock_warning` (exact copy)
  - `test_confirm_posts_opening_stock_movements_and_avg_cost` (weighted average across an existing purchase receipt)
  - `test_confirm_allocates_os_number`
  - `test_confirm_twice_409`
  - `test_delete_draft_only`
  - `test_cancel_reverses_with_negative_opening_stock_movements`
  - `test_cancel_insufficient_stock_409`
  - `test_cancel_deletes_units_and_blocked_by_sold_unit`
  - `test_serials_on_opening_line` (batch against a confirmed opening line; purchase_date = entry_date; vendor from line)
  - `test_list_filters_value_line_count`
  - permissions (create vs approve vs delete)
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the full suite + ruff → GREEN; regenerate openapi.
- [ ] **Step 5: Commit** `feat(api): opening stock documents`.

### Task 4: CRM — New product, tracking/warranty, serials on product detail

**Files:**
- Create `src/routes/inventory/new.tsx` (+ test), `src/routes/inventory/ProductFields.tsx` (shared fields/pickers extracted from `detail.tsx`), `src/components/serials/{AddSerialsDialog,SerialTable,parseSerials}.tsx|ts` (+ tests), `src/api/serials.ts` (keys `['serials',…]`).
- Modify `src/routes/inventory/{detail,index}.tsx` (+ tests), `src/router.tsx`, `src/api/schema.d.ts` (`pnpm gen:api`).

**Interfaces:**
- `parseSerials(text: string) -> {serial: string; imei?: string}[]`: one per line, `SERIAL, IMEI` or a tab separator, blank lines dropped.
- `<AddSerialsDialog productId source? onDone />`: without `source` it shows a source-line select from `source-lines`. It shows a live "x of y" count, and a 409 shows the clashing serials.
- `<SerialTable productId />`: list with edit/delete.

- [ ] **Step 1: Failing tests:**
  - `parses_scanner_input` (blank lines, comma/tab IMEI, trims)
  - `new_product_form_posts_and_navigates`
  - `new_product_gated`
  - `tracking_switch_and_warranty_patch`
  - `switch_back_409_message_shown`
  - `serials_section_lists_units_with_warranty_marker`
  - `add_serials_dialog_source_select_live_count_and_post`
  - `add_serials_409_lists_clashes`
  - `edit_unit_status_defective`
  - `delete_unit_confirm`
  - `inventory_list_pending_badge_and_links` ("New product", "Opening stock", "Serial lookup")
- [ ] **Step 2–4:** RED → implement → `pnpm test && pnpm build && pnpm lint` (no new warnings; baseline 8) GREEN.
- [ ] **Step 5: Commit** `feat(crm): new product form and serial numbers on products`.

### Task 5: CRM — serials on purchase invoices, serial lookup

**Files:** Modify `src/routes/purchases/review.tsx` (confirmed view), `src/routes/purchases/CancelAndCorrectDialog.tsx` and the cancel dialog (+ tests). Create `src/routes/inventory/serials.tsx`, `src/routes/inventory/serialSearch.ts` (+ tests). Modify `src/router.tsx`.

- [ ] **Step 1: Failing tests:**
  - `confirmed_invoice_shows_x_of_y_serials_and_add`
  - `fixed_source_add_serials`
  - `cancel_dialog_warns_serials_removed`
  - `cancel_and_correct_warns_serials_removed`
  - `serial_lookup_search_in_url_enter_searches`
  - `serial_lookup_status_filter`
  - `serial_lookup_row_detail_shows_trail` (bill link, vendor, warranty until, "Customer: —")
  - `serial_lookup_gated`
- [ ] **Step 2–4:** RED → implement → `pnpm test && pnpm build && pnpm lint` GREEN.
- [ ] **Step 5: Commit** `feat(crm): serials on purchase invoices and serial lookup`.

### Task 6: CRM — opening stock screens

**Files:** Create `src/routes/inventory/opening/{index,editor,detail,search}.tsx|ts` (+ tests), `src/api/openingStock.ts`. Modify `src/router.tsx`.

- [ ] **Step 1: Failing tests:**
  - `list_status_filter_value_lines`
  - `new_entry_add_lines_save_draft`
  - `plus_new_product_dialog_adds_line_product`
  - `existing_stock_warning_shown`
  - `confirm_via_dialog_gated_on_approve`
  - `delete_draft_gated`
  - `confirmed_detail_serial_counts_and_add_serials`
  - `cancel_gated_on_delete_and_409_message`
  - `server_422_field_message`
- [ ] **Step 2–4:** RED → implement → `pnpm test && pnpm build && pnpm lint` GREEN.
- [ ] **Step 5: Commit** `feat(crm): opening stock screens`.

### Task 7: Manual check

- [ ] Back up the dev DB, rehearse 0017 up/down/up on a copy, then apply it to the dev DB. Restart if needed.
- [ ] Via the API (admin):
  - Create a throwaway serialized product.
  - Create an opening stock draft with 3 units and confirm it (OS number).
  - Batch 3 serials, then try a 4th (expect 422) and a duplicate (expect 409).
  - Look up a serial and check its trail.
  - Cancel the opening stock (units removed, stock reversed).
- [ ] Clean up: delete the throwaway product; it has ledger history, so it is deactivated rather than deleted. Name it clearly, e.g. "ZZ manual check". Leave no drafts. Report to the owner.

---

## Execution notes (2026-12-05)
- Built task by task with a review after each. erp-api `75175f4..1d89458`, erp-crm `25deec5..de4e29c`. Final: API 689 passed / 1 skipped, ruff clean; CRM 371 passed, build OK, lint at the 8-warning baseline.
- Migrations: 0017 (serial_units, opening stock tables, product tracking/warranty). Its downgrade refuses once opening stock has been posted or serial units exist (movements are append-only); restore a backup instead. 0018 grants Purchase Manager `inventory.create` + `inventory.edit` on existing databases, because the seed only syncs Super Admin grants. 0018's downgrade removes those two grants from that role.
- Decisions made during the build:
  - The "existing stock" warning on an opening stock draft only appears when on hand > 0.
  - Race between switching a product to quantity tracking and adding serials: the product row is locked FOR SHARE when serials are added and FOR UPDATE on the switch.
  - Fractional invoice/opening lines show "quantity not whole" and take no serials.
  - Confirmed purchase invoice lines find their line id via `/serials/source-lines` (invoice id + line number).
  - `GET /api/crm/stock` now includes products with no stock (on hand 0), and a new `GET /api/crm/products?q=` search feeds the opening stock picker. The search also accepts `inventory.create` alone.
  - Product movement history shows the opening stock number with a link.
  - `product_in_use` counts opening stock lines and serial units.
- Manual check on a copy of the dev DB (so the dev DB keeps no throwaway product or used OS number): create a serialized product → draft → confirm (OS/26-27/…) → add 2 serials (a third refused) → lookup with vendor warranty → cancel removes serials and stock. Dev DB is now at 0018.

## Follow-ups
- A user with `inventory.approve` but not `inventory.create` sees opening stock drafts read-only with no Confirm button.
- Expose `line_id` on the invoice view's lines (LineSuggestion), replacing the line-number lookup.
- Serial batch audit records have `entity_id = None`; record per-unit audit before warranty claims (R1d).
- Serial lookup shows the first 100 results with no paging; the purchases list cancel dialog does one extra GET for the serial count.
- Opening stock editor: no unsaved-changes guard; saving refreshes only the list query.
- The "Serial lookup" link on Inventory is not gated on `inventory.view` (the page itself is).
- No CRM test for the invoice line's "Could not load serial source" state.
- The picker shows a remembered earlier pick by name only (no part code) until it reappears in search results.
