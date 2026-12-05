# GST tax invoice from a sales order — design

Date: 2026-12-05 · Status: draft for owner review · Repos: erp-api, erp-crm · Branch: feat/invoice-intake
Builds on: `2026-12-05-quotation-to-sales-order-design.md`, `2026-12-05-margin-and-line-gst-design.md`, `2026-12-05-serials-opening-stock-design.md`.

## Intent
The business can quote and take orders but cannot yet bill. This round adds the **GST tax invoice**: the legal bill handed to the customer. Issuing it is the moment goods leave the warehouse, serial numbers are recorded against the customer, and the order moves towards "invoiced". It prints as a PDF with the company's bank details so the customer can pay.

A trading shop often delivers part of an order now and the rest when stock arrives, sometimes after the customer has paid in full. So one order can have several invoices, each for what actually went out. Recording money (advances, part payments) is the **next round**; this round leaves room for it.

## Goals
- Create invoices **only from a sales order** (no direct/counter invoices).
- **Partial invoicing**: bill any part of what remains on an order; an order can carry several invoices.
- Invoice lines follow the order exactly (rate, discount, GST %): **no price editing on the invoice**.
- Pick the exact **serial numbers** going out for serialized products.
- **Draft → issue**: drafts have no number; issuing takes the next **gapless** number (INV/26-27/00001), removes stock, marks serials sold to the customer.
- Cancel an issued invoice (number kept, marked cancelled; stock, serials and reservation restored).
- **Bank details** on the company profile, printed on the invoice.
- Tax invoice PDF (original / duplicate / triplicate copies).
- Order shows invoiced / remaining per line, its invoices, and statuses partly invoiced / invoiced / closed; "Close remaining" drops the undelivered part.

## Non-goals (this round)
- Payments, advances, receipts, balance due, customer ledger (next round).
- Direct invoices without an order; proforma invoice (later small round).
- Credit/debit notes and sales returns; e-invoice/e-way bill API integration (numbers are typed in); GSTR-1 export; journals.
- Delivery notes / separate dispatch step.

## Anti-goals
- Goods never leave stock without an issued invoice; an issued invoice never exists without its stock movement.
- A number is never skipped, reused or given to a draft.
- An invoice never disagrees with its order's prices or GST rates.
- A serial unit is never sold twice or sold while out of stock.

## Owner decisions
- Partial invoicing (A); full payment before full delivery is common — handled by payments next round as an advance against the order, applied to each invoice.
- Payments next round; invoices only from an order; invoice prices follow the order (A).
- Earlier standing decisions: permissions decide everything; cost/margin visible to anyone who can view, never on PDFs; GST/HSN on products; bank details belong on invoice/proforma.

## Approaches
- **(A, chosen)** Separate `sales_invoices` + lines linked to order lines, with a draft → issued → cancelled life cycle. Matches quotes/orders (own number, frozen history), lets the user review and preview before a gapless number is taken.
- (B) One-step issue (no drafts). Fewer states, but no review or PDF preview, and a mistake can only be fixed by cancelling a real number.
- (C) Delivery note + invoice as two documents. More paperwork; owner chose stock leaving at invoice.

## Claude's calls (owner can correct)
- One **open draft per order** at a time; while it exists the order can't be edited or cancelled ("Finish or delete the draft invoice first").
- Invoicing uses the order line's **reserved stock first, then free stock**.
- **Invoice date**: defaults to today at issue; may be back-dated but not before the latest issued invoice's date in the **invoice date's** fiscal year, and not in the future. A back-dated year-end invoice (e.g. 31 March entered on 2 April) is allowed and takes the next number of that earlier year's series (`next_number` already picks the series from the date).
- **HSN required** on every invoice line at issue (order line's HSN, else the product's current HSN; none → refused).
- Cancelling an issued invoice needs a reason; the dialog warns: "Cancel only if this invoice hasn't been reported in GSTR-1. Otherwise a credit note is needed (coming later)."
- Cancelled quantity goes back onto the order and is **re-reserved** (as much as is available). Cancelling an invoice on a closed order reopens it.
- After issue only reference fields are editable: IRN, ack no/date, e-way bill no/date, transporter, vehicle no, notes.
- Cost and margin on invoice detail are visible to anyone with `invoices.view` (standing rule; Accountants included), never on the PDF.
- Each invoice line stores the **unit cost** (MAIN average cost at issue) for later margin/COGS; this is the cost the stock left at.
- Several partial invoices' totals can differ by paise from the order total (each invoice rounds its own GST and round-off). Accepted, stated in the order view as "Invoiced ₹X of ₹Y".

## Design

