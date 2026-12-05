# Quotation → Sales Order Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Company profile, product selling price, quotations (optional GST, PDF, statuses, convert) and sales orders that reserve available stock and show shortfalls.

**Architecture:** erp-api: migration 0019 adds `company_profile`, `products.selling_price`, `quotations`/`quotation_lines`, `sales_orders`/`sales_order_lines`, `stock_reservations`. New modules: `app/company` (profile), `app/sales` (`tax.py`, `words.py`, `quotations.py`, `orders.py`, `reservations.py`, `pdf.py`, `templates/`, routers). `app/inventory.remove_stock` gains a reserved-stock guard. erp-crm: Settings → Company profile, Sales → Quotations and Orders screens, Reserved/Available in Inventory.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, pytest + testcontainers, Jinja2 + WeasyPrint (new deps); React 19 + TS, TanStack Router/Query, react-hook-form + zod, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-05-quotation-to-sales-order-design.md`

## Global Constraints

- Migration `0019`, down_revision `0018`. Downgrade refuses (RuntimeError "Cannot downgrade 0019: quotations or sales orders exist; restore a backup instead") when any quotation or sales order exists; otherwise drops what it added (with no orders, `stock_balances.reserved` is already 0).
- Single stock location: reservations/availability use `main_warehouse(db)`. `available = on_hand − reserved − damaged`.
- Numbering: `next_number(db, "quotation"|"sales_order", doc_date)` on **first save** (create). Format `QT/26-27/00001`, `SO/26-27/00001`. No DELETE endpoints for quotes or orders.
- Quote stored statuses `draft|sent|accepted|rejected|converted|cancelled`. Expired is computed: status ∈ {draft, sent} and `valid_until < istToday` → API field `is_expired: true`; send/accept/convert on an expired quote → 422 "Quotation expired on 20-12-2026; extend Valid until first". Editable only in draft|sent, else 409 "Quotation is <status> and can't be edited".
- Order statuses `draft|confirmed|cancelled`. Line `reserved_qty` ≥ 0 and ≤ qty. Shortfall = qty − reserved_qty (confirmed only).
- GST (`app/sales/tax.py`): seller state = company `state_code`; place of supply = customer `place_of_supply` → `registered_state_code` → billing address state → else 422 "Set the customer's place of supply". Same state ⇒ CGST = SGST = round2(taxable × rate / 200); else IGST = round2(taxable × rate / 100). taxable = round2(qty × unit_price × (1 − discount_pct/100)). Round half up. grand_raw = Σtaxable + Σtax (when `include_gst`) or Σtaxable (when not); grand_total = round to whole rupee half up; round_off = grand_total − grand_raw. Line rate resolved via `rate_on(db, product.hsn_code_id, doc_date)` → product `gst_rate`, only when a line is new or its product changed; otherwise the stored rate is kept. No HSN ⇒ warning `{code:"no_hsn", line_no, message:"No HSN on <product name>"}`.
- `include_gst` (quotes only, default true). Orders always include GST. Convert copies lines/prices/rates; order grand total includes GST.
- Company profile must have `legal_name` and `state_code` before creating a quote or order: else 422 "Set up the company profile first (legal name, GSTIN/state)".
- Reservation: confirm / reserve / edit / cancel lock the order row, then `stock_balances` rows for its products in sorted product-id order (FOR UPDATE). Each change writes `stock_reservations(order_line_id, product_id, qty_delta, reason ∈ confirm|top_up|edit|release, created_by, created_at)`. Reservations never write `stock_movements`. Invariant: per product, Σ reserved_qty of confirmed order lines == `stock_balances.reserved` (MAIN).
- `remove_stock` raises `ReservedStockConflict(product_name, reserved)` when `on_hand − qty < reserved`; purchase cancel and opening stock cancel map it to 409 "5 units of SSD 1TB are reserved for sales orders — release them first".
- Permissions: company GET any logged-in user, PUT `settings.edit`. Quotes: view `quotations.view`; create/duplicate `quotations.create`; edit/send/accept/reject/cancel `quotations.edit`; convert `quotations.edit` + `sales.create`; PDF `quotations.download`. Orders: view `sales.view`; create `sales.create`; edit/confirm/reserve/cancel-draft `sales.edit`; cancel confirmed `sales.approve`; PDF `sales.download`. Add `settings`, `quotations`, `sales` to `IN_USE_MODULES`. Seed grants unchanged.
- Cost/margin (product `avg_cost`, margin % = (unit_price×(1−disc) − cost)/unit_price×(1−disc)) returned on quote/order detail lines to anyone who can view them; never in PDFs.
- PDFs: Jinja2 HTML → WeasyPrint, `Content-Type: application/pdf`, `Content-Disposition: attachment; filename="QT-26-27-00001.pdf"`. Quote PDF footer "This is a quotation, not a tax invoice." No-GST quote prints "Prices exclusive of GST. GST extra as applicable." No bank details anywhere. Amount in words: Indian numbering, "Rupees One Lakh Twenty Thousand and Fifty Paise Only" / "Rupees Five Hundred Only".
- CRM labels: nav "Sales" with "Quotations", "Orders"; Settings → "Company profile"; "New quotation", "New order", "Include GST?", "Valid until", "Send", "Mark accepted", "Mark rejected", "Duplicate", "Convert to order", "Download PDF", "Confirm order", "Reserve available", "Cancel order", "Reserved", "Available", "Short", "Expired", "Selling price".
- No float in `app/`. Every mutation audited (`quotation.*`, `sales_order.*`, `company_profile.updated`). Format errors → 422, never 500. Regenerate `openapi.json` after API changes, then `pnpm gen:api`.
- Commits on `feat/invoice-intake`, each ending `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage `erp-crm/.env.example` or `erp-api/docs/STATUS.md`. Don't edit `erp-api/.env`. Tests hermetic (`STORAGE_BACKEND=local`). Use the Edit tool, not sed, for multi-line edits.

