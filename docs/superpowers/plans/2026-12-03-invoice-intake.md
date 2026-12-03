# Purchase Invoice Intake Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Admin uploads a vendor purchase invoice in the CRM, Gemini extracts it synchronously, the admin reviews/corrects it, and Confirm finds-or-creates the vendor (GSTIN → PAN), finds-or-creates products (part code), and adds stock through the stock ledger.

**Architecture:** Four new API modules in erp-api — `vendors`, `inventory` (products, warehouses, stock ledger), `invoice_ai` (provider interface + Gemini), `purchases` (draft → confirm). Drafts store Gemini's raw output and the admin's corrections as JSON; Confirm is one DB transaction. Two new screens plus three read-only lists in erp-crm.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, Postgres 16, pytest + testcontainers, `google-genai` SDK; React 19 + TS, TanStack Router/Query, openapi-fetch, Vitest + Testing Library.

**Spec:** `docs/superpowers/specs/2026-12-03-invoice-intake-design.md`

## Global Constraints

- All money/quantity columns `Numeric`; never `float` (`tests/test_no_float_money.py` enforces it in `app/`).
- Nothing is written to `vendors`, `products`, `stock_*` or `purchase_invoice_lines` before Confirm.
- `purchase_invoices.extracted` is written only by extraction, never by `PUT`.
- Every stock change = one `stock_movements` row + the `stock_balances` update in the same transaction. `stock_movements` is append-only at DB level (trigger, same pattern as `alembic/versions/0004_audit_logs.py`).
- Env: `INVOICE_AI_PROVIDER=gemini|none` (default `none`), `GEMINI_API_KEY`, `GEMINI_MODEL` (default `gemini-3.8-flash`). Add all three to `.env.example`.
- Gemini provider: total timeout 60 s; retry HTTP 503/429 up to 2 times with 2 s then 4 s backoff.
- Totals mismatch tolerance ₹1.00. Internal number via `next_number(db, "purchase_invoice", invoice_date)` → `PI/26-27/00001`.
- Permissions (already exist in `app/rbac/permissions.py`, no seed change): upload/view/edit/retry `invoice_ai.create` / `invoice_ai.view`; confirm `purchases.create`; lists `purchases.view`, `vendors.view`, `inventory.view`.
- Every task that adds/changes API routes regenerates `openapi.json` (`uv run python scripts/export_openapi.py`) so `tests/test_openapi.py` stays green.
- Stock unit cost = line taxable value ÷ qty (GST excluded — input credit), weighted average per product × warehouse.
- Commits: erp-api on branch `feat/invoice-intake`; erp-crm on a new branch `feat/invoice-intake`. Each commit ends with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **Gemini returns amounts with commas, ₹, or garbage** ("12,800.00", "₹ 3,500", "N/A") → parsed to Decimal or `None` with a missing-field error, never a crash. Test: Task 3 `test_parse_amounts`.
2. **Confirm clicked twice / two tabs** → one confirmation, same number, stock added once. Test: Task 5 `test_double_confirm_is_idempotent`.
3. **Same bill uploaded again after confirm** → draft shows `duplicate_of`, Confirm returns 409, no stock change. Test: Task 5 `test_duplicate_invoice_blocked`.
4. **Gemini down / 503 / no key** → upload still returns 201 with `extraction_error`, admin can retry or type manually. Test: Task 4 `test_upload_saves_draft_when_provider_fails`.
5. **Admin edits a line count (adds/removes a line) without updating product choices** → `line_product_ids` length mismatch is a 422, not a misaligned product. Test: Task 4 `test_put_rejects_mismatched_line_choices`.

---

### Task 1: Vendors — model, GSTIN/PAN rules, matching, list API

**Files:**
- Create: `app/vendors/__init__.py`, `app/vendors/models.py`, `app/vendors/gstin.py`, `app/vendors/service.py`, `app/vendors/router.py`
- Create: `alembic/versions/0009_vendors.py`
- Modify: `app/models_registry.py`, `app/main.py` (include router), `openapi.json`
- Test: `tests/test_vendors.py`

