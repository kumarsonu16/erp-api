# GST Tax Invoice Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Bill confirmed sales orders with GST tax invoices — partial, serial-picked, draft → issued (gapless number, stock out) → cancellable — with a tax invoice PDF and bank details.

**Architecture:** New `app/invoices/` package (models, service, router, PDF template) beside `app/sales/`, reusing `app/sales/tax.py`, `app/sales/reservations.py`, `app/inventory/service.py` stock functions, `app/numbering.next_number("tax_invoice", date)` and the WeasyPrint loader in `app/sales/pdf.py`. One migration (0022). CRM gets an invoice editor launched from the order, an invoices list/detail, order-detail additions and bank fields.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, pytest + testcontainers, Jinja2 + WeasyPrint; React 19/TS, TanStack, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-05-gst-tax-invoice-design.md`

## Global Constraints
- Invoices only from an order; invoice lines copy description, HSN (else product's current HSN), unit, rate, discount, GST % and `gst_rate_manual` from the order line — never editable on the invoice.
- Statuses: invoice `draft | issued | cancelled`; order adds `partly_invoiced | invoiced | closed`. **Open orders** = `confirmed` + `partly_invoiced` everywhere `confirmed` meant "holds reservations / editable after confirm / top-up / open orders on product / invariant".
- Number only on issue: `next_number(db, "tax_invoice", invoice_date)` → `INV/26-27/00001`; a rolled-back issue consumes nothing. One `draft` per order (partial unique index).
- Lock order on issue/cancel/close: **order row → invoice row → balances sorted by product id (FOR UPDATE) → serial units sorted by id (FOR UPDATE)**.
- Invariants after every path: Σ `reserved_qty` of open-order lines == MAIN `stock_balances.reserved` (`tests/helpers_sales.assert_reservation_invariant`); stock never changes without a movement; `invoiced_qty <= qty`; `reserved_qty <= qty - invoiced_qty`; a serial unit is `sold` on at most one issued invoice.
- Copy (exact):
  - Order blocked by draft: `Finish or delete the draft invoice first`
  - No HSN at issue: `Line {n}: {product} has no HSN code — add it on the product`
  - Serial count: `Line {n}: pick {qty} serial number(s) for {product}`
  - Serial not available: `Serial {serial} is not in stock`
  - Too much: `Line {n}: only {can} can be invoiced now`
  - Date: `Invoice date can't be before {dd-mm-yyyy} (last issued invoice)` / `Invoice date can't be in the future`
  - Cancel warning (CRM): `Cancel only if this invoice hasn't been reported in GSTR-1. Otherwise a credit note is needed (coming later).`
  - Issue confirm (CRM): `This takes the next invoice number and removes the stock.`
- IFSC `^[A-Z]{4}0[A-Z0-9]{6}$` (uppercased); UPI `^[\w.\-]+@[\w]+$`.
- Permissions: create/edit/delete draft, preview, issue → `invoices.create`; reference fields after issue → `invoices.edit`; cancel → `invoices.delete`; list/detail → `invoices.view`; PDF → `invoices.download`; close remaining → `sales.edit`. Seed grants unchanged; add `invoices` to `IN_USE_MODULES`. Cost/margin in API detail for viewers, never on PDFs.
- Migration `0022` (down_revision `0021`); downgrade refuses if any `sales_invoices` row exists. Never run alembic on the dev DB.
- Commands: API `STORAGE_BACKEND=local uv run pytest -q`, `uv run ruff check . && uv run ruff format --check .`, `STORAGE_BACKEND=local uv run python scripts/export_openapi.py openapi.json`; CRM `pnpm gen:api`, `pnpm test && pnpm build && pnpm lint` (lint baseline 8).
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage erp-api `docs/STATUS.md`, `.superpowers/`, erp-crm `.env.example`; don't touch `erp-api/.env`.

## Review Focus
- Issuing when the order line's reservation is smaller than qty (part reserved, part free) and when free stock is held by *another* order's reservation → must not eat the other order's reservation (`remove_stock` guard → 422 "only N can be invoiced now", not 500). Test in Task 3.
- Two concurrent issues of different drafts can't exist (one draft per order) but the same serial on two orders' drafts can: second issue must fail cleanly. Test in Task 3.
- Product HSN or order line edited after the draft was saved: issue re-reads order line values and the product HSN fallback, never stale draft copies. Test in Task 3.
- Cancel after the product's average cost moved: stock returns at the line's `unit_cost`, avg recomputed by `receive_stock`. Test in Task 3.
- Order with a draft invoice: edit / cancel / Reserve-available behaviour (edit+cancel blocked with copy; top-up allowed). Test in Task 2.