## Review Focus

1. **Two orders confirmed at once for the last 3 units** → together they reserve 3, never 6; the other shows the shortfall. Test: Task 3 `test_concurrent_confirm_never_over_reserves` (two sessions/threads).
2. **A confirmed order's qty lowered below what it holds, or a line removed** → excess released, balance reserved matches. Test: Task 3 `test_edit_confirmed_releases_excess` + invariant helper asserted after every reservation test.
3. **Purchase cancelled after its stock was reserved by an order** → 409 with the reserved message; nothing changes. Test: Task 3 `test_purchase_cancel_blocked_by_reservation`.
4. **Inter-state customer with discounts and an amount that rounds at ₹x.50** → IGST lines and round-off exact. Test: Task 2 `test_tax_inter_state_discount_round_off_half_up`.
5. **Quote saved with GST off, later converted** → order totals include GST on the same prices; the quote's stored figures unchanged. Test: Task 3 `test_convert_no_gst_quote_adds_gst_on_order`.

---

### Task 1: API — migration 0019, company profile, selling price

**Files:** Create `alembic/versions/0019_sales_quotations_orders.py`, `app/company/{__init__,models,schemas,service,router}.py`, `app/sales/{__init__,models}.py`. Modify `app/inventory/{models,schemas,service,router}.py` (selling_price), `app/rbac/permissions.py` (IN_USE_MODULES), `app/models_registry.py`, `app/main.py`, `pyproject.toml` + `uv.lock` (`jinja2`, `weasyprint`), `Dockerfile` (runtime stage: `apt-get install -y --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 && rm -rf /var/lib/apt/lists/*`), `openapi.json`. Test `tests/test_company_profile.py`, `tests/test_product_selling_price.py`, `tests/test_migration_0019.py`.

