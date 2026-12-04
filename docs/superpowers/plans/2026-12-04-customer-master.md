# Customer Master Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Individual and Company customers with auto Client ID, multiple phone numbers, GSTIN-derived PAN/state/registration type/place of supply, billing/shipping addresses, and a pluggable GSTIN lookup.

**Architecture:** New `app/customers` module (model, schemas, service, router) + `app/customers/gst.py` (state list, derivation, lookup provider) in erp-api; new `src/routes/customers/` pages in erp-crm reusing existing list/detail patterns.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, pytest + testcontainers; React 19 + TS, TanStack Router/Query, react-hook-form + zod, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-04-customer-master-design.md`

## Global Constraints

- Client ID format `CL-00001` (zero-padded to 5, grows beyond) from Postgres sequence `customer_client_seq`.
- `customer_type` ∈ `individual|company`; Individual requires `contact_name` + ≥1 contact number; Company requires `company_name`.
- GST registration types exactly: `regular`, `composition`, `sez`, `unregistered`, `consumer`, `overseas`, `uin`. Suggested: GSTIN → `regular`; no GSTIN → individual `consumer`, company `unregistered`. Explicit client values are kept.
- Place of supply derivation: GSTIN state code → billing address state → `97` when type is `overseas`; explicit client value kept. State list exactly as in the spec (served by `GET /api/crm/meta/states`).
- GSTIN/PAN use `app/vendors/gstin.py` helpers; PAN derived from GSTIN when GSTIN present (mismatching explicit PAN → 422 "PAN does not match GSTIN").
- Phones: strip spaces/dashes, optional leading `+`, 10–15 digits, dedupe, max 5 per list → else 422 naming the field.
- Lookup provider env `GSTIN_LOOKUP_PROVIDER=local` (default; only provider shipped); local returns `fetched: false`, `message: "Online GST lookup is not configured — enter these details manually"`.
- Exact CRM labels as listed in the spec "Form" section; "+ Add"; "Same as Billing Address"; "Fetch details"; "New customer"; "Already a customer: <client_id>".
- No float in `app/`; length limits → 422 not 500; audit every mutation; regenerate `openapi.json` (`STORAGE_BACKEND=local uv run python scripts/export_openapi.py openapi.json`) and `pnpm gen:api`.
- Commits on `feat/invoice-intake`, ending `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage `erp-crm/.env.example`; don't edit `erp-api/.env`; tests hermetic (`STORAGE_BACKEND=local`).

## Review Focus

1. **Individual with a GSTIN** → registration type `regular`, not `consumer`. Test: Task 1 `test_individual_with_gstin_is_regular`.
2. **User overrides place of supply, then edits the GSTIN** → override kept. Test: Task 1 `test_place_of_supply_override_kept`; Task 3 `pos_override_kept_after_lookup`.
3. **Duplicate GSTIN** → 409 naming the existing client ID. Test: Task 1 `test_gstin_clash_409_names_client_id`.
4. **Phone typed as "98765 43210" or "+91-98765-43210"** → stored normalised, accepted. Test: Task 1 `test_phone_normalisation`.
5. **Switching type Individual → Company mid-form** → shared fields (GSTIN, addresses, numbers) kept. Test: Task 3 `type_switch_keeps_shared_fields`.

---

### Task 1: API — customers model, CRUD, derivation

**Files:** Create `app/customers/{__init__,models,schemas,service,router,gst}.py`, `alembic/versions/0014_customers.py`; modify `app/models_registry.py`, `app/main.py`, `openapi.json`. Test `tests/test_customers.py`.

**Interfaces (produces):** `Customer` model per spec; `gst.py`: `STATES: dict[str, str]`, `suggest_registration_type(customer_type, gstin) -> str`, `derive_place_of_supply(gstin, billing_state, registration_type) -> str | None`; service `create_customer(db, actor, data: CustomerCreate) -> Customer`, `update_customer(db, customer, upd: CustomerUpdate, actor) -> Customer`, `delete_or_deactivate_customer(db, customer, actor) -> Literal["deleted","deactivated"]`, `list_customers(db, *, q, type, status, limit, offset) -> tuple[list[Customer], int]`; routes per spec incl. `GET /api/crm/meta/states` → `[{code, name}]` (any authenticated user). Schemas carry explicit-override flags implicitly: a field present in the request body is explicit.

