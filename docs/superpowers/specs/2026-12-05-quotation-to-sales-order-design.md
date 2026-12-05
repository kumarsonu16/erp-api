# Quotation → Sales Order (R1d round 1) — Design

Date: 2026-12-05 · Status: draft for owner review · Repos: erp-api, erp-crm · Branch: feat/invoice-intake

## Intent and the why
The business can buy and stock goods but cannot sell yet. The owner wants order management in this order: **quotation → sales order first**, then the **GST tax invoice** (round 2). A quotation is something sent to a customer, so it must print as a branded PDF from day one. A trading business often takes an order before the stock arrives, so an order may ask for more than is available.

Success for this round: a salesperson prices a quote for a customer, downloads a PDF to send by email/WhatsApp, marks it accepted, converts it to a sales order, and the order holds the stock that is available (showing any shortfall). Nobody else can sell the units that order holds.

## Goals
1. **Company profile** (single legal entity): legal name, trade name, GSTIN, state code, address, phone, email, logo, default quotation terms. Bank details are not part of this round (owner: they belong on the proforma / tax invoice, added in that round). Needed for GST split and PDFs; reused by round 2 invoices.
2. **Product selling price**: optional default selling price on products; fills quote/order lines; editable per line.
3. **Quotations**: create, edit (draft and sent), duplicate, PDF, statuses, expiry, convert to sales order.
4. **Sales orders**: from an accepted quote or created directly; confirm reserves available stock and shows shortfall; "Reserve available" tops up later; cancel releases; statuses.
5. **GST computed on the server** for every quote/order line and totals.

## Non-goals (this round)
- Tax invoice, stock leaving the warehouse, serial picking, payments, journals (round 2 and later).
- Proforma invoice, discount approval workflow, email/WhatsApp sending from the app, shipping records, returns, credit/debit notes (R1.5 per roadmap).
- Customer website / online orders (R2/R3).
- Multiple GSTINs / branches (schema keeps a single company row).

## Anti-goals
- GST, totals or reservation computed in the frontend (frontend may preview; server is authoritative and stores results).
- Reserved stock ever exceeding on-hand stock, or a reservation changing without an order action.
- A sent/accepted quotation silently changing after it became an order.
- Internal data (cost, margin) appearing on the customer PDF.

## Constraints
- Existing patterns: FastAPI + SQLAlchemy 2 + Alembic (next migration 0019), `require`/`require_any` permissions, `{items,total}` lists, audit via `app.audit.service.record`, gapless numbering `next_number(db, doc_type, date)` with existing prefixes `quotation: QT`, `sales_order: SO` (format like `QT/26-27/00001`), dates in IST, sorted lock order.
- Single stock location: all reservations and availability use the `MAIN` warehouse (`main_warehouse()`); warehouses screen is deferred by the owner, so lines carry no warehouse.
- Stock balances already have `reserved`; `available = on_hand − reserved − damaged` (damaged is 0 today).
- RBAC modules already exist: `settings`, `quotations`, `sales`; mark them in-use so they show in the Roles matrix. **Owner rule: whoever holds a permission can do that action and see everything on the screen it opens; roles are adjusted in Roles & Permissions, not by special-case code.** Seeded grants are unchanged: today Sales Executive can create quotes and draft orders (`sales.create`) but confirming/editing orders needs `sales.edit` (Sales Manager); the owner can grant it in the Roles screen.
- GST: seller state = company state code; place of supply = customer's `place_of_supply` (fallback: registered state, then billing address state). Same state → CGST + SGST (half each); different → IGST. Rate per line = the product's HSN current rate on the document date (`rate_on`), fallback product `gst_rate`.
- Money: Decimal; line amounts to 2 dp; grand total rounded to nearest rupee with a round-off line (Indian invoice convention).
- PDF rendering: HTML (Jinja2) → PDF via WeasyPrint; Dockerfile must install pango (`libpango-1.0-0 libpangoft2-1.0-0`); local macOS has pango via Homebrew.

## Approaches considered
- **Documents:** (A, chosen) separate `quotations` and `sales_orders` tables with their own lines — each has its own number and history; a quote stays frozen after conversion; round 2's tax invoice is a third separate type, matching the spec's "proforma and tax invoices must remain separate". (B) one `sales_documents` table with a type that changes — fewer tables but a quote and its order would share or rewrite rows, muddling history.
- **PDF:** (A, chosen) HTML templates + WeasyPrint — easy to restyle, reused for invoices. (B) ReportLab drawing code — no system libraries but every layout change is code.
- **Shortfall (owner decided):** allow confirm, reserve what's available, show shortfall, top up via "Reserve available". Rejected: block confirm until fully available; no reservation at all.
- **PDF in round 1 (owner decided):** yes, with company profile.

## Design