**Interfaces (produces):**
- Models: `CompanyProfile` (single row; fields per spec, `logo_file_id` FK files, `quotation_terms` text, `quotation_validity_days` int default 15), `Quotation`, `QuotationLine`, `SalesOrder`, `SalesOrderLine`, `StockReservation` — columns per spec "Quotations"/"Sales orders" plus `include_gst` on quotations, totals `taxable_total, cgst_total, sgst_total, igst_total, round_off, grand_total` NUMERIC(14,2), customer snapshot JSONB `customer_snapshot` + `place_of_supply` + `seller_state_code`. Unique `(quotation_id, line_no)`, `(sales_order_id, line_no)`; unique `sales_orders.quotation_id` where not null.
- `Product.selling_price: Decimal|None` (≥ 0, 2 dp) in `ProductDetail`, `ProductUpdate`, `ProductCreate`, `StockRow`.
- `get_profile(db) -> CompanyProfile` (row created by migration), `require_profile_ready(db) -> CompanyProfile` raising `CompanyNotReady` (the 422 copy).
- `GET /api/crm/company`, `PUT /api/crm/company` (`CompanyIn`; GSTIN validated with customers' GSTIN check; `state_code` defaults to `gstin[:2]`; state code must be in `app.customers.gst.STATES`).

- [ ] **Step 1: Failing tests:** `test_get_company_any_user`, `test_put_company_requires_settings_edit`, `test_put_company_gstin_sets_state_and_validates` (bad GSTIN 422), `test_require_profile_ready_422_copy`, `test_selling_price_create_update_and_stock_row`, `test_selling_price_negative_422`, `test_in_use_modules_include_sales`, `test_migration_0019_up_down_up` and `test_downgrade_0019_refuses_with_quotation`.
- [ ] **Step 2:** Run `STORAGE_BACKEND=local uv run pytest tests/test_company_profile.py tests/test_product_selling_price.py tests/test_migration_0019.py -q` → FAIL.
- [ ] **Step 3:** Implement models, migration (creates the single empty `company_profile` row), service/router, selling price, deps (`uv add jinja2 weasyprint`), Dockerfile lines.
- [ ] **Step 4:** Full suite + `uv run ruff check . && uv run ruff format --check .` → PASS; regenerate `openapi.json`.
- [ ] **Step 5:** Commit `feat(api): company profile, selling price, sales tables`.

### Task 2: API — GST calculation, amount in words, quotations

**Files:** Create `app/sales/{tax,words,quotations,schemas,router_quotations}.py`. Modify `app/main.py`, `openapi.json`. Test `tests/test_sales_tax.py`, `tests/test_amount_words.py`, `tests/test_quotations.py`.

**Interfaces:**
- Consumes: Task 1 models, `require_profile_ready`, `next_number`, `rate_on`, `main_warehouse`.
- Produces:
  - `tax.py`: `@dataclass LineIn(qty, unit_price, discount_pct, gst_rate)`; `@dataclass LineTax(taxable, cgst, sgst, igst, line_total)`; `@dataclass Totals(taxable_total, cgst_total, sgst_total, igst_total, round_off, grand_total)`; `compute(lines: list[LineIn], intra_state: bool, include_gst: bool) -> tuple[list[LineTax], Totals]`; `place_of_supply_for(customer) -> str` (raises `TaxError` with the 422 copy).
  - `words.py`: `amount_in_words(amount: Decimal) -> str`.
  - `quotations.py`: `create_quotation(db, actor, data: QuotationIn) -> Quotation`, `update_quotation(db, actor, q, data)`, `transition(db, actor, q, action: Literal["send","accept","reject","cancel"])`, `duplicate(db, actor, q) -> Quotation`, `preview(db, data: QuotationIn) -> QuotationOut-shaped dict` (no save, no number), `resolve_lines(db, data_lines, existing_lines, doc_date) -> list[resolved]` (shared with orders in Task 3: keeps stored rate unless product changed/new).
  - Schemas: `QuotationLineIn(product_id, description?, qty>0, unit_price≥0, discount_pct 0–100)`, `QuotationIn(customer_id, quote_date?, valid_until?, include_gst=True, notes?, terms?, lines min 1)`, `QuotationOut` (all stored fields, `is_expired`, `warnings`, lines with `cost`, `margin_pct`, and `sales_order {id, number}|null`), `QuotationPage {items,total}` with rows `number, quote_date, valid_until, customer_name, status, is_expired, grand_total`.
  - Routes `/api/crm/quotations`: `GET ""` (status incl. `expired`, customer_id, q, date_from, date_to, limit, offset), `GET /{id}`, `POST ""` 201, `PUT /{id}`, `POST /preview`, `POST /{id}/send|accept|reject|cancel`, `POST /{id}/duplicate` 201. Serialized products require whole qty (422 "Quantity of <product> must be a whole number").
- [ ] **Step 1: Failing tests:**
  - tax: `test_tax_intra_state_18`, `test_tax_inter_state_discount_round_off_half_up`, `test_tax_zero_rate_and_28`, `test_tax_include_gst_false_grand_excludes_tax`, `test_place_of_supply_fallbacks_and_422`.
  - words: `test_words_lakh_crore_paise` (100050.50 → "Rupees One Lakh Fifty and Fifty Paise Only"; 500 → "Rupees Five Hundred Only"; 12345678 → "Rupees One Crore Twenty Three Lakh Forty Five Thousand Six Hundred Seventy Eight Only").
  - quotations: `test_create_numbers_and_snapshots` (QT/26-27/00001, customer snapshot, seller state), `test_create_requires_company_profile`, `test_valid_until_defaults_from_profile_days`, `test_rate_from_hsn_on_date_and_frozen_on_edit` (change HSN rate, re-save untouched line keeps old rate, changed-product line gets new), `test_no_hsn_warning`, `test_transitions_and_readonly_409`, `test_expired_computed_blocks_send_accept`, `test_extend_valid_until_unexpires`, `test_duplicate_copies_as_is_new_number_draft`, `test_preview_no_number_consumed`, `test_cost_margin_on_detail`, `test_permissions_matrix` (Employee 403; Sales Executive create/edit OK), `test_list_filters_incl_expired`, `test_serialized_whole_qty_422`, audit rows.
- [ ] **Step 2:** Run the three test files → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Full suite + ruff → PASS; regenerate `openapi.json`.
- [ ] **Step 5:** Commit `feat(api): GST calculation and quotations`.

### Task 3: API — sales orders, convert, reservations, reserved-stock guard

**Files:** Create `app/sales/{orders,reservations,router_orders}.py`. Modify `app/sales/{schemas,router_quotations,quotations}.py` (convert), `app/inventory/service.py` (`ReservedStockConflict`, guard in `remove_stock`), `app/purchases/service.py` + `app/purchases/router.py`, `app/opening_stock/{service,router}.py` (409 mapping), `app/inventory/{schemas,router}.py` (`reserved`, `available` on `StockRow` and `ProductDetail`; `open_orders: [{id, number, customer_name, qty, reserved_qty}]` on `ProductDetail`), `app/main.py`, `openapi.json`. Test `tests/test_sales_orders.py`, `tests/test_reservations.py`.

**Interfaces:**
- Consumes: Task 2 `compute`, `resolve_lines`, `place_of_supply_for`; `main_warehouse`.
- Produces:
  - `reservations.py`: `reserve_for_order(db, actor, order, reason: Literal["confirm","top_up"]) -> None`; `set_line_reserved(db, actor, line, new_reserved, reason)`; `release_order(db, actor, order) -> None`; `_lock_balances(db, product_ids) -> dict[uuid, StockBalance]` (sorted FOR UPDATE; creates missing MAIN balance rows first via INSERT … ON CONFLICT DO NOTHING); test helper `assert_reservation_invariant(db)` in `tests/helpers_sales.py`.
  - `orders.py`: `create_order(db, actor, data: SalesOrderIn) -> SalesOrder`, `update_order(...)` (draft: anything; confirmed: lines/qty/price/discount, customer change → 409 "Customer can't change after the order is confirmed"; qty below reserved releases excess; removed lines release all), `confirm(db, actor, o)`, `reserve_available(db, actor, o)`, `cancel(db, actor, o, reason)` (reason required for confirmed; 422 "Give a reason"), `convert_quotation(db, actor, q) -> SalesOrder` (only `accepted` and not expired; sets quote `converted` + `sales_order_id`; 409 "Quotation already converted to SO/26-27/00001"). Inactive product on confirm → 422 "<product> is inactive".
  - Schemas `SalesOrderLineIn` (as quote line), `SalesOrderIn(customer_id, order_date?, customer_po_number?, expected_dispatch_date?, notes?, lines)`, `SalesOrderOut` (lines incl. `reserved_qty`, `short_qty`, `available_now`, `cost`, `margin_pct`; `quotation {id, number}|null`; `has_shortfall`), page rows incl. `has_shortfall`.
  - Routes `/api/crm/sales-orders`: `GET ""` (status, customer_id, q, date range, `shortfall=true`), `GET /{id}`, `POST ""` 201, `PUT /{id}`, `POST /{id}/confirm|reserve|cancel`; `POST /api/crm/quotations/{id}/convert` 201 → `SalesOrderOut`.
- [ ] **Step 1: Failing tests:** `test_direct_order_numbers_SO`, `test_confirm_reserves_min_qty_available_and_logs`, `test_confirm_partial_shows_shortfall`, `test_reserve_available_tops_up_after_receipt`, `test_concurrent_confirm_never_over_reserves`, `test_edit_confirmed_releases_excess`, `test_remove_line_releases`, `test_increase_qty_does_not_auto_reserve`, `test_customer_change_after_confirm_409`, `test_cancel_releases_and_requires_reason`, `test_cancel_confirmed_requires_sales_approve`, `test_inactive_product_confirm_422`, `test_convert_only_accepted_once`, `test_convert_no_gst_quote_adds_gst_on_order`, `test_purchase_cancel_blocked_by_reservation`, `test_opening_stock_cancel_blocked_by_reservation`, `test_stock_row_reserved_available_and_product_open_orders`, `test_reservations_never_write_movements`, permissions matrix; every reservation test ends with `assert_reservation_invariant`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Full suite + ruff → PASS; regenerate `openapi.json`.
- [ ] **Step 5:** Commit `feat(api): sales orders with stock reservation`.

### Task 4: API — quotation and order PDFs

**Files:** Create `app/sales/pdf.py`, `app/sales/templates/{base.html,quotation.html,sales_order.html,styles.css}`. Modify `app/sales/router_quotations.py`, `app/sales/router_orders.py`, `openapi.json`. Test `tests/test_sales_pdf.py` (add `pypdf` to dev deps for text extraction).

**Interfaces:**
- Consumes: Task 1 profile (logo bytes via `get_storage().get(key)`; any storage error → render without logo), Task 2 `amount_in_words`.
- Produces: `render_quotation_pdf(db, q) -> bytes`, `render_order_pdf(db, o) -> bytes`; routes `GET /api/crm/quotations/{id}/pdf` (`quotations.download`), `GET /api/crm/sales-orders/{id}/pdf` (`sales.download`).
- Content per spec "PDF" plus Global Constraints copy: tax summary grouped by rate; GST columns hidden when `include_gst` false; order PDF titled "Sales Order" with customer PO number when present; dates `dd-mm-yyyy`; money with Indian grouping `1,20,000.50`.
- [ ] **Step 1: Failing tests:** `test_quote_pdf_headers_and_text` (number, legal name, GSTIN, grand total `1,20,000.00`, words, footer copy), `test_quote_pdf_no_gst_copy_and_no_tax_columns`, `test_pdf_never_contains_cost_or_bank`, `test_pdf_logo_missing_storage_still_renders`, `test_order_pdf_title_and_po`, `test_pdf_permissions`, `test_indian_grouping_format`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Full suite + ruff → PASS; regenerate `openapi.json`.
- [ ] **Step 5:** Commit `feat(api): quotation and sales order PDFs`.

### Task 5: CRM — company profile, selling price, Sales navigation

**Files:** Create `src/routes/settings/company.tsx` (+ test), `src/api/company.ts`. Modify `src/layout/AppShell.tsx` (Sales group: Quotations, Orders gated on `quotations.view` / `sales.view`; Settings → Company profile gated on `settings.view` or `settings.edit`), `src/router.tsx` (placeholder "Coming soon" routes `/sales/quotations`, `/sales/orders` replaced in Tasks 6–7), `src/routes/inventory/{ProductFields.tsx,productForm.ts,index.tsx,detail.tsx}` (Selling price field; Inventory list columns "Selling price", "Reserved", "Available"; product detail Reserved/Available and "Open orders" list linking to orders). Run `pnpm gen:api` first.
- Company profile form: legal name, trade name, GSTIN (fills state), state select (`STATES` from customers code in CRM, reuse existing state list), address, phone, email, logo upload (existing files upload endpoint; preview), quotation terms, validity days. Read-only without `settings.edit`.
- [ ] **Step 1: Failing tests:** `company_profile_saves_and_gstin_fills_state`, `company_profile_readonly_without_settings_edit`, `sales_nav_gated`, `selling_price_in_product_form_patch`, `inventory_list_shows_reserved_available`, `product_detail_open_orders`.
- [ ] **Step 2:** `pnpm test` → FAIL. **Step 3:** Implement. **Step 4:** `pnpm test && pnpm build && pnpm lint` (baseline 8) → PASS.
- [ ] **Step 5:** Commit `feat(crm): company profile, selling price, sales navigation`.

### Task 6: CRM — quotations

**Files:** Create `src/routes/sales/quotations/{index,editor,detail,search}.tsx` (+ tests), `src/components/sales/{LinesEditor,TotalsPanel,CustomerPicker}.tsx`, `src/api/quotations.ts`. Modify `src/router.tsx`.
- List: filters status (incl. Expired), customer search, date presets (reuse purchases' `dateRange`), number search; "New quotation" gated `quotations.create`; Expired badge.
- Editor: CustomerPicker (search `/customers?q`), "Include GST?" switch, Valid until (default from profile days), LinesEditor (product search via `/products?q` showing "Name · part_code", description, qty, unit price defaulting to selling price, discount %; cost and margin % columns), TotalsPanel fed by debounced `POST /quotations/preview` (server is the only GST source), warnings list, notes, terms (default from profile). Company-profile-not-ready 422 shows a link to Settings → Company profile.
- Detail: status chip, actions by status/permission (Send, Mark accepted, Mark rejected, Cancel, Duplicate, Convert to order with a dialog showing the order's GST-inclusive total, Download PDF), link to converted order. `LinesEditor`/`TotalsPanel`/`CustomerPicker` are reused by Task 7.
- [ ] **Step 1: Failing tests:** `quote_list_filters_and_expired_badge`, `new_quote_defaults_and_preview_totals_from_server`, `include_gst_off_hides_tax_columns`, `price_defaults_to_selling_price`, `actions_by_status_and_permission`, `expired_blocks_send_with_message`, `convert_dialog_shows_gst_total_and_navigates`, `download_pdf_link`, `company_not_ready_links_settings`.
- [ ] **Step 2:** FAIL. **Step 3:** Implement. **Step 4:** `pnpm test && pnpm build && pnpm lint` → PASS.
- [ ] **Step 5:** Commit `feat(crm): quotations`.

### Task 7: CRM — sales orders

**Files:** Create `src/routes/sales/orders/{index,editor,detail,search}.tsx` (+ tests), `src/api/salesOrders.ts`. Modify `src/router.tsx`.
- List: filters status, customer, dates, "Has shortfall"; Short badge; "New order" gated `sales.create`.
- Editor: reuses Task 6 components (GST always on), customer PO number, expected dispatch date; for confirmed orders the customer is read-only and qty edits show "Reserved" per line.
- Detail: per-line Ordered / Reserved / Short / Available now; actions Confirm order (`sales.edit`), Reserve available (only when shortfall, `sales.edit`), Cancel order (reason dialog; `sales.approve` when confirmed), Download PDF (`sales.download`); link to source quotation. After any action invalidate `['stock']`, `['product']`, order queries.
- [ ] **Step 1: Failing tests:** `order_list_shortfall_filter_and_badge`, `confirm_shows_reserved_and_short`, `reserve_available_only_with_shortfall`, `cancel_requires_reason_and_approve_for_confirmed`, `confirmed_customer_readonly`, `pdf_link_gated`, `invalidates_stock_after_confirm`.
- [ ] **Step 2:** FAIL. **Step 3:** Implement. **Step 4:** `pnpm test && pnpm build && pnpm lint` → PASS.
- [ ] **Step 5:** Commit `feat(crm): sales orders`.

### Task 8: Manual check

- [ ] Back up the dev DB (`pg_dump -Fc` to the scratchpad); rehearse `alembic upgrade head` / `downgrade 0018` / `upgrade head` on a copy; apply to the dev DB.
- [ ] On a **separate copy** of the dev DB (so no QT/SO numbers are consumed in dev), run the API on another port and exercise: company profile → quote with GST (intra-state) and one without → PDF downloads open and show the right totals/words → accept → convert → confirm with shortfall (order more than on hand) → receive stock via opening stock → Reserve available → cancel order releases → purchase cancel blocked while reserved. Drop the copy.
- [ ] Report results to the owner.

---

## Execution notes (2026-12-05)
- Built task by task with a review after each, then a whole-branch review and one fix wave. erp-api `b94b61c..8c1377a`, erp-crm `0f26f66..39887c1`. Final: API 791 passed / 1 skipped, ruff clean; CRM 431 passed, build OK, lint at the 8-warning baseline.
- Migrations: 0019 (company profile row, `products.selling_price`, quotations, sales orders, `stock_reservations`; downgrade refuses once any quote/order exists) and 0020 (index on `stock_reservations.order_line_id`). Dev DB migrated to 0020 after a rehearsal on a copy.
- Owner decisions during design: GST optional per quotation (orders always include GST, added on top at convert); no bank details this round (they come with the proforma / tax invoice); permissions decide who sees what (cost/margin shown to anyone who can view the document; never on PDFs); short orders reserve what is available and show the shortfall; next round is the GST tax invoice.
- Decisions made during the build:
  - Quote/order numbers on first save; no deletes; Expired is computed (draft/sent past valid until) and blocks send/accept/convert until extended.
  - GST rate frozen per line; re-resolved only for new lines / changed product; duplicate re-resolves rates on the new date but keeps prices.
  - Preview takes the document id and uses stored lines; for an accepted quote it pins the stored place of supply (matches convert), otherwise re-reads the customer (matches save).
  - Lines carry an optional `id`; the server matches by id first, then by product (first come first served).
  - Reservations: lock order row → balances sorted by product id; every change logged in `stock_reservations`; never touches the stock ledger; `remove_stock` refuses to eat into reserved stock (`on_hand − qty − damaged < reserved`) with a 409 in purchase and opening stock cancel. Inactive products refused as new lines on confirmed orders and skipped by Reserve available.
  - Notes/terms: omitted keeps (PUT) or uses the company default terms (create); explicit empty clears.
  - PDFs: WeasyPrint loaded lazily (macOS finds Homebrew pango automatically; 503 if the engine is missing); banners DRAFT / CANCELLED / REJECTED / EXPIRED; CI and Docker install pango.
  - Logo has its own endpoints guarded by `settings.edit`; it can only be a PNG/JPEG file and is only served if it is one.
- Manual check on copies of the dev DB (no QT/SO numbers used in dev): profile-required 422; GST intra-state and no-GST inter-state figures checked by hand (₹2,243.00 / ₹1,000.00); PDFs; send/accept/convert once; confirm 4 with 1 on hand → 1 reserved, 3 short; opening stock +5 → Reserve available fills it; opening stock cancel blocked while reserved; cancel order needs a reason and releases everything.

## Follow-ups
- Fill in the real Company profile (Settings → Company profile) before creating the first quotation — the dev DB has an empty profile.
- Replaced/removed logo files stay in storage (no cleanup).
- A line id sent with a changed product becomes a new line (not a 422); a new line of a removed product can inherit that stored line by product match.
- Skipped inactive lines on Reserve available give no signal on the order.
- `ReservedStockConflict` message ignores the damaged share (damaged is always 0 today).
- Quotation list customer filter shows "Selected customer" after reload; Send/Accept stay enabled on expired quotes (API 422 shown).
- Client-side max lengths on the company profile; a few untested CRM paths (logo upload UI, 422 display).
- A Sales Executive can create draft orders but confirming needs `sales.edit` (grant it in Roles & Permissions if wanted).
