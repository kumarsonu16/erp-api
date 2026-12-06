# Project status — start here

Last updated: 2026-12-06. Update this file at the end of every feature round.

## Where the work is
- Repos: `erp-api` (FastAPI), `erp-crm` (React), `erp-web` (empty placeholder, Release 2).
- Branch: **`r1a-foundation`** in erp-api and erp-crm holds all work to date (customer payments merged 2026-12-06) (feature branches `feat/invoice-intake`, `feat/ui-redesign`, `integrate/redesign-invoices` were merged into it on 2026-12-06 and can be deleted). **No GitHub remote yet** — add one per repo and `git push -u origin r1a-foundation`.
- Roadmap source: `docs/superpowers/specs/2026-11-29-platform-stack-design.md` ("Revised release order"); full scope in `requirement.md`.
- Each feature has a design in `docs/superpowers/specs/` and a plan in `docs/superpowers/plans/`. Each plan ends with "Execution notes" (decisions) and "Follow-ups".

## Run locally
- API: `cd erp-api && uv run uvicorn app.main:create_app --factory --reload --port 8000` (DB migration head: 0023 — dev DB migrated 2026-12-06).
- CRM: `cd erp-crm && pnpm dev` → http://localhost:5173. Admin login comes from `SEED_ADMIN_*` in `erp-api/.env`.
- Tests: `STORAGE_BACKEND=local uv run pytest -q` + `uv run ruff check .` (984 passed, 2 skipped); `pnpm exec vitest run --dir src && pnpm build && pnpm lint` (577 passed; lint 0 errors — use `--dir src` while the old `.claude/worktrees/ui-redesign` folder exists, plain `pnpm test` picks it up too; on a busy machine add `--testTimeout=30000` or rerun a timed-out file alone).
- After API schema changes: `STORAGE_BACKEND=local uv run python scripts/export_openapi.py openapi.json`, then `pnpm gen:api` in erp-crm.
- Google Drive setup: `docs/google-drive-setup.md`. The Google app is in "Testing", so the Drive token expires every 7 days. To stop that, publish the app "In production", then re-run `scripts/gdrive_connect.py`.

