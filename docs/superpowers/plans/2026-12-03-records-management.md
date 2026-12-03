# Purchase Cancel/Delete, Vendor & Inventory Management Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let admins delete draft purchase invoices, cancel confirmed ones (reversing stock), leave the review screen without saving, and view/edit/delete vendors and products, with "Stock" renamed "Inventory".

**Architecture:** Three API slices in erp-api (purchases cancel/delete, vendor management, product management) reuse the existing ledger (`stock_movements` append-only, `stock_balances` locked updates), audit and RBAC. Three CRM slices in erp-crm add dialogs, detail pages and the rename.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, pytest + testcontainers; React 19 + TS, TanStack Router/Query, react-hook-form + zod, openapi-fetch, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-03-records-management-design.md`

## Global Constraints

- Stock never changes without a new `stock_movements` row; existing movements are never updated/deleted; balances only change with a movement in the same transaction under `SELECT … FOR UPDATE`.
- Stock never goes negative: cancel → 409 `Cannot cancel: stock for <product name> is lower than this invoice added`, nothing written.
- Cancel reversal: one `purchase_return` movement per line, `qty = -line.qty`, `unit_cost` = that line's original receipt movement `unit_cost`; `avg_cost = (on_hand·avg − qty·cost)/(on_hand − qty)` quantised `0.0001`, and `0` when the new on_hand is `0`.
- Internal invoice numbers are kept on cancel (no renumbering).
- Delete vs deactivate: vendors hard-delete only with no purchase invoices (any status) and no stock movements; products only with no stock movements and no invoice lines; otherwise `status='inactive'`. Response `{"result": "deleted" | "deactivated"}`.
- Permissions (all exist): purchase delete/cancel `purchases.delete`; vendors `vendors.view/edit/delete`; products `products.edit/delete`, detail view `products.view` OR `inventory.view` (use `require_any`).
- Every mutation audited via `app.audit.service.record` (actions: `purchase_invoice.deleted`, `purchase_invoice.cancelled`, `vendor.updated`, `vendor.deleted`, `vendor.deactivated`, `product.updated`, `product.deleted`, `product.deactivated`).
- GSTIN/PAN on vendor edit: same `normalise_gstin`/`is_valid_gstin`/`normalise_pan`/`is_valid_pan` rules as intake → 422 on invalid; unique GSTIN / part code clash → 409.
- Regenerate `openapi.json` in every API task; `pnpm gen:api` in CRM tasks. No `float` in `app/`. CRM money stays string/decimal-safe (`money.ts`).
- Commits on `feat/invoice-intake` in each repo, ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never commit `erp-crm/.env.example`.

## Review Focus

1. **Cancel after another invoice added more of the same product** → reversal uses this invoice's own cost and avg recalculates correctly (not reset). Test: Task 1 `test_cancel_with_later_receipt_keeps_correct_avg`.
2. **Double-click Cancel / two tabs** → one reversal, second call returns the cancelled invoice. Test: Task 1 `test_cancel_is_idempotent`.
3. **Delete a vendor that only has a cancelled invoice** → deactivated, not deleted (history kept). Test: Task 2 `test_delete_vendor_with_cancelled_invoice_deactivates`.
4. **Editing a vendor's GSTIN to one another vendor has** → 409 with a readable message, nothing changed. Test: Task 2 `test_patch_vendor_gstin_clash_409`.
5. **Leaving the review screen with unsaved edits via Cancel** → asks first; clean form leaves immediately. Test: Task 4 `cancel_with_dirty_form_asks_first`.

---

### Task 1: API — delete draft, cancel confirmed purchase invoice

**Files:**
- Create: `alembic/versions/0012_purchase_cancel.py`
- Modify: `app/purchases/models.py`, `app/purchases/service.py`, `app/purchases/router.py`, `app/purchases/schemas.py`, `app/inventory/service.py`, `openapi.json`
- Test: `tests/test_purchase_cancel.py`

**Interfaces:**
- Produces: migration 0012 — CHECK `status IN ('draft','confirmed','cancelled')`; columns `cancelled_by` (FK users, null), `cancelled_at` (timestamptz, null), `cancel_reason` (Text, null); downgrade restores the old CHECK (fails if cancelled rows exist — acceptable).
- Produces in `app/inventory/service.py`: `remove_stock(db, *, actor, product, warehouse, qty: Decimal, unit_cost: Decimal, vendor_id, purchase_invoice_id, movement_type="purchase_return") -> StockMovement` — qty > 0 is the amount removed; writes movement with `-qty`; raises `InsufficientStock(product_name)` if `on_hand < qty`.
- Produces in `app/purchases/service.py`: `delete_draft(db, draft_id, actor, storage) -> None` (409 `DraftNotDeletable` unless draft); `cancel_invoice(db, invoice_id, actor, reason: str | None) -> PurchaseInvoice` (idempotent; `CancelBlocked(message)` on insufficient stock).
- Produces routes: `DELETE /api/crm/purchase-invoices/{id}` → 204; `POST /api/crm/purchase-invoices/{id}/cancel` body `{"reason": str | null}` → 200 DraftOut; both `purchases.delete`. DraftOut: `status: Literal["draft","confirmed","cancelled"]`, plus `cancelled_at`, `cancelled_by_name`, `cancel_reason` (null unless cancelled). `PurchaseInvoiceRow.status` includes `cancelled`. Cancelled invoices are read-only: PUT/extract/confirm → 409.

- [x] **Step 1: Failing tests** (reuse `tests/purchase_fixtures.py`: `fake`, `pclient`, `padmin`):
  - `test_delete_draft_removes_row_and_file` (204; GET → 404; storage key gone).
  - `test_delete_confirmed_409`; `test_delete_requires_purchases_delete` (Employee and a role with only `invoice_ai.*` → 403).
  - `test_cancel_reverses_stock`: confirm sample (1 @ 12800) → cancel → `status="cancelled"`, balance `on_hand=0`, `avg_cost=0`; one `purchase_return` movement `qty=-1`, `unit_cost=12800.0000`, linked to invoice + vendor; number unchanged `PI/26-27/00001`; audit `purchase_invoice.cancelled` with reason.
  - `test_cancel_with_later_receipt_keeps_correct_avg`: invoice A 1 @ 12800, invoice B 2 @ 12000 (avg 12266.6667, on_hand 3) → cancel A → on_hand 2, `abs(avg - Decimal("12000")) <= Decimal("0.0001")` (stored avg 12266.6667 carries rounding; use the same quantize rounding mode as `receive_stock`).
  - `test_cancel_is_idempotent` (second cancel 200, still one return movement).
  - `test_cancel_blocked_when_stock_too_low`: confirm A (qty 1), then insert a `manual_adjustment` movement −1 via `remove_stock(..., movement_type="manual_adjustment")` → cancel 409 with the exact message naming the product; no new movement; status still confirmed.
  - `test_cancelled_invoice_can_be_reentered` (upload same bill → `duplicate_of is None`, confirm 200 new number `PI/26-27/00002`).
  - `test_cancelled_is_read_only` (PUT/extract/confirm → 409); `test_cancel_draft_409`.
- [x] **Step 2:** `uv run pytest tests/test_purchase_cancel.py -v` → FAIL. **Step 3:** Implement. **Step 4:** `uv run pytest -q`, `uv run ruff check .` → PASS (regenerate `openapi.json`).
- [x] **Step 5: Commit** `feat(api): delete draft and cancel confirmed purchase invoices`.

### Task 2: API — vendor detail, edit, delete/deactivate

**Files:**
- Modify: `app/vendors/router.py`, `app/vendors/service.py`, `app/vendors/schemas.py` (create if absent), `app/purchases/schemas.py` + `app/purchases/service.py` (VendorSuggestion.inactive), `openapi.json`
- Test: `tests/test_vendor_manage.py`

**Interfaces:**
- Consumes: Task 1 status values.
- Produces: `GET /api/crm/vendors/{id}` → `VendorDetail` = VendorOut fields + `confirmed_invoice_count: int`, `can_delete: bool` (true when no invoices of any status and no movements), `recent_invoices: list[{id, number, status, vendor_invoice_no, invoice_date, grand_total}]` (10 newest). `PATCH /api/crm/vendors/{id}` body `VendorUpdate` (all optional: name, gstin, pan, state, state_code, address, city, pin, phone, email, notes, status `active|inactive`) → VendorDetail. `DELETE /api/crm/vendors/{id}` → `{"result": "deleted"|"deactivated"}`.
- Produces service: `update_vendor(db, vendor, upd: VendorUpdate, actor) -> Vendor`; `delete_or_deactivate_vendor(db, vendor, actor) -> Literal["deleted","deactivated"]`; `vendor_usage(db, vendor_id) -> tuple[int, bool]` (invoice count any status, has movements).
- Produces: `VendorSuggestion.inactive: bool` (true when the suggested vendor's status is `inactive`).

- [x] **Step 1: Failing tests:** `test_vendor_detail_with_recent_invoices`; `test_patch_vendor_fields_and_audit` (before/after in audit); `test_patch_vendor_invalid_gstin_422`; `test_patch_vendor_invalid_pan_422`; `test_patch_vendor_gstin_clash_409` (nothing changed); `test_patch_vendor_normalises_spaced_gstin`; `test_delete_unused_vendor_deletes`; `test_delete_vendor_with_confirmed_invoice_deactivates`; `test_delete_vendor_with_cancelled_invoice_deactivates`; `test_inactive_vendor_still_matches_and_flagged` (draft suggestion `matched_by="gstin"`, `inactive=True`; confirm allowed); permissions: Employee 403 on GET detail/PATCH/DELETE; role with only `vendors.view` 200 GET, 403 PATCH/DELETE.
- [x] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** full suite + ruff → PASS.
- [x] **Step 5: Commit** `feat(api): vendor detail, edit and delete/deactivate`.

### Task 3: API — product detail, edit, delete/deactivate; inventory list status

**Files:**
- Modify: `app/inventory/router.py` (add product routes under prefix `/api/crm/products`; keep `/api/crm/stock`), `app/inventory/service.py`, `app/inventory/schemas.py` (create if absent), `app/purchases/schemas.py` + service (LineSuggestion.inactive), `openapi.json`
- Test: `tests/test_product_manage.py`

**Interfaces:**
- Produces: `GET /api/crm/stock?include_inactive=false` — `StockRow` gains `status`; inactive products excluded unless `include_inactive=true`. `GET /api/crm/products/{id}` (`require_any("products.view","inventory.view")`) → `ProductDetail` {id, name, part_code, hsn, unit, gst_rate, status, on_hand, avg_cost, can_delete, movements: list[{created_at, type, qty, unit_cost, vendor_name, invoice_id, invoice_number}] (20 newest)}. `PATCH /api/crm/products/{id}` (`products.edit`) body `ProductUpdate` (optional: name, part_code, hsn, unit, gst_rate 0–100, status) → ProductDetail; on_hand/avg_cost not accepted (extra fields → 422). `DELETE /api/crm/products/{id}` (`products.delete`) → `{"result": ...}`.
- Produces service: `update_product(db, product, upd, actor) -> Product`; `delete_or_deactivate_product(db, product, actor) -> Literal["deleted","deactivated"]`.
- Produces: `LineSuggestion.inactive: bool`.

- [x] **Step 1: Failing tests:** `test_product_detail_with_movements` (after confirm + cancel: two movements newest first, on_hand 0); `test_patch_product_fields_and_audit`; `test_patch_product_part_code_clash_409`; `test_patch_product_gst_rate_out_of_range_422`; `test_patch_product_rejects_on_hand_422`; `test_delete_unused_product_deletes`; `test_delete_product_with_movements_deactivates`; `test_stock_list_hides_inactive_by_default` (+ `include_inactive=true` shows it with `status="inactive"`); `test_inactive_product_still_matches_and_flagged`; permissions: Employee (has `inventory.view`) 200 GET detail, 403 PATCH/DELETE.
- [x] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** full suite + ruff → PASS.
- [x] **Step 5: Commit** `feat(api): product detail, edit and delete/deactivate`.

### Task 4: CRM — purchases: review Cancel/Back, list View/Delete/Cancel

**Files:**
- Modify: `src/api/schema.d.ts` (`pnpm gen:api`), `src/routes/purchases/review.tsx`, `src/routes/purchases/index.tsx`
- Create: `src/components/ConfirmDialog.tsx` (wraps `components/ui/alert-dialog`; props `{open, title, description, confirmLabel, destructive?, onConfirm, children?}`) — reused by Tasks 5–6.
- Test: `src/routes/purchases/review.test.tsx`, `src/routes/purchases/index.test.tsx`, `src/components/ConfirmDialog.test.tsx`

**Interfaces:**
- Consumes: Task 1 routes and DraftOut cancel fields.
- Copy (exact): review buttons "Cancel" (draft) / "Back" (read-only); dirty prompt title "Discard unsaved changes?", confirm "Discard"; list delete dialog title "Delete draft invoice?", confirm "Delete"; cancel dialog title "Cancel invoice <number>?", body "This takes the stock it added back out. The invoice stays in the list as Cancelled.", optional "Reason" textarea, confirm "Cancel invoice"; cancelled banner "Cancelled on <dd-mm-yyyy> by <name>" + ": <reason>" when present; status badges "Draft" / "Confirmed" / "Cancelled".

- [x] **Step 1: Failing tests:** `cancel_with_clean_form_navigates_back`; `cancel_with_dirty_form_asks_first` (Discard → navigates, no PUT; dismiss → stays); `read_only_shows_back`; `cancelled_banner_shows_reason`; list: `view_button_opens_review`; `delete_draft_with_confirmation` (DELETE sent only after confirm; row disappears after refetch); `cancel_confirmed_with_reason` (POST body `{"reason":"wrong bill"}`); `cancel_409_shows_message` (toast with server detail); `actions_hidden_without_purchases_delete`; `cancelled_row_has_no_actions_but_view`; rows still have `cursor-pointer`.
- [x] **Step 2:** `pnpm test` → FAIL. **Step 3:** Implement. **Step 4:** `pnpm test`, `pnpm build`, `pnpm lint` (no new warnings) → PASS.
- [x] **Step 5: Commit** `feat(crm): purchase cancel/delete actions and review cancel`.

### Task 5: CRM — vendor detail, edit, delete; inactive badge

**Files:**
- Create: `src/routes/vendors/detail.tsx` (route `/vendors/$id`); move `src/routes/vendors.tsx` → `src/routes/vendors/index.tsx`
- Modify: `src/router.tsx`, `src/routes/purchases/review.tsx` (Inactive vendor badge)
- Test: `src/routes/vendors/detail.test.tsx`, `src/routes/vendors/index.test.tsx`

**Interfaces:**
- Consumes: Task 2 routes, `ConfirmDialog` (Task 4).
- Copy: delete dialog title "Delete vendor <name>?"; body when `can_delete` "This vendor has never been used and will be deleted." else "This vendor has purchase history, so it will be marked Inactive instead of deleted."; confirm "Delete" / "Make inactive"; success toasts "Vendor deleted" / "Vendor marked inactive"; review badge "Inactive vendor".

- [x] **Step 1: Failing tests:** `list_row_opens_detail`; `detail_shows_recent_invoices` (row → `/purchases/{id}`); `edit_saves_patch` (PATCH body has only changed fields; form validates GSTIN format client-side with the same regex as the API); `patch_409_shows_message`; `delete_dialog_wording_unused` / `_used`; `delete_navigates_to_list`; `edit_and_delete_hidden_without_permissions`; review `inactive_vendor_badge`.
- [x] **Step 2–4:** RED → implement → `pnpm test/build/lint` GREEN.
- [x] **Step 5: Commit** `feat(crm): vendor detail, edit and delete`.

### Task 6: CRM — Stock → Inventory; product detail, edit, delete; inactive badge

**Files:**
- Create: `src/routes/inventory/index.tsx` (from `src/routes/stock.tsx`, route `/inventory`), `src/routes/inventory/detail.tsx` (route `/inventory/$id`)
- Modify: `src/router.tsx` (`/stock` → redirect `/inventory`), `src/layout/AppShell.tsx` (label "Inventory"), `src/api/stock.ts` (add `include_inactive` to the query key/params; review picker keeps active-only), `src/routes/purchases/review.tsx` (Inactive product badge)
- Delete: `src/routes/stock.tsx`
- Test: `src/routes/inventory/index.test.tsx`, `src/routes/inventory/detail.test.tsx`, `src/layout/AppShell.test.tsx`

**Interfaces:**
- Consumes: Task 3 routes, `ConfirmDialog`.
- Copy: page title "Inventory"; checkbox "Show inactive"; delete dialog title "Delete product <name>?"; bodies "This product has never been stocked and will be deleted." / "This product has stock history, so it will be marked Inactive instead of deleted."; confirm "Delete" / "Make inactive"; review badge "Inactive product"; detail shows on-hand and average cost read-only with note "Stock changes only through purchases and cancellations."

- [x] **Step 1: Failing tests:** `nav_shows_inventory_label`; `stock_path_redirects_to_inventory`; `show_inactive_toggles_param`; `row_opens_detail`; `detail_shows_movements` (types rendered "Purchase receipt" / "Purchase return"); `edit_saves_patch_without_quantity_fields` (no on_hand input exists); `delete_dialog_wording_unused` / `_used`; `edit_delete_hidden_without_permissions`; review `inactive_product_badge`.
- [x] **Step 2–4:** RED → implement → `pnpm test/build/lint` GREEN.
- [x] **Step 5: Commit** `feat(crm): inventory rename with product detail, edit and delete`.

### Task 7: Manual check

- [x] `uv run alembic upgrade head`; restart API (it caches settings). In the CRM as admin: open `PI/26-27/00001` → Back; Cancel it with a reason → banner + Cancelled badge; Inventory shows the cabinet at 0 (Show inactive not needed; product still active); delete the leftover drafts; open Shri Infotech → Delete → dialog says Make inactive → vendor Inactive; `/stock` lands on `/inventory`.

---

## Execution notes (2026-12-03)

- All 7 tasks done plus final-review fixes (erp-api `0212acf`, erp-crm `83f3330`). erp-api 393 passed / 1 skipped; erp-crm 148 passed.
- Rulings beyond the plan: average cost never goes below 0 on cancel; vendor edit re-derives PAN from GSTIN and rejects mismatches; confirm and cancel lock stock in the same product order; Delete/"Make inactive" hidden for records already inactive with history.

### Follow-ups (triaged "can wait")
- Draft deleted while its Gemini extraction is running returns a 500 (should be 404).
- Movement-history tests: multi-line partial-failure cancel, avg-floor branch, blob-delete failure.
- `confirmed_invoice_count` via count(*); 404/409 documented in OpenAPI responses; length limits in schemas (OpenAPI) not only service.
- CRM: rows without link semantics; background refetch can reset a dirty form; sidebar navigation not dirty-guarded; cancel-dialog title flicker on close; `['vendor'|'product', id]` not evicted after delete (refetch then 404 message).
