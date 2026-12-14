# How to check the new accounting work (14 Dec 2026)

This guide walks you through everything built while you were away: where to click, what to type, and what you should see. Each section ends with a short "If something looks wrong" note.

Built in this stretch:
1. Business summary
2. Stock adjustments and the Stock in/out report
3. Customer returns (credit notes) and returns to suppliers (debit notes)
4. GST: the monthly GST report and recording GST paid to the government
5. Cash & bank report

---

## 0. Before you start: run the new version safely

**Where the work is.** All of it is on a separate branch, `feat/accounting-rounds`, in two extra folders next to your usual ones:
- `erp-api-rounds` (the server)
- `erp-crm-rounds` (the screens)

Your usual `erp-api` / `erp-crm` folders and your normal database were **not changed**. Nothing is merged or pushed.

**Use a copy of your data, not the real one.** The new version adds three database changes (0027 stock adjustments, 0028 credit/debit notes, 0029 GST payments). I tested on a copy called `erp_rounds`, made from the backup `erp-api/var/backups/erp-before-0026-2026-12-14.dump`. To check the screens yourself, point the new server at that copy:

First **stop your usual API and CRM** (the screens always talk to the server on port 8000). Then:

```bash
cd erp-api-rounds
uv run alembic -x url=postgresql+psycopg://erp:erp@localhost:5434/erp_rounds upgrade head
DATABASE_URL=postgresql+psycopg://erp:erp@localhost:5434/erp_rounds uv run uvicorn app.main:create_app --factory --reload --port 8000
```

```bash
cd erp-crm-rounds
pnpm dev
```

Open http://localhost:5173 and log in as admin as usual. When you're done, stop these two and start your usual ones again.

> **One thing to know before merging later.** The bank-accounts work (database change 0026) was done in another session and isn't committed yet. My changes start from 0025. When both are merged, one small "join" step is needed so the two lines of database changes meet. I'll do that when you say merge. Until then, please don't run the new version against your real database.

**Easy way to undo anything you try:** every document here can be cancelled (with a reason), and a cancel puts back the stock and money exactly. Or simply drop the `erp_rounds` copy and restore it again from the backup.

---

## 1. Business summary

**Where:** Accounts → **Business summary**. Only people with "Reports: view" see it; Admin and Accountant have it.

**What you should see:**
- Four tiles:
  - **Customers owe you**
  - **You owe suppliers**
  - **GST**: to pay this month, or credit carried forward
  - **Cash & bank**
  Each tile opens its own list.
- **GST by month**: one row per month of this financial year, with columns Collected on sales · Paid on purchases · Paid to government · To pay / Credit.
- **Cash & bank — recent**: the latest money in and out, with a **See all** link to the Cash & bank report.

**Check it:**
1. Note "Customers owe you". Open Sales → Receivables. The total there should be the same number.
2. Note "You owe suppliers". Purchases → Payables should match.
3. Record a ₹100 cash receipt (Sales → Payments → New). Cash & bank should go up by ₹100, and Customers owe you should go down by ₹100 if you applied it to an invoice.

**If something looks wrong:** take a screenshot of the tile and of the matching list. They read from the same accounting entries, so a difference points to one specific document.

---

## 2. Stock adjustments

For stock that changes without a purchase or sale: damaged, lost, found, or a count that didn't match.

**Where:** Inventory → **Adjustments** → **New adjustment**.

**Reasons:** Count correction · Damaged / written off · Lost / stolen · Found · Other.

**Try it:**
1. New adjustment → reason **Found** → pick a product → quantity **+1**. The cost is filled in from the product's average cost; you can change it. Save, then **Confirm**.
2. You get a number like `SA/26-27/00001`. Inventory shows that product's stock up by 1.
3. Open the adjustment. "Accounting entries" shows stock value going up against "Inventory Adjustments".
4. **Cancel** it, giving a reason. Stock goes back down by 1.

**Rules to expect:**
- Taking out more than you have is refused.
- Serial-numbered products: you pick which serial numbers are damaged or lost. Those serials then show **"Written off (damaged)"** on Inventory → Serial numbers, and can't be sold.
- The adjustment date can't be in the future, and can't be before the start of the previous financial year.
- A cancel needs a reason.

---

## 3. Stock in/out report

**Where:** Inventory → **Stock in/out**.

**What you should see:** for each product in the chosen period:
- Opening
- In (purchases, opening stock, found, customer returns)
- Out (sales, damaged/lost, returns to supplier)
- Closing

