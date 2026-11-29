# Design: IT Hardware ERP + CRM + E-commerce — Stack & Release Plan

## Context
`requirement.md` (master spec) describes a three-app platform for a **new** Indian IT-hardware trading business: internal CRM/ERP, a central API, and a public e-commerce/lead website, deployed on DigitalOcean. The spec prescribes NestJS + Prisma + BullMQ and Next.js for both frontends. The owner wants a **Python backend**, **Next.js for the website**, and **React + TypeScript for the CRM**. This doc records the agreed stack, the revised release order, and what's left to the builder. Spec rules on correctness (stock ledger, double-entry, human-approved invoice posting, backend-only GST) remain unchanged.

## Intent & the why
- Owner knows Python best, wants AI/OCR (PaddleOCR is Python-native), expects to hire Python devs, and sees reporting/accounting as natural in Python.
- New business: no legacy data or Tally; must be able to **buy (with AI invoice upload), stock, and sell with GST tax invoices from this system** at launch.

## Goals / Non-goals / Anti-goals
- **Goals (Release 1):** AI purchase-invoice upload with human verification → purchase posting → stock ledger → quotation / sales order / GST tax invoice → payments → double-entry journals; RBAC; audit log.
- **Non-goals for Release 1:** public website, online checkout/payment gateway, custom PC builder, blog/SEO UI, GSTR-1/3B prep, TDS, courier APIs, Tally export.
- **Anti-goals:** any path that changes stock or money without a ledger/journal entry; auto-posting extracted invoices; GST computed in frontend; website touching CRM APIs or DB.

## Approaches considered (backend)
| Option | Trade-off |
|---|---|
| Django + DRF + Celery | Built-in auth/RBAC/migrations/admin; recommended by Claude |
| **FastAPI + SQLAlchemy + Alembic (CHOSEN by owner)** | Modern, typed, excellent OpenAPI; we must build auth, RBAC, audit, numbering ourselves |
| Django + Django Ninja | Middle path; smaller ecosystem |

Frontend: CRM as Vite React SPA (no SEO need behind login; Next.js unnecessary). Website stays Next.js (SEO/SSR).

