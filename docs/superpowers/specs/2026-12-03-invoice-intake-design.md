# Design: Purchase Invoice Intake (upload → Gemini → vendor → stock)

## Intent & the why
The owner wants to walk the real business flow step by step, starting with how stock enters the business: an admin uploads a vendor's purchase invoice in the CRM, Gemini reads it, the vendor is found or created, and the products go into inventory linked to that vendor. It's the first slice of R1b (masters + inventory) and R1c (AI invoice upload) from `2026-11-29-platform-stack-design.md`, built end to end so the flow can be used on real bills (`bills-sample/`) now. Spec reference: `requirement.md` §3.1, §4, §5, §6.

## Goals
- Admin uploads a PDF/JPG/PNG invoice; the request waits while Gemini extracts it (synchronous, owner's choice: "keep simple for now").
- Vendor identified by **GSTIN, then PAN**; reuse if found, else create from the invoice (owner's rule).
- Repeat purchases of the same product **add stock to the existing product**; each purchase remembers its vendor and price (owner's decision).
- Human review before anything is saved: admin sees extracted values, corrects them, clicks Confirm.
- Every stock change is a stock-ledger movement; the same invoice cannot add stock twice.

## Non-goals (this slice)
Vendor payable, payments, GST journal entries (option B — later, built on the purchase invoice record this slice creates); partial GRN; serialized stock / serial numbers; PaddleOCR; per-field confidence scores; multi-warehouse UI; vendor/product edit screens beyond what review needs; background jobs.

## Anti-goals (failure even if it works)
- Stock changes without a stock movement row.
- Anything saved to vendors/products/stock before the admin clicks Confirm.
- Silently altering extracted values — differences are shown, never auto-fixed.
- Double stock from confirming the same invoice twice (double click, retry, re-upload).
- Gemini hardcoded through the app — it lives behind a provider interface.

## Approaches considered (how extraction runs)
- **A. Background job (Celery)** — upload returns immediately, worker calls Gemini, CRM polls. Sturdier, more moving parts.
- **B. Synchronous (chosen by owner)** — the upload request calls Gemini and returns the draft. Simplest; admin waits ~5–20 s. Failure handling: the draft is still saved with an error, and the admin can retry extraction or type the invoice in manually.
- PaddleOCR + Gemini (spec §6.5) dropped: Gemini reads images/PDFs directly; PaddleOCR is heavy and fits App Platform poorly. The provider interface keeps it addable later.

## The flow
1. **Upload** — CRM "Purchases → Upload invoice". `POST /api/crm/purchase-invoices` (multipart). Saves the file via existing `save_upload(purpose="invoice_upload")`, creates a `purchase_invoices` row `status=draft`, calls the extraction provider (timeout ~60 s), stores the raw result in `extracted` (JSON), returns the draft with match suggestions and warnings. Provider failure → draft saved with `extraction_error`; response still 201.
2. **Review** — CRM review screen: invoice image/PDF on the left, editable form on the right (vendor, invoice details, lines, totals). `PUT /api/crm/purchase-invoices/{id}` saves corrections into `corrected` (JSON); `extracted` is never overwritten. `POST /{id}/extract` retries Gemini.
3. **Confirm** — `POST /api/crm/purchase-invoices/{id}/confirm`, one DB transaction: resolve/create vendor → resolve/create each product → write invoice lines → stock movement + balance update per line → assign internal number `PI/26-27/00001` via `next_number` → `status=confirmed` → audit records. Confirming an already-confirmed invoice returns the existing result (idempotent).

## Matching rules
- **Vendor:** normalise GSTIN (upper, strip spaces). Exact GSTIN match → reuse. Else PAN (from invoice, or chars 3–12 of GSTIN) match → reuse — per owner, PAN identifies the vendor even if a different-state GSTIN appears; the review screen shows "matched by PAN, GSTIN differs". Else create new. No GSTIN and no PAN (unregistered vendor) → review screen offers vendors with the same name, default "create new" *(Claude's call)*.
- **Product:** Gemini extracts a `part_code` per line (e.g. `CF-9010052-WW`) separately from the description. Exact match on `products.part_code` → existing product. Otherwise the admin picks an existing product (search box) or "create new" on the review screen; default "create new" *(Claude's call)*.
- The review screen shows each match as a badge ("Existing vendor: Digit Computers" / "New vendor"); the admin can override any match.

## Validation (shown on review; spec §6.8)
- **Blocking:** vendor name, invoice number, invoice date present; ≥1 line; qty > 0; rate ≥ 0; GSTIN, if present, matches the 15-char format and a valid state code; not a duplicate.
- **Warnings (confirm still allowed):** line taxable ≠ qty × rate − discount; CGST+SGST vs IGST inconsistent with vendor state vs place of supply; sum of lines + taxes + charges + round-off ≠ grand total (tolerance ₹1); missing HSN.
- **Duplicate:** same vendor + same normalised vendor invoice number → blocked at confirm (DB unique constraint on confirmed invoices) and warned at upload if already seen.

## Data (new tables; all money `Numeric`, never float)
- `vendors` — name, gstin (unique, nullable), pan (indexed), state, state_code, address, city, pin, phone, email, status, notes. Fields per §3.1 not on invoices stay nullable.
- `products` — name, part_code (unique, nullable), hsn, unit, gst_rate, tracking_type (`quantity` only for now), status.
- `warehouses` — seeded single "Main Warehouse".
- `purchase_invoices` — internal number, file_id, status (`draft`/`confirmed`), vendor_id, vendor_invoice_no, invoice_date, place_of_supply, irn, totals (taxable, cgst, sgst, igst, other charges, round-off, grand total), `extracted` JSON, `corrected` JSON, extraction_error, created_by, confirmed_by, confirmed_at.
- `purchase_invoice_lines` — product_id, description, hsn, qty, unit, rate, discount, taxable, cgst/sgst/igst % and amount, cess, total. Purchase price history per vendor = query over these.
- `stock_movements` — append-only (same DB-level protection as `audit_logs`): product, warehouse, type (`purchase_receipt` now; spec's other types reserved), qty, unit_cost, vendor_id, purchase_invoice_id, created_by, created_at.
- `stock_balances` — product × warehouse: on_hand, reserved, damaged, avg_cost (weighted average). Only changed in the same transaction as a movement.

## Gemini provider
- `InvoiceExtractionProvider` protocol: `extract(file_bytes, content_type) -> ExtractedInvoice` (pydantic model mirroring §6.2–6.4 plus `part_code`; amounts as decimal strings).
- `GeminiProvider` uses the `google-genai` SDK: file bytes inline, structured JSON output against the schema, temperature 0. `NoneProvider` (returns empty draft) for when AI is off.
- Env: `INVOICE_AI_PROVIDER=gemini|none`, `GEMINI_API_KEY`, `GEMINI_MODEL` (default `gemini-3.8-flash`).
- Gemini returns 503 "high demand" at times (seen on 2026-12-03 across all Flash models): the provider retries 503/429 up to 2 times with short backoff (within the ~60 s budget), then saves the draft with `extraction_error` so the admin can hit Retry or enter manually. Tests use a fake provider; one optional live test against `bills-sample/` runs only when `GEMINI_API_KEY` is set.

## Permissions & audit
- Upload/review/retry: `invoice_ai.create`. Confirm: `purchases.create`. Lists: `vendors.view`, `products.view`, `inventory.view`, `purchases.view`. Super Admin has all; existing default roles get the matching codes in the RBAC seed.
- Audit: vendor created, product created, invoice confirmed (with before/after of corrections).

## CRM screens
- **Upload invoice** — drop zone → "Reading invoice…" spinner → review screen.
- **Review invoice** — described above; Confirm button disabled while blocking errors exist; warnings in amber.
- **Purchase invoices** list (number, vendor, date, total, status) → opens review (read-only once confirmed).
- **Vendors** list and **Stock** list (product, part code, on hand, avg cost, last vendor) — read-only for now.

```
┌──────────────── Review invoice DCPL/09858/26-27 ────────────────┐
│ [invoice image]   │ Vendor  Digit Computers Pvt Ltd  [New vendor]│
│                   │ GSTIN 07AADCD9156G1ZJ   PAN AADCD9156G       │
│                   │ Invoice no / date / place of supply          │
│                   │ Lines: desc | part code | HSN | qty | rate | │
│                   │        GST | total | [Product: New ▾]        │
│                   │ Totals  calc 15,104.00  invoice 15,104.00 ✓  │
│                   │                        [Save] [Confirm]      │
└───────────────────┴──────────────────────────────────────────────┘
```

## Left to the builder
Exact module layout (`app/vendors`, `app/inventory`, `app/purchases`, `app/invoice_ai` suggested); migration split; PDF preview in CRM (iframe vs image); exact Gemini prompt; product search UX; table component reuse.

## Verification
pytest (testcontainers) with fake provider: vendor reuse by GSTIN, by PAN, creation; product reuse by part code; stock movement + balance + avg cost; duplicate confirm blocked; double confirm idempotent; nothing written before confirm; extracted JSON never overwritten; provider failure still saves draft. Vitest for review screen warnings and Confirm gating. Manual: both `bills-sample/` invoices through the real Gemini key; upload sample1 twice → second blocked as duplicate.