Each figure is shown as quantity and value. You can choose:
- a period: This month, Last month, This FY, or Custom;
- a search term, and a category;
- **Download CSV**.

**Check it:** for any product, Opening + In − Out = Closing. Click a product to see its history, which can be filtered by type. Adjustments, credit notes and debit notes each link to their document.

---

## 4. Customer returns: credit notes

**Where:**
- Open an issued invoice → **Return goods**.
- Or Sales → **Credit notes**.

**Try it:**
1. Open an issued invoice → **Return goods**. Each line shows how much can still be returned.
2. Enter the quantity returned, and for each line choose:
   - **Back in stock**, if the goods are fine to resell; or
   - **Damaged / defective**, which leaves them out of stock.
   For serial-numbered items, tick which serial numbers came back.
3. Save, then **Confirm**. You get `CN/26-27/00001`. The amounts are worked out with the same GST as the invoice.
4. **Download PDF** prints the credit note.

**What happens to the money:**
- The credit note is first used against that invoice's unpaid amount.
- If the invoice was already paid, the extra becomes **customer credit**. You can use that credit on another invoice, or refund it (Sales → Payments shows a row for the credit note).
- The invoice page gets a **Returns** card listing its credit notes.

**What I checked on the copy:** a full return of `INV/26-27/00002` (₹1,770) gave `CN/26-27/00001` for ₹1,770: taxable ₹1,500, CGST ₹135, SGST ₹135. The invoice's due amount went from ₹1,770 to ₹0, and the item went back into stock. Cancelling the credit note brought the due amount back to ₹1,770.

**Rules to expect:**
- You can't return more than was sold, less anything already returned.
- A credit note **can't be cancelled once its credit has been used on another invoice**, and the message tells you so. Undo that use first.

---

## 5. Returns to suppliers: debit notes

**Where:**
- Open a confirmed purchase bill → **Return to supplier**.
- Or Purchases → **Debit notes**.

**Try it:**
1. On a bill → **Return to supplier** → enter the quantity, and pick serial numbers if the product has them. Save, then **Confirm**. You get `DN/26-27/00001`, and the stock goes down.
2. **Download PDF** prints the debit note to send to the supplier.

**What happens to the money:**
- The debit note first reduces what you owe on that bill.
- If the bill was already paid, the extra becomes **supplier advance**, which is used automatically on the next bill from that supplier.

**Rules to expect:**
- You can't send back stock you no longer have, for example if it has already been sold.
- A full return doesn't include the bill's freight or other charges.

**Known limitation (my call — tell me if you need it):** goods a customer returned as **Damaged / defective** never went back into stock, so they can't be sent to the supplier on a debit note. If you return faulty goods to suppliers often, we can add a separate flow for that.

---

## 6. GST report and GST payments

**Where:** Accounts → **GST**.

**What you should see:**
- A **Month / Quarter / Financial year** choice and a month picker.
- At the top: **To pay**, or **Credit carried forward**.
- A table for CGST · SGST · IGST · Cess, with three columns:
  - **Collected on sales**: GST on your invoices, minus credit notes.
  - **Paid on purchases**: GST on bills, minus debit notes. This is your input credit.
  - **Paid to government**: what you recorded as paid for that month.
- Credit brought forward / To pay / Credit carried forward.
- **Documents**: every invoice, credit note, bill, debit note and GST payment behind the numbers, grouped Sales / Purchases / Payments, with party, GSTIN and amounts. A cancelled document shows twice: once as itself, and once as a minus row in the month it was cancelled.
- **Download CSV** to share with your accountant.

**Record a GST payment:**
1. **Record GST payment**. "For month" defaults to last month and "Paid on" defaults to today.
2. Choose the mode (cash, UPI, bank transfer or cheque), and enter the challan number as the reference.
3. Enter CGST, SGST and IGST. Save. You get `GSTP/26-27/00001`.
4. That month's **To pay** goes down by the amount you entered. Cash or bank goes down too.
5. **Cancel** (with a reason) undoes it. The undo shows up in reports as a row starting **"Cancelled:"**.
6. The **GST payments** card lists payments *for* the months you're viewing (not by the day paid). People who can see reports but not GST payments (e.g. Sales Manager) see the report without this card.