---

### Task 1: Schema, models, bank details, open-order statuses

**Files:**
- Create: `alembic/versions/0022_sales_invoices.py`, `app/invoices/__init__.py`, `app/invoices/models.py`
- Modify: `app/company/models.py`, `app/company/schemas.py` (+validation), `app/sales/models.py` (`ORDER_STATUSES`, `RESERVATION_REASONS`, `SalesOrderLine.invoiced_qty`, order close fields), `app/sales/schemas.py` (`OrderStatus`), `app/inventory/models.py` (`MOVEMENT_TYPES` + `sales_cancel`, `StockMovement.sales_invoice_id`), `app/inventory/service.py` (`receive_stock`/`remove_stock` gain `sales_invoice_id: uuid.UUID | None = None`), every `"confirmed"` open-order check in `app/sales/orders.py`, `app/sales/reservations.py`, `app/inventory/router.py:290`, `tests/helpers_sales.py` invariant, `app/rbac/permissions.py` (`IN_USE_MODULES`), `app/db` model registry if any, `openapi.json`
- Test: `tests/test_invoices_schema.py`, `tests/test_company_profile.py`, existing sales tests stay green

**Interfaces:**
- Produces: models `SalesInvoice`, `SalesInvoiceLine`, `SalesInvoiceLineSerial` (fields exactly as the spec's Data section); `INVOICE_STATUSES = ("draft","issued","cancelled")`; `OPEN_ORDER_STATUSES = ("confirmed","partly_invoiced")` in `app/sales/models.py`; reasons `invoice`, `invoice_cancel`; company fields `bank_account_name, bank_name, bank_account_number, bank_ifsc, bank_branch, upi_id, invoice_terms`.

- [ ] **Step 1: Failing tests** — migration up/down/up (tables, partial unique draft index, constraints `invoiced_qty <= qty` and `reserved_qty <= qty - invoiced_qty` reject bad rows; downgrade refuses with an invoice row); company PUT accepts/uppercases IFSC, rejects `ABCD1234567` (422) and bad UPI; a `partly_invoiced` order's reserved lines count in `assert_reservation_invariant` and in product "open orders"; Reserve available works on `partly_invoiced`.
- [ ] **Step 2: Run** them — FAIL.
- [ ] **Step 3: Implement**; replace `== "confirmed"` open-order checks with `in OPEN_ORDER_STATUSES` (keep `confirm()` setting `"confirmed"`).
- [ ] **Step 4: Run** full suite + ruff — pass; regenerate openapi.
- [ ] **Step 5: Commit** `feat(api): sales invoice schema, bank details, open order statuses`.

### Task 2: Draft invoices (create, edit, delete, preview, list, detail) and order view

**Files:**
- Create: `app/invoices/schemas.py`, `app/invoices/service.py`, `app/invoices/router.py`
- Modify: `app/main.py` (router), `app/sales/orders.py` (line view `invoiced_qty`, `remaining_qty`, `can_invoice_now`; order view `invoices: [{id, number, status, invoice_date, grand_total}]`, `invoiced_total`, `open_draft_invoice_id`; edit/cancel blocked while a draft exists; invoiced-line locks), `app/sales/http.py` (`KNOWN_ERRORS` if used), `openapi.json`
- Test: `tests/test_invoices_drafts.py`, `tests/test_sales_orders*.py` additions

**Interfaces:**
- Consumes: Task 1 models; `tax.compute(lines, intra_state, include_gst=True)`; order's `place_of_supply`/`seller_state_code`.
- Produces:
  - `InvoiceLineIn {sales_order_line_id: UUID, qty: Decimal(gt 0, 3 dp), serial_unit_ids: list[UUID] = []}`; `InvoiceIn {invoice_date: date | None, transporter_name, vehicle_number, notes, terms (≤5000), lines: list[InvoiceLineIn] (1..500)}`; omitted `terms` on create → company `invoice_terms`.
  - `InvoiceView` (header + lines with `serials: [{id, serial, imei}]`, `cost`, `margin_pct`, order number, `warnings`), `InvoiceRow` for the list.
  - Service: `create_draft(db, actor, order, data) -> SalesInvoice`, `update_draft(...)`, `delete_draft(...)`, `preview(db, order_id, data) -> dict`, `invoice_view(db, inv) -> dict`, `list_invoices(db, *, status, customer_id, date_from, date_to, q, page, page_size)`; `can_invoice_now(line, balance) = min(qty - invoiced_qty, reserved_qty + available(balance))` (0 for non-open orders).
  - Routes per the spec's API section (paths, permissions as in Global Constraints).

- [ ] **Step 1: Failing tests:** create draft from a confirmed order (number null, totals = tax module, lines copy order values, HSN falls back to product, `gst_rate_manual` copied); second draft on same order → 409 `Finish or delete the draft invoice first`; qty > remaining → 422 with loc `body.lines[i].qty`; serialized non-whole qty → 422; serial of another product → 422; line from another order → 422; draft on draft/cancelled/invoiced/closed order → 409; omitted terms take company `invoice_terms`; PUT replaces lines; DELETE removes; preview totals equal saved totals; list filters + q on number/customer/order number; detail shows cost/margin; order view shows invoiced/remaining/can_invoice_now and `open_draft_invoice_id`; order PUT and cancel with a draft → 409 copy; Reserve available still works; permissions (Sales Executive 403 on create; Accountant can GET, 403 on create).
- [ ] **Step 2: Run** — FAIL.
- [ ] **Step 3: Implement** (mirror `app/sales/router_orders.py` patterns: errors, audit `sales_invoice.created/updated/deleted`, pagination shape).
- [ ] **Step 4: Run** full suite + ruff; regenerate openapi.
- [ ] **Step 5: Commit** `feat(api): draft sales invoices from orders`.

### Task 3: Issue, cancel, close remaining

**Files:**
- Modify: `app/invoices/service.py`, `app/invoices/router.py`, `app/sales/orders.py` (`close_order`, status recompute helper `recompute_status(order, lines)`), `app/sales/router_orders.py` (`POST /sales-orders/{id}/close`), `app/serials/` (helpers to mark sold / back in stock if cleaner), `openapi.json`
- Test: `tests/test_invoices_issue.py`, `tests/test_invoices_cancel.py`, `tests/test_sales_close.py`

**Interfaces:**
- Consumes: Task 2 service; `set_line_reserved(db, actor, line, new_reserved, reason, balances=…)`; `lock_balances`; `remove_stock(..., movement_type="sales_dispatch", sales_invoice_id=…)`; `receive_stock(..., movement_type="sales_cancel", sales_invoice_id=…)`; `require_profile_ready`; `next_number`.
- Produces: `issue(db, actor, inv, invoice_date: date | None) -> SalesInvoice`; `cancel(db, actor, inv, reason: str) -> SalesInvoice`; `update_references(db, actor, inv, data)` for issued invoices (IRN, ack no/date, e-way no/date, transporter, vehicle, notes); `close_order(db, actor, order, reason) -> SalesOrder`. Audit actions `sales_invoice.issued/cancelled/references_updated`, `sales_order.closed`.

- [ ] **Step 1: Failing tests:**
  - Issue: number `INV/26-27/00001` then `00002`; draft never numbered; forced failure after `next_number` (e.g. bad serial) leaves the next issue at the same number; stock −qty with `sales_dispatch` movement carrying `sales_invoice_id` and `unit_cost` = avg cost; line `unit_cost` stored; reservation reduced first (`invoice` reason), then free stock; free stock held by another order's reservation not taken → 422 `Line 1: only N can be invoiced now`; serial count wrong → 422 copy; serial sold/not in stock → 422 `Serial X is not in stock`; serials become `sold` with customer and `sold_at`; HSN missing → 422 copy; HSN added on product after draft → issue succeeds with it; order line rate edited after draft → issue uses order line rate (draft lines refreshed); date rules (before last issued → 422 copy; future → 422; 31-03 in previous FY allowed and numbered in that FY's series); order status partly_invoiced → invoiced; invariant holds; profile not ready → 422; issue of issued/cancelled → 409.
  - Concurrency: two sessions issue invoices of two orders picking the same serial → exactly one succeeds (threads + separate sessions, like the existing reservation concurrency test).
  - Cancel: reason required (422); stock back via `sales_cancel` at line `unit_cost` (avg recomputed even if avg moved since); serials `in_stock`, customer/sold_at cleared; `invoiced_qty` reduced; re-reserved `min(qty, available)`; closed order reopened to `partly_invoiced`/`confirmed`; draft cancel → 409 (use delete); invariant holds.
  - References: PUT on issued invoice with `invoices.edit` changes only IRN/e-way/transport/notes; lines/qty in body → 422; without permission 403.
  - Close remaining: only `partly_invoiced` (else 409), reason required, releases reservations, status `closed`, can_invoice_now 0, new draft refused 409; order totals unchanged.
