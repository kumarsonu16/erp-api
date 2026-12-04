# Design: Brands, Categories/Subcategories, HSN/SAC masters

Built on `feat/invoice-intake` (erp-api + erp-crm). Source: `requirement.md` §3.3–3.5 and §4 (product fields Brand, Category, Subcategory, HSN/SAC). Owner's direction: link the masters to Products, and link purchase invoice HSN lines to the HSN master. Decisions the owner did not make are marked **(Claude's call)**.

## Intent
Replace free-text product attributes with managed masters, so every product carries a real brand, category/subcategory and HSN/SAC code. Future sales invoices, GST reports and the website catalogue can then rely on them. Nothing is hardcoded in the CRM (§3.3).

## Owner's decisions
- **Unknown HSN on a purchase invoice line → auto-create (option A).** At confirm, an HSN code not yet in the master is created with the line's GST rate and flagged **needs review**. The review screen warns before confirm. Existing free-text HSN values on products and lines are backfilled into the master the same way.
- **Storage approach: code table + rate history** (Claude's pick, owner handed over the how). Products and lines link to the *code*, and the rate is looked up by date. Rejected: a flat row-per-period table, because products would point at expired rows after a rate change; and a generic lookup table, because HSN needs its own fields and categories need hierarchy.

## Goals
- CRUD for Brands, Categories (two levels), and HSN/SAC codes with dated GST rates, all through the CRM.
- Product → brand, category, subcategory, HSN code (all optional).
- Purchase invoice line → HSN code (nullable FK) at confirm, plus the printed text kept as a snapshot.
- Review-time warnings: HSN not in master (will be created), GST % differs from the master rate in effect on the invoice date.

## Non-goals
A product create screen; setting brand/category on the invoice review screen; inventory list filters by brand/category; HSN seed data from the government schedule; sales-side use of HSN rates; image or SEO fields. (These are follow-ups.)

## Anti-goals
- Blocking invoice confirm because the master is incomplete (owner chose auto-create).
- Hardcoded category or brand lists in the CRM.
- Losing what the vendor's bill actually printed: the line keeps its `hsn` text.

## Data (erp-api, migration 0015)

### `brands`
`id`, `name` String(100) not null, `status` `active|inactive`, timestamps. Unique index on `lower(name)`.

### `categories`
`id`, `name` String(100) not null, `parent_id` FK categories nullable (`ON DELETE RESTRICT`), `status`, timestamps. Unique index on `(coalesce(parent_id, '00000000-0000-0000-0000-000000000000'), lower(name))`. Top-level rows have `parent_id` NULL, and subcategories point at a top-level row. The service enforces two levels only: a subcategory's parent must have `parent_id` NULL, and a category with children cannot become a child **(Claude's call: one table, not two)**.

