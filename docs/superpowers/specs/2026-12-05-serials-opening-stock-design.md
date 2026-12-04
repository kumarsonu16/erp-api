# Design: Serialized products and opening stock

Built on `feat/invoice-intake` (erp-api + erp-crm). Source: `requirement.md` §4 (Serialized Inventory: serial, IMEI, warranty, purchase reference, stock location; Warranty Period; Stock Tracking Type) and §5 (every stock change is a ledger movement). Roadmap R1b: "serialized products (one serial per unit), opening stock/balances". Decisions the owner did not make are marked **(Claude's call)**.

## Intent
The owner sells IT hardware (laptops, GPUs, SSDs and so on) and needs serial numbers for two things:
1. **Vendor warranty claims:** for any serial, find which vendor sold it, which bill and date, and when the vendor warranty ends.
2. **Which unit went to which customer:** this arrives with sales (R1d). This round lays the groundwork: unit status, plus an empty customer/sale link.

Opening stock loads what is already on the shelves, including serials for serialized items, so the system matches reality before sales start.

## Owner's decisions
- **Serials can be added after Confirm (option A).** Confirming a purchase invoice never waits for serials. Missing ones show as "serials pending" on the product and the invoice, and are entered or scanned later, for example when unpacking. Sales (R1d) will require picking a serial, so no unit leaves without one.
- **Serial storage: a unit table with pending worked out.** One row per real serial; "pending" is computed. Rejected: blank placeholder rows created at confirm (half-empty rows, cleanup on cancel), and a list of serials stored on the invoice line (no status, no lookup, no customer link).
- **Opening stock: a document with several lines** (`OS-…` numbering), draft → confirm, posting stock movements of a new `opening_stock` type. Rejected: a per-product "add opening stock" button (too slow for loading a whole shelf).
- **Warehouses stay single (`MAIN`).** "Stock location" from §4 is the warehouse of the receiving movement, which is always `MAIN` for now.

## Goals
- Products have a tracking type (`quantity` | `serialized`) and `warranty_months`, both editable on the product page.
- Serial units: serial, IMEI (optional), status, source (purchase invoice line or opening stock line), vendor, purchase date, vendor warranty expiry, notes; empty `customer_id` / sale link for R1d.
- Serial entry against a source line: type, or scan one per line, many at once.
- Pending counts per product and per source line. A serial lookup screen.
- A **New product** form (needed for shelf items that never came in on a bill).
- Opening stock documents: draft, edit, delete draft, confirm (posts stock), cancel (reverses stock).

## Non-goals
Picking serials on sales or dispatch (R1d); customer warranty; returns/RMA flows; multi-warehouse stock location; CSV import of opening stock (R1.5); barcode generation/printing; GRN (R1c).

## Anti-goals
- Blocking invoice confirm on missing serials.
- Changing stock outside a ledger movement (§5). Opening stock is a movement; serial entry never changes quantities.
- Losing the link from a serial back to the bill it came on.

## Data (erp-api, migration 0017, down_revision 0016)

### Products (alter)
- `tracking_type` already exists (`quantity` default). Add a CHECK `tracking_type IN ('quantity','serialized')` if one is missing.
- Add `warranty_months` Integer nullable (0–120).
- Switching `quantity` → `serialized` is always allowed. The product's current in-stock quantity then shows as pending.
- Switching `serialized` → `quantity` is allowed only when the product has no serial units. Otherwise 409 "Remove this product's serial numbers first".

### `serial_units`
- `id`, `product_id` FK not null (indexed).
- `serial` String(100) not null, stored normalised: trimmed, inner whitespace removed, upper-cased **(Claude's call)**.
- `imei` String(15) nullable, exactly 15 digits when given.
- `status` `in_stock|sold|returned|defective`, default `in_stock`. Only `in_stock` ↔ `defective` can be set by hand now; `sold`/`returned` are for R1d.
- Source, exactly one of: `purchase_invoice_line_id` FK (`ON DELETE RESTRICT`) or `opening_stock_line_id` FK. CHECK that exactly one is non-null.
- `vendor_id` FK nullable (copied from the invoice; for opening stock, an optional vendor chosen on the line).
- `purchase_date` Date nullable (`purchase_invoices.invoice_date` / opening stock `entry_date`).
- `vendor_warranty_until` Date nullable. Default = `purchase_date` + product `warranty_months`, set when the unit is created and editable per unit. Changing `warranty_months` later does not rewrite existing units **(Claude's call)**.
- `customer_id` FK customers nullable, plus `sold_at` nullable. Unused this round (R1d).
- `notes` Text nullable; timestamps; `created_by`.
- Unique `(product_id, serial)`. Unique `(product_id, imei)` where imei is not null.

### Pending counts (computed, not stored)
- **Per source line:** `line.qty − count(units on that line)`. Never negative: adding more serials than the line quantity → 422 "Line 2 has 20 units; 20 serials already entered".
- **Per product:** `on_hand − count(units of the product with status in ('in_stock','defective'))`, floored at 0. For a quantity-tracked product, pending is always 0 and not shown.
- A line "with room" belongs to a **confirmed** purchase invoice or a **confirmed** opening stock entry (not draft, not cancelled), and has `entered < qty`. A serialized product's line with a fractional qty takes no serials: 422 "Line quantity 2.5 is not a whole number; correct the invoice first". It shows as "quantity not whole" in the CRM **(Claude's call)**.
- Serials can be entered against any source line of the product that still has room. This includes lines confirmed before the product was switched to serialized.

### Opening stock
- `opening_stock_entries`: `id`, `number` String(30) unique nullable (allocated at confirm via `next_number(db, "opening_stock", entry_date)`; add `"opening_stock": "OS"` to `DOC_PREFIXES`), `status` `draft|confirmed|cancelled`, `entry_date` Date not null, `notes`, `created_by`, `confirmed_by/at`, `cancelled_by/at`, `cancel_reason`, timestamps.
- `opening_stock_lines`: `id`, `entry_id` FK `ON DELETE CASCADE`, `line_no`, `product_id` FK not null, `qty` Numeric(14,3) > 0, `unit_cost` Numeric(14,4) ≥ 0, `vendor_id` FK nullable (for warranty claims), `notes`. Unique `(entry_id, line_no)`.
- `stock_movements`: add `opening_stock` to the type CHECK, and add `opening_stock_entry_id` FK nullable.
- A serialized product's line qty must be a whole number (422). The same applies to purchase invoice lines of serialized products at serial-entry time only. Confirm is never blocked.

## Behaviour

### Purchase invoices
- **Confirm:** unchanged. No serial work happens at confirm.
- **Cancel:** blocked (409 via the existing `CancelBlocked` path) if any unit on the invoice's lines has a status other than `in_stock`/`defective`. "Cannot cancel: serial ABC123 has been sold" (future-proof). Otherwise the units on those lines are deleted in the same transaction, audited as `serial_unit.deleted` with reason "invoice cancelled".
- **Cancel & correct:** same rule. Serials are not carried to the correction draft. They are re-entered after the corrected invoice is confirmed **(Claude's call)**. The UI warns "N serials will be removed".

### Serial entry
- `POST /api/crm/serials/batch` `{source: {purchase_invoice_line_id | opening_stock_line_id}, units: [{serial, imei?, vendor_id?, vendor_warranty_until?, notes?}]}` (`vendor_id` overrides the vendor copied from the source; useful for opening stock lines with no vendor) creates all or nothing.
- Checks:
  - The source is confirmed.
  - The product is serialized.
  - Room on the line.
  - Duplicates within the batch and against existing units → 409 listing the clashing serials ("Already on file: ABC123 (SSD 1TB), XYZ9").
- Audit `serial_unit.created` with count + source.
- `PATCH /api/crm/serials/{id}` `{serial?, imei?, status? (in_stock|defective), vendor_warranty_until?, notes?}`.
- `DELETE /api/crm/serials/{id}`: only when `status in ('in_stock','defective')` and `customer_id` is null. This is a hard delete; the unit returns to pending.

### Opening stock
- **Draft CRUD:** `entry_date` defaults to today; lines can be added, edited and removed while in draft.
- **Confirm (one transaction):**
  - Lock the entry; validate lines (product active, qty > 0, whole number for serialized, cost ≥ 0).
  - Allocate the number.
  - For each line in sorted product-id order, `receive_stock(...)` with movement type `opening_stock`, linked to the entry. `receive_stock` gains a `movement_type` parameter (default `purchase_receipt`).
  - Audit.
- Draft GET/PUT responses carry `warnings: [{code, line_no, message}]`, computed by the API. The first warning, `existing_stock`: a product that already has stock movements → warning on the draft "SSD 1TB already has stock (5); this adds 10 more", not a block **(Claude's call)**.
- **Cancel:** reverse each line with `remove_stock` (same `InsufficientStock` → 409 as purchase cancel). The reversal is a negative movement of the same `opening_stock` type, linked to the entry, so no extra type is needed **(Claude's call)**. `remove_stock` gains `movement_type` and `opening_stock_entry_id` parameters, mirroring `receive_stock`. Blocked if any unit on its lines is not in stock or defective. Otherwise its units are deleted. Status → `cancelled`, number kept.
- **Delete:** drafts only.

### New product
- `POST /api/crm/products` (`products.create`): `{name, part_code?, unit, gst_rate, hsn_code_id?, brand_id?, category_id?, subcategory_id?, tracking_type, warranty_months?}`.
- Same validation as PATCH (`_check_links`, part-code uniqueness 409).
- Audit `product.created`. 201 with `ProductDetail`.

## API (erp-api) — permissions **(Claude's call)**
- Serial entry, edit and delete: `inventory.edit`. Serial lookup/list: `inventory.view`.
- Opening stock: view `inventory.view`; create/edit/delete draft `inventory.create`; confirm `inventory.approve`; cancel `inventory.delete`. Admin has everything; the Purchase Manager seed role should get `inventory.create`/`inventory.edit` if it doesn't already (check `app/rbac/seed.py`).
- Products: `ProductDetail` gains `tracking_type`, `warranty_months`, `serials_pending: int`, `serial_count: int`. `ProductUpdate` gains `tracking_type`, `warranty_months`. `StockRow` gains `tracking_type`, `serials_pending`.
- `GET /api/crm/serials?q=&product_id=&status=&source_type=&limit&offset` → `{items,total}`. Each item: serial, imei, product {id,name}, status, vendor name, purchase date, vendor_warranty_until, `warranty_active` (until ≥ today), source {type, id, number, line_no}. `q` matches serial or IMEI by prefix (case-insensitive).
- `GET /api/crm/serials/{id}`.
- Purchase invoice detail (`DraftOut` for confirmed invoices): each line gains `serialized: bool`, `serials_entered: int`, `serials_pending: int`.
- `GET /api/crm/serials/source-lines?product_id=` → the product's source lines with room: `[{type, line_id, number, date, vendor, qty, entered}]`. Used by the product page's "Add serials".
- Opening stock: `/api/crm/opening-stock` list `{items,total}` (status filter, `q` on number), get, POST, PUT draft (`{entry_date, notes, lines:[…]}`), DELETE draft, `POST /{id}/confirm`, `POST /{id}/cancel` `{reason?}`. Detail lines include `serials_entered`/`serials_pending` once confirmed.

## CRM (erp-crm)
- **Inventory list:** a "New product" button (`products.create`); an "Opening stock" link (`inventory.view`) to `/inventory/opening-stock`; a "Serial lookup" link to `/inventory/serials`; a "Serials pending" badge per row when > 0.
- **New product** (`/inventory/new`): the same fields and pickers as the product detail edit form, plus Tracking ("Quantity" / "Serial numbers") and "Warranty (months)". After save, go to the product detail.
- **Product detail:**
  - Tracking switch and "Warranty (months)".
  - A **Serial numbers** section listing units (Serial, IMEI, Status, Vendor, Purchased, Warranty until with an expired/active marker, Source link), with edit/delete per unit.
  - "Add serials" opens a dialog: pick the source line with room (from `source-lines`), then a textarea where one serial is typed or scanned per line. IMEI goes after a comma or tab ("SERIAL, IMEI"). The textarea Enter key adds a new line; a scanner's Enter just ends the line. It shows "12 of 20 entered" live, and "N serials pending" at the top.
- **Purchase invoice detail (confirmed):** per serialized line, "x of y serials" with an "Add serials" button opening the same dialog, with the source fixed. The cancel and cancel-&-correct dialogs show "N serials will be removed" when N > 0.
- **Opening stock:**
  - The list shows Number, Date, Status, Lines, Value.
  - The editor works like manual invoice entry. Lines have a product picker with "+ New product" (opens the New product form in a dialog), Qty, Unit cost, Vendor (optional picker) and Notes.
  - Buttons: Save draft, Confirm (`inventory.approve`) via ConfirmDialog, Delete draft.
  - A confirmed entry shows each serialized line with "x of y serials" + "Add serials", plus Cancel (`inventory.delete`).
- **Serial lookup** (`/inventory/serials`): a search box (focused, scanner-friendly; Enter searches) plus status filter, URL-backed. Results table as in the API list. A row opens a detail panel with the full trail: bill number and date link, vendor, warranty until, status, plus "Customer: —" (for R1d).
- Reuse `ConfirmDialog`, `formatApiError`, `formatDate`, `recordDetail.ts`, URL search validation, masters picker queries.

## Stock leaving outside sales (Claude's call)
Today only purchase-invoice cancel and opening-stock cancel reduce stock, and both delete the units on their own lines. So units can't be orphaned this round. Any future stock-reducing flow (manual adjustment, purchase return, sales dispatch) must pick or update serial units. This is recorded as a follow-up for R1c/R1d.

## Left to the builder
Exact layouts, the textarea parsing helper, the audit payload shape, query shapes, component split.

## Verification
- **pytest:**
  - serial normalisation and IMEI validation;
  - batch create: room on the line, duplicates in the batch / on file → 409 listing serials, source not confirmed, product not serialized;
  - pending per line and per product, including a product switched after stock existed;
  - serialized → quantity blocked with units;
  - unit edit/delete rules; `vendor_warranty_until` default;
  - purchase cancel deletes units, and is blocked for a sold unit (set via SQL);
  - opening stock draft CRUD, confirm posts `opening_stock` movements with weighted average and number `OS…`, whole-number rule, the existing-stock warning, cancel reverses and handles insufficient stock, delete draft only;
  - new product POST;
  - serial lookup q/status filters;
  - permissions; migration up/down/up.
- **Vitest:**
  - new product form;
  - tracking switch + warranty;
  - serials section and the add-serials dialog (parsing, live count, 409 shows clashing serials);
  - invoice detail serial counts + cancel warning;
  - opening stock editor (lines, + New product, confirm, cancel);
  - serial lookup search/URL;
  - pending badge on the inventory list.
