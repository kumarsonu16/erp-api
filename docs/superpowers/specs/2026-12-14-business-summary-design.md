# Business summary page — design (short)

Date: 2026-12-14. Status: approved by owner. Branch: `feat/accounting`.

## Why
The owner wants one plain-language place to see where the business stands —
who owes them, whom they owe, GST this month, cash and bank. Owner,
2026-12-14: it must **not** be on the dashboard (that is for daily work);
it's its own section under **Accounts**, opened when someone wants it, and
it includes the two small sections (GST by month, recent cash & bank).

## Goals
- Page **Accounts → Business summary** (`/accounts/summary`), as of today (IST).
- Four tiles:
  1. **Customers owe you** — due and overdue (same figures as Receivables
     totals); opens Sales → Receivables.
  2. **You owe suppliers** — due and overdue (same figures as Payables
     totals); opens Purchases → Payables.
  3. **GST this month** — "₹X to pay" or "₹X credit carried forward".
  4. **Cash & bank** — cash in hand (1000) and bank (1010) balances.
- **GST by month** table: each month of the current FY up to this month —
  Month · Collected · Paid on purchases · To pay · Credit carried forward.
- **Cash & bank — recent**: last 20 journal lines on 1000/1010 — Date ·
  What (document label, e.g. "Receipt RCPT/26-27/00002") · Cash/Bank · In ·
  Out; each row links to its document where the CRM already knows the route.

## GST rule (from the books)
Per month m: collected = Σ(credit − debit) on 2100/2101/2102 dated in m;
paid on purchases = Σ(debit − credit) on 1300/1301/1302/1303 dated in m;
net = collected − paid. Running credit: start of FY credit = max(0, −Σ all
GST lines before the FY start) (i.e. input exceeding output earlier);
each month: available = net − credit_in; to pay = max(0, available);
credit_out = max(0, −available). The tile shows this month's row. Reversals
are just lines in the month they're dated (cancel → negative). GST payments
to the government aren't recorded yet, so "to pay" is before any payment
(shown as a note on the page).

## Non-goals
Full GST ledger (round 6), cash in/out report with periods (round 7), GST
payment entry, multiple bank accounts, export/PDF, charts. Dashboard is
unchanged.

## Anti-goals
Figures that disagree with Receivables / Payables / Journals; Debit/Credit
wording; showing money figures to roles without `reports.view`.

## Approaches
One sensible way: one API endpoint computing from `journal_lines` (and the
existing Payables/Receivables summary helpers for the two party tiles), one
CRM page. Computing from documents was rejected (could drift from the books);
composing in the CRM from existing endpoints isn't possible (no GST / cash
endpoints exist).

## Decided
- `GET /api/crm/business-summary` → { as_of, receivables {due, overdue},
  payables {due, overdue}, gst {month, collected, paid, to_pay,
  credit_carried}, cash {cash, bank}, gst_months [ … same fields per month ],
  recent_cash [ {date, label, source_type, source_id, account: "cash"|"bank",
  money_in, money_out} ] }. Permission `reports.view`; `reports` joins
  IN_USE_MODULES (Admin and Accountant already hold `reports.view`).
- Nav item "Business summary" in the Accounts group (above Journals), gated
  `reports.view`; breadcrumb and command palette entry.

## Left to the builder
Exact tile styling (StatTile/StatGrid primitives), empty states, how
recent-cash labels are built (reuse the Journals `source_label` logic),
which source types get links (same mapping as the Journals screen).
