# Design: Purchases usability round + Google Drive storage

Follow-up to `2026-12-03-invoice-intake-design.md` and `2026-12-03-records-management-design.md`. Same branches (`feat/invoice-intake` in erp-api and erp-crm).

## Intent & the why
The owner is using the purchase flow and wants it smoother day to day: clearer action buttons, a way to record a bill when upload/Gemini fails, an easy fix path for a confirmed invoice with a mistake (confirmed invoices stay locked), a Purchases list that can be searched and filtered, and the bills themselves kept in the owner's Google Drive with a sensible folder structure and a link visible in the CRM.

## Goals (owner's asks)
1. **Icon buttons** for View / Delete / Cancel on the Purchases list.
2. **Enter manually** — create a purchase invoice without uploading a file; optionally attach the bill later.
3. **Cancel & correct** (owner picked Option A) — one action on a confirmed invoice: cancel it and open a new draft pre-filled with its data and file.
4. **List filters** — status dropdown, search, date presets (Today, Yesterday, Last 7 days, Last 30 days), custom date range; cancelled invoices hidden by default (not deleted).
5. **Google Drive storage** — bills stored in the owner's personal Drive in a folder structure; the Drive link stored in the DB and shown in the UI.

## Decisions (owner)
- Confirmed invoices are **not editable**; corrections go through Cancel & correct.
- Cancelled invoices are **kept** (never deleted), hidden by default via the status filter.
- Drive = owner's **personal** Google account; files shared **"anyone with the link"** for now; finer permissions later if needed.
- Drive is **the** store for new uploads when `STORAGE_BACKEND=gdrive` (no mirroring to local/Spaces).

## Non-goals
Editing confirmed invoices; deleting cancelled invoices; per-user Drive permissions; migrating already-stored local files to Drive; Google Workspace / service-account setup; background upload queues.

## Anti-goals
- Losing the link between a cancelled invoice and its corrected replacement.
- A Drive failure leaving a half-created draft or an orphan Drive file.
- The app reading or touching any Drive files it didn't create.
- Filters that silently drop rows (e.g. drafts without an invoice date vanishing under a date filter).

## Approaches considered
- **Drive as a storage backend behind the existing `Storage` layer (chosen).** One setting switches backends; the rest of the app is unchanged.
- **Keep local/Spaces as primary and mirror confirmed bills to Drive.** Rejected: owner wants Drive to be where bills live; two copies add sync work with no current benefit.
- **Service account / Shared Drive.** Rejected: owner uses a personal Gmail; service accounts can't own files in a personal My Drive.
- Filtering in the browser vs the API: **API (chosen)** — the list already caps at 200 rows; server-side filtering + paging scales.

## Behaviour

### 1. Icon buttons (CRM)
Purchases list actions become labelled buttons with lucide icons: **View** (`Eye`, outline), **Delete** (`Trash2`, destructive), **Cancel** (`Ban`, destructive), **Drive** (`ExternalLink`, ghost; only when a Drive link exists). Each keeps its text label and has a tooltip (`title`) and `aria-label` including the invoice ("View PI/26-27/00002"). Same style for the review screen's action bar where these actions appear.