### Company profile (`settings`)
- Single row table `company_profile` (created empty by migration). Fields: legal_name, trade_name, gstin, state_code (2-digit, derived from GSTIN when given, editable), address (line1, line2, city, pin, state), phone, email, logo (file id via existing files storage), quotation_terms (text), quotation_validity_days (default 15).
- API: `GET /api/crm/company` (any logged-in user), `PUT /api/crm/company` (`settings.edit`). GSTIN validated with the existing customer GST helpers.
- CRM: Settings → Company profile screen.
- Creating a quote is refused (422 "Set up the company profile first (legal name, GSTIN/state)") until legal_name and state_code exist.

### Product selling price
- `products.selling_price NUMERIC(14,2) NULL`, editable in New product / product detail (`products.edit`). Shown in the Inventory list.

### Quotations
- `quotations`: number (assigned on first save, gapless; drafts get a number too — Claude's call, see below), quote_date, valid_until (default date + validity days), customer_id, customer snapshot (name, GSTIN, billing/shipping address, place of supply state) taken at save, seller_state_code snapshot, status, notes, terms, totals (taxable, cgst, sgst, igst, round_off, grand_total), sales_order_id (set on conversion), created_by, timestamps.
- **GST is optional per quotation (owner):** the quote editor asks "Include GST?" (`include_gst` boolean, default on, changeable while editable).
  - On: lines and PDF show HSN, GST %, CGST/SGST or IGST, tax summary and GST-inclusive grand total.
  - Off: prices are shown exclusive of GST; tax columns and summary are hidden on screen and PDF; grand total = taxable value + round-off; the PDF prints "Prices exclusive of GST. GST extra as applicable." GST is still computed and stored internally (so conversion and margin need no recalculation), just not shown.
  - Sales orders always show GST (they lead to the tax invoice). Converting a no-GST quote keeps the same exclusive prices and adds GST on top in the order; the convert dialog states the new GST-inclusive total before confirming.
- `quotation_lines`: line_no, product_id, description (defaults to product name, editable), hsn_code snapshot, qty, unit, unit_price, discount_pct (0–100), taxable_value, gst_rate, cgst, sgst, igst, line_total.
- Statuses (stored): `draft → sent → accepted → converted`; `sent → rejected`; `draft/sent/accepted → cancelled`. **Expired is computed, never stored**: a draft/sent quote whose valid_until < today (IST) shows as Expired; it cannot be sent, accepted or converted until valid_until is moved forward by editing. Lists can filter Expired.
- Editable while draft or sent (editing a sent quote keeps it sent; audit records the change). Accepted/rejected/converted/cancelled are read-only.
- No delete for quotes or orders: numbers are assigned when a draft is first saved (gapless), so unwanted drafts are cancelled instead.
- Duplicate: new draft with today's date, same customer and lines, prices refreshed? **No** — copied as-is (Claude's call); the user edits.
- Convert: only from `accepted`; creates a sales order in draft with copied lines and the quote's prices/GST; quote becomes `converted` and links to the order. One quote → at most one order.
- PDF: `GET /api/crm/quotations/{id}/pdf` (`quotations.download`) — company header and logo, customer block with GSTIN and place of supply, lines (description, HSN, qty, unit, rate, discount, taxable, GST %), tax summary by rate (CGST/SGST or IGST), round off, grand total in figures and words (Indian numbering), validity, terms, "This is a quotation, not a tax invoice". No bank details. Filename `QT-26-27-00001.pdf`.
- API (`/api/crm/quotations`): list (status, customer, q on number/customer, date range), get, create, update (PUT whole document), status actions (`/send`, `/accept`, `/reject`, `/cancel`), `/duplicate`, `/convert`, `/pdf`. Permissions: view `quotations.view`; create/duplicate `quotations.create`; edit and status actions `quotations.edit`; convert `quotations.edit` + `sales.create`; PDF `quotations.download`.
- CRM: Sales → Quotations list (filters like purchases), editor (customer picker with search, product search picker reusing `/products?q`, live preview totals from a server `POST /quotations/preview` call so GST stays server-side), detail with actions and Download PDF. Cost (product avg cost) and margin % per line are shown in the quote/order editors and detail to anyone with `quotations.view` (quotes) or `sales.view` (orders) — owner: permissions decide who sees what, no extra rule. Never on PDFs.