## Done
| Feature | Plan |
|---|---|
| R1a Foundation: auth, RBAC, audit, document numbering, file storage, chart of accounts seed, journals service, CI | `2026-11-29-r1a-foundation.md` |
| Purchase invoice upload → Gemini extraction → review → confirm; vendor matched by GSTIN/PAN or created; stock added (weighted average); duplicate-invoice check | `2026-12-03-invoice-intake.md` |
| Records management: delete draft, cancel confirmed invoice (reverses stock), vendor and inventory view/edit/delete-or-deactivate, Stock renamed to Inventory | `2026-12-03-records-management.md` |
| Purchases usability: icon buttons, manual invoice entry, cancel & correct, list filters (status, search, date presets, custom range), bills stored in Google Drive with links | `2026-12-03-purchases-usability-drive.md` |
| Customer Master: Individual/Company, auto Client ID, multiple numbers, GSTIN → PAN/state/place of supply/registration type, addresses with same-as-billing (legal/trade name and GST status are manual) | `2026-12-04-customer-master.md` |
| Roles & Permissions: roles list, create/rename/delete custom roles, permission matrix per section | `2026-12-04-roles-permissions.md` |
| Masters: Brands, two-level Categories, HSN/SAC with dated GST rates (CRM "Masters" section); products link to brand/category/subcategory/HSN; invoice lines link to HSN, unknown codes auto-created at confirm and flagged "Needs review"; review warnings (not in master, rate mismatch, inactive, malformed); old free-text HSN backfilled; §3.3/§3.5 example categories and brands seeded | `2026-12-04-masters-brands-categories-hsn.md` |
| Serialized products + opening stock: product tracking (quantity / serial numbers) and warranty months, New product form; serials added after confirm on purchase invoice lines and opening stock lines with pending counts, IMEI, vendor warranty expiry; Serial lookup; cancel removes serials (refused if sold); opening stock documents (draft → confirm → cancel, OS/26-27/00001); product search endpoint; Inventory list shows zero-stock products; Purchase Manager gets inventory create/edit (migration 0018) | `2026-12-05-serials-opening-stock.md` |
| Quotation → Sales Order (R1d round 1): Company profile (Settings; no bank details yet), product selling price; quotations with optional GST, server-side CGST/SGST or IGST, round-off, amount in words, statuses with computed expiry, duplicate, PDF (QT/26-27/00001); sales orders from an accepted quote or direct, confirm reserves available stock and shows shortfall, Reserve available, cancel releases, order PDF (SO/26-27/00001); Reserved/Available in Inventory; purchase/opening stock cancel blocked when it would take reserved stock | `2026-12-05-quotation-to-sales-order.md` |
| GST tax invoice from a sales order (R1d round 2): bank details on the company profile; partial invoices per order (draft → issue → cancel, one draft per order), qty prefilled from "Can now", serial numbers picked per unit (sold to the customer, back in stock on cancel), prices exactly as on the order, gapless INV/26-27/00001 taken at issue, stock leaves at issue, order statuses Partly invoiced / Invoiced / Closed with Close remaining, IRN/e-way/transporter fields, invoice PDF (Original/Duplicate/Triplicate, DRAFT/CANCELLED banners, bank details, HSN summary); Sales → Invoices list and detail; product movements link to the invoice (migration 0022) | `2026-12-05-gst-tax-invoice.md` |
| Selling price ↔ Margin % on products (margin on selling price, linked both ways, Margin % column in Inventory); GST % editable per quote/order line (defaults from HSN, "Use HSN rate" reset, mismatch warning, carried through convert/duplicate) | `2026-12-05-margin-and-line-gst.md` |
| UI/UX redesign (CRM only, no API/schema change): design tokens (Inter, #2563EB primary, #101D32 sidebar), shared primitives (buttons, inputs, badges, tables, sheet), grouped collapsible sidebar, header with breadcrumbs + Ctrl/⌘K search, PageHeader/filters/sortable tables/pagination/empty-loading-error states on every list, Orders as reference screen (Has shortfall, More filters, row menus), dashboard with live counts. Merged into `r1a-foundation` with the invoice work; Invoices added to the new nav/search/breadcrumbs and the invoice list/detail/editor restyled on the new primitives. Sorting is client-side on the loaded page; no notifications bell (no backend); HSN effective dates only on HSN detail | — |
| Customer payments (R1d round 3): receipts by cash/UPI/bank transfer/cheque (RCPT/26-27/00001) with proof upload ("Proof missing" until attached), applied to an order as advance and/or to issued invoices, leftover kept as customer credit; advances auto-pay invoices at issue; Close remaining / order cancel / order edit move leftover advance to credit; invoice cancel returns money to the order (or credit if closed); Apply credit / Use credit; refunds from credit (RFND/26-27/00001, oldest receipts first); cancel payment (refused while a refund drew from it) and cancel refund; full move history per payment; receipt and refund voucher PDFs; invoice Paid/Due/Unpaid–Partly paid–Paid, outstanding per invoice and per customer, dashboard Outstanding receivables; Sales → Payments list/detail; Purchase Manager loses payments.view (migration 0023). No journals yet, no gateway | `2026-12-06-customer-payments.md` |

## Remaining (in roadmap order)
**R1b Masters + Inventory — almost done**
- Users screen exists (`/users`): check it covers create, edit, deactivate and role assignment.
- Warehouses: deferred (see below).

**R1c Purchase — partly done**
- Vendor payable and purchase journals on confirm (deliberately left out so far: "vendor + stock only").
- Goods receipt (GRN), including partial receipts.
- Vendor payments.

**R1d Sales + Accounts — rounds 1–3 done (quotation → sales order → tax invoice → customer payments)**
- **Next: proforma** (small round: quotation + bank details).
- Invoice follow-ups: credit notes for cancelling invoices already in GSTR-1; e-invoice/e-way bill generation (IRN fields are manual for now).
- Journals posting, customer/vendor ledgers, receivables/payables.

**Deferred (owner, 2026-12-05):** Warehouses screen — only one stock location, so the single `MAIN` warehouse stays hardcoded. Revisit when a second location or stock transfers are needed (the schema already supports several warehouses).

**Later:** R1.5 (proforma, credit/debit notes, returns, CSV import, shipping, purchase orders, discount approval, email/WhatsApp); R2 website + leads; R3 checkout + PC builder; R4 GST returns/TDS/full reports.

## Housekeeping before production
- Push both repos to GitHub (no remote yet); then delete the merged local branches and the old `erp-crm/.claude/worktrees/ui-redesign` worktree (its vite server may still be running on port 5174).
- Commit this file (owner).
- Work through the "Follow-ups" sections of each plan. The main ones:
  - Configure app logging.
  - Drive error on `/files/{id}/content` returns 500.
  - Unique index on lower(role name).
  - Row link semantics in CRM lists.
  - Unsaved-changes guard on the sidebar.
  - Company profile is filled in the dev DB, but **bank details are empty** — add them (Settings → Company profile) so they print on invoices.
  - Margin/line-GST follow-ups (see that plan's Follow-ups).
  - Tax invoice follow-ups: credit notes, e-invoice/e-way generation, a few CRM permission-aware links (editor order link, inventory detail links), preview-error line numbers, GSTIN state change on a partly invoiced order (close + re-order), no warning when the customer has no address (see that plan's Follow-ups).
  - Customer payments follow-ups (see that plan's Follow-ups): ₹1 round-off between order and invoice totals, proof/file reads return 500 on a Drive error, customer summary does 2 queries per open order.
  - Dev DB has 3 confirmed test orders (SO/26-27/00001–00003) from manual checks; cancel them or keep as samples.
  - Quotation/order follow-ups (logo file cleanup, line-id edge cases, Sales Executive needs `sales.edit` to confirm orders).
  - Serials/opening stock follow-ups (approve-only role can't confirm opening stock; expose invoice line id; per-unit serial audit before warranty claims).
  - Review the 2 backfilled HSN codes (847330, 94013900) marked "Needs review" in Masters → HSN / SAC.

## Working rules (owner's)
- Never commit or print secrets; don't edit `erp-api/.env`; never stage `erp-crm/.env.example`.
- Commit/push only when the owner asks. Commit trailer: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Don't run the live Gemini test (`RUN_LIVE_GEMINI=1`) unless asked; `GEMINI_MODEL=gemini-3.5-flash-lite` (free tier).
- Flow per feature: design (spec) → plan → subagent-driven build with reviews → update this file.
