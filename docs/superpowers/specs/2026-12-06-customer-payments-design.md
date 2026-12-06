# Customer payments (R1d round 3) — design

Date: 2026-12-06 · Status: draft for owner review · Repos: erp-api, erp-crm · Branch: new `feat/customer-payments` from `r1a-foundation`

## Intent
The shop takes money from customers by cash, UPI, bank transfer or cheque — often **in full before everything is delivered** ("the shopkeeper takes money from the customer and sends the remaining product later"). Today the system issues GST invoices but has no record of money received, so nobody can see what a customer has paid, what is still due, or how much advance is sitting on an order. This round records payments, ties them to orders and invoices, and shows outstanding and credit per invoice, order and customer.

## Decisions (owner)
- **Record payments only — no accounting entries this round** (Option A). Journals/ledgers come in a later round that turns these records into entries.
- **Payments + "applied to" rows** (approach 1, below).
- A payment can be taken **against an order** (held as advance), **against invoices**, or **on account** (customer credit).
- When an order's invoice is **issued**, that order's advance is applied to it automatically, up to the invoice's total, oldest payment first. **Cancelling** the invoice moves the money back to the order's advance.
- **Leftover advance** when an order is closed (Close remaining) or cancelled becomes **customer credit** for their next order. Credit is applied to an invoice with one click ("Apply credit"), not automatically.
- **Refund is optional**: from customer credit, record a refund (amount, date, mode, reference). Own number.
- **Modes**: Cash, UPI, Bank transfer, Cheque. **No payment gateway** — staff record the payment by hand after the money arrives.
- **Proof upload**: attach a photo/PDF (UPI screenshot, bank slip, cheque image). **Required for UPI, Bank transfer and Cheque, optional for Cash** — but saving without required proof is allowed and the record is flagged **"Proof missing"** (filterable), so a busy counter can attach it later. Same rule for refunds.
- **Permissions**: `payments.view / create / delete (cancel) / download`. Accountant: all four. Sales Manager: view, create. Sales Executive: view, create. Admin/Super Admin: all.

## Goals
- Record a payment in under a minute from the order, the invoice, or Sales → Payments.
- Always answer: what has this customer paid, what is due on each invoice, how much advance is on each order, how much credit the customer has.
- Every rupee traceable from payment to the order/invoice/credit it sits on, so the journals round can post entries without re-deriving anything.

## Non-goals (this round)
- Journal entries, customer ledger in accounting terms, bank/cash account balances, bank reconciliation.
- Payment gateways, payment links, automatic bank feeds.
- Vendor payments (R1c), proforma, credit notes, TDS deducted by customer, payment reminders, interest.
- Cheque bounce workflow beyond cancelling the payment with a reason.

## Anti-goals
- An invoice must never show "Paid" when money was taken back (cancelled payment, refund) — outstanding always recomputes from live applied rows.
- Money must never disappear or double-count: for every payment, Σ applied rows = payment amount, always.
- No edits that rewrite history silently: a wrong payment is cancelled (with reason, audited), not edited in amount.

## Approaches considered
1. **Payments + applied-to rows (chosen).** One record per payment/refund; child rows say where the money sits: an order (advance), an invoice, or customer credit. Exact per-invoice due and which payment paid what; cancel/issue/close just move rows; maps 1:1 to future journal entries. More moving parts (moves at issue, cancel, close), each simple.
2. **Running balance per customer (rejected).** Passbook-style in/out with due matched oldest-first. Simpler, but can't hold money for a specific order (the owner's main case), can't show which payment paid which invoice, and gets muddled on invoice cancel.

## Design

### Data
- **`customer_payments`**: id, `number` (gapless, `RCPT/26-27/00001` via `next_number(db, "payment_received", date)`; refunds use a new doc type `customer_refund` → prefix `RFND`), `kind` (`receipt` | `refund`), `customer_id`, `payment_date`, `mode` (`cash` | `upi` | `bank_transfer` | `cheque`), `reference` (UTR / cheque no. / UPI ref, optional, ≤100), `amount` (>0, 2 dp), `notes`, `proof_file_id` (nullable FK to stored files, purpose `document`), `status` (`active` | `cancelled`), `cancel_reason`, `cancelled_at/by`, created/updated by/at.
  - `proof_missing` is computed: mode ≠ cash and no proof file.
  - Cheque: also `cheque_date` and `bank_name` (optional).