### Sales orders
- `sales_orders`: number, order_date, customer_id + snapshot, seller_state_code snapshot, quotation_id (nullable), status, customer_po_number (optional), expected_dispatch_date (optional), notes, totals as quotes, created_by, timestamps.
- `sales_order_lines`: as quotation lines + `reserved_qty NUMERIC(14,3) DEFAULT 0`. Shortfall = qty − reserved_qty (derived).
- Statuses this round: `draft → confirmed → cancelled`, `draft → cancelled`. Round 2 adds invoiced/partly invoiced.
- Confirm: locks the order, then stock balances for its products in product-id order (FOR UPDATE), reserves `min(qty, available)` per line, increments `stock_balances.reserved`, writes a `stock_reservations` log row per change (order line, product, qty delta, reason confirm/top_up/release/edit, user, time). Products that are inactive are refused. Quantity on serialized products must be whole. Reservation is quantity-only; serial units are not earmarked (serial picking happens at invoice in round 2).
- Reserve available (top up): same locking; for lines with shortfall reserves more from current available. Button only when a shortfall exists.
- Edit after confirm: allowed for qty/price/discount/lines while confirmed (Claude's call: sales teams revise orders); reducing a line's qty below reserved releases the excess; removing a line releases all; increasing qty does not auto-reserve (use Reserve available). The customer and the place-of-supply snapshot cannot change after confirm. New lines added after confirm start with nothing reserved.
- Cancel: releases all reservations; reason required; order read-only.
- Stock views: Inventory list and product detail show Reserved and Available; product detail lists open orders holding its stock.
- Reservation never moves stock and never touches the stock ledger (`stock_movements`) or average cost; `stock_reservations` is the audit trail. Invariant tested: `sum(open order lines reserved_qty) per product == stock_balances.reserved`.
- Receiving stock does not auto-reserve for waiting orders (explicit Reserve available). Purchase cancel / opening stock cancel must not push available below 0: `remove_stock` raises a new `ReservedStockConflict` (distinct from `InsufficientStock`) when `on_hand − qty < reserved`, mapped to 409 "N units are reserved for sales orders — release them first" in both callers.
- API (`/api/crm/sales-orders`): list (status, customer, q, date range, "has shortfall" filter), get, create (direct), update, `/confirm`, `/reserve`, `/cancel`, `/pdf` (order confirmation PDF, same template family — Claude's call, cheap once quotation PDF exists). Permissions: view `sales.view`; create `sales.create`; edit/confirm/reserve `sales.edit`; cancel `sales.approve` (confirmed) or `sales.edit` (draft).
- CRM: Sales → Orders list with shortfall badge, editor, detail showing per-line Ordered / Reserved / Short, actions.

### GST computation (shared module `app/sales/tax.py`)
- Input: seller state, place of supply, lines (qty, unit_price, discount_pct, gst_rate). Per line: gross = qty × unit_price; taxable = round2(gross × (1 − discount_pct/100)); intra-state → cgst = sgst = round2(taxable × rate/200), igst 0; inter-state → igst = round2(taxable × rate/100). Totals summed; grand_total_raw = taxable + taxes; round_off = round_to_rupee(raw) − raw (half up); grand_total = rounded.
- Unregistered customer with no place of supply → falls back to billing state; if still unknown → 422 "Set the customer's place of supply".
- Rate is resolved from the HSN master on the document date when a line is added or its product changes; existing lines keep their stored rate on later saves, and conversion copies rates as-is. So a saved document never changes because the HSN master changed.
- Product with no HSN: falls back to the product's gst_rate and the editor/API returns a warning "No HSN on <product>" (not blocking for quotes/orders; round 2 invoices will require HSN).
- Tested with exact rupee cases including 0%, 5%, 18%, 28%, discounts and round-off ±0.50.

### Amount in words
Indian numbering (lakh/crore), "Rupees … and … Paise Only".

## Calls Claude made (owner can correct)
- Quote numbers are assigned when a draft is first saved (gapless), like purchases' approach of numbering documents early; a cancelled quote keeps its number.
- Duplicate copies prices as-is; it doesn't refresh to current selling prices.
- Confirmed orders stay editable (qty/price/lines), with reservations adjusted; the customer is locked.
- GST is optional per quote (owner); orders always include GST, added on top of a no-GST quote's prices at conversion.
- Quotes and orders are numbered on first save and never deleted; unwanted drafts are cancelled. Cancelling a confirmed order needs `sales.approve`.
- Expired is computed, not stored; an expired quote must have its validity extended before it can be sent/accepted/converted.
- GST rate frozen per line once set; re-resolved only for new/changed-product lines.
- Missing HSN: warning, not a block, for quotes/orders.
- Reservation is quantity-only (no serial earmarking).
- Order confirmation PDF included (same template family).
- No automatic reservation when stock arrives; "Reserve available" is manual and the orders list can filter "has shortfall".
- Stock removals (purchase/opening cancel) are refused if they would eat into reserved stock.

## Left to the builder
Table/column naming details, CRM component structure, PDF styling within the content above, index choices, how the preview endpoint shares code with save.

## Verification
- API: pytest on Postgres — GST cases, numbering, status transitions, convert-once, reservation invariant under confirm/top-up/edit/cancel, concurrent confirm of two orders on the last unit (one gets it), `remove_stock` refusal, permissions, PDF returns application/pdf with key text (number, totals) extractable.
- CRM: Vitest for editors, actions, permission gating, shortfall display.
- Manual check on a copy of the dev DB: company profile → quote → PDF → accept → convert → confirm with shortfall → receive stock → reserve available → cancel releases.
