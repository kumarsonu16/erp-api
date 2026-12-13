# Vendor payments and party ledgers (accounting round 2) — design

Date: 2026-12-13. Status: draft for owner review. Branch: `feat/accounting`.

## Why

Owner's point 3 (vendor ledger), and point 10 (customer ledger/statement)
pulled forward because it reads the same journal lines. In the owner's words:
vendor details come first; a vendor can be paid in advance or from the
purchase process; a purchase may be fully paid or partly paid with the rest
due. "That's why we need a ledger for each vendor and customer as well,
because we have to send them a statement and we will get a summary as well."
A statement is a **PDF** the user downloads and sends (owner, 2026-12-13) —
no public link.

Round 1 (journal posting) already posts every bill to Accounts Payable (2000)
with the vendor as party, and every customer invoice/receipt to Receivable
(1100) / Customer Advances (2300) with the customer as party. Nothing reduces
a vendor's balance yet.

## Goals

1. **Vendor setup additions:** payment terms (days), bank details, opening
   balance.
2. **Vendor payments**, tied to bills (owner chose option A): pay a bill in
   full or part (from the bill page or a payments screen), pay several bills at
   once, pay in advance; advances auto-pay the next confirmed bill; cancel with
   reversal; payment voucher PDF; proof upload.
3. **Bill payment status:** Unpaid / Partly paid / Paid, due amount, due date,
   overdue.
4. **Vendor ledger** and **customer ledger**: on-screen statement for a period
   with opening balance, each transaction, running balance, closing balance;
   **PDF statement** download.
5. **Summaries:** Payables list (each vendor: due, overdue, advance) and
   Receivables list (each customer: due, overdue, advance/credit), with totals.
6. **Customer additions needed for the above:** payment terms (days) so
   invoices get a due date and overdue works; customer opening balance.
7. **Settle for less** (owner, 2026-12-13): close a vendor bill or a customer
   invoice whose small remainder won't be paid (discount, round-off,
   deduction) — it becomes Paid and the remainder is booked as a discount.

## Non-goals (this round)

- Vendor refunds (vendor returning an advance) and purchase returns / debit
  notes — round 5 (returns). An advance with no bill stays on the vendor until
  then.
- TDS on vendor payments.
- Multiple bank accounts (all non-cash modes use 1010 Bank Accounts).
- Public statement links, emailing/WhatsApp from the app.
- The dashboard "Business summary" tiles — next round; this round provides the
  figures and lists they will open.
- Reminders / dunning for overdue amounts.

## Anti-goals

- A statement that disagrees with the books: ledgers are computed **from
  journal lines**, never from documents.
- Paying more than a bill's due (refused, as for customer invoices).
- Debit/Credit wording on owner-facing statements and summaries: use
  "Bill", "Paid", "You owe", "Owes you", "Advance".
- Breaking the customer payments flows.

## Approaches considered

- **A. Payments tied to bills (chosen by owner).** Mirrors customer payments:
  each vendor payment's money sits on specific bills, the opening balance, or
  as advance, with an append-only move history. Bills get paid/due status and
  overdue. Most work, but the customer side is a proven template.
- **B. Payments against the vendor only** (no per-bill tracking; bills
  treated as paid oldest-first on the fly). About half the work, but "pay from
  the bill" becomes cosmetic and bills can't show their own status. Rejected.
- **C. Ledger built from documents instead of journals.** Duplicates the
  rules the journals hold; reports could disagree with the books. Dropped.

## Design

### Vendor and customer setup

Vendors gain: `payment_terms_days` (int ≥ 0, nullable = no terms),
`bank_account_name`, `bank_account_number`, `bank_ifsc`, `bank_name`,
`bank_upi` (all optional text). Customers gain `payment_terms_days`.
Edited on the existing vendor / customer detail pages.

**Opening balance** (one per party, **optional, manual**). The owner will
start the system fresh with no old bills, so opening balances are not part of
any normal flow; they are an option on the vendor / customer page for anyone
who does carry a balance in (owner, 2026-12-13). If a party has bills /
invoices dated before the opening balance's `as_of`, the page shows a warning
that the same debt may be counted twice (no block).
`party_opening_balances` `party_opening_balances`
(`party_type` vendor|customer, `party_id`, `as_of` date, `amount` > 0,
`direction`):

