# Journal posting (accounting round 1) — design

Date: 2026-12-13. Status: draft for owner review.

## Why

The owner listed 12 things the ERP must cover. Four of them (vendor ledger,
customer ledger/statement, GST ledger, cash in/out report) and the accounting
half of "purchase transaction – reverse" all read from the books, and today
nothing writes to the books. The posting engine (`app/accounting/service.py`:
`post_journal`, `reverse_journal`, append-only trigger, party on each line,
seeded chart of accounts) exists but no feature calls it.

This round makes every existing money event post a balanced double-entry
journal, and every cancel post a reversal (never a delete). It is the
foundation; the reports themselves come in later rounds:

1. **This round:** journal posting.
2. Vendor payments + vendor ledger.
3. Customer ledger / statement (PDF).
4. Stock adjustments + stock in/out report.
5. Sales returns / credit notes; purchase returns / debit notes.
6. GST ledger (output, input, net payable per month).
7. Cash in/out report (simple: cash and bank receipts and payments by
   period — owner chose this over a formal cash flow statement).

## Goals

- Purchase invoice confirm, cancel, cancel-and-correct post / reverse journals.
- Opening stock confirm / cancel post / reverse journals.
- Sales invoice issue / cancel post / reverse journals, including cost of
  goods sold.
- Customer receipts, refunds, their cancels, and every movement of money
  between advance and invoice post journals.