**What I checked on the copy:** December showed *To pay ₹132.10* (credit brought forward ₹3,905.70 from November). Recording `GSTP/26-27/00001` for December — CGST ₹50 + SGST ₹50, cash — made it *To pay ₹32.10*; the Cash & bank report went from closing ₹12,700 to ₹12,600 with a "GST paid" row of ₹100. Cancelling brought both back (₹132.10 and ₹12,700), with a "Cancelled: GST payment GSTP/26-27/00001" money-in row.

**How the month-by-month works:** if a month ends with more input credit than GST collected, the extra is carried into the next month — including from March into April of the next year. A month where you owe GST doesn't borrow from later months. The same rule drives the Business summary's GST tile, so the two always agree. Credit is pooled across CGST, SGST and IGST here; the exact set-off order is worked out when you file.

**Check it:** compare one month's "Collected on sales" with the GST on that month's invoices, minus credit notes. For a quick check, use the documents list or its CSV.

**Rules to expect:**
- A payment can't be for a future month.
- "Paid on" can't be before the month it is for, or in the future.
- At least one amount must be more than 0.
- Cess has no field: you don't collect cess on sales, so there is nothing to pay.

---

## 7. Cash & bank report

**Where:** Accounts → **Cash & bank**, or **See all** on the Business summary.

**What you should see:**
- **Account:** Both (the default), Cash, or Bank.
- **Period:** This month (the default), Last month, This FY, or Custom (up to today).
- Four tiles: **Opening balance · Money in · Money out · Closing balance**.
- **Where money came from / went**:
  - Receipts from customers
  - Refunds to customers
  - Payments to suppliers
  - GST paid
  - Other
  Each with In and Out amounts.
- Every movement in date order: Date · What (click to open the document) · Party · Cash/Bank · In · Out · Running balance.
- **Download CSV**.

**Check it:**
1. Opening + Money in − Money out = Closing.
2. The closing balance for "This month" should match the Cash & bank tile on the Business summary.
3. Record a cash receipt and refresh the page. It appears as a new row under Money in.

> Bank is one combined "Bank" account for now. The report doesn't yet split money by each of your bank accounts, because receipts and payments don't yet record which bank account they used.

---

## 8. Who can see what

| Screen | View | Create / confirm | Cancel |
|---|---|---|---|
| Business summary, GST report, Cash & bank | Admin, Accountant, Sales Manager | — | — |
| Stock in/out | anyone with Inventory: view | — | — |
| Adjustments | Admin, Accountant, Purchase Manager, Inventory Manager | Admin, Purchase Manager, Inventory Manager | Admin only |
| Credit notes | Admin, Sales Manager, Accountant | same | Admin, Sales Manager |
| Debit notes | Admin, Purchase Manager, Accountant | same | Admin, Purchase Manager |
| GST payments | Admin, Accountant | Admin, Accountant | Admin, Accountant |

You can change any of these under Settings → Roles.

---

## 9. Calls I made on my own (please glance over)

- Business summary sits under Accounts, not on the dashboard, as you asked.
- **Credit notes and debit notes**:
  - Money from a note is applied to its own invoice or bill first; anything left becomes customer credit or supplier advance.
  - A credit note whose credit is already used elsewhere can't be cancelled.
  - A full return on a debit note leaves out the bill's freight and other charges.
  - Damaged goods returned by a customer can't go back to the supplier (above).
- **Stock adjustments**:
  - The cost of "Found" or "Count correction (+)" stock defaults to the product's average cost.
  - Written-off serial numbers are marked and can't be sold.
- **GST**:
  - A payment counts in the month it's **for**, not the day it was paid.
  - Future-dated bills don't count until their date.
  - Output cess is always 0.
- **Cash & bank**:
  - The row list stops at 5,000 entries, and the page says so. The totals still cover everything.

## 10. Left for later

- Returning damaged goods to suppliers.
- Splitting the bank balance per bank account.
- Small accounting tidy-ups noted in each plan's "Follow-ups" (`erp-api-rounds/docs/superpowers/plans/`).
- Merging everything once you're happy (with the 0026 join step).

## 11. Test results

- **Server tests:** 1,319 passed, 2 skipped (run 14 Dec 2026 on the final code).
- **Screen tests:** 765 passed; build OK; lint 0 errors.
- **On the copy of your data (`erp_rounds`):** all three database changes applied; the accounting check (`scripts/backfill_journals.py --dry-run`) is balanced at ₹1,63,946.20 on both sides. The worked examples above (adjustment, credit note, GST payment) were each done and then cancelled, so the copy is back where it started apart from the cancelled documents.
- Every piece of work had its own review, then a final review per round; all findings were fixed and re-checked.