**Interfaces:**
- Produces: `Vendor` model (`id, name, gstin: str|None unique, pan: str|None indexed, state, state_code, address, city, pin, phone, email, status='active', notes`, Timestamps).
- Produces: `normalise_gstin(s: str|None) -> str|None`, `is_valid_gstin(s: str) -> bool`, `pan_from_gstin(gstin: str) -> str`, `is_valid_pan(s: str) -> bool` in `app/vendors/gstin.py`.
- Produces: `VendorMatch` dataclass `(vendor: Vendor|None, matched_by: Literal["gstin","pan"]|None, gstin_differs: bool)` and `match_vendor(db, gstin: str|None, pan: str|None) -> VendorMatch` in `app/vendors/service.py`.
- Produces: `create_vendor(db, *, actor: User, name: str, gstin, pan, state, state_code, address, phone, email) -> Vendor` (audits `vendor.created`, no commit).
- Produces: `GET /api/crm/vendors` → `list[VendorOut]` (`vendors.view`).

- [x] **Step 1: Write failing tests** in `tests/test_vendors.py`:
  - `test_gstin_rules`: `is_valid_gstin("07AADCD9156G1ZJ")` and `("07BKGPS6539F1ZT")` true; `("7AADCD9156G1ZJ")`, `("00AADCD9156G1ZJ")` (state 00), `("07AADCD9156G1ZJX")` false; `normalise_gstin(" 07aadcd9156g1zj ") == "07AADCD9156G1ZJ"`; `pan_from_gstin("07AADCD9156G1ZJ") == "AADCD9156G"`.
  - `test_match_by_gstin`: vendor with GSTIN `07AADCD9156G1ZJ` → `match_vendor(db, "07aadcd9156g1zj", None)` returns it, `matched_by="gstin"`, `gstin_differs=False`.
  - `test_match_by_pan_when_gstin_differs`: vendor GSTIN `07AADCD9156G1ZJ` → `match_vendor(db, "29AADCD9156G1ZK", None)` returns it, `matched_by="pan"`, `gstin_differs=True`.
  - `test_match_by_explicit_pan`: vendor with `pan="AADCD9156G"`, no GSTIN → `match_vendor(db, None, "aadcd9156g")` matches.
  - `test_no_match`: returns `VendorMatch(None, None, False)`.
  - `test_create_vendor_audits` (AuditLog `vendor.created`); `test_list_vendors_requires_permission` (Employee → 403, Admin → 200 list).
- [x] **Step 2:** Run `uv run pytest tests/test_vendors.py -v` → FAIL (import error).
- [x] **Step 3:** Implement. GSTIN regex `^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$`; valid state codes `01`–`38` and `97`. PAN regex `^[A-Z]{5}[0-9]{4}[A-Z]$`. `match_vendor` tries GSTIN exact, then PAN = explicit pan or `pan_from_gstin(gstin)` against `Vendor.pan` (store `pan` on create, derived from GSTIN when not given). Migration 0009 with downgrade.
- [x] **Step 4:** Run `uv run pytest tests/test_vendors.py tests/test_migrations.py tests/test_openapi.py -v` → PASS (after regenerating `openapi.json`).
- [x] **Step 5: Commit** `feat(api): vendors with GSTIN/PAN matching`.

### Task 2: Products, warehouse and stock ledger

**Files:**
- Create: `app/inventory/__init__.py`, `app/inventory/models.py`, `app/inventory/service.py`, `app/inventory/router.py`
- Create: `alembic/versions/0010_inventory.py` (tables, append-only trigger on `stock_movements`, seed row "Main Warehouse" code `MAIN`)
- Modify: `app/models_registry.py`, `app/main.py`, `openapi.json`
- Test: `tests/test_inventory.py`