### 2. Enter manually
- API: `POST /api/crm/purchase-invoices/manual` (perm `invoice_ai.create`) → 201 DraftOut, draft with `file_id = NULL`, `extracted = NULL`, no provider call. `purchase_invoices.file_id` becomes nullable (migration).
- `POST /api/crm/purchase-invoices/{id}/file` (multipart `file`, perm `invoice_ai.create`, drafts only, 409 otherwise) attaches or replaces the bill on a draft (old file removed from storage after commit). Does **not** run extraction (Claude's call — the admin may already have typed it; a separate "Read with AI" = existing `POST /{id}/extract` works once a file exists).
- `POST /{id}/extract` on a draft with no file → 409 "Attach the bill first".
- DraftOut gains `has_file: bool` and `file_url: str | null` (Drive web link when available).
- CRM: Purchases list gets **Enter manually** (`PencilLine`) next to **Upload invoice**; it creates the draft and opens the review screen. Review screen without a file shows a placeholder "No bill attached" with an **Attach bill** button (file picker) and, after attaching, the preview + "Read with AI" button.

### 3. Cancel & correct
- API: `POST /api/crm/purchase-invoices/{id}/cancel-and-correct` body `{reason?}` (perm `purchases.delete` AND `invoice_ai.create`; 403 if either missing) — one transaction: cancel exactly as today (stock reversal, idempotency, insufficient-stock 409) **and** create a new draft whose `corrected` = the cancelled invoice's final data + vendor/product choices (vendor_id and each line's product_id pinned as explicit choices), `extracted` = copied from the original, `file_id` = a **new** `stored_files` row pointing at a **copy** of the original bill (Drive `files.copy`; local/S3 copy bytes) so deleting the new draft never removes the cancelled invoice's bill. Returns `{cancelled: DraftOut, draft: DraftOut}`.
- Link columns on `purchase_invoices`: `corrects_id` (FK self, null) on the new draft; DraftOut exposes `corrects_number` and `corrected_by_number` (the latest non-deleted draft/invoice whose `corrects_id` is this one).
- If the new draft is deleted, the cancelled invoice simply has no `corrected_by_number`.
- CRM: confirmed invoice (list row and review screen) gets **Cancel & correct** (`FilePen`) next to Cancel; dialog title "Cancel and correct <number>?", body "This cancels the invoice (its stock is taken back out) and opens a copy you can fix and confirm again.", optional Reason, confirm "Cancel & correct". On success → navigate to the new draft. Cancelled banner adds " · Corrected by <number|Draft>" (link). New draft shows "Correcting <old number>".

### 4. List filters, search, paging
- API `GET /api/crm/purchase-invoices` params: `status` = `active` (default: draft + confirmed) | `draft` | `confirmed` | `cancelled` | `all`; `q` (case-insensitive contains on vendor name, vendor invoice no, PI number, vendor GSTIN); `date_from`, `date_to` (inclusive, `YYYY-MM-DD`) applied to `COALESCE(invoice_date, created_at AT TIME ZONE 'Asia/Kolkata')::date`; `limit` (default 50, max 200), `offset`. Response becomes `{items: [PurchaseInvoiceRow], total: int}` (breaking change to the list shape — CRM updated in the same round). Row gains `has_file`, `file_url`.
- CRM: toolbar with search (debounced 300 ms), Status select (Active / Draft / Confirmed / Cancelled / All), Date select (All time / Today / Yesterday / Last 7 days / Last 30 days / Custom range… with two date inputs), "Showing a–b of N", Previous/Next. Presets computed in IST: Today = today..today; Yesterday; Last 7 days = today−6..today; Last 30 days = today−29..today. All filter state lives in the URL search params (validated by TanStack Router) so refresh/share keeps it; changing a filter resets to page 1. Empty result shows "No invoices match these filters" with a "Clear filters" button.