- **`payment_allocations`** (the applied-to rows): id, `payment_id`, `target` (`order` | `invoice` | `credit`), `sales_order_id` / `sales_invoice_id` (one set per target; none for credit), `amount` (>0), `source` (`manual` | `auto_issue` | `invoice_cancel` | `order_close` | `order_cancel` | `apply_credit`), created_at/by.
  - Rows are **moved, not edited**: a move deletes/reduces the source row and adds the destination row in one transaction (amounts are split when partial). Each move is audited with before/after.
  - Invariant (DB-enforced where practical, test-enforced always): for an active receipt, Σ allocations = amount; a cancelled receipt has no allocations.
- **Refund**: a `refund` record has no allocations; it consumes customer credit by reducing that customer's `credit` allocation rows (oldest first) by its amount. Cancelling a refund restores credit as a new credit row on the original payment(s) (tracked via a `refund_sources` link: refund_id, payment_id, amount).
- Migration 0023: the tables, doc type `customer_refund`, and grants for existing system roles (seed only syncs new roles — Sales Executive gets `payments.view/create`; Accountant/Sales Manager already have theirs). `payments` added to IN_USE_MODULES.

### Derived figures (computed in queries, not stored)
- Invoice: `paid = Σ invoice allocations`; `due = grand_total − paid`; payment status `unpaid` (paid 0) / `partly_paid` / `paid` (due 0). Cancelled invoice: no payment status.
- Order: `advance = Σ order allocations`; `received = Σ (order allocations + allocations on this order's invoices)`.
- Customer: `outstanding = Σ due over issued invoices`; `credit = Σ credit allocations`; `advance on orders = Σ order allocations`.
- Overpaying an invoice is not possible: an invoice allocation can't exceed its `due` (422).

### Flows
- **Record payment** (POST `/customer-payments`): customer, date (≤ today; current or previous FY like invoices), mode, reference, amount, notes, optional proof, and a list of allocations `{target, id, amount}`; anything not allocated goes to credit. Allowed targets: the customer's open orders (confirmed / partly invoiced) and issued invoices with due > 0. Σ allocations ≤ amount.
  - From an order page: prefilled to that order, amount defaults to the order's balance (grand total − received).
  - From an invoice page: prefilled to that invoice, amount defaults to its due.
  - From Payments → New: pick customer, then a table of their open invoices (oldest first) and open orders with "Apply" amounts; a "Fill oldest first" helper.