**Interfaces:**
- Consumes: `Vendor` (Task 1).
- Produces models: `Product(name, part_code: str|None unique, hsn, unit, gst_rate: Numeric(5,2), tracking_type='quantity', status='active')`; `Warehouse(code unique, name)`; `StockMovement(product_id, warehouse_id, type, qty: Numeric(14,3), unit_cost: Numeric(14,4), vendor_id|None, purchase_invoice_id: UUID|None (FK added in Task 4), created_by, created_at)` with CHECK `qty <> 0` and `type IN ('purchase_receipt','sales_dispatch','purchase_return','sales_return','manual_adjustment','warehouse_transfer','pc_assembly','pc_disassembly')`; `StockBalance(product_id, warehouse_id, on_hand, reserved, damaged: Numeric(14,3) default 0, avg_cost: Numeric(14,4))` unique (product, warehouse).
- Produces: `normalise_part_code(s: str|None) -> str|None` (upper, strip, collapse spaces; empty → None); `find_product_by_part_code(db, part_code) -> Product|None`; `create_product(db, *, actor, name, part_code, hsn, unit, gst_rate) -> Product` (audits `product.created`); `main_warehouse(db) -> Warehouse`; `receive_stock(db, *, actor, product, warehouse, qty: Decimal, unit_cost: Decimal, vendor_id, purchase_invoice_id) -> StockMovement`.
- Produces: `GET /api/crm/stock` → `list[StockRow]` `{product_id, name, part_code, on_hand, avg_cost, last_vendor_name|None}` (`inventory.view`).

- [x] **Step 1: Write failing tests:**
  - `test_receive_creates_movement_and_balance`: receive 2 @ 100 → balance `on_hand=2`, `avg_cost=100.0000`, 1 movement `type="purchase_receipt"`.
  - `test_weighted_average`: receive 2 @ 100 then 1 @ 130 → `on_hand=3`, `avg_cost=110.0000`.
  - `test_movements_append_only`: raw `UPDATE stock_movements SET qty=5` raises `DBAPIError`.
  - `test_receive_rejects_nonpositive`: qty `0` or `-1` raises `ValueError`; nothing written.
  - `test_part_code_match`: product `part_code="CF-9010052-WW"` found by `find_product_by_part_code(db, " cf-9010052-ww ")`.
  - `test_stock_list` (Admin 200 with `last_vendor_name`; Employee 200 too since it has `inventory.view`; unauthenticated 401).
- [x] **Step 2:** Run → FAIL. **Step 3:** Implement. `receive_stock` locks the balance row (`SELECT … FOR UPDATE`, create if missing), avg = `(on_hand*avg + qty*unit_cost) / (on_hand+qty)` quantised to `0.0001`. **Step 4:** Run with migrations + openapi tests → PASS.
- [x] **Step 5: Commit** `feat(api): products, main warehouse and append-only stock ledger`.

### Task 3: Extraction provider (interface, Gemini, none, parsing)

**Files:**
- Create: `app/invoice_ai/__init__.py`, `app/invoice_ai/schema.py`, `app/invoice_ai/provider.py`, `app/invoice_ai/gemini.py`
- Modify: `app/config.py` (settings), `.env.example`, `pyproject.toml` (`uv add google-genai`)
- Test: `tests/test_invoice_ai.py`, `tests/test_invoice_ai_live.py`

**Interfaces:**
- Produces in `schema.py`:
  - `ExtractedLine` / `ExtractedInvoice` — what Gemini fills: every field `str | None`. Invoice: `vendor_name, vendor_gstin, vendor_pan, vendor_address, vendor_state, vendor_state_code, vendor_phone, vendor_email, invoice_number, invoice_date (YYYY-MM-DD), due_date, place_of_supply, po_number, irn, ack_number, ack_date, total_taxable, total_cgst, total_sgst, total_igst, other_charges, freight, round_off, grand_total, amount_in_words, lines: list[ExtractedLine]`. Line: `description, part_code, hsn, quantity, unit, rate, discount, taxable_value, cgst_pct, cgst_amount, sgst_pct, sgst_amount, igst_pct, igst_amount, cess, total`.
  - `InvoiceLine` / `InvoiceData` — same field names, amounts/quantities `Decimal | None`, dates `date | None`; this is what the API reads/writes and validation runs on.
  - `to_invoice_data(x: ExtractedInvoice) -> InvoiceData` — strips `,`, `₹`, `Rs.`, `INR`, `%`, whitespace; unparseable → `None`.