- [ ] **Step 2: Run** — FAIL.
- [ ] **Step 3: Implement** with the Global Constraints lock order.
- [ ] **Step 4: Run** full suite + ruff; regenerate openapi.
- [ ] **Step 5: Commit** `feat(api): issue and cancel sales invoices, close remaining`.

### Task 4: Tax invoice PDF

**Files:**
- Create: `app/invoices/templates/tax_invoice.html` (extends `app/sales/templates/base.html` or shares its styles)
- Modify: `app/invoices/pdf.py` or `app/sales/pdf.py` (`render_invoice_pdf(db, inv, copy)` reusing `_html_cls`, `format_inr`, `amount_in_words`), `app/invoices/router.py` (`GET /sales-invoices/{id}/pdf?copy=`), `openapi.json`
- Test: `tests/test_invoices_pdf.py` (pypdf text)

**Interfaces:** `copy: Literal["original","duplicate","triplicate"] = "original"` → labels `Original for Recipient` / `Duplicate for Transporter` / `Triplicate for Supplier`. Filename `INV-26-27-00001.pdf`, draft `INV-DRAFT.pdf`, `Content-Disposition: attachment`.

- [ ] **Step 1: Failing tests:** text contains `Tax Invoice`, copy label per `copy`, invoice number/date, order number, bill-to GSTIN, ship-to, `Place of supply`, `Reverse charge: No`, `S/N:` with the serials, HSN, tax summary (CGST/SGST intra, IGST inter), round off, amount in words, bank details + UPI when set and absent when not, IRN/e-way when set, `Authorised Signatory`; `DRAFT` banner on draft, `CANCELLED` on cancelled; no cost/margin text; 503 copy when the engine is missing (reuse existing pattern); permission `invoices.download`.
- [ ] **Step 2–4:** run (FAIL) → implement → full suite + ruff, openapi.
- [ ] **Step 5: Commit** `feat(api): tax invoice PDF`.