### Company profile
Add: `bank_account_name`, `bank_name`, `bank_account_number`, `bank_ifsc` (validated `^[A-Z]{4}0[A-Z0-9]{6}$`, uppercased), `bank_branch`, `upi_id` (optional, `name@handle`), `invoice_terms` (default text on new invoices). Issuing an invoice requires the profile to be ready (same as quotes) — bank details are optional (printed only if present).

### Data (migration 0022)
- `sales_invoices`: id; `number` (null until issued; unique when set); `status` draft|issued|cancelled; `sales_order_id` (required); `customer_id`; `customer_snapshot` (name, GSTIN, billing address, as on orders); `ship_to` snapshot (customer's shipping address, or billing if same/missing); `place_of_supply`, `seller_state_code` (copied from the order); `invoice_date` (planned date on a draft; final on issue); totals `taxable_total`, `cgst_total`, `sgst_total`, `igst_total`, `round_off`, `grand_total`; `customer_po_number` (copied from order); `irn`, `irn_ack_no`, `irn_ack_date`, `eway_bill_number`, `eway_bill_date`, `transporter_name`, `vehicle_number`; `notes`, `terms`; `issued_at/by`, `cancelled_at/by`, `cancel_reason`; created/updated by/at.
  - Partial unique index: one `draft` per `sales_order_id`.
- `sales_invoice_lines`: id, invoice_id, `sales_order_line_id`, line_no, product_id, description, hsn_code, qty, unit, unit_price, discount_pct, gst_rate, gst_rate_manual, taxable_value, cgst, sgst, igst, line_total, `unit_cost` (null on drafts, set at issue).
- `sales_invoice_line_serials`: line_id, serial_unit_id (unique per line). A unit may appear on a cancelled invoice and a later one; "sold once" is enforced by the unit's status at issue.
- `sales_order_lines.invoiced_qty` (default 0; sum of qty on **issued** invoice lines). Constraints: `invoiced_qty <= qty`, `reserved_qty <= qty - invoiced_qty`.
- `sales_orders.status` adds `partly_invoiced`, `invoiced`, `closed`; plus `closed_at/by`, `close_reason`.
- `stock_movements`: add `sales_invoice_id` (FK; `remove_stock`/`receive_stock` gain a `sales_invoice_id` parameter); new type `sales_cancel` (stock back from a cancelled invoice). Issue writes `sales_dispatch`.
- `stock_reservations.reason` adds `invoice` and `invoice_cancel`.
- Numbering: `next_number(db, "tax_invoice", invoice_date)` (prefix INV already registered).

### Order changes
- Order line view adds `invoiced_qty`, `remaining_qty` (qty − invoiced), `can_invoice_now` (min(remaining, reserved + free available)).
- Status after each issue/cancel: nothing invoiced → `confirmed`; some → `partly_invoiced`; all lines fully invoiced → `invoiced` (all reservations are then 0).
- Editing an order with invoiced lines: invoiced lines can't be removed, qty can't go below `invoiced_qty`, and rate/discount/GST % of a line with `invoiced_qty > 0` are locked; new lines allowed. `invoiced`, `closed`, `cancelled` orders are read-only.
- Cancel order: only when nothing has been invoiced (otherwise use Close remaining) and no draft invoice is open (delete the draft first).
- **Close remaining** (`POST /sales-orders/{id}/close`, reason required, `sales.edit`): only for `partly_invoiced`; releases all reservations; status `closed`. Line quantities and the order total are **not** changed; `closed` is a status. On a closed order `can_invoice_now` is 0, the UI shows the remainder as "closed", and "Invoiced ₹X of ₹Y" still uses the order total. Cancelling an invoice on a closed order reopens it to `partly_invoiced` (or `confirmed` if nothing stays invoiced) and re-reserves.
- **Open orders** are `confirmed` and `partly_invoiced`: every place that today treats `confirmed` as "holds reservations / can be edited / can be topped up" (reservations, Reserve available, edit-after-confirm, open orders on products, the reservation invariant helper) must include `partly_invoiced`.

### Invoice life cycle
- **Create draft** from an order (`confirmed` or `partly_invoiced`, no open draft): body lists `{sales_order_line_id, qty, serial_unit_ids[]}` for lines to bill, plus header fields. The CRM pre-fills qty = `can_invoice_now`. Description, HSN, rate, discount, GST % come from the order line (HSN falls back to the product's current HSN). Totals computed with the existing tax module (`include_gst` true, order's place of supply / seller state). Draft validation: qty > 0, ≤ remaining; serialized → whole qty; serial ids belong to that product (count/stock checked again at issue).
- **Edit draft** (PUT, full replacement of lines/header), **delete draft** (hard delete). Order edits blocked while a draft exists.
- **Issue** (`POST /sales-invoices/{id}/issue`, optional `invoice_date`): one transaction, lock order: **order row → invoice row → balances sorted by product id (FOR UPDATE) → serial units sorted by id (FOR UPDATE)**. Checks: profile ready; order still `confirmed`/`partly_invoiced`; each line qty ≤ remaining and ≤ line reserved + free available; serialized lines have exactly `qty` serials, each `in_stock` and of that product; every line has an HSN; invoice date rule. Then per line: reduce the line reservation by `min(reserved, qty)` via `set_line_reserved` (reason `invoice`), `remove_stock(... movement_type="sales_dispatch", sales_invoice_id=…, unit_cost=avg_cost)`, store `unit_cost`, bump `invoiced_qty`, mark serials `sold` with `customer_id`, `sold_at`. Take the number, set status/issued fields, recompute order status, audit.
- **Cancel** (`POST /sales-invoices/{id}/cancel`, reason required): same lock order. Per line: `receive_stock` back at the line's `unit_cost` with type `sales_cancel`; serials → `in_stock`, customer/sold_at cleared; `invoiced_qty` −= qty; re-reserve `min(qty, available)` (reason `invoice_cancel`); reopen a closed order; recompute status; audit.
- Errors keep the existing shapes (422 field errors with `loc`, 409 state conflicts).

### API (prefix `/api/crm`)
- `POST /sales-orders/{id}/invoices` (`invoices.create`) → draft.
- `GET /sales-invoices` (`invoices.view`; filters status, customer, date range, q on number/customer/order number; paginated like other lists).
- `GET /sales-invoices/{id}` (`invoices.view`; lines with serials, cost and margin, order link, warnings).
- `PUT /sales-invoices/{id}` draft only (`invoices.create`); after issue only the reference fields (`invoices.edit`).
- `DELETE /sales-invoices/{id}` draft only (`invoices.create`).
- `POST /sales-invoices/preview` (`invoices.create`) — server totals for the editor.
- `POST /sales-invoices/{id}/issue` (`invoices.create`); `POST /sales-invoices/{id}/cancel` (`invoices.delete`).
- `GET /sales-invoices/{id}/pdf?copy=original|duplicate|triplicate` (`invoices.download`).
- `POST /sales-orders/{id}/close` (`sales.edit`).
- Seed grants unchanged (Sales Manager: all invoices actions; Accountant: view, download). `invoices` added to IN_USE_MODULES.

### PDF
"Tax Invoice" with copy label ("Original for Recipient", "Duplicate for Transporter", "Triplicate for Supplier"); company block (legal/trade name, GSTIN, address, logo); invoice no/date, order no, customer PO; bill-to (name, GSTIN, address) and ship-to; place of supply (code – state); "Reverse charge: No"; lines (description with "S/N: …" for serials, HSN, qty, unit, rate, disc %, taxable, GST %); tax summary by rate (CGST/SGST or IGST); round off; grand total in figures and words; IRN / ack / e-way bill if present; bank details and UPI if present; terms; "For <legal name> — Authorised Signatory". Banners DRAFT / CANCELLED. Filename `INV-26-27-00001.pdf` (draft: `INV-DRAFT.pdf`). No cost or margin.

### CRM
- Settings → Company profile: Bank details section (+ invoice terms).
- Order detail: Invoiced / Remaining columns, "Invoiced ₹X of ₹Y", Invoices section (number or Draft, date, total, status), buttons **Create invoice** (or **Open draft invoice**), **Close remaining**.
- Invoice editor (from the order): per order line — ordered, invoiced, remaining, can invoice now, **Qty to invoice** (0 = skip), **Serials** picker for serialized products (search in-stock units of that product, pick exactly qty); invoice date, transporter, vehicle, notes, terms; server-preview totals; Save draft, Issue (confirm dialog: "This takes the next invoice number and removes the stock").
- Invoice detail: lines with serials, totals, status, Issue / Delete draft / Cancel (reason + GSTR-1 warning), reference fields edit after issue, PDF with copy choice, link to order.
- Sales → **Invoices** list with filters; nav item.

## Verification
- API: draft create/edit/delete; can't exceed remaining; one draft per order; issue removes stock (movement `sales_dispatch` with invoice id), consumes reservation first then free stock, numbers gapless and only on issue (rolled-back issue doesn't consume one); serial count/status/product checks; serial marked sold to customer; HSN required; date rule; order statuses through partial → invoiced; close remaining; cancel restores stock at unit cost, serials, invoiced qty, re-reserves, reopens closed order; reservation invariant and stock-movement invariant hold after every path; concurrency: two issues on the same order / same serial can't both succeed; permissions per endpoint; PDF text (title, copy label, S/N, bank, banners); migration up/down/up (downgrade refuses if invoices exist).
- CRM: bank fields; order columns/buttons by status and permission; editor pre-fill, serial picker count rule, issue confirm; invoice detail actions; list filters.
- Manual check on a copy of the dev DB, including a partial invoice of a serialized product, cancel, and the PDF.