- **Order fully invoiced**: any advance left on the order moves to customer credit (`order_close`).
- **Invoice issued** (inside the existing issue transaction, after numbering): move that order's advance onto the invoice, oldest payment first, up to the invoice total. Locks: the order's allocation rows FOR UPDATE, taken after the existing invoice lock order.
- **Invoice cancelled**: move all its allocations back to the order as advance (source `invoice_cancel`). If the order is already closed/cancelled, they go to customer credit instead.
- **Order closed (Close remaining) or cancelled**: move the order's remaining advance to customer credit (`order_close` / `order_cancel`). Cancelling an order that has invoice allocations isn't possible today anyway (orders with issued invoices can't be cancelled).
- **Apply credit** (invoice page, button "Apply credit ₹X"): moves credit rows (oldest first) onto the invoice up to its due. Also available on an open order ("Use credit as advance").
- **Re-allocate** (payment page, advanced, `payments.create`): move an allocation from credit/order to another open order/invoice of the same customer — for correcting where money was put. Not allowed to move money off an invoice to somewhere else except via cancel.
- **Cancel payment** (`payments.delete`, reason required): removes all its allocations (invoices become unpaid/partly paid again); refused if its money was refunded (cancel the refund first). Number stays used.
- **Refund** (customer page → Credit → Refund; `payments.create`): amount ≤ credit, date, mode, reference, notes, proof. Cancel refund (`payments.delete`, reason) restores the credit.
- **Proof**: upload on create or later (PUT `/customer-payments/{id}/proof`, also allowed on cancelled? no — active only); replace/remove allowed with `payments.create`; stored like purchase bills (Drive or local), opened via the existing files content route.

### PDF
- Payment receipt PDF (`payments.download`): company header (logo, GSTIN, address), "Payment Receipt" / "Refund Voucher", number, date, customer (name, GSTIN, address), amount + amount in words, mode + reference (+ cheque details), applied to (order/invoice numbers and amounts, or "Advance / Credit"), notes, "Received with thanks", authorised signatory. CANCELLED banner when cancelled. Reuses the quotation/invoice PDF machinery.

### CRM screens
- **Sales → Payments** list (new nav entry, `payments.view`): Number, Date, Customer, Mode, Reference, Amount, Applied to (summary), Status (Active / Cancelled), "Proof missing" chip. Filters: kind (Receipts / Refunds), mode, customer, date range, Proof missing, search (number, reference, customer). Row menu: Open, Download receipt.
- **Record payment** dialog/page (as above) with proof upload (drag-drop/camera on mobile), mode-specific fields, live "Unallocated → credit ₹X" line.
- **Payment detail**: header (number, status badge, amount), customer, mode/reference/cheque, proof preview/link (with Attach/Replace), applied-to table with move history, actions: Download receipt, Re-allocate, Cancel.
- **Order detail**: "Payments" card — Received ₹X · Applied to invoices ₹Y · Advance ₹Z, list of payments, **Record payment** button (`payments.create`), "Use credit as advance" when the customer has credit.
- **Invoice detail**: Paid / Due and payment status chip, list of payments applied, **Record payment** and **Apply credit ₹X** buttons. Invoices list gains a Payment status column + filter (Unpaid / Partly paid / Paid).
- **Customer detail**: Outstanding, Advance on orders, Credit tiles; Payments history (receipts + refunds); **Refund** button on credit.
- **Dashboard**: Outstanding receivables tile (sum of dues).
- All screens on the redesign primitives (PageHeader, SalesListFilters-style filters, DetailGrid, TableStateRows, RowActions).

### Permissions
- Endpoints: list/detail/PDF need `payments.view` (+ `payments.download` for PDF); create/proof/apply credit/re-allocate/refund need `payments.create`; cancel payment/refund need `payments.delete`. Payment summary on order/invoice/customer pages is shown with `payments.view`; buttons hidden without the action permission.
- The automatic moves at issue/cancel/close run under the user doing that action (no payments permission needed for them).

## Constraints
- Money as Decimal, 2 dp, server-side only; CRM shows server figures (formatInr).
- Gapless numbers taken inside the create transaction (rolled back → number not used).
- Concurrency: payment create/cancel/apply lock the target invoice/order rows (same lock order as invoicing: order → invoice) and the payment row; refunds lock the customer's credit rows.
- Audit every create, cancel, move and proof change.
- Dates: payment date in the current or previous FY and not in the future.
- No changes to invoice/order totals or GST.

## Verification
- API tests: create against order/invoice/credit; Σ invariant after every flow; auto-apply on issue (oldest first, partial, more advance than invoice, less advance than invoice); invoice cancel returns to order (and to credit when order closed); close/cancel order → credit; apply credit; re-allocate; cancel payment (invoice back to due); refund ≤ credit, cancel refund restores; proof required flag; permissions per endpoint; concurrency (two payments on one invoice can't overpay); PDF renders receipt/refund/cancelled; migration up/down/up.
- CRM tests: record from each entry point with defaults; validation (over-allocation, overpay invoice); proof missing chip; order/invoice/customer summaries; apply credit; cancel with reason; refund.
- Manual check on a copy of the dev DB: the owner's scenario — ₹1,82,900 paid up front on a 3-laptop + 10-mouse order, two partial invoices auto-paid, Close remaining → credit ₹59,000 used on a new order's invoice, a refund, receipts PDF.

## Calls made after the builder check (owner can correct)
- **Order advance is earmarked**: it only ever pays invoices of that same order. **Credit can pay any** of the customer's issued invoices (or be put on any open order as advance).
- **Order allocation cap, enforced by the API (422)**: an order's advance can't exceed its balance (grand total − already received on it). Anything above goes to credit. When an order becomes fully invoiced, closed or cancelled, any advance still on it moves to credit.
- **Allocation history table** (`payment_allocation_moves`: payment, from target, to target, amount, source, at, by), never edited. It drives the "move history" on the payment page, keeps what a cancelled receipt was applied to (the receipt PDF and detail show "Applied before cancel"), and gives the journals round a full trail. The audit log still records each change too.
- **Refunds draw from credit rows, oldest first**, and record which payments they drew from (`refund_sources`). Cancelling a payment is refused if any refund drew from it, even partly (cancel the refund first). Cancelling a refund puts the credit back on those same payments.
- **Payment date** may be before the invoice date: advances are paid before invoicing, and that's normal. Dates are limited only to the current or previous FY and to not being in the future.
- **No per-user scoping**: a Sales Executive with `payments.view` sees all customers' payments, like every other module today.
- **Cheque date and bank name are optional.** The **dashboard** gets an "Outstanding receivables" tile.
- Checked in the code: Close remaining exists, and orders with issued invoices can't be cancelled ("use Close remaining"), so the order-cancel move only ever handles pure advance.

## Left to the builder
- Exact table/column names, endpoint shapes beyond those named, component breakdown, how "move" history is displayed, query structure for derived figures (views vs. subqueries), proof file size/type limits (reuse purchase upload limits).
