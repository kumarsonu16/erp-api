# Sales & purchase returns — credit notes and debit notes (accounting round 5) — design

Date: 2026-12-14. Status: owner delegated the design ("do the remaining
rounds by yourself", 2026-12-14); every decision is **my call** unless marked
as the owner's. Branch `feat/accounting-rounds`.

## Why
Owner's point 5: goods come back. A customer returns items from an invoice,
or the business sends items back to a supplier. Today the only tool is
cancelling the whole invoice / bill, which is wrong after money moved or when
only part comes back. GST law needs a numbered **credit note** (sales return)
and lets the buyer issue a **debit note** (purchase return), each tied to the
original invoice.

## Goals

### Credit note (sales return) — `CN/26-27/00001`, doc type `credit_note`
- Created from an **issued** sales invoice ("Return goods" on the invoice).
  Draft → confirm → cancel. Date: ≥ invoice date, ≤ today (IST), current or
  previous FY. Reason: `returned` "Goods returned", `damaged` "Damaged in
  transit", `wrong_item` "Wrong item sent", `other` "Other"; optional notes.
- Lines pick invoice lines: qty ≤ invoiced − already returned on confirmed
  credit notes (whole numbers for serial-tracked). Each line has **Back in
  stock** (default yes).
- Amounts: per-unit taxable value and GST rate/split exactly as on the
  invoice line × returned qty; total rounded to the rupee the way invoices
  are (round-off line). If the credit notes together return everything on
  the invoice, the last one's total is made exactly invoice total − earlier
  credit notes (no paise left behind).
- Serial-tracked lines: pick serials sold on that invoice line → `in_stock`
  when back in stock, else `defective`; serial records the credit-note line.
- Confirm:
  - Stock: back-in-stock lines come in at the cost they left at (the sale's
    movement unit cost), movement `sales_return`, linked to the credit note.
  - Journal (`source_type='credit_note'`, dated the credit-note date):
    Dr 4000 Sales (taxable), Dr 2100/2101/2102 (GST), ± 4900 round off /
    Cr 2300 Customer Advances (party = customer); back-in-stock value Dr 1200
    / Cr 5000.
  - Money: a `CustomerPayment` of new kind `credit_note` (mode NULL, amount =
    total, linked) is created and **applied to the original invoice** up to
    its amount due through the existing allocation + move posting (Dr 2300 /
    Cr 1100). Anything left is the customer's credit — usable on other
    invoices / orders or refunded with the existing screens.
- Cancel (reason): refused while any of its credit sits on another invoice /
  order or was refunded ("Move the credit back first"), or when restocked
  goods are gone (serial sold / free qty short). Otherwise reverses the
  allocation, the payment, stock and serials (→ `sold`) and the journal
  (dated IST today).
- The original invoice can't be cancelled while it has a confirmed credit
  note. Invoice detail shows a "Returns" card; amount due shrinks by itself.
- PDF "Credit Note": seller and customer GSTINs, original invoice number and
  date, HSN, rates, CGST/SGST or IGST, totals in words.

### Debit note (purchase return) — `DN/26-27/00001`, doc type `debit_note`
- Created from a **confirmed** bill ("Return to supplier"). Same lifecycle,
  dates, reasons (`returned` "Goods returned", `damaged` "Damaged / defective",
  `excess` "Excess quantity", `other` "Other").
- Lines pick bill lines: qty ≤ billed − already returned. Serial-tracked:
  pick serials received on that bill and still `in_stock` → `returned`.
- Stock goes out at the bill line's unit cost (movement `purchase_return`,
  linked); refused if it would take reserved stock or go negative.
- Amounts: bill line taxable per unit and GST × qty, rounded like bills;
  the full-return rule as above.
- Journal (`source_type='debit_note'`): Dr 1400 Vendor Advances (party =
  vendor) / Cr 1200 (stock value removed), Cr 1300–1303 (GST), difference
  between taxable and stock value to 5200, ± 4900.
- Money: a `VendorPayment` of new kind `debit_note` (mode NULL) applied to the
  bill up to its due (existing move: Dr 2000 / Cr 1400); the rest stays as
  the supplier advance, usable on their next bill.
- Cancel mirrors the credit note (stock back in at the same cost, serials →
  `in_stock`). Bill can't be cancelled while it has a confirmed debit note.
- PDF "Debit Note" to send to the supplier.

### Everywhere else
- Customer / vendor ledgers, Receivables / Payables, Journals, Business
  summary and the Stock in/out report pick these up from the books and
  movements; ledger rows read "Credit note CN/…" / "Debit note DN/…".
- Lists: Sales → Credit notes, Purchases → Debit notes (filters: status,
  party, date; search number / invoice number).

## Non-goals
Credit/debit notes without goods (price corrections — the existing settle
covers discounts), returns against cancelled or draft documents, refunds
*from* a supplier in cash (the debit-note balance stays as an advance;
follow-up), e-invoice / IRN, GSTR filing.

## Anti-goals
Output GST or stock changing without a numbered document; a return larger than
what was sold/bought; money double-counted between the credit note and the
invoice due; Debit/Credit wording on screens other than the document names.

## Approaches
- **Credit as a payment-like credit (chosen)** — the note's money becomes a
  `credit_note` / `debit_note` kind payment applied to the invoice/bill. All
  existing due, ledger, advance, refund and move logic works unchanged.
- Separate "credited" column on invoices — every due/summary/ledger query
  would need changing and leftover credit would need its own machinery.
  Rejected.

## Permissions
New modules `credit_notes` and `debit_notes` (view, create, delete):
credit notes — Admin, Sales Manager (view/create/delete), Accountant (view,
create); debit notes — Admin, Purchase Manager (view/create/delete),
Accountant (view, create). Confirm needs create, cancel needs delete.

## Migration
`0028`, down_revision `0027`: tables `credit_notes`, `credit_note_lines`,
`debit_notes`, `debit_note_lines`; `stock_movements.credit_note_id`,
`debit_note_id`; serial links (`credit_note_line_id`,
`returned_by_debit_note_line_id`); payment kinds + `credit_note_id` /
`debit_note_id` on the payment tables (CHECK: mode NULL only for opening /
note kinds); doc types `CN`, `DN`; permissions and grants.

## Left to the builder
Screen layouts (mirror invoice/bill editors), PDF layout (mirror the tax
invoice template), list page sizes.