- Money received before an invoice sits in **Customer Advances (2300)**, a
  liability, not in receivables (owner's decision, option A).
- Existing confirmed/issued documents in the DB get journals through a
  one-off, re-runnable backfill.
- A way to see the entries: a Journals list in the CRM and an "Accounting
  entries" panel on each document.

## Non-goals (this round)

- Ledgers, statements, GST ledger, cash report, trial balance, P&L, balance
  sheet (later rounds).
- Vendor payments (round 2) — so vendor balances only grow for now.
- Manual journal entry screen, expenses, multiple bank accounts, account
  transfers, opening balances for parties.
- Editing the chart of accounts from the CRM.

## Anti-goals

- A journal that doesn't balance, or a posted journal edited or deleted.
- A document that changes state without its journal (or a journal without
  its document): posting happens **in the same transaction** as the state
  change, so a failure rolls back both.
- Breaking any existing flow or its tests: posting is added beside the
  current logic, not a rewrite of it.

## Constraints from the existing code

- Services flush; routers commit. `post_journal` flushes and audits; the
  caller's transaction commits it.
- `reverse_journal` refuses to reverse a reversal or reverse twice.
- `JournalLine.party_type` is `customer` or `vendor` with `party_id`; no FK.
- All customer-money movements already go through `allocations.add` /
  `allocations.move`, each writing an append-only `PaymentAllocationMove`
  (`from_target` / `to_target` ∈ order, invoice, credit, or NULL for money
  arriving / leaving).
- Purchase stock cost = line `taxable / qty`; other charges, freight and cess
  are **not** in stock cost. Sales invoice lines store `unit_cost` (cost at
  issue), so COGS can be posted.
- Journal number series: `next_number(db, "journal", date)` (already used).

## Approaches considered

- **A. Separate Customer Advances account (chosen by owner).** Receipts land
  in 2300 Customer Advances; when money is applied to an invoice an entry
  moves it to 1100 Accounts Receivable. Balance sheet correct; statements can
  show "advance held" separately. More entries.
- **B. Everything through Receivable.** Receipt credits 1100 directly; an
  advance is a negative receivable. Simpler, fewer entries, but advances are
  hidden inside receivables. Rejected.

Also considered for how posting is wired:

- **Posting inside each service function (chosen).** A small
  `app/accounting/posting.py` module with one function per event
  (`post_purchase`, `post_sales_invoice`, …), called at the end of the
  existing service functions. Same transaction, easy to test, explicit.
- **Event/listener (SQLAlchemy events or a bus).** Less coupling, but hides
  the posting, makes ordering and failure handling harder. Rejected.
- **Nightly batch from documents.** Books lag; reversal timing gets fuzzy.
  Rejected (the backfill reuses the same posting functions for history only).

## Accounts

Existing system accounts used: 1000 Cash in Hand, 1010 Bank Accounts,
1100 Accounts Receivable, 1200 Inventory, 1300/1301/1302 Input
CGST/SGST/IGST, 2000 Accounts Payable, 2100/2101/2102 Output CGST/SGST/IGST,
2300 Customer Advances, 3200 Opening Balance Equity, 4000 Sales,
4900 Round Off, 5000 Cost of Goods Sold.

New system accounts (added to the seed `CHART` and a data migration):

- **1303 Input Cess** (asset) — purchase line cess.
- **5210 Purchase Charges** (expense) — purchase invoice other charges and
  freight (they are not in stock cost today, so they can't go to Inventory
  without the Inventory account drifting from stock value).

Payment mode → account: `cash` → 1000; `upi`, `bank_transfer`, `cheque` →
1010.

Party: every 1100 and 2300 line carries `party_type='customer'`; every 2000
line carries `party_type='vendor'`. Other lines carry no party.

## Entries

`source_type` / `source_id` on every entry point back to the document, so a
document's entries can be found and the backfill can skip what is posted.

### Purchase invoice — `source_type='purchase_invoice'`

On confirm, dated `invoice_date`:

| Account | Dr | Cr |
|---|---|---|
| 1200 Inventory | Σ line taxable (matches the stock movements) | |
| 1300 / 1301 / 1302 Input CGST / SGST / IGST | each non-zero tax | |
| 1303 Input Cess | cess total, if any | |
| 5210 Purchase Charges | other charges + freight, if any | |
| 4900 Round Off | round-off if positive… | …or if negative |
| 2000 Accounts Payable (vendor) | | grand total |

Inventory takes the sum of the line taxable values, not the header taxable
total, so account 1200 stays equal to the stock value. Any difference between
the header and the lines, and any gap between the stored grand total and the
sum of the parts (extracted invoices can carry a total that doesn't add up),
goes to 4900 Round Off so the entry always balances. (Sign: grand total =
parts + round-off, so a positive round-off is a debit to 4900.) Builder's call whether a difference
above ₹1 should block the confirm instead; if blocking, the existing confirm
validation is the place.

On cancel: `reverse_journal` of that entry, dated the cancel date, reason =
the cancel reason. Cancel-and-correct = cancel (reversal) + the corrected
invoice posts its own entry when confirmed.

### Opening stock — `source_type='opening_stock'`

On confirm, dated the entry's date: Dr 1200 Inventory / Cr 3200 Opening
Balance Equity, value = Σ qty × unit cost (the same value the stock
movements carry). On cancel: reversal, dated the cancel date.

### Sales invoice — `source_type='sales_invoice'`

On issue, dated `invoice_date`, **two entries** (so sales and cost can be
read separately): the sale (`source_type='sales_invoice'`) and the cost
(`source_type='sales_invoice_cost'`), both with the invoice id as
`source_id`.

Sale:

| Account | Dr | Cr |
|---|---|---|
| 1100 Accounts Receivable (customer) | grand total | |
| 4000 Sales | | taxable total |
| 2100 / 2101 / 2102 Output CGST / SGST / IGST | | each non-zero tax |
| 4900 Round Off | if negative… | …if positive |

Cost (skipped if the cost is zero): Dr 5000 Cost of Goods Sold /
Cr 1200 Inventory, value = Σ line qty × `unit_cost`, rounded to paise.

On cancel: both reversed, dated the cancel date.

Note: the issue hook auto-applies the order's advance to the invoice; those
money movements post their own entries (next section) in the same
transaction. The sale and cost entries are posted **after** the hooks run
(see "Lock order").

### Customer money — receipts, refunds, movements

Rule: **all received money enters through Customer Advances**; receivable
only changes when money lands on or leaves an invoice.

Receipt (`source_type='customer_payment'`), on record, dated
`payment_date`: Dr cash/bank (by mode) / Cr 2300 Customer Advances
(customer), full amount.

Refund (`source_type='customer_refund'`), on record, dated the refund's
`payment_date`: Dr 2300 (customer) / Cr cash/bank (by the **refund's** mode).

Movements (`source_type='payment_move'`, `source_id` = the
`PaymentAllocationMove` id), one entry per move, dated by what caused the
move, so the books agree with the documents at month end:

- advance auto-applied at invoice issue (`auto_issue`) → the invoice date;
- money applied while recording a receipt (`manual` on a new receipt) → the
  receipt's `payment_date`;
- everything else (invoice cancel, apply credit, reallocate, order
  close/cancel/edit, payment cancel) → the day it happens (IST today).

The posting function takes the date from its caller; `allocations.add` /
`move` gain an optional `entry_date` that the callers above pass.

| Move | Entry |
|---|---|
| NULL → invoice (receipt applied straight to an invoice) | Dr 2300 / Cr 1100 |
| order or credit → invoice (advance auto-pay at issue, apply credit, reallocate) | Dr 2300 / Cr 1100 |
| invoice → order or credit (invoice cancel, reallocate) | Dr 1100 / Cr 2300 |
| invoice → NULL (payment cancelled while on an invoice) | Dr 1100 / Cr 2300 |
| order ↔ credit, invoice → invoice, NULL → order/credit, order/credit → NULL | none (same account, or covered by the receipt/refund entry) |

Both lines of a move entry carry the customer as party.

Cancel receipt: its moves to NULL post as per the table (invoice money goes
back into advances first), then the receipt entry is reversed (dated the
cancel date), taking the whole amount out of advances and cash/bank.
Cancel refund: the refund entry is reversed; its `refund_cancel` moves
(NULL → credit) post nothing.

Check of the rule: after any sequence, 2300 for a customer = money on orders
+ credit; 1100 = invoice totals − money on invoices. The tests should assert
these two identities against `customer_advance` + `customer_credit` and
`customer_outstanding`.

Where it hooks in: the move entries are posted from `allocations.add` /
`allocations.move` right after the `PaymentAllocationMove` row is written
(the only two places moves are created), so every current and future caller
is covered. Receipt / refund entries are posted from `record_receipt` /
`record_refund`, and reversed from `cancel_payment` / `cancel_refund`.

### Dates and periods

- Entry date = the document's date for originals; the cancel date (IST
  today) for reversals; moves as above.
- No period locking this round.

### Lock order

`next_number` locks the journal counter row (one per financial year) until
commit. To avoid deadlocks with the payment row locks, **the journal counter
is always the last lock taken**: every posting happens after the business
function has taken all its row locks. Concretely, in `invoices.issue` the sale
and cost entries are posted after `hooks.on_invoice_issued`; move entries are
posted from `allocations.add` / `move`, which run only after their callers
have locked the payments (`lock_for` / `lock_payments`). Journal numbers stay
gapless (a rolled-back transaction gives its number back). A test runs
concurrent issue + receipt + apply credit and asserts no deadlock.

### Who posts

`posted_by_id` is required. When the business action has no actor (some
service calls and tests pass `None`), the entry is posted as the seeded admin
user.

## Backfill

A script `scripts/backfill_journals.py` (and a function in `posting.py` it
calls) that, in one transaction per document:

- walks confirmed and cancelled purchase invoices, opening stock entries,
  issued and cancelled sales invoices, receipts and refunds, and all
  `PaymentAllocationMove` rows, in time order;
- posts the original entry with the document's date; for cancelled
  documents also posts the reversal dated the cancel date;
- posts move entries with the dating rule above (invoice date for
  `auto_issue`, receipt date for moves made with the receipt, otherwise the
  move's `created_at` as an IST date);
- skips anything that already has an entry with the same
  `source_type`/`source_id` — safe to run again;
- posts as the seeded admin user (or a user given by flag);
- prints a summary and the trial-balance totals (Σ Dr = Σ Cr) at the end.

Run on the dev DB after the migration; production has no data yet.

## API

- `GET /journals` — paged list, filters: date range, account code,
  `source_type`, `source_id`, search on number/narration. Permission
  `journals.view`.
- `GET /journals/{id}` — exists; add account code/name and party name to
  lines if not already returned.
- Document detail endpoints don't change; the CRM panel calls
  `GET /journals?source_type=…&source_id=…`. For a sales invoice the panel
  also wants the payment-move entries that touched it: the list endpoint
  accepts `invoice_id` and returns entries whose source is the invoice or a
  move to/from it, and `payment_id` (the receipt/refund entry plus that
  payment's move entries) for the payment page.

## CRM

- **Accounts → Journals** list (new sidebar item under a new "Accounts"
  group, shown with `journals.view`): number, date, narration, source
  (linked to the document), total, reversed/reversal badge; filters as the
  API; row opens a detail sheet with the lines (account, party, Dr, Cr) and
  links to the reversal / reversed entry.
- **"Accounting entries" panel** on purchase invoice, opening stock, sales
  invoice and payment detail pages (collapsed by default, only with
  `journals.view`).
- Built on the existing redesign primitives (PageHeader, filters, tables,
  sheet).

```
Accounts › Journals
[ Date: This month ▾ ] [ Account ▾ ] [ Source ▾ ] [ Search… ]
JV/26-27/00012  13 Dec  Sales invoice INV/26-27/00004   ₹11,800.00
JV/26-27/00013  13 Dec  Cost of goods INV/26-27/00004   ₹ 8,200.00
JV/26-27/00014  13 Dec  Advance applied RCPT/…/00002    ₹ 5,000.00
```

## Permissions

`journals.view` already exists and is already given to Admin and
Accountant. Posting needs no permission — it
rides on the user's permission to do the business action.

## Testing

- Unit tests per posting function: lines, amounts, accounts, parties, dates,
  balance; zero-tax and IGST cases; round-off both signs; cess and other
  charges; zero-cost COGS skipped.
- Flow tests through the existing service functions: confirm → cancel →
  correct; issue with advance auto-pay → cancel invoice → apply credit →
  refund → cancel refund → cancel payment; after each step assert the
  2300/1100 identities above and that Σ Dr = Σ Cr overall.
- A posting failure (e.g. a missing account) rolls back the business action.
- Backfill: run twice, second run posts nothing; totals balance.
- Full existing suite stays green.

## Left to the builder

- Cancelling a document that has no journal (dev data before the backfill):
  skip the reversal and log it.
- Exact narration wording (should name the document number and party).
- Whether a purchase grand-total mismatch above ₹1 blocks confirm (see
  above).
- Index on `journal_entries (source_type, source_id)` if the list filter
  needs it (likely yes — add in the migration).
- Paging/sorting details of the Journals list, following the existing lists.