### 5. Google Drive storage
- **Setup (owner, once):** create a Google Cloud project, enable Drive API, create an OAuth client of type *Desktop app*, put `GDRIVE_CLIENT_ID` / `GDRIVE_CLIENT_SECRET` in `.env`, run `uv run python scripts/gdrive_connect.py` (opens browser, owner signs in, script prints/writes `GDRIVE_REFRESH_TOKEN`). Scope: `https://www.googleapis.com/auth/drive.file` only (app-created files). Optional `GDRIVE_ROOT_FOLDER_NAME` (default `ERP`). Steps documented in `docs/google-drive-setup.md`.
- **Backend:** `GoogleDriveStorage` implements the `Storage` protocol; `STORAGE_BACKEND=gdrive` selects it (validation error at startup if client id/secret/refresh token missing). Library: `google-api-python-client` + `google-auth` (Claude's call).
- **Protocol extension:** `put()` returns `PutResult(external_id: str | None, web_url: str | None)` (local/S3 return `None`s); new `copy(src_key, dst_key) -> PutResult`; new `relocate(key, folder_path: list[str], name: str) -> None` (no-op for local/S3). `stored_files` gains `external_id` (Drive file id) and `web_url`.
- **Folder structure:** `ERP/Purchase Invoices/Drafts/<YYYY-MM-DD>_<sanitised original name>` on upload/attach. On confirm: relocate to `ERP/Purchase Invoices/<FY e.g. 2026-27>/<MM-MonthName e.g. 11-November>/<Vendor name>/<PI number with / → -> (<vendor invoice no with / → ->).<ext>` using invoice date for FY/month. Folders created on demand and cached by path (Drive `files.list` lookup by name + parent, then create). Cancel: file stays. Draft delete: `files.update(trashed=true)` (recoverable 30 days).
- **Sharing:** after create, `permissions.create(type=anyone, role=reader)`; `web_url` = `webViewLink`. (Known trade-off: forwarded links open the bill.)
- **Failure handling:** upload — Drive error → 502 "Couldn't save the bill to Google Drive, please try again" and nothing written (draft insert rolled back; if the Drive file was created before the DB failed, delete it). Relocate on confirm runs **after** the confirm commit; failure is logged and retried next time the invoice is opened (Claude's call: never block a confirm on a folder move). Retries: 2 on 429/5xx with short backoff; 30 s timeout per call.
- In-app preview keeps using `GET /{id}/file` (API downloads from Drive and streams it, with the existing permission check).
- **UI:** "Open in Google Drive" link on the review screen (when `file_url`), Drive icon button on list rows.

## Data changes (migration 0013)
- `purchase_invoices.file_id` nullable; add `corrects_id` UUID FK → purchase_invoices.id, null, indexed.
- `stored_files`: add `external_id` String(200) null, `web_url` String(500) null, `relocate_pending` Boolean not null default false.
- Downgrade: drop added columns; restoring `file_id NOT NULL` fails if manual drafts exist (acceptable, documented).

## Permissions
Existing codes only. Manual create / attach: `invoice_ai.create`. Cancel & correct: `purchases.delete` + `invoice_ai.create`. List: `purchases.view`.

## Settled after builder check (Claude's calls)
- **`drive.file` scope** covers everything here: the app creates every folder and file it touches, so `files.copy`, `files.update`, `permissions.create` and folder lookup by name+parent work across restarts and refreshed tokens (same OAuth client). Folder lookup excludes trashed items; a folder the owner deleted is **recreated** on next use. Folder ids cached in-process only (no DB table).
- **Refresh-token lifetime:** an OAuth app left in "Testing" issues tokens that expire after 7 days. Setup doc instructs the owner to set the consent screen's publishing status to **"In production"** (`drive.file` is a non-sensitive scope, so no Google verification is needed). If Drive auth fails (`invalid_grant` / 401), uploads return **503 "Google Drive is disconnected — ask an admin to run scripts/gdrive_connect.py"**, and `GET /api/health` gains `"storage": "ok" | "drive_disconnected"`.
- **Relocate retry:** `stored_files.relocate_pending` boolean (migration 0013). Set true in the confirm transaction for Drive-backed files; after commit the relocate runs; success clears it. If it failed, `GET /purchase-invoices/{id}` retries best-effort (errors logged, never fail the GET). The Drive link stays the same after a move, so `file_url` is always valid.
- **Cancel & correct order:** copy the bill first (outside the DB transaction). Copy fails → 502, nothing cancelled. DB transaction fails after the copy → delete the copy. Original has no file → new draft has `file_id = NULL`.
- **Attach/replace and draft delete:** failure to trash the old Drive file is logged and ignored.
- **Date filter:** `date_from > date_to` → 422. No extra index at this scale.
- **Search (`q`)** matches, case-insensitively: PI number; vendor invoice number column; the linked vendor's name and GSTIN (confirmed/cancelled); and for drafts the current data's `vendor_name`, `vendor_gstin`, `invoice_number` (from `corrected.data` when present, else `extracted`) via JSON fields — so unconfirmed drafts are found too.
- **`file_url`** only returned to callers who can see the invoice (same permission as the list/detail).
- **List shape change** affects only the CRM Purchases list (and upload page cache invalidation); no other callers.

## Left to the builder
Exact Drive client wiring and folder cache; component structure of the toolbar; whether date presets live in a small helper module; empty/loading states styling.

## Verification
pytest: manual draft (no file) round-trips and confirms; attach replaces file and removes old; extract without file 409; cancel-and-correct is atomic (stock reversed + new draft pinned choices + copied file; blocked cancel writes nothing); corrected_by/corrects numbers; list filters (each status, q fields, date range incl. draft fallback, paging total); GoogleDriveStorage with a fake Drive service (put shares + returns link, relocate builds the folder path, copy, delete trashes, failure → no DB row); settings validation. Vitest: icon buttons + aria labels; Enter manually flow; Attach bill; Cancel & correct dialog → navigates to new draft; banners; filter toolbar ↔ URL params, presets in IST, paging, clear filters. Manual: connect Drive with the owner's account, upload sample1, confirm, see it under `ERP/Purchase Invoices/2026-27/11-November/<Vendor>/`.