### Task 5: CRM — bank details, order detail additions, nav

**Files:**
- Modify: `src/routes/settings/company.tsx` (+ `src/api/company.ts`), `src/routes/sales/orders/detail.tsx`, `src/routes/sales/orders/StatusBadge.tsx`, `src/routes/sales/orders/index.tsx`/`search.ts` (status filter values), nav component, `src/api/schema.d.ts` (`pnpm gen:api`)
- Test: company and orders tests

**Interfaces:** order detail shows per line Invoiced / Remaining; "Invoiced ₹X of ₹Y"; Invoices section (number or `Draft`, date, total, status badge, link to `/sales/invoices/$id`); buttons: **Create invoice** (`invoices.create`, open order, no draft) → `/sales/invoices/new?order=<id>`; **Open draft invoice** when `open_draft_invoice_id`; **Close remaining** (`sales.edit`, `partly_invoiced`; dialog with required reason); Edit/Cancel order hidden when a draft exists or anything is invoiced (Cancel only when nothing invoiced). Status badges for `partly_invoiced` ("Partly invoiced"), `invoiced`, `closed`. Nav: Sales → Invoices (`invoices.view`).

- [ ] **Step 1: Failing tests** for each of the above (bank fields save with IFSC uppercase and inline errors from 422).
- [ ] **Step 2–4:** FAIL → implement → `pnpm test && pnpm build && pnpm lint`.
- [ ] **Step 5: Commit** `feat(crm): bank details and invoicing on sales orders`.

### Task 6: CRM — invoice editor with serial picker

**Files:**
- Create: `src/routes/sales/invoices/editor.tsx` (routes `/sales/invoices/new?order=` and `/sales/invoices/$id/edit` for drafts), `src/components/sales/SerialPicker.tsx`, `src/api/invoices.ts` if the codebase uses per-module API helpers
- Modify: route tree
- Test: `src/routes/sales/invoices/invoices.test.tsx`, `src/components/sales/SerialPicker.test.tsx`

**Interfaces:** rows per open order line: product, ordered, invoiced, remaining, can invoice now, **Qty to invoice** (default `can_invoice_now`, 0 = skip, max remaining), **Serials** for serialized products (SerialPicker: searches `GET /api/crm/serials?product_id=&status=in_stock&q=`, multi-select chips, shows `n of qty picked`, blocks Save/Issue unless exactly qty); header: invoice date, transporter, vehicle, notes, terms; totals from `POST /sales-invoices/preview` (reuse `useServerPreview`, `TotalsPanel`, `WarningsList`, `ErrorNote`); Save draft (POST/PUT) → detail; Issue (save then `POST …/issue` behind ConfirmDialog with the exact confirm copy) → detail. Lines with qty 0 are not sent; at least one line required.