- Vendor: `we_owe` (you owed the vendor) or `advance` (you had paid ahead).
- Customer: `they_owe` or `credit` (they had paid ahead).
- Set or changed only while no payment has been applied to it (needs
  `vendor_payments.create` / `payments.create` — the money permission, so
  the Accountant role can do it; builder's call recorded below); changing it
  reverses the old journal and posts the new one. Delete = reverse.
- Journal (`source_type='party_opening'`, dated `as_of`):
  vendor we_owe: Dr 3200 Opening Balance Equity / Cr 2000 (vendor);
  vendor advance: Dr 1400 Vendor Advances (vendor) / Cr 3200;
  customer they_owe: Dr 1100 (customer) / Cr 3200;
  customer credit: Dr 3200 / Cr 2300 (customer).
- Vendor `advance` and customer `credit` opening balances become an advance
  / credit allocation row (so they can pay bills/invoices like any advance);
  `we_owe` / `they_owe` become a payable target named "Opening balance".

### Due dates

- Purchase bill: `due_date` set at confirm = the extracted/entered due date
  if the bill has one, else `invoice_date + vendor.payment_terms_days`, else
  none. Editable later on a confirmed bill (audited; no journal effect).
- Sales invoice: `due_date` set at issue = `invoice_date +
  customer.payment_terms_days`, else none. Printed on the invoice PDF when
  set.
- Overdue = due > 0 and `due_date < today` (IST).

### Vendor payments — data

Mirrors `customer_payments` (see
`2026-12-06-customer-payments-design.md`):

- **`vendor_payments`**: number (gapless, new doc type `vendor_payment` →
  prefix `VPAY`, e.g. `VPAY/26-27/00001`), vendor_id, payment_date (≤ today,
  current or previous FY), mode (`cash` | `upi` | `bank_transfer` | `cheque`),
  reference, cheque_date, bank_name, amount > 0, notes, proof_file_id,
  status (`active` | `cancelled`), cancel_reason/at/by, created_by/at.
  `proof_missing` computed as for customers.
- **`vendor_payment_allocations`**: payment_id, target (`bill` | `opening` |
  `advance`), purchase_invoice_id (for bill), amount > 0, source, created
  at/by. Sources: `manual`, `auto_confirm`, `bill_cancel`, `apply_advance`,
  `reallocate`, `payment_cancel`.
- **`vendor_payment_moves`**: append-only history exactly like
  `payment_allocation_moves` (from/to target, ids, amount, source, seq).
- Invariant: active payment ⇒ Σ allocations = amount; cancelled ⇒ none.
- Derived: bill `paid = Σ bill allocations`, `due = grand_total − paid`,
  status `unpaid` / `partly_paid` / `paid`; vendor `due = Σ bill dues +
  opening due`, `advance = Σ advance allocations`, `overdue = Σ dues of bills
  past due date`.

### Vendor payments — flows

- **Record payment** (`POST /vendor-payments`): vendor, date, mode,
  reference, amount, notes, optional proof, allocations `{target, id,
  amount}` to the vendor's confirmed bills with due > 0 and/or its opening
  balance due; anything unallocated becomes advance.
  - From a bill page: prefilled to that bill, amount defaults to its due —
    covers "paid at purchase time" (full or part).
  - From Vendors → vendor → Pay, or Purchases → Payments → New: list of open
    bills oldest first with "Fill oldest first".
- **Bill confirmed:** **any** advance the vendor has (from an advance
  payment, a leftover, an opening `advance`, or money freed by a bill cancel)
  auto-pays it, oldest payment first, up to its due (`auto_confirm`). This is
  broader than the customer side, where only the order's own advance pays an
  invoice and general credit waits for "Apply credit" — vendors have no
  orders, and paying ahead for the next bill is the owner's stated use.
  Customer credit stays manual (unchanged). An opening `we_owe` due is never
  auto-paid; it is paid by choosing it when recording a payment or by "Use
  advance" on the opening balance.
- **Bill cancelled** (incl. cancel & correct): money on it goes back to
  advance (`bill_cancel`); the corrected bill's confirm then auto-pays from
  that advance.
- **Apply advance** (bill page, "Use advance ₹X"): moves advance onto the
  bill up to its due.
- **Re-allocate** (payment page): move money between advance and bills of
  the same vendor; never off a bill except by cancel (same rule as
  customers).
- **Cancel payment** (reason required): all its allocations leave; bills
  become unpaid/partly paid again.
- **Proof**: upload/replace like customer payments.
- Concurrency / locks: same pattern as customer payments — bill row →
  payment rows by id → allocation rows; posting last (journal counter is the
  last lock), as in round 1.

### Vendor payments — journals

Same rule as customers, mirrored: **all paid money leaves through Vendor
Advances (1400)**; Payable (2000) only changes when money lands on or leaves a
bill or the opening balance.

- Payment (`source_type='vendor_payment'`, dated payment_date): Dr 1400
  (vendor) / Cr 1000 or 1010 by mode.
- Move (`source_type='vendor_payment_move'`, one per move): to bill or
  opening → Dr 2000 / Cr 1400; from bill or opening (to advance or out) →
  Dr 1400 / Cr 2000; advance ↔ advance or bill → bill: nothing. Dated like
  customer moves: `auto_confirm` → the bill's invoice date; applied while
  recording the payment → payment_date; otherwise today (IST).
- Cancel payment: its moves post, then the payment entry is reversed.
- Identities (tested after every step): per vendor, Σ2000 (Cr−Dr) = bill dues
  (after settlements) + opening due; Σ1400 (Dr−Cr) = advance.
- The backfill script and `GET /journals` learn the new source types
  (`party_opening`, `vendor_payment`, `vendor_payment_move`, `settlement`);
  the Journals screen labels them "Opening balance", "Vendor payment",
  "Vendor advance move", "Settlement", and the entries panel appears on the vendor payment page.

### Settle for less (vendor bills and customer invoices)

- Action **"Settle for less"** on a confirmed bill / issued invoice with due >
  0: amount (≤ due, > 0), reason (required). Stored as
  `document_settlements` (doc type `purchase_invoice` | `sales_invoice`,
  doc id, amount, reason, status active|reversed, created/reversed at/by).
- Due becomes `grand_total − paid − settled`; status Paid when due = 0. A
  settled bill/invoice is no longer overdue.
- Journals (`source_type='settlement'`, dated the settlement day, IST today):
  vendor bill: Dr 2000 Accounts Payable (vendor) / Cr **4200 Discount
  Received** (new income account); customer invoice: Dr **5300 Discount
  Allowed** (new expense account) / Cr 1100 Receivable (customer).
- **Undo settlement** while the document is active: reverses the entry, due
  returns. Cancelling the bill/invoice first undoes its settlement (in the
  same transaction).
- Appears on the ledger/statement as its own row ("Settled for less —
  discount"), and in the Journals screen as "Settlement".
- Permission: `vendor_payments.create` (bills) / `payments.create`
  (invoices).
- Also closes the existing customer-payments follow-up (₹1 round-off between
  order and invoice totals).

### Customer side changes

- Customer payments gain allocation target `opening` (pay a customer's
  opening balance due) with the same move journal rule (to opening → Dr 2300 /
  Cr 1100; from opening → Dr 1100 / Cr 2300). Customer `credit` opening
  balance is a credit allocation row on a synthetic "opening" source —
  builder decides whether that is a zero-number pseudo-payment or a separate
  table, as long as Apply credit and refunds treat it like any credit.
- Invoices gain `due_date` (above).

### Ledgers (statements)

Computed from `journal_lines` for the party:

- Vendor: accounts 2000 and 1400 with `party_type='vendor'`.
- Customer: accounts 1100 and 2300 with `party_type='customer'`.

Balance = what the party is owed / owes overall = (payable − vendor advance)
for vendors, (receivable − customer advance) for customers. Moves between the
party's own advance and its bills net to zero across the two accounts, so
**move entries are hidden** from the statement; only documents with a net
effect appear: opening balance, bills / invoices, payments / receipts,
refunds, cancellations (shown as their own dated line, e.g. "Bill
PI/26-27/00003 cancelled").

`GET /vendors/{id}/ledger?from&to` and `GET /customers/{id}/ledger?from&to`
(default: current FY to date) return: party, period, opening balance at
`from`, rows (date, document type, document number + link id, narration,
amount increasing what's owed, amount decreasing it, running balance),
closing balance, plus current figures (due, overdue, advance). Row amounts
are the net of the entry's party lines.

Wording on screen and PDF:

- Vendor: columns Date · Document · Bill · Paid · Balance; footer "You owe
  SHRI INFOTECH ₹23,500" or "SHRI INFOTECH owes you ₹2,000 (advance)".
- Customer: Date · Document · Invoice · Received · Balance; footer
  "Rahul Sharma owes you ₹770" or "You hold ₹10,000 for GST Individual".

```
SHRI INFOTECH — Statement 1 Apr 2026 – 13 Dec 2026
Date     Document              Bill      Paid      Balance
01 Apr   Opening balance                            40,000
28 Nov   Bill PI/26-27/00004   3,500                43,500
05 Dec   Payment VPAY/26-27/01           20,000     23,500
                          You owe SHRI INFOTECH ₹23,500
```

**PDF statement** (`…/ledger/pdf?from&to`): company header (logo, GSTIN,
address), "Statement of account", party name/GSTIN/address, period, the
table above, closing line, open bills/invoices with due dates and overdue
marked, generated date. Reuses the invoice PDF machinery.

### Summaries

- **Purchases → Payables** list: vendor, due, overdue, advance, oldest
  unpaid bill date; totals row; row opens the vendor ledger. Filter: only
  with dues / overdue only / search.
- **Sales → Receivables** list: same for customers (due, overdue,
  advance + credit).
- Figures from the same queries as the ledger/current figures.

### CRM screens

- Vendor detail: new fields (terms, bank, opening balance); tiles Due /
  Overdue / Advance; **Ledger** tab (period picker, table, Download PDF);
  **Pay vendor** button; payments history.
- Customer detail: payment terms, opening balance; **Ledger** tab with PDF.
- Purchase bill detail: Paid / Due / status chip, due date, payments applied,
  **Record payment**, **Use advance ₹X**.
- Purchases list: Payment status column + filter (Unpaid / Partly paid /
  Paid / Overdue).
- **Purchases → Vendor payments** list and payment detail (mirrors Sales →
  Payments): voucher PDF, re-allocate, cancel, proof, accounting entries
  panel.
- **Purchases → Payables** and **Sales → Receivables** summaries.
- Sales invoice: due date shown; invoices list gains Overdue filter.
- All on the redesign primitives.

### Permissions

- New module `vendor_payments` (view, create, delete, download), per the
  customer-payments follow-up ("vendor payments need their own permission
  codes"). Purchase Manager and Accountant get all four; Admin all.
- Vendor ledger / Payables need `vendor_payments.view`; customer ledger /
  Receivables need `payments.view`. PDF needs the module's `.download`.
- Opening balances: vendors.edit / customers.edit plus the payments view
  permission of that side.

### Migration and backfill

One migration: new columns and tables, doc type `vendor_payment`, permission
grants for existing system roles, `vendor_payments` into IN_USE_MODULES.
Existing confirmed bills get `due_date` = `invoice_date + vendor terms`
(none today, so null). The backfill script handles the new source types.

## Testing

- Vendor payment flows mirroring the customer payment tests: record with
  allocations, advance auto-pay on confirm, bill cancel → advance, cancel &
  correct → auto-pay corrected bill, apply advance, re-allocate, cancel
  payment, overpay refused, concurrent payments on one bill can't overpay,
  posting failure rolls back.
- Journal identities per vendor after every step; Σ Dr = Σ Cr.
- Opening balances: each direction posts correctly, can be paid, can't be
  changed once paid against.
- Ledger: opening balance at `from` equals the sum before `from`; running
  balance; closing equals current balance; move entries hidden; cancelled
  bill shows original and cancellation lines; the "Rahul example" ends at 0:
  customer with an order for ₹16,000 + 18% IGST, a cash receipt of ₹18,880
  recorded as advance on the order, then invoice issued for the whole order
  (₹18,880, auto-paid from the advance) — statement rows: invoice +18,880,
  receipt −18,880, closing 0 (the advance move is hidden).
- Settle for less: bill ₹3,500, payment ₹3,450, settle ₹50 → Paid, ledger
  closes at 0, Dr 2000 / Cr 4200 posted; undo returns the due; cancel bill
  undoes settlement first.
- Due dates / overdue from terms and from extracted due date.
- PDFs render (vendor, customer, voucher), including empty period.
- CRM: screens, permissions, PDF download buttons.

## Calls made after the builder check (owner can correct)

- Auto-pay on bill confirm uses any vendor advance (see Flows); customer
  credit remains manual; opening dues are never auto-paid.
- Opening balances are gated by the money permission
  (`vendor_payments.create` / `payments.create`), not vendors.edit /
  customers.edit, so the Accountant can enter them.
- New accounts: 4200 Discount Received (income), 5300 Discount Allowed
  (expense).

## Left to the builder

- How the customer `credit` opening balance is represented (pseudo-payment vs
  table), keeping Apply credit / refunds working unchanged.
- Exact narrations and statement row wording within the vocabulary above.
- Pagination of the ledger table on screen (PDF prints all rows of the
  period).
- Whether the bill page's "Record payment" opens the same dialog as the
  payments screen (preferred) or a lighter one.