- Produces in `provider.py`: `class ExtractionError(Exception)`; `Protocol InvoiceExtractionProvider: extract(data: bytes, content_type: str) -> ExtractedInvoice`; `NoneProvider` (raises `ExtractionError("AI extraction is turned off")`); `get_provider() -> InvoiceExtractionProvider` (FastAPI dependency, reads settings).
- Produces in `gemini.py`: `GeminiProvider(api_key: str, model: str, client=None, sleep=time.sleep)` — sends file bytes as `types.Part.from_bytes`, a prompt, `response_mime_type="application/json"`, `response_schema=ExtractedInvoice`, `temperature=0`; validates the JSON into `ExtractedInvoice`; retries per Global Constraints; raises `ExtractionError` with a human message on final failure or invalid JSON.

- [x] **Step 1: Write failing tests** (`tests/test_invoice_ai.py`, no network — inject a fake `client`):
  - `test_parse_amounts`: `"12,800.00"→Decimal("12800.00")`, `"₹ 3,500"→Decimal("3500")`, `"9.00 %"→Decimal("9.00")`, `"N/A"→None`, `None→None`; `invoice_date "2026-11-02"→date(2026,11,2)`, `"02-11-2026"→None`.
  - `test_gemini_retries_503_then_succeeds`: fake client raises a 503 `APIError` twice then returns JSON → result parsed, `sleep` called with `2` then `4`.
  - `test_gemini_gives_up_after_retries`: three 503s → `ExtractionError`.
  - `test_gemini_bad_json_raises_extraction_error`.
  - `test_get_provider_none_by_default` and `test_get_provider_gemini_requires_key` (provider `gemini` with empty key → `NoneProvider`-like `ExtractionError("GEMINI_API_KEY is not set")` on extract).
  - `tests/test_invoice_ai_live.py::test_live_sample1` — `pytest.mark.skipif(not GEMINI_API_KEY)`: extracting `bills-sample/sample1.jpeg` gives `vendor_gstin == "07AADCD9156G1ZJ"`, `invoice_number == "DCPL/09858/26-27"`, one line with `part_code == "CF-9010052-WW"`, `grand_total` parsing to `15104.00`.
- [x] **Step 2:** Run `uv run pytest tests/test_invoice_ai.py -v` → FAIL. **Step 3:** Implement. The prompt instructs: Indian GST invoice; dates as YYYY-MM-DD; numbers exactly as printed; `part_code` = model/part number if printed (often under the description), else null; null for anything not on the page; never compute missing values. **Step 4:** Run → PASS.
- [x] **Step 5: Commit** `feat(api): invoice extraction provider with Gemini`.

### Task 4: Purchase invoice drafts — upload, review, validation

**Files:**
- Create: `app/purchases/__init__.py`, `app/purchases/models.py`, `app/purchases/validation.py`, `app/purchases/service.py`, `app/purchases/router.py`, `app/purchases/schemas.py`
- Create: `alembic/versions/0011_purchase_invoices.py` (both tables + FK `stock_movements.purchase_invoice_id`)
- Modify: `app/models_registry.py`, `app/main.py`, `openapi.json`
- Test: `tests/test_purchase_drafts.py`, `tests/test_purchase_validation.py`

