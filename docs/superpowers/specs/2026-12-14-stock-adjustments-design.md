# Stock adjustments + stock in/out report (accounting round 4) — design

Date: 2026-12-14. Status: owner delegated the design ("do the remaining
rounds by yourself", 2026-12-14); every decision below is **my call** unless
marked as the owner's. Branch: `feat/accounting-rounds` (worktrees
`erp-api-rounds` / `erp-crm-rounds`).

## Why
Owner's point 4: "Inventory (in stock, out) — manage quantity". Today stock
only changes through purchases, opening stock and sales invoices; there is no
way to correct a count, write off damaged/lost goods, or record found stock,
and no report showing what came in and went out over a period.
requirement.md §5: "Never update stock quantity directly without creating a
stock movement record"; movement type `manual_adjustment` already exists.

## Goals
1. **Stock adjustment** documents (Inventory → Adjustments), modelled on
   opening stock entries: draft → confirm → cancel, number `SA/26-27/00001`
   (doc type `stock_adjustment`), date (≤ today, current or previous FY),
   reason, notes, lines.
   - Reasons: `count_correction` ("Count correction"), `damaged`
     ("Damaged / written off"), `lost` ("Lost / stolen"), `found` ("Found"),
     `other` ("Other").
   - Line: product, direction `in` | `out`, qty (> 0; whole number for
     serial-tracked products), optional note. For `in`, unit cost defaults to
     the product's current average cost (editable; required if the product
     has no cost yet).
   - Confirm: each `out` line takes stock out at the current average cost via
     `remove_stock(movement_type="manual_adjustment")`; each `in` line adds at
     its unit cost via `receive_stock(movement_type="manual_adjustment")`
     (weighted average updates as for purchases). Stock movements carry
     `stock_adjustment_id`.
   - `out` can't take reserved stock (same rule as purchase cancel: refuse
     with the product name and how much is free).
   - Serial-tracked products: `out` lines pick serials currently `in_stock`
     (required at confirm, count = qty). They get status `defective` when the
     reason is `damaged`, otherwise a new status `written_off`; each serial
     records the adjustment line it left on. `in` lines get serials entered
     after confirm, like opening stock (pending count shown). Cancel puts
     `out` serials back to `in_stock` and removes `in` serials (refused if
     any was sold).
   - Cancel (reason required): reverses every movement (in → out at the same
     cost, out → back in at the cost it left at); refused if an `in` line's
     stock is no longer there (would go negative) or its serials were sold.
2. **Journal** (`source_type='stock_adjustment'`, dated the adjustment date):
   out: Dr 5200 Inventory Adjustments / Cr 1200 Inventory (value = qty × cost
   taken); in: Dr 1200 / Cr 5200. Net per document, one entry; cancel
   reverses (dated IST today). Zero-value documents post nothing (round-1
   rule). Backfill learns the source type.
3. **Stock in/out report** (Inventory → Stock in/out): period (This month
   default, This FY, Last month, Custom), search, category filter; one row per
   product with any movement or stock: Opening qty · In · Out · Closing qty ·
   Closing value (at current average cost). In/Out split into columns by
   kind: Purchases, Opening stock, Sales, Adjustments (and later Returns) —
   on screen as In and Out with a breakdown tooltip/expand; totals row.
   Clicking a row opens the product page's movement history filtered to the
   period. API `GET /stock-report?from&to&q&category_id&limit&offset` with
   totals. CSV export of the same rows (my call: cheap and useful for counts).
4. **Product movement history** (product page) gains the adjustment link and
   a date filter.

## Non-goals
Warehouses/transfers (owner deferred), damaged-stock bucket separate from
on-hand (adjustment `damaged` writes it off instead — simpler; the
`stock_balances.damaged` column stays unused), stock count sheets / barcode
counting, low-stock alerts, valuation methods other than weighted average,
PC assembly.

## Anti-goals
Stock changing without a movement; stock value in the books (1200) drifting
from the stock valuation; negative stock; taking reserved stock.

## Approaches
- **Adjustment documents (chosen)** — auditable, numbered, cancellable,
  journal per document; mirrors opening stock, which users already know.
- Inline "+/−" on the product page — faster for one item but no document to
  review or cancel, and many small journals. Rejected.

## Permissions
New module `stock_adjustments` (view, create, edit, delete) — Admin all;
Inventory Manager and Purchase Manager view/create/edit; Accountant view.
Confirm needs `create`, cancel needs `delete`. Report needs `inventory.view`.

## Migration
Branches from 0025 (the shared dev DB has another session's uncommitted
0026; a merge revision joins the heads later): tables
`stock_adjustments`, `stock_adjustment_lines`, `stock_movements.
stock_adjustment_id`, `serial_units.stock_adjustment_line_id` (source for
`in` serials; widen the one-source CHECK) and `serial_units.
removed_by_adjustment_line_id` (for `out` serials), serial status
`written_off`, doc
type `stock_adjustment` → `SA`, permissions + grants for existing system
roles.

## Left to the builder
Exact screens (mirror Opening stock list/editor/detail), CSV column names,
report pagination size.