## Decided stack
- **erp-api repo** — Python 3.12, FastAPI, SQLAlchemy 2.0 (async or sync — builder's call, see below), Alembic, Pydantic v2, PostgreSQL 16, `Decimal`/`NUMERIC` for all money, UTC timestamps, UUID PKs.
- **Workers** — Celery + Redis (OCR, AI extraction, PDF, email, reminders). *Claude's call.*
- **OCR** — PaddleOCR in a separate worker image behind `InvoiceExtractionProvider` (OCR provider + AI provider interfaces, env-selected: `INVOICE_OCR_PROVIDER`, `INVOICE_AI_PROVIDER`, `GEMINI_API_KEY`). Manual entry fallback.
- **erp-crm repo** — React + TypeScript + Vite, TanStack Query/Table/Router, shadcn/ui, Tailwind, React Hook Form + Zod. Desktop-first.
- **erp-web repo** — Next.js App Router + TypeScript + Tailwind (Release 2).
- **API contract** — erp-api commits `openapi.json` (a test fails if stale); each frontend generates its own typed client from it with openapi-typescript.
- **Repos (owner decision, 2026-11-29)** — three separate git repos side by side under `digital-ocean-tech/`: `erp-api` (uv; also holds requirement.md and docs), `erp-crm` (pnpm), `erp-web` (pnpm). Each has its own GitHub Actions CI/CD; dev/staging/prod.
- **Infra (Claude's call)** — DO Managed PostgreSQL, DO Managed Redis/Valkey, DO Spaces (invoices, PDFs, images), App Platform (api, worker, ocr-worker, crm static, web) to start; move to Droplets/DOKS only if cost/scale demands.

## Backend architecture
- Module-based layout: `auth/ rbac/ masters/ products/ inventory/ purchase/ invoice_ai/ sales/ accounting/ shipping/ leads/ audit/ numbering/ files/`. Each module: `models.py`, `schemas.py`, `repository.py`, `service.py`, `router.py`. Routers call services only; services own transactions.
- **Inventory** — only `inventory.service.post_movement()` changes stock; writes `stock_movements` + updates `stock` balance (available/reserved/damaged) in one transaction with `SELECT … FOR UPDATE`.
- **Accounting** — only `accounting.service.post_journal()` writes journals; asserts debit == credit; no deletes, reversals only.
- **Posting orchestration** — e.g. `purchase.service.confirm_and_post(invoice_id, idempotency_key)` calls inventory + accounting inside one DB transaction; unique constraint on (vendor_gstin, vendor_invoice_no, fiscal_year) + idempotency key table.
- **Auth** — two principal types: staff (JWT access + httpOnly refresh, RBAC permission checks via FastAPI dependencies) and customers (separate tables, public scope only). Separate routers: `/api/crm/*` (staff) and `/api/public/*` (website).
- **Audit** — `audit_logs` written by service layer for sensitive operations (who, what, before/after JSON).
- **Numbering** — `document_sequences` per doc type + fiscal year (Apr–Mar), row-locked increment, gapless for tax invoices.
- **Invoice AI** — store original in Spaces → Celery job → OCR → AI → JSON with per-field confidence → validation (recalc totals, GSTIN format/state code, duplicates) → vendor/product matching → editable preview; store original extracted + corrected values.

## Business decisions (owner, from review)
- **Stock valuation: weighted average** per product per warehouse. Each movement stores `unit_cost` and running `avg_cost`; COGS journal posted at tax-invoice time (perpetual inventory). Backdated entries are blocked once a period is closed (no re-costing engine in R1).
- **Single GSTIN, one state**; schema keeps a `company`/`gst_registration` table so multi-GSTIN can be added. Place of supply vs company state decides CGST+SGST vs IGST.
- **E-way bill / IRN: manual entry fields** in R1 (generated on govt portal); GSP integration later behind an adapter.
- **Timeline: 1–2 months, solo with Claude Code.** R1 is trimmed accordingly (below). Honest note: even trimmed, this is tight; AI upload is the riskiest piece, so manual purchase entry ships first and AI upload layers on top.
- *Claude's calls from review:* serials captured at goods receipt (one row per unit, linked to purchase line); R1 is invoice-first purchasing (GRN against invoice, partial receipts supported, no GRNI account); purchase orders deferred.

## Revised release order (replaces spec §23 ordering)
- **R1a Foundation (wk 1–2):** three repos, CI, envs, auth, RBAC, audit, numbering, Spaces file storage, chart of accounts seed.
- **R1b Masters + Inventory (wk 2–4):** vendors, customers, brands, categories, HSN/SAC (effective dates), warehouses, products (serialized + quantity), opening stock/balances; stock ledger with weighted average.
- **R1c Purchase (wk 4–6):** manual purchase invoice + GRN (partial), vendor payable, payments; then AI upload pipeline (PaddleOCR + Gemini, verification UI, duplicate checks).
- **R1d Sales + Accounts (wk 6–8):** quotation (PDF) → sales order w/ reservation → GST tax invoice (PDF) → payments + allocations; journals, customer/vendor ledgers, receivables/payables.
- **Deferred from R1 (trim list):** proforma invoice (quotation PDF serves meanwhile), credit/debit notes, sales/purchase returns, CSV import, shipping records, purchase orders, discount approval workflow, email/WhatsApp sending.
- **R1.5:** the trim list above.
- **R2:** website catalogue + Request Quotation + leads; lead management in CRM; SEO metadata.
- **R3:** checkout + payment gateway adapter, customer accounts, custom PC builder.
- **R4:** GST registers/GSTR prep, TDS, full financial reports, dashboards, bank reconciliation.

## Claude's calls (correctable)
Celery over ARQ; App Platform first; pnpm + uv; single legal entity / single GSTIN with multi-warehouse schema (company table kept so multi-GSTIN is possible later); Gemini as initial AI provider per spec; fiscal year Apr–Mar.

## Left to the builder
Sync vs async SQLAlchemy; exact codegen tool; PDF engine (WeasyPrint suggested); test tooling (pytest + testcontainers, Vitest, Playwright); exact chart-of-accounts seed.

## Next steps after approval
1. `git init`, save this as `docs/superpowers/specs/2026-11-29-platform-stack-design.md`, commit.
2. Update `requirement.md` §2 / §21 to reflect the Python stack and revised release order.
3. Invoke superpowers:writing-plans to produce the R1a Foundation plan. The spec's §22 doc set is produced just-in-time per release (SYSTEM_ARCHITECTURE, DATABASE_SCHEMA, ER_DIAGRAM first) rather than all 17 upfront, to fit the 1–2 month target.

## Verification
- Design: owner review of this doc + builder check.
- Implementation (per phase): pytest unit/integration on Postgres (testcontainers) covering ledger invariants (stock never changes without movement; journals always balance; duplicate invoice/payment rejected); OpenAPI client regenerated with no type errors in CRM; Playwright smoke of upload → verify → post → stock & ledger visible.