- [x] **Step 1: Failing tests:** `test_client_id_sequence` (two creates → `CL-00001`, `CL-00002` relative to the sequence start; assert pattern `^CL-\d{5,}$` and increment); `test_individual_requires_name_and_number` (422 each); `test_company_requires_company_name`; `test_individual_with_gstin_is_regular`; `test_individual_without_gstin_is_consumer`; `test_company_without_gstin_is_unregistered`; `test_gstin_derives_pan_state_pos` (`07AADCD9156G1ZJ` → PAN `AADCD9156G`, `registered_state_code` `07`, PoS `07`); `test_pan_mismatch_422`; `test_place_of_supply_from_billing_state_when_no_gstin`; `test_place_of_supply_override_kept` (create with PoS `27` and GSTIN `07…` → `27`; PATCH other field → still `27`); `test_same_as_billing_copies`; `test_phone_normalisation` ("98765 43210" and "+91-98765-43210" accepted, stored `9876543210` / `+919876543210`); `test_phone_invalid_422`; `test_gstin_clash_409_names_client_id`; `test_list_filters_search_paging` (q by GSTIN, phone, client_id; type filter; total); `test_delete_customer`; `test_audit_rows`; permissions (Employee 403; Sales Executive can create/edit, not delete); `test_states_endpoint`; migration up/down/up green.
- [x] **Step 2–4:** RED → implement → `STORAGE_BACKEND=local uv run pytest -q`, ruff GREEN; regenerate openapi.
- [x] **Step 5: Commit** `feat(api): customer master with GST derivation`.

### Task 2: API — GSTIN lookup provider + endpoint

**Files:** Modify `app/customers/gst.py`, `app/customers/router.py`, `app/config.py` (`gstin_lookup_provider: Literal["local"]="local"`), `.env.example`, `openapi.json`. Test `tests/test_gstin_lookup.py`.

**Interfaces:** `GstinLookupResult` schema per spec; `Protocol GstinLookupProvider: lookup(gstin: str) -> GstinLookupResult`; `LocalGstinLookup`; `get_gstin_lookup()` dependency. Route `GET /api/crm/gstin/{gstin}/lookup` with `require_any("customers.create","customers.edit","vendors.create")`; normalises input; invalid → 422; fills `existing_customer`.

- [x] **Step 1: Failing tests:** `test_lookup_valid_local` (all derived fields, `fetched` false, exact message); `test_lookup_normalises_spaces_lowercase`; `test_lookup_invalid_422`; `test_lookup_existing_customer`; `test_lookup_permission` (Employee 403; Purchase Manager (vendors.create) 200).
- [x] **Step 2–4:** RED → implement → full suite + ruff GREEN; regenerate openapi.
- [x] **Step 5: Commit** `feat(api): GSTIN lookup endpoint with local provider`.

### Task 3: CRM — Customers list, form, detail

**Files:** Create `src/routes/customers/{index,new,detail,CustomerForm,search}.tsx|ts` (+ tests), `src/api/meta.ts` (states query, key `['meta','states']`); modify `src/router.tsx`, `src/layout/AppShell.tsx` (nav "Customers"), `src/api/schema.d.ts` (`pnpm gen:api`).

- [x] **Step 1: Failing tests:** list: `list_search_type_status_paging_in_url`, `row_opens_detail`, `new_button_gated`; form: `individual_fields_exact_labels`, `company_fields_exact_labels`, `type_switch_keeps_shared_fields`, `add_and_remove_numbers` ("+ Add", × remove, max 5), `gstin_lookup_fills_fields` (PAN, Registered State, PoS, reg type; company legal/trade/status only when fetched), `lookup_not_configured_message_shown`, `existing_customer_warning_links`, `pos_override_kept_after_lookup`, `regtype_override_kept_after_lookup`, `same_as_billing_hides_and_copies`, `create_posts_and_navigates_to_detail`, `server_422_shows_field_message`, `server_409_shows_message`; detail: `detail_read_view`, `edit_sends_patch_changed_fields_only`, `delete_with_confirmation`, `edit_delete_gated`; nav `customers_nav_by_permission`.
- [x] **Step 2–4:** RED → implement → `pnpm test`, `pnpm build`, `pnpm lint` (no new warnings) GREEN.
- [x] **Step 5: Commit** `feat(crm): customer master screens`.

### Task 4: Manual check
- [x] Migrate dev DB, restart API (uvicorn factory). Via API: create an Individual (consumer) and a Company with GSTIN `07AADCD9156G1ZJ`; lookup; duplicate 409; list search. Report results to the owner.

---

## Execution notes (2026-12-04)
- Done: erp-api d4b6b6d..7deca54, erp-crm 3e0e4ac..a228295 (514 API / 241 CRM tests). Manual API check passed; sample customers CL-00001..00003 left in the dev DB.
- Owner decision: Legal Name, Trade Name, GST Registration Status are manual entry (no third-party lookup); only the local GSTIN derivation ships.
- Rulings: manual flags `registration_type_manual` / `place_of_supply_manual`; registered_state_code must match GSTIN (422); phone input caps (≤20 raw entries, ≤30 chars); place of supply / registered state derived from GSTIN only for listed state codes (25/28 fall back to billing); CRM sends derived fields only when the user changed them; Status select on edit only.

### Follow-ups (can wait)
- Lookup `existing_customer` name visible to `vendors.create` holders without `customers.view`.
- Dynamic number rows: link row errors via aria-describedby; focus after remove.
- Search: JSON punctuation in q matches numbers columns; parentheses accepted only in search.
- Tests: concurrent GSTIN clash branch; remove-last-row; manual→Auto-detect null on edit.