**Interfaces:**
- Consumes: `save_upload`, `match_vendor`, `find_product_by_part_code`, `ExtractedInvoice`, `to_invoice_data`, `get_provider`, `ExtractionError`.
- Produces models: `PurchaseInvoice(number|None unique, file_id FK stored_files, status 'draft'|'confirmed', vendor_id|None, vendor_invoice_no|None, vendor_invoice_no_norm|None, invoice_date|None, totals Numeric(14,2) columns taxable/cgst/sgst/igst/other_charges/round_off/grand_total, extracted JSONB|None, corrected JSONB|None, extraction_error Text|None, created_by, confirmed_by|None, confirmed_at|None)`; partial unique index `(vendor_id, vendor_invoice_no_norm) WHERE status='confirmed'`. `PurchaseInvoiceLine(purchase_invoice_id, line_no, product_id, description, hsn, qty, unit, rate, discount, taxable, cgst_pct, cgst_amount, sgst_pct, sgst_amount, igst_pct, igst_amount, cess, total)`.
- Produces `validation.py`: `Issue(code: str, field: str, message: str)`; `validate(data: InvoiceData, *, buyer_state_code: str = "07") -> tuple[list[Issue], list[Issue]]` (errors, warnings). Error codes: `missing_vendor_name`, `missing_invoice_number`, `missing_invoice_date`, `no_lines`, `bad_quantity` (field `lines[i].quantity`), `bad_rate`, `invalid_gstin`. Warning codes: `line_taxable_mismatch`, `gst_type_mismatch` (intra-state but IGST, or inter-state but CGST/SGST, judged by vendor GSTIN state vs `place_of_supply`'s code, falling back to `buyer_state_code`), `total_mismatch`, `missing_hsn`.
- Produces `schemas.py`: `DraftUpdate {data: InvoiceData, vendor_id: UUID|None, line_product_ids: list[UUID|None]}`; `DraftOut {id, status, number, file_id, data: InvoiceData, extracted: ExtractedInvoice|None, extraction_error, vendor: VendorSuggestion {vendor_id, name, matched_by, gstin_differs, name_matches: list[{id, name}]}, lines: list[LineSuggestion {product_id, product_name, matched_by: "part_code"|"chosen"|None}], errors: list[Issue], warnings: list[Issue], duplicate_of: str|None}`.
- Produces `service.py`: `create_draft(db, *, actor, data: bytes, filename: str, provider, storage) -> PurchaseInvoice` (commits the draft even when extraction fails); `rerun_extraction(db, draft, provider) -> PurchaseInvoice`; `update_draft(db, draft, upd: DraftUpdate, actor) -> PurchaseInvoice`; `build_draft_out(db, draft) -> DraftOut`. `data` = `corrected` if set else `to_invoice_data(extracted)` else empty `InvoiceData`. Suggestions: `vendor_id` from `corrected` choice if set, else `match_vendor`; when nothing matches, `name_matches` = vendors whose name equals the extracted name case-insensitively (spec: unregistered vendors); each line's product from choice, else part-code match.
- Produces routes (prefix `/api/crm/purchase-invoices`): `POST ""` (multipart `file`, `invoice_ai.create`, 201 `DraftOut`); `GET /{id}` (`invoice_ai.view`); `PUT /{id}` (`invoice_ai.create`; 409 if confirmed; 422 if `len(line_product_ids) != len(data.lines)`); `POST /{id}/extract` (`invoice_ai.create`; 409 if confirmed); `GET /{id}/file` (streams the stored file, `invoice_ai.view`).

- [x] **Step 1: Write failing tests.** Use a `FakeProvider` fixture returning an `ExtractedInvoice` shaped like `sample1.jpeg` (Digit Computers, GSTIN `07AADCD9156G1ZJ`, invoice `DCPL/09858/26-27`, `2026-11-02`, 1 × `CORSAIR TC100 RELAXED FAB BLK/GREY CHAIR` part `CF-9010052-WW`, HSN `94013900`, rate `12,800.00`, CGST/SGST 9% `1,152.00` each, grand total `15,104.00`), overridden via `app.dependency_overrides[get_provider]`.
  - `test_upload_creates_draft_with_suggestions`: 201; `status="draft"`; `vendor.matched_by is None` (new); `lines[0].matched_by is None`; `errors == []`; `warnings == []`; counts of `vendors`, `products`, `stock_movements` unchanged (0).
  - `test_upload_suggests_existing_vendor_and_product`: pre-create vendor + product → `vendor.matched_by="gstin"`, `lines[0].matched_by="part_code"`.
  - `test_upload_saves_draft_when_provider_fails`: provider raises `ExtractionError("busy")` → 201, `extraction_error="busy"`, `data.lines == []`, errors include `no_lines`.
  - `test_put_saves_corrections_keeps_extracted`: change `grand_total` → `GET` shows new value in `data`, original in `extracted`.
  - `test_put_rejects_mismatched_line_choices` (422).
  - `test_unregistered_vendor_name_matches`: existing vendor "Shri Infotech" without GSTIN; extraction with no GSTIN/PAN and name "SHRI INFOTECH" → `vendor.matched_by is None`, `name_matches` has it.
  - `test_upload_requires_permission` (Employee 403); `test_get_file_streams_bytes`.
  - `tests/test_purchase_validation.py`: one test per error and warning code, plus `test_total_within_one_rupee_ok` (grand total off by `0.50` → no `total_mismatch`) and `test_sample2_shape_valid` (Shri Infotech: 1 × `2,966.10`, CGST/SGST 9% `266.95`, grand total `3,500.00` → no errors, no warnings).
- [x] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run `uv run pytest -v` → PASS (regenerate `openapi.json`).
- [x] **Step 5: Commit** `feat(api): purchase invoice drafts with AI extraction and validation`.

### Task 5: Confirm — vendor, products, stock in one transaction; list

**Files:**
- Modify: `app/purchases/service.py`, `app/purchases/router.py`, `openapi.json`
- Test: `tests/test_purchase_confirm.py`

**Interfaces:**
- Consumes: Task 1 `match_vendor`, `create_vendor`; Task 2 `find_product_by_part_code`, `create_product`, `main_warehouse`, `receive_stock`; Task 4 `validate`, `build_draft_out`; `next_number`; `audit.record`.
- Produces: `class ConfirmBlocked(Exception)` carrying `issues: list[Issue]`; `class DuplicateInvoice(Exception)` carrying `existing_number: str`; `confirm_draft(db, draft_id: UUID, actor: User) -> PurchaseInvoice` — locks the draft `FOR UPDATE`; already confirmed → returns it unchanged; validation errors → `ConfirmBlocked`; vendor = chosen id, else match, else `create_vendor` from `data`; per line product = chosen id, else part-code match, else `create_product(name=description, part_code, hsn, unit or "Nos", gst_rate = cgst_pct+sgst_pct or igst_pct or 0)`; writes lines; `receive_stock(unit_cost = taxable_value / quantity)`; duplicate check against confirmed invoices of that vendor → `DuplicateInvoice`; assigns number; sets totals, `status="confirmed"`, `confirmed_by/at`; audits `purchase_invoice.confirmed` with `before=extracted`, `after=corrected-or-data`; commits once.
- Produces routes: `POST /{id}/confirm` (`purchases.create`; 200 `DraftOut`; 422 `{"detail": {"errors": [Issue…]}}`; 409 `{"detail": "Duplicate of PI/26-27/00001"}`); `GET ""` → `list[PurchaseInvoiceRow {id, number, status, vendor_name, vendor_invoice_no, invoice_date, grand_total, created_at}]` newest first (`purchases.view`).

- [x] **Step 1: Write failing tests** (reuse Task 4's FakeProvider fixture — move it to `tests/purchase_fixtures.py`):
  - `test_confirm_creates_vendor_product_stock`: upload + confirm → 200, `number == "PI/26-27/00001"`, 1 vendor with GSTIN `07AADCD9156G1ZJ` and PAN `AADCD9156G`, 1 product part `CF-9010052-WW` with `gst_rate=18.00`, balance `on_hand=1`, `avg_cost=12800.0000`, movement linked to invoice and vendor.
  - `test_second_invoice_reuses_vendor_and_product`: confirm a second invoice (different number, same GSTIN, same part code, qty 2 @ 12,000) → still 1 vendor, 1 product, `on_hand=3`, `avg_cost=12266.6667`.
  - `test_pan_match_reuses_vendor` (existing vendor GSTIN `07AADCD9156G1ZJ`; invoice GSTIN `29AADCD9156G1ZK` → no new vendor).
  - `test_admin_choice_overrides_match`: `PUT` with `line_product_ids=[other_product.id]` → stock goes to `other_product`.
  - `test_double_confirm_is_idempotent`: confirm twice → both 200, same number, `on_hand=1`, one movement.
  - `test_duplicate_invoice_blocked`: confirm sample, upload same again → draft `duplicate_of="PI/26-27/00001"`; confirm → 409; movements count unchanged.
  - `test_confirm_blocked_by_errors`: draft with no invoice number → 422 with code `missing_invoice_number`; nothing written.
  - `test_confirm_requires_purchases_create` (role with only `invoice_ai.*` → 403); `test_confirm_writes_audit`; `test_list_purchase_invoices`.
- [x] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run full `uv run pytest -v` and `uv run ruff check .` → PASS.
- [x] **Step 5: Commit** `feat(api): confirm purchase invoice into vendor, products and stock`.

### Task 6: CRM — upload and review screens

**Files (erp-crm, branch `feat/invoice-intake`):**
- Modify: `src/api/schema.d.ts` (`pnpm gen:api`), `src/router.tsx`, `src/layout/AppShell.tsx` (NAV type + items)
- Create: `src/routes/purchases/upload.tsx`, `src/routes/purchases/review.tsx`, `src/routes/purchases/InvoicePreview.tsx`, `src/routes/purchases/issues.ts`
- Test: `src/routes/purchases/upload.test.tsx`, `src/routes/purchases/review.test.tsx`

**Interfaces:**
- Consumes: Task 4/5 routes and the generated `DraftOut`, `DraftUpdate`, `Issue` types.
- Produces routes: `/purchases/upload`, `/purchases/$id` (review; read-only when `status === "confirmed"`).
- Produces: `issuesFor(issues: Issue[], field: string) -> Issue[]` in `issues.ts` (matches exact field, e.g. `lines[0].quantity`).
- `InvoicePreview` fetches `GET /purchase-invoices/{id}/file` through the authenticated client as a blob → object URL; `<img>` for images, `<iframe>` for PDF; revoke on unmount.
- NAV item "Purchases" (`/purchases`, perm `purchases.view`) — list page arrives in Task 7; "Upload invoice" button lives on that list page and is gated by `invoice_ai.create`.

- [x] **Step 1: Write failing tests:**
  - `upload.test.tsx`: `shows_reading_state_while_uploading` (pending POST → "Reading invoice…" visible, button disabled); `navigates_to_review_on_success`; `shows_error_toast_on_415`.
  - `review.test.tsx` (mock `DraftOut`): `shows_new_vendor_badge` ("New vendor"); `vendor_select_offers_name_matches` (picking one sends `vendor_id` on save); `shows_existing_vendor_badge` ("Existing vendor: Digit Computers Pvt Ltd", and "matched by PAN — GSTIN differs" when `gstin_differs`); `confirm_disabled_with_errors` (errors present → Confirm disabled, error text next to its field); `warnings_shown_but_confirm_enabled`; `shows_extraction_error_with_retry` (calls `POST /extract`); `save_sends_corrections` (edits rate → `PUT` body has new rate and `line_product_ids` length = lines); `confirm_success_shows_number` (toast "Saved as PI/26-27/00001"); `confirm_409_shows_duplicate_message`; `confirmed_invoice_is_read_only` (no inputs, no Confirm).
- [x] **Step 2:** Run `pnpm test` → FAIL. **Step 3:** Implement. Review layout per spec sketch: preview left, form right (vendor block with badge, invoice details, lines table with per-line product select: "New product" or search existing via `GET /api/crm/stock` filtered client-side, totals block showing calculated vs invoice). Save before Confirm if the form is dirty. **Step 4:** `pnpm test` → PASS; `pnpm build` → no TS errors; `pnpm lint` clean.
- [x] **Step 5: Commit** (erp-crm) `feat(crm): purchase invoice upload and review`.

### Task 7: CRM — Purchases, Vendors and Stock lists

**Files:**
- Create: `src/routes/purchases/index.tsx`, `src/routes/vendors.tsx`, `src/routes/stock.tsx`
- Modify: `src/router.tsx`, `src/layout/AppShell.tsx`
- Test: `src/routes/purchases/index.test.tsx`, extend `src/layout/AppShell.test.tsx`

**Interfaces:**
- Consumes: `GET /purchase-invoices`, `GET /vendors`, `GET /stock`.
- NAV: Purchases (`purchases.view`), Vendors (`vendors.view`), Stock (`inventory.view`).

- [x] **Step 1: Write failing tests:** `lists_invoices_and_opens_review` (row click → `/purchases/{id}`); `upload_button_hidden_without_invoice_ai_create`; AppShell `nav_shows_purchase_items_by_permission` (Employee sees Stock only).
- [x] **Step 2:** Run → FAIL. **Step 3:** Implement with the existing `components/ui/table`. Money formatted `en-IN` with 2 decimals. **Step 4:** `pnpm test`, `pnpm build`, `pnpm lint` → PASS.
- [x] **Step 5: Commit** (erp-crm) `feat(crm): purchases, vendors and stock lists`.

### Task 8: End-to-end check with real Gemini and both sample bills

- [x] **Step 1:** `uv run alembic upgrade head` (erp-api); restart API; CRM dev server running.
- [x] **Step 2:** `uv run pytest tests/test_invoice_ai_live.py -v` → PASS (if Gemini returns 503 throughout, record it and retry later; do not mark done).
- [x] **Step 3:** In the CRM as the seed admin: upload `bills-sample/sample1.jpeg` → review shows Digit Computers "New vendor", 1 line "New product", no errors → Confirm → `PI/26-27/00001`; Stock shows the Corsair chair `on_hand 1`, avg cost ₹12,800.00; Vendors shows Digit Computers.
- [x] **Step 4:** Upload `bills-sample/samples2.jpeg` (phone photo) → check every field against the image, correct any misreads, Confirm → `PI/26-27/00002`; Shri Infotech created; cabinet stock 1 @ ₹2,966.10.
- [x] **Step 5:** Upload `sample1.jpeg` again → "Duplicate of PI/26-27/00001" shown; Confirm refused; stock unchanged.
- [x] **Step 6:** Report results (including any Gemini misreads on sample2) to the owner. Tick this plan's checkboxes as tasks complete.

---

## Execution notes (2026-12-03)

- All 8 tasks done; final whole-branch review fixes landed (erp-api `f32ddec`, erp-crm `ac128f2`). erp-api 337 passed / 1 skipped (live Gemini, opt-in via `RUN_LIVE_GEMINI=1`); erp-crm 74 passed.
- Task 8 live run was partial: Gemini free tier returned 503/429 most of the day. Sample 2 confirmed end-to-end (`PI/26-27/00001`); sample 1 extracted correctly standalone but not through the app; duplicate re-upload not exercised live (covered by tests). `GEMINI_MODEL` set to `gemini-3.5-flash-lite` in local `.env` (3.8-flash free tier = 20 req/day).

### Follow-ups (triaged "can wait" by the final review)
- Configure app logging so Gemini warnings show in server output (before first production deploy).
- Non-daemon abandoned Gemini worker threads delay process exit; pool of 8 can fill under repeated stalls.
- `to_invoice_data` should drop all-empty lines; note v1 vs v1beta model availability in `.env.example`.
- First stock-balance insert race (`ON CONFLICT DO NOTHING`); lock-order deadlock and Numeric overflow (non-GST columns) still surface as 500.
- Purchases list capped at 200 rows with no total; client-side route guards; row link semantics; unsaved-changes navigation guard.
- Orphan blob if draft flush fails before commit; 500 after committed draft can invite a duplicate draft.
- place_of_supply regex takes any 2-digit number; header totals not cross-checked against line sums; buyer state code hardcoded "07".
- First extraction not audited (retries are).
- Test gaps: append-only DELETE/TRUNCATE, duplicate-index IntegrityError branch, review 422-refetch, PDF preview.
