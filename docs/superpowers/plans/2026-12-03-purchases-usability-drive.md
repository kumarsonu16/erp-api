# Purchases Usability Round + Google Drive Storage Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Icon action buttons, manual purchase invoice entry with attach-later, Cancel & correct, a filterable/paged Purchases list, and Google Drive as the bill store with a folder structure and links in the CRM.

**Architecture:** erp-api extends the `Storage` protocol (results, copy, relocate) and adds a `GoogleDriveStorage` backend selected by `STORAGE_BACKEND=gdrive`; purchases gains manual drafts, attach, cancel-and-correct and a filtered list endpoint. erp-crm updates the Purchases list (toolbar, paging, icon buttons) and the review screen (no-file state, attach, Drive link, correct banners).

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, pytest + testcontainers, `google-api-python-client` + `google-auth` + `google-auth-oauthlib`; React 19 + TS, TanStack Router (search params) + Query, lucide-react, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-03-purchases-usability-drive-design.md`

## Global Constraints

- Confirmed invoices are never editable; cancelled invoices are never deleted.
- Drive scope exactly `https://www.googleapis.com/auth/drive.file`; the app never lists or touches files it didn't create.
- Folder paths: drafts `ERP/Purchase Invoices/Drafts/<YYYY-MM-DD>_<sanitised original name>`; confirmed `ERP/Purchase Invoices/<FY>/<MM-MonthName>/<Vendor name>/<PI number, "/"→"-"> (<vendor invoice no, "/"→"-">).<ext>` — FY from `app.common.time.fiscal_year(invoice_date)` formatted `2026-27`, month like `11-November`. Root folder name from `GDRIVE_ROOT_FOLDER_NAME` (default `ERP`).
- Sharing: `permissions.create(type="anyone", role="reader")`; `web_url` = `webViewLink`.
- Drive calls: 30 s timeout, 2 retries on 429/5xx with short backoff; auth failure (`invalid_grant`/401) → `StorageDisconnected`; upload API → 503 `Google Drive is disconnected — ask an admin to run scripts/gdrive_connect.py`; other Drive failure on upload → 502 `Couldn't save the bill to Google Drive, please try again`.
- Never block confirm on a Drive move: relocate after commit; `stored_files.relocate_pending` retried best-effort in `GET /purchase-invoices/{id}`.
- Partial-failure rule: if a Drive file was created and the DB write then fails, delete (trash) that Drive file; failures to trash an old/replaced file are logged and ignored.
- List API: `GET /api/crm/purchase-invoices?status=active|draft|confirmed|cancelled|all&q=&date_from=&date_to=&limit=50&offset=0` → `{items, total}`; default `status=active` (draft+confirmed); `limit` max 200; `date_from > date_to` → 422; date compared on `COALESCE(invoice_date, (created_at AT TIME ZONE 'Asia/Kolkata')::date)`.
- Permissions: manual create / attach `invoice_ai.create`; cancel-and-correct needs BOTH `purchases.delete` and `invoice_ai.create`; list `purchases.view`.
- UI copy (exact): buttons "View", "Delete", "Cancel", "Cancel & correct", "Enter manually", "Upload invoice", "Attach bill", "Read with AI", "Open in Google Drive"; no-file placeholder "No bill attached"; cancel-and-correct dialog title "Cancel and correct <number>?", body "This cancels the invoice (its stock is taken back out) and opens a copy you can fix and confirm again.", confirm "Cancel & correct"; banners " · Corrected by <number|Draft>" and "Correcting <number>"; empty list "No invoices match these filters" + "Clear filters"; paging "Showing <a>–<b> of <N>", "Previous", "Next"; status options "Active", "Draft", "Confirmed", "Cancelled", "All"; date options "All time", "Today", "Yesterday", "Last 7 days", "Last 30 days", "Custom range…".
- Regenerate `openapi.json` in API tasks; `pnpm gen:api` in CRM tasks. No `float` in `app/`. Commits on `feat/invoice-intake` in each repo ending `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage `erp-crm/.env.example`. Never commit secrets; never run the live Gemini test.

## Review Focus

1. **Drive file created, then the DB insert fails** (e.g. duplicate key, crash) → the Drive file is trashed; no orphan. Test: Task 2 `test_upload_db_failure_trashes_drive_file`.
2. **Cancel & correct when the stock check blocks the cancel** → 409, original still confirmed, no new draft, the copied bill is trashed. Test: Task 4 `test_cancel_and_correct_blocked_cleans_up_copy`.
3. **Draft with no invoice date under a date filter** → included by its upload date (IST), not silently dropped. Test: Task 5 `test_date_filter_uses_upload_date_for_undated_drafts`.
4. **Search for a GSTIN that's only on an unconfirmed draft** → found. Test: Task 5 `test_search_finds_unconfirmed_draft_by_gstin`.
5. **Refreshing the Purchases page with filters set** → filters and page restored from the URL. Test: Task 6 `filters_restore_from_url`.

---

### Task 1: API — storage protocol extension, migration 0013

**Files:**
- Create: `alembic/versions/0013_storage_links_manual_drafts.py`
- Modify: `app/files/storage.py`, `app/files/models.py`, `app/files/service.py`, `app/purchases/models.py`, `app/config.py` (`storage_backend` Literal adds `"gdrive"`; Drive settings added but backend wired in Task 2), `openapi.json`
- Test: `tests/test_storage_protocol.py`

**Interfaces:**
- Produces in `app/files/storage.py`: `@dataclass PutResult(external_id: str | None = None, web_url: str | None = None)`; `Storage.put(key, data, content_type) -> PutResult`; `Storage.copy(src_key: str, dst_key: str) -> PutResult`; `Storage.relocate(key: str, folder_path: list[str], name: str) -> None`; `class StorageError(Exception)`, `class StorageDisconnected(StorageError)`. `LocalStorage`/`S3Storage`: put returns `PutResult()`, copy copies bytes, relocate is a no-op.
- Produces columns: `stored_files.external_id` String(200) null, `web_url` String(500) null, `relocate_pending` Boolean not null default false; `purchase_invoices.file_id` nullable; `purchase_invoices.corrects_id` UUID FK self null, indexed.
- `save_upload` stores `PutResult` into `external_id`/`web_url`.

- [x] **Step 1: Failing tests:** `test_local_put_returns_empty_result`; `test_local_copy_duplicates_bytes`; `test_local_relocate_noop`; `test_save_upload_records_external_link` (fake storage returning `PutResult("abc","https://drive/x")` → row has both); migration up/down/up still passes (`tests/test_migrations.py`).
- [x] **Step 2:** RED. **Step 3:** Implement. **Step 4:** `uv run pytest -q`, ruff → GREEN.
- [x] **Step 5: Commit** `feat(api): storage results, copy/relocate, migration for links and manual drafts`.

### Task 2: API — GoogleDriveStorage, settings, connect script, health

**Files:**
- Create: `app/files/gdrive.py`, `scripts/gdrive_connect.py`, `docs/google-drive-setup.md`
- Modify: `app/files/storage.py` (`get_storage` returns `GoogleDriveStorage` for `gdrive`), `app/config.py` (`gdrive_client_id`, `gdrive_client_secret`, `gdrive_refresh_token`, `gdrive_root_folder_name="ERP"`; empty → None; `storage_backend="gdrive"` with any missing → startup `ValueError` naming them), `.env.example`, `app/main.py` (health), `app/purchases/router.py` (map `StorageDisconnected` → 503, other `StorageError` on upload → 502 with the exact messages), `pyproject.toml`/`uv.lock`
- Test: `tests/test_gdrive_storage.py`

**Interfaces:**
- Consumes: Task 1 protocol.
- Produces: `GoogleDriveStorage(service, root_folder_name: str, sleep=time.sleep)` + `GoogleDriveStorage.from_settings()`. Keys map to Drive files via `appProperties={"erpKey": key}` (lookup `files.list(q="appProperties has { key='erpKey' and value='<key>' } and trashed=false")`), so the protocol stays key-based. `put` uploads into `<root>/Purchase Invoices/Drafts` with name `<YYYY-MM-DD>_<sanitised original name from key>`, creates the anyone-reader permission, returns `PutResult(id, webViewLink)`. `get` downloads bytes. `delete` sets `trashed=true`. `copy` → `files.copy` into Drafts + permission + new appProperties. `relocate` ensures folders (create missing; lookup by name+parent+mimeType folder, `trashed=false`; in-process cache dict path→id, invalidated on 404) and moves (`addParents`/`removeParents`) + renames.
- Health: `GET /api/health` → `{"status":"ok","storage":"ok"|"drive_disconnected"}` (Drive backend does a cheap `about.get(fields="user")`; other backends always `"ok"`).
- `scripts/gdrive_connect.py`: uses `google_auth_oauthlib.flow.InstalledAppFlow.from_client_config` with the client id/secret from `.env`, scope `drive.file`, `run_local_server(port=0)`, prints the refresh token and the line to put in `.env` (never writes other secrets).
- `docs/google-drive-setup.md`: numbered steps — create project, enable Drive API, OAuth consent screen (External, add own email as test user, then **Publish app → In production** to avoid 7-day token expiry), create OAuth client "Desktop app", fill `.env`, run the script, set `STORAGE_BACKEND=gdrive`, restart API.

- [x] **Step 1: Failing tests** (fake Drive `service` object recording calls; no network): `test_put_creates_in_drafts_shares_and_returns_link`; `test_relocate_builds_folder_path_and_renames` (asserts folder chain `ERP/Purchase Invoices/2026-27/11-November/DIGIT COMPUTERS PVT. LTD` and name `PI-26-27-00002 (DCPL-09858-26-27).jpg`); `test_relocate_recreates_trashed_folder`; `test_copy_creates_new_shared_file`; `test_delete_trashes`; `test_retry_on_503_then_success`; `test_invalid_grant_raises_disconnected`; `test_settings_gdrive_requires_credentials`; `test_health_reports_drive_disconnected`; `test_upload_drive_disconnected_returns_503` (purchases upload with a storage raising `StorageDisconnected` → 503 exact message, no draft row); `test_upload_db_failure_trashes_drive_file`.
- [x] **Step 2:** RED. **Step 3:** Implement (add deps with `uv add google-api-python-client google-auth google-auth-oauthlib`). **Step 4:** full suite + ruff GREEN.
- [x] **Step 5: Commit** `feat(api): Google Drive storage backend with setup script`.

### Task 3: API — manual drafts, attach bill, relocate on confirm

**Files:**
- Modify: `app/purchases/service.py`, `app/purchases/router.py`, `app/purchases/schemas.py`, `openapi.json`
- Test: `tests/test_purchase_manual.py`

**Interfaces:**
- Consumes: Tasks 1–2.
- Produces routes: `POST /api/crm/purchase-invoices/manual` → 201 DraftOut (`file_id` null, no provider call); `POST /api/crm/purchase-invoices/{id}/file` (multipart `file`) → 200 DraftOut (drafts only; 409 otherwise; replaces + trashes old after commit; no extraction). `POST /{id}/extract` with no file → 409 `Attach the bill first`. DraftOut + list row gain `has_file: bool`, `file_url: str | None`. `GET /{id}/file` with no file → 404.
- Produces service: `create_manual_draft(db, actor) -> PurchaseInvoice`; `attach_file(db, draft_id, actor, data, filename, storage) -> PurchaseInvoice`; `relocate_confirmed_file(db, invoice, storage) -> None` (builds the confirmed path per Global Constraints; clears `relocate_pending`; logs on failure). Confirm sets `relocate_pending=True` for files with `external_id`, then calls `relocate_confirmed_file` after commit; `GET /{id}` retries when pending.

- [x] **Step 1: Failing tests:** `test_manual_draft_has_no_file_and_confirms` (type data via PUT, confirm → PI number, stock added); `test_attach_file_to_manual_draft`; `test_attach_replaces_and_trashes_old`; `test_attach_on_confirmed_409`; `test_extract_without_file_409`; `test_get_file_without_file_404`; `test_confirm_relocates_drive_file` (fake Drive storage: after confirm, relocate called with the exact path/name, `relocate_pending` false); `test_relocate_failure_does_not_block_confirm_and_retries_on_get`; permissions: Employee 403 on manual/attach.
- [x] **Step 2–4:** RED → implement → full suite + ruff GREEN.
- [x] **Step 5: Commit** `feat(api): manual purchase drafts, attach bill, Drive relocation on confirm`.

### Task 4: API — cancel & correct

**Files:**
- Modify: `app/purchases/service.py`, `app/purchases/router.py`, `app/purchases/schemas.py`, `openapi.json`
- Test: `tests/test_purchase_correct.py`

**Interfaces:**
- Consumes: existing `cancel_invoice` internals, Task 1 `Storage.copy`, `corrects_id`.
- Produces: `POST /api/crm/purchase-invoices/{id}/cancel-and-correct` body `{"reason": str|null}` (optional) → 200 `{"cancelled": DraftOut, "draft": DraftOut}`; requires both permissions (403 naming the missing one). Order: copy bill (if any) via `Storage.copy` + new `stored_files` row data prepared; then one DB transaction: cancel (same checks) + insert draft with `corrects_id`, `extracted` copied, `corrected` = `{data, vendor_id: <booked vendor>, line_product_ids: [<booked product per line>], new_vendor: false, line_new_product: [false…]}`, new file row. Any failure after copy → delete the copy. Copy failure → 502, nothing changed. Non-confirmed → 409.
- DraftOut gains `corrects_number: str | None` (`"Draft"` never — it's the original's number) and `corrected_by_number: str | None` (newest invoice with `corrects_id = this.id`; its number, or `"Draft"` if unnumbered).

- [x] **Step 1: Failing tests:** `test_cancel_and_correct_creates_prefilled_draft` (original cancelled, stock reversed; draft data equals original final data; choices pinned; new file row with different key; `corrects_number` = original number; original `corrected_by_number="Draft"`, then after confirming the draft → its new number); `test_cancel_and_correct_without_file` (draft `file_id` null); `test_cancel_and_correct_blocked_cleans_up_copy` (insufficient stock → 409, original confirmed, no draft, copy deleted); `test_cancel_and_correct_copy_failure_502`; `test_cancel_and_correct_requires_both_permissions`; `test_deleting_correction_draft_clears_corrected_by`.
- [x] **Step 2–4:** RED → implement → full suite + ruff GREEN.
- [x] **Step 5: Commit** `feat(api): cancel and correct purchase invoices`.

### Task 5: API — list filters, search, paging

**Files:**
- Modify: `app/purchases/router.py`, `app/purchases/service.py`, `app/purchases/schemas.py`, `openapi.json`
- Test: `tests/test_purchase_list_filters.py`

**Interfaces:**
- Produces: list endpoint per Global Constraints returning `PurchaseInvoicePage {items: list[PurchaseInvoiceRow], total: int}`, ordered newest `created_at` first then id. `q` matches (ILIKE `%q%`, trimmed; empty ignored): PI number, `vendor_invoice_no`, linked vendor name and GSTIN, and for rows without a vendor the current data's `vendor_name`, `vendor_gstin`, `invoice_number` from `corrected->'data'` if present else `extracted` (JSONB `->>`). Row `vendor_name` for drafts falls back to the current data's vendor name.

- [x] **Step 1: Failing tests:** `test_default_status_hides_cancelled`; `test_status_each_value`; `test_search_by_pi_number_vendor_invoice_no_vendor_name_gstin`; `test_search_finds_unconfirmed_draft_by_gstin`; `test_date_range_inclusive`; `test_date_filter_uses_upload_date_for_undated_drafts`; `test_date_from_after_to_422`; `test_paging_total_and_offset` (60 rows → limit 50 offset 50 → 10 items, total 60); `test_limit_max_200_422_above`.
- [x] **Step 2–4:** RED → implement → full suite + ruff GREEN.
- [x] **Step 5: Commit** `feat(api): purchase list filters, search and paging`.

### Task 6: CRM — Purchases list: toolbar, paging, icon buttons

**Files:**
- Modify: `src/api/schema.d.ts` (`pnpm gen:api`), `src/routes/purchases/index.tsx`, `src/router.tsx` (search-param validation for `/purchases`: `status`, `q`, `range` = `all|today|yesterday|7d|30d|custom`, `from`, `to`, `page`), `src/routes/purchases/upload.tsx` (invalidate `['purchase-invoices']` prefix)
- Create: `src/lib/dateRange.ts` (`rangeToDates(range, from?, to?, now = new Date()) -> {date_from?: string, date_to?: string}` computed in IST)
- Test: `src/routes/purchases/index.test.tsx`, `src/lib/dateRange.test.ts`

**Interfaces:**
- Consumes: Task 5 list API, Task 3 `has_file`/`file_url`.
- Query key `['purchase-invoices', params]`.

- [x] **Step 1: Failing tests:** `dateRange`: today/yesterday/7d/30d at `2026-12-03T20:00:00Z` (IST 2026-12-04 01:30) → today `2026-12-04`, yesterday `2026-12-03`, 7d `2026-11-28..2026-12-04`, 30d `2026-11-05..2026-12-04`. List: `icon_buttons_have_labels` (aria-label "View PI/26-27/00002", "Delete draft…", "Cancel PI/…", "Open in Google Drive"); `search_debounced_sends_q`; `status_select_sends_status`; `custom_range_sends_dates`; `filters_restore_from_url`; `changing_filter_resets_page`; `paging_next_previous_and_count_text`; `empty_state_clear_filters`; `drive_button_only_when_file_url`.
- [x] **Step 2–4:** RED → implement → `pnpm test`, `pnpm build`, `pnpm lint` GREEN.
- [x] **Step 5: Commit** `feat(crm): purchases filters, paging and icon actions`.

### Task 7: CRM — Enter manually, Attach bill, Drive link on review

**Files:**
- Modify: `src/routes/purchases/index.tsx` (Enter manually button, `invoice_ai.create`), `src/routes/purchases/review.tsx`, `src/routes/purchases/InvoicePreview.tsx`
- Test: `src/routes/purchases/review.test.tsx`, `src/routes/purchases/index.test.tsx`

**Interfaces:**
- Consumes: Task 3 routes.

- [x] **Step 1: Failing tests:** `enter_manually_creates_and_opens_review`; `no_file_shows_placeholder_and_attach`; `attach_bill_uploads_and_shows_preview` (then "Read with AI" visible and calls `/extract`); `read_with_ai_hidden_without_file`; `open_in_drive_link_when_file_url` (`href` = file_url, `target="_blank"`, `rel="noopener noreferrer"`); `attach_hidden_for_confirmed`.
- [x] **Step 2–4:** RED → implement → test/build/lint GREEN.
- [x] **Step 5: Commit** `feat(crm): manual purchase entry and attach bill`.

### Task 8: CRM — Cancel & correct

**Files:**
- Modify: `src/routes/purchases/index.tsx`, `src/routes/purchases/review.tsx`
- Test: same test files

**Interfaces:**
- Consumes: Task 4 route + DraftOut `corrects_number`/`corrected_by_number`; `ConfirmDialog` (props incl. required `onOpenChange`).

- [x] **Step 1: Failing tests:** `cancel_and_correct_from_list_navigates_to_new_draft`; `cancel_and_correct_from_review`; `cancel_and_correct_hidden_without_both_permissions`; `cancelled_banner_shows_corrected_by_link`; `draft_shows_correcting_banner`; `cancel_and_correct_409_shows_message`.
- [x] **Step 2–4:** RED → implement → test/build/lint GREEN.
- [x] **Step 5: Commit** `feat(crm): cancel and correct purchase invoices`.

### Task 9: Manual check (owner + controller)

- [x] Owner follows `docs/google-drive-setup.md`, runs `scripts/gdrive_connect.py`, sets `STORAGE_BACKEND=gdrive`; controller runs `uv run alembic upgrade head` and restarts the API.
- [x] Upload `bills-sample/samples2.jpeg` → file appears under `ERP/Purchase Invoices/Drafts`; review shows "Open in Google Drive"; confirm → moved to `ERP/Purchase Invoices/2026-27/11-November/SHRI INFOTECH/…`.
- [x] Enter manually → type a bill → Attach bill → confirm. Cancel & correct it → new draft pre-filled → confirm → banners link both ways. Filters: Cancelled hidden by default; search by GSTIN; Yesterday/Last 7 days; refresh keeps filters.

---

## Execution notes (2026-12-04)

- All 9 tasks done plus final-review fixes (erp-api `abf2996`, erp-crm `4f1fc4b`). Real-Drive check passed: upload → Drafts, confirm → `2026-27/11-November/<Vendor>/PI-… (…).jpg`, attach, delete → trash, Cancel & correct copy, filters.
- Dev API must run as `uv run uvicorn app.main:create_app --factory --reload` (`fastapi dev` doesn't support the factory).
- Rulings beyond the plan: attach shares upload's 503/502 mapping; DraftOut exposes `corrects_id`/`corrected_by_id` so the banners link; Cancel & correct with a missing bill opens the draft without a bill; Drive errors on preview/Read with AI map to 503/502 and are logged.

### Follow-ups (triaged "can wait")
- `GET /api/crm/files/{id}/content` still returns 500 on a Drive error (one-line fix with the shared helper).
- Generic `/api/crm/files` uploads under gdrive land in "Purchase Invoices/Drafts" with link sharing — make folder/sharing purpose-aware.
- Best-effort relocate retry on GET can block ~90 s during a slow Drive outage (use retries=0); `relocate_pending` stays set forever if the Drive file is gone.
- Drive client rebuilt per request; global folder lock held across network calls; multi-worker duplicate folder creation on first use.
- Large uploads (10–15 MB) use non-resumable upload — verify with a real large file or switch to resumable.
- CRM: Delete/Cancel use ghost-red rather than the destructive variant; brief empty-state flash after page redirect; no loading cue while filters change; Cancel & correct dialog loses the typed reason on failure.
- Tests: LIKE-escape, combined filters, newest-wins correction ids, 502/503 toasts in CRM.
- Google app is in "Testing" status → Drive token expires every 7 days until published "In production".
