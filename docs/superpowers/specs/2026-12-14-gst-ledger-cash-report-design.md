# GST ledger (round 6) and Cash in/out report (round 7) — design

Date: 2026-12-14. Status: owner delegated the design ("do the remaining
rounds by yourself", 2026-12-14); every decision is **my call** unless marked.
Owner's earlier words: round 7 is "a simple report, not a formal cash flow
statement". Branch `feat/accounting-rounds`. Both are read-mostly reports on
the journals, so one spec and one plan.

## Round 6 — GST ledger (Accounts → GST)

### Why
The owner needs to know, per month, how much GST was collected, how much was
paid on purchases, what is left to pay, and which documents make up those
figures — and to record the GST actually paid to the government so "to pay"
becomes true after payment.

### Goals
- Page **Accounts → GST** (`reports.view`). Period: month picker (default this
  month) or quarter or FY.
- Summary per head (CGST, SGST, IGST, Cess): Collected on sales (output, net
  of credit notes) · Paid on purchases (input, net of debit notes) · Paid to
  government · Credit brought forward · To pay / Credit carried forward. Same
  rule as the Business summary, extended with payments: available =
  collected − paid on purchases − credit in − paid to government.
  Credit is pooled across heads (simple; my call — exact cross-head set-off
  order is an accountant's job at filing time; a note on the page says so).
- Document list for the period: Date · Document (Invoice / Credit note / Bill /
  Debit note / GST payment, with number and link) · Party · GSTIN · Taxable ·
  CGST · SGST · IGST · Cess · Total, grouped "Sales" / "Purchases" /
  "Payments", from journal lines on 21xx / 13xx joined to their source
  documents. CSV download of the list.
- **Record GST payment** (`gst.create`): month it is for, date paid, mode
  (cash / bank modes as customer payments), reference (challan no.), amounts
  per head; number `GSTP/26-27/00001` (doc type `gst_payment`). Journal
  (`source_type='gst_payment'`): Dr 2100/2101/2102 (and cess output if any)
  / Cr 1000 or 1010. Cancel (reason, `gst.delete`) reverses.
- Business summary GST tile and "GST by month" subtract GST payments
  (column "Paid to government" added).

### Non-goals
GSTR-1/3B JSON, e-invoicing, reverse charge, TDS/TCS, cross-head set-off
journals, interest/late fee.

## Round 7 — Cash in/out (Accounts → Cash & bank)

### Goals
- Page **Accounts → Cash & bank** (`reports.view`). Period (This month default,
  Last month, This FY, Custom); account: Cash / Bank / Both.
- Header: Opening balance · Money in · Money out · Closing balance.
- Rows from journal lines on 1000/1010 in the period, oldest first: Date ·
  What (Receipt RCPT/…, Payment VPAY/…, Refund …, GST payment GSTP/…, Opening
  …) · Party · Cash/Bank · In · Out · Running balance. Rows link to their
  documents. CSV download.
- "Where money came from / went" small totals by kind (Receipts from
  customers, Refunds to customers, Payments to suppliers, GST paid, Other).
- The Business summary's "Cash & bank — recent" gets a "See all" link here.

### Non-goals
Formal cash-flow statement (operating/investing/financing), bank
reconciliation, multiple bank accounts (one 1010 today), expenses entry.

## Approaches
- **From the journals (chosen)** — same numbers as Journals/ledgers/business
  summary; one query per section.
- From documents — would duplicate the posting rules and drift. Rejected.

## Migration
`0029` (down_revision `0028`): `gst_payments` table, doc type `GSTP`;
`gst` and `reports` already exist as permission modules (`gst` joins
IN_USE_MODULES; Admin, Accountant hold `gst.*` — check seed).

## Left to the builder
Screen layouts (StatGrid + tables like the Business summary), CSV columns.