- [ ] **Step 1: Failing tests:** pre-fill from order; serialized row needs exact picks; preview body shape; 422 field errors mapped to rows; issue confirm flow; edit draft loads its lines and serials.
- [ ] **Step 2–4:** FAIL → implement → `pnpm test && pnpm build && pnpm lint`.
- [ ] **Step 5: Commit** `feat(crm): sales invoice editor with serial picking`.

### Task 7: CRM — invoices list and detail

**Files:**
- Create: `src/routes/sales/invoices/index.tsx`, `src/routes/sales/invoices/detail.tsx`, `src/routes/sales/invoices/search.ts`, `src/routes/sales/invoices/StatusBadge.tsx`
- Test: `src/routes/sales/invoices/invoices.test.tsx`

**Interfaces:** list columns Number (or `Draft`), Date, Customer, Order, Total, Status; filters status, customer, date range, search (URL search params like orders list). Detail: header, bill/ship-to, lines with `S/N` chips, cost/margin columns, totals; actions by status and permission — draft: Edit, Issue (confirm copy), Delete; issued: Edit references (dialog: IRN, ack no/date, e-way no/date, transporter, vehicle, notes; `invoices.edit`), Cancel (`invoices.delete`, dialog with the exact GSTR-1 warning and required reason), PDF with copy select (Original/Duplicate/Triplicate; `saveBlob`/`pdfName`); link back to order.

- [ ] **Step 1: Failing tests** for list filters/rows, each action's visibility by status/permission, cancel needs reason and shows warning, references save, PDF request uses `copy`.
- [ ] **Step 2–4:** FAIL → implement → `pnpm test && pnpm build && pnpm lint`.
- [ ] **Step 5: Commit** `feat(crm): sales invoices list and detail`.

### Task 8 (controller): manual check and wrap-up
- Rehearse 0022 on a copy of the dev DB (backup first), run the full flow on a copy (bank details, partial invoice of a serialized and a quantity product, PDF copies, cancel, close remaining), then migrate the dev DB, update STATUS.md (uncommitted), fill Execution notes and Follow-ups below.

## Execution notes
- Built subagent-driven, 7 tasks with a review after each, then a whole-branch review per side (API, then CRM + seams) and one fix wave each. API: 66b93c3, ae639ab, 6319184, c6d667e, 2fa3d9e, 310ce20 (review fixes), 9bc633f (movement invoice refs, clearer GSTIN message). CRM: 8511eaf, f43a4ed, 3c37845, f52d3f1, 70d2940, 22fcd4e.
- Rulings beyond the spec: draft `invoice_date` is nullable and is sent only when chosen (issue uses body date, else stored date, else today); customer snapshot/ship-to refreshed from the master at draft and at issue, GSTIN state ≠ place of supply → 422; invoice date limited to the current or previous FY; `seller_snapshot` stored at issue and used by the PDF; serial edits/deletes blocked on units on issued or draft invoices; reference edits split onto `PUT /sales-invoices/{id}/references`; PDF available for drafts (original only) and cancelled invoices.
- Owner approved the five screen mockups before the CRM tasks.
- 0022 rehearsed on a copy, dev DB migrated (backup `devdb-pre-0022.dump`). Full flow run on a throwaway copy: bank details, partial invoice of a serialized (2 of 3) and a quantity product (4 of 10), draft/second-draft/HSN guards, issue (INV numbering, serials sold, stock and reservations), three PDF copies, references, cancel (stock and serials back, order back to confirmed), second invoice, close remaining (reservation released). Copy dropped.
- Tests at the end: API 902 passed, 2 skipped; CRM 472 (every file green; the full run times out randomly on a busy machine).

## Follow-ups
- Customer payments next (advances against orders, applied to invoices).
- Credit notes for invoices already reported in GSTR-1; e-invoice/e-way generation (IRN fields are manual now).
- CRM minors: editor's order link and inventory detail links ignore sales.view/invoices.view; preview error "Line N" not mapped to order line numbers; open-draft redirect reads the cached order only.
- A partly invoiced order whose customer GSTIN state changed can only be closed and re-ordered (message says so).
- Customer bill-to shows no address when the customer master has none — nothing warns at invoice time.
