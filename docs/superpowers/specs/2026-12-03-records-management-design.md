# Design: Purchase cancel/delete, Vendor & Inventory management

Follow-up to `2026-12-03-invoice-intake-design.md`, same branches (`feat/invoice-intake` in erp-api and erp-crm).

## Intent & the why
After using the intake flow, the owner wants the records it creates to be manageable from the CRM: leave the review screen without saving, remove or undo purchase invoices, and view/edit/delete vendors and products. "Stock" is renamed "Inventory".

## Goals (owner's list)
1. **Cancel** button on the purchase review/edit screen.
2. **Delete** on the Purchases list with a confirmation dialog.
3. Rows on the Purchases list visibly openable (pointer cursor + a View button).
4. **Vendors:** view, edit, delete.
5. **Stock → Inventory** (nav label, page title, route `/inventory`), with view, edit, delete per product.

## Decision (owner picked Option A)
- **Drafts** can be **deleted**.
- **Confirmed invoices** cannot be deleted; they get **Cancel invoice**, which reverses their stock and marks them *Cancelled* (kept in the list with their file).
- **Vendors / products:** delete when never used; otherwise mark *Inactive*.

## Anti-goals
- Stock changing without a stock-movement row; editing or deleting existing movements.
- Stock going negative.
- Losing the record of a confirmed purchase.
- Typing over an on-hand quantity.

## Behaviour

### Purchase invoices
- **Review screen Cancel** — navigates back to `/purchases` without saving; if the form is dirty, a confirm dialog "Discard unsaved changes?" first. Present in draft and confirmed (read-only) views (labelled "Back" when read-only — Claude's call).
- **Delete draft** — `DELETE /api/crm/purchase-invoices/{id}` (perm `purchases.delete`): only `status='draft'` (409 otherwise). Deletes the draft row and its stored file (row + blob). Audited `purchase_invoice.deleted`.
- **Cancel confirmed** — `POST /api/crm/purchase-invoices/{id}/cancel` (perm `purchases.delete`), optional `reason` text. One transaction: lock the invoice; if already cancelled return it (idempotent); for each line write a `purchase_return` stock movement with `qty = -line.qty`, `unit_cost = the original receipt's unit_cost`, linked to invoice + vendor; update balance: `on_hand -= qty`, `avg_cost = (on_hand·avg − qty·cost)/(on_hand − qty)` quantised 0.0001, and `0` when the new on_hand is 0. If any line would take on_hand below 0 → 409 "Cannot cancel: stock for <product> is lower than this invoice added", nothing written. Sets `status='cancelled'`, `cancelled_by`, `cancelled_at`, `cancel_reason`. The internal number is kept (gapless numbering untouched). Audited `purchase_invoice.cancelled`.
- A cancelled invoice no longer counts for duplicate detection (the same bill can be re-entered); the partial unique index changes to `WHERE status='confirmed'` — already so.
- **List** — status badge Draft / Confirmed / Cancelled; per row: **View** (always) and **Delete…** (drafts) or **Cancel…** (confirmed), both behind confirmation dialogs (Cancel dialog has an optional reason field); rows keep `cursor-pointer`. Buttons shown only with `purchases.delete`.
- Review screen for a cancelled invoice: read-only, banner "Cancelled on <date> by <name>: <reason>".

### Vendors
- `GET /api/crm/vendors/{id}` (`vendors.view`) — vendor + counts (confirmed invoices) + last 10 purchase invoices.
- `PATCH /api/crm/vendors/{id}` (`vendors.edit`) — editable: name, gstin, pan, state, state_code, address, city, pin, phone, email, notes, status (`active`/`inactive`). Same GSTIN/PAN validation and normalisation as intake; GSTIN unique (409 on clash). Audited with before/after.
- `DELETE /api/crm/vendors/{id}` (`vendors.delete`) — hard delete when the vendor has no purchase invoices (any status) and no stock movements; otherwise set `status='inactive'`. Response says which happened (`{"result": "deleted"|"deactivated"}`). Audited.
- Inactive vendors still match by GSTIN/PAN during intake (no duplicates); DraftOut vendor suggestion gains `inactive: bool` and the review screen shows an "Inactive vendor" badge. Confirming against an inactive vendor is allowed (Claude's call — the bill is real).
- CRM: Vendors list rows open `/vendors/$id` (detail with Edit form and Delete… dialog that states delete vs deactivate before confirming — uses a `GET` usage count from the detail response).

### Inventory (products)
- Route `/inventory` replaces `/stock` (old path redirects). Nav label "Inventory". Query key stays shared with the review picker.
- `GET /api/crm/products/{id}` (`products.view` or `inventory.view`) — product + balance (on_hand, avg_cost) + last 20 stock movements (date, type, qty, unit cost, vendor, invoice number).
- `PATCH /api/crm/products/{id}` (`products.edit`) — editable: name, part_code (unique, normalised; 409 on clash), hsn, unit, gst_rate (0–100), status. **Not** on_hand / avg_cost. Audited.
- `DELETE /api/crm/products/{id}` (`products.delete`) — hard delete when no stock movements and no invoice lines; otherwise `status='inactive'`. Same response shape as vendors. Audited.
- Inactive products still match by part code at intake; LineSuggestion gains `inactive: bool` with an "Inactive product" badge.
- The Inventory list shows inactive products too, with a status badge and a filter "Show inactive" (default off) — Claude's call.

## Data changes
- `purchase_invoices`: `status` allows `cancelled`; add `cancelled_by` (FK users, null), `cancelled_at` (null), `cancel_reason` (Text, null). Migration 0012 with downgrade.
- No change to `stock_movements` (type `purchase_return` already allowed; qty may be negative — CHECK is `qty <> 0`).

## Permissions
All codes exist: `purchases.delete`, `vendors.view/edit/delete`, `products.view/edit/delete`, `inventory.view`. Default roles unchanged.

## Left to the builder
Detail page layout; form library reuse (react-hook-form + zod as in review); exact dialog copy beyond what's stated; whether the vendor/product detail lives on its own route or a side panel (route preferred for links).

## Verification
pytest: cancel reverses stock and avg cost (incl. back to 0), cancel idempotent, cancel blocked when stock too low (nothing written), cancelled invoice re-enterable, draft delete removes row + blob, confirmed delete 409; vendor/product PATCH validation + uniqueness 409; delete vs deactivate by usage; permissions 403s. Vitest: review Cancel (dirty prompt), list View/Delete/Cancel dialogs and permission gating, vendor/product detail edit + delete dialog wording, `/stock` → `/inventory` redirect, Inactive badges.