### `hsn_codes`
`id`, `code` String(8) unique not null, `kind` `hsn|sac`, `description` String(500) nullable, `status` `active|inactive`, `needs_review` bool default false, `source` `manual|invoice|backfill` **(Claude's call)**, timestamps.
- Code format **(Claude's call)**: after stripping spaces, dots and dashes, digits only, length 4, 6 or 8. `kind` is inferred as `sac` when the code starts with `99` (SAC codes are 99xxxx), else `hsn`. It can be edited.

### `hsn_rates`
`id`, `hsn_code_id` FK hsn_codes `ON DELETE CASCADE`, `gst_rate` Numeric(5,2) (0–100), `effective_from` Date not null, `effective_to` Date nullable (open-ended), `created_at`. CHECK `effective_to IS NULL OR effective_to >= effective_from`.
- No overlapping periods per code. Enforced in the service under `SELECT … FOR UPDATE` on the parent `hsn_codes` row **(Claude's call; no btree_gist exclusion constraint)**.
- Adding a rate whose `effective_from` falls after the open rate's start closes the open rate at `effective_from − 1 day`. Any other overlap → 422 "Overlaps the 18% rate from 2024-04-01".
- `rate_on(code, date)` returns the row covering the date, or none.
- The §3.4 "Effective From / Effective To" fields are shown per rate row. §3.4 "Status" maps to `hsn_codes.status`.

### Products (alter)
Add `brand_id`, `category_id`, `subcategory_id`, `hsn_code_id` (all nullable FKs, indexed). Drop `products.hsn` after the backfill. The service keeps the pair consistent: `subcategory_id` must be a child of `category_id`, and setting a subcategory without a category fills the category from the parent. Keep `products.gst_rate` as is **(Claude's call)**. When the HSN changes in the CRM, the form pre-fills the HSN's rate in effect today, and the user can still edit it.

### Purchase invoice lines (alter)
Add `hsn_code_id` nullable FK (indexed). Keep `hsn` text as the printed snapshot (stored normalised).

### Backfill (in migration 0015)
1. Collect the distinct normalised valid codes from `products.hsn` and `purchase_invoice_lines.hsn`. Invalid strings are skipped; they stay on lines as text and go unlinked on products (reported in the migration log).
2. Create `hsn_codes` with `needs_review=true` and `source='backfill'`.
3. Rate: collect line rates (only lines with a known GST %, see "GST % known vs unknown") and product `gst_rate` values **greater than 0** (a stored product 0 is ambiguous, because confirm writes 0 when a line had no GST %). If they agree on exactly one value, insert one rate row with `effective_from = 2017-07-01` (GST start) and an open `effective_to`. Otherwise insert no rate; the review flag covers it **(Claude's call)**.
4. Set `products.hsn_code_id` and `purchase_invoice_lines.hsn_code_id`, then drop `products.hsn`.
5. Downgrade re-adds `products.hsn` filled from the linked code, then drops the new tables and columns.

### Seed (data migration, Claude's call)
Insert the §3.3 example categories and subcategories and the §3.5 example brands. This is DB data, not CRM code, and stays fully editable. It's idempotent: the seed skips names that already exist.

## Invoice intake changes
- **GST % known vs unknown (Claude's call):** a line's GST % is *known* when any of `igst_pct`, `cgst_pct` or `sgst_pct` is non-null. The rate is IGST % if set, else CGST % + SGST %, and an explicit 0 counts as a real nil rate. When all three are null the rate is *unknown*: no mismatch warning and no rate row created.
- **Normalisation:** a line's `hsn` is normalised (strip spaces, dots and dashes) when the draft is saved and read.
- **Malformed HSN is a warning, not an error (Claude's call; keeps with the owner's "don't block intake" choice and the anti-goal):** `invalid_hsn`, "Line 2: HSN/SAC '84713' is not 4, 6 or 8 digits; it will be kept as text and not linked to the master". The line keeps its text and `hsn_code_id` stays null. Missing HSN stays a warning.
- **Warnings (DB-aware, computed alongside `_confirm_issues`):**
  - `hsn_not_in_master`: "Line 2: HSN 84713010 is not in the HSN master; it will be added for review on confirm".
  - `hsn_rate_mismatch` (only when the line's GST % is known and the master has a rate covering the invoice date): "Line 2: GST 12% differs from the HSN master rate 18% on 2026-11-20".
  - `hsn_inactive`: "Line 2: HSN 8471 is inactive in the master".
- **Confirm:** for each line with a valid HSN, find or create the code with `source='invoice'` and `needs_review=true`. When a new code is created and the line has a GST %, add a rate row with `effective_from` = invoice date, open-ended. **Confirm never changes an existing code (Claude's call):** no new rate, no `needs_review` re-flag and no status change, even on a rate mismatch or a missing rate for that date. Those surface only as review warnings before confirm. Set `line.hsn_code_id`. A newly created product gets `hsn_code_id` from its line. An existing product with no HSN gets the line's HSN filled in. An existing product with a different HSN is left alone. Confirm never changes an existing product's `gst_rate`, even when it fills in the HSN **(Claude's call)**. A newly created product gets `gst_rate` from the line exactly as today. Audit `hsn_code.created` (with `source`).
- Concurrency: create the code with `INSERT … ON CONFLICT (code) DO NOTHING`, then select it.
- **Cancel** leaves auto-created codes in place. They're master data.

## API (erp-api)
Each module follows the customers/vendors router pattern: list `{items,total}`, get, POST 201, PATCH (`extra="forbid"`), and DELETE → `{"result":"deleted"|"deactivated"}` (hard delete when unused, else deactivate, same as products). Duplicate names/codes → 409 with a message. Length/format errors → 422 with field-named messages. All changes are audited.

- `/api/crm/brands`: `q`, `status=active|inactive|all`. Perms `brands.*`. "Unused" = no product references it.
- `/api/crm/categories`: `GET` returns the tree `[{id,name,status,product_count,children:[…]}]` with `status` filter; POST `{name, parent_id?}`; PATCH `{name?, parent_id?, status?}`. Delete: a category with subcategories → 409 "Delete or move its subcategories first". Unused = no product references it. Perms `categories.*`.
- `/api/crm/hsn`: `q` (code prefix or description), `kind`, `status`, `needs_review=true|false`, paging. Detail includes `rates[]` and `current_rate`. POST `{code, kind?, description?, gst_rate?, effective_from?}` (optional first rate). PATCH `{description?, kind?, status?, needs_review?}`; the code itself is immutable **(Claude's call)**. `POST /api/crm/hsn/{id}/rates`, `PATCH /api/crm/hsn/{id}/rates/{rate_id}`, `DELETE /api/crm/hsn/{id}/rates/{rate_id}`. Unused = no product and no invoice line references it. Perms `hsn.*`; rate changes need `hsn.edit`.
- Picker access **(Claude's call)**: the list endpoints also accept `products.edit`, so someone editing a product can fill its pickers without `brands.view` etc. (`require_any`).
- Products: `ProductDetail` gains `brand {id,name}|null`, `category`, `subcategory`, `hsn {id,code,current_rate}|null`, and drops `hsn` text. `ProductUpdate` gains `brand_id`, `category_id`, `subcategory_id`, `hsn_code_id` (nullable, validated to exist and be active unless unchanged) and drops `hsn`. The stock list (`StockRow`) gains `brand_name`, `category_name`.
- Purchase draft line suggestion / confirmed line view exposes `hsn_code_id`.
- `IN_USE_MODULES` gains `brands`, `categories`, `hsn`. Admin keeps all permissions through the existing seed.

## CRM (erp-crm)
- Nav: a "Masters" group with Brands (`brands.view`), Categories (`categories.view`) and HSN / SAC (`hsn.view`). The routes are `/masters/brands`, `/masters/categories`, `/masters/hsn` and `/masters/hsn/$id`.
- **Brands:** search, status filter, a table (Name, Status, Products) with inline "Add brand", inline rename, and Deactivate/Delete through ConfirmDialog.
- **Categories:** a tree list. Each category row expands to show its subcategories, with "Add subcategory" under each and "Add category" at the top. Rename, Move (pick a parent) and Delete/Deactivate are available per row.
- **HSN / SAC:** list (Code, Kind, Description, Current GST %, Status, a "Needs review" badge) with search, kind/status filters, a "Needs review" toggle and URL-backed paging. The detail page edits description, kind and status, has a "Mark reviewed" button, and shows a rate history table (Rate, From, To) with Add rate / edit / delete.
- **Product detail (Inventory):** the HSN text input becomes a searchable HSN picker. Brand, Category and Subcategory selects are added (subcategory options filter by category). Choosing an HSN pre-fills GST % from its current rate. The Inventory list gains Brand and Category columns.
- **Invoice review:** the new warnings render through the existing warning UI. A line's HSN cell shows a small "new" tag when the code isn't in the master.
- Reuse: `ConfirmDialog`, `recordDetail.ts`, `formatApiError`, the URL search validation pattern from purchases.

## Left to the builder
Exact component layout, picker implementation (combobox vs select with search), audit payload shapes, query shapes.

## Verification
- **pytest:** code normalisation/kind inference; brand/category/HSN CRUD, duplicate 409s and delete-vs-deactivate; two-level category rule and subcategory-category consistency on products; rate overlap rules and auto-closing the open rate; `rate_on`; picker access via `products.edit`; invoice warnings (not in master, rate mismatch only when GST % known, inactive, invalid → warning + unlinked); confirm auto-creates the code + rate with the review flag and links line and product; existing product HSN rules (gst_rate untouched; existing code never modified by confirm); migration backfill (agreeing rate vs conflicting rates, invalid strings) and up/down/up.
- **Vitest:** brands inline add/rename/delete; category tree add/move; HSN list filters + needs-review; rate add/edit; product pickers (subcategory filtered, GST pre-fill); review "new" tag.
