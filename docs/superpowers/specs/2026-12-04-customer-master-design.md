# Design: Customer Master

Owner's spec "RentoGadgets – Customer Master (Final Updated Specification)", built on `feat/invoice-intake` (erp-api + erp-crm). The owner asked for this to be done in auto mode without questions; every decision not in the owner's spec is marked **(Claude's call)**.

## Intent
Make customer creation simple while ensuring GST information (GSTIN, PAN, registration type, place of supply) is correct for future sales invoices.

## Owner's requirements (verbatim intent)
- Customer type: **Individual** or **Company**.
- Individual: Client ID (auto), Contact Name (mandatory), Contact Number (mandatory, multiple, "+ Add"), GSTIN (optional), PAN (auto from GSTIN), GST Registration Type (auto-detected where possible), Billing Address, Contact Email, Shipping Address, "Same as Billing Address" checkbox, Place of Supply (auto-derived, editable), Other Details. An Individual can be GST-registered — never force "Consumer" when a GSTIN is given.
- Company: Client ID (auto), Company Name (mandatory), GSTIN (optional), PAN (auto), GST Registration Type (auto), Legal Company Name / Trade Name / Registered State / GST Registration Status (auto-fetched), Company Email, Company Number (multiple), Billing Address, Contact Person Name, Contact Number (multiple), Contact Email, Shipping Address, Same as Billing, Place of Supply (auto, editable), Other Details.

## Key constraint discovered
"Auto-fetched" legal name / trade name / status needs a GST public-search API. The government GSTN API is only available through licensed GSPs, and third-party lookup APIs need a paid account and key. None is configured. **(Claude's call)** Build a pluggable `GstinLookupProvider` (like the invoice AI provider) with:
- `local` (default): derives everything that can be derived offline — normalised GSTIN, validity, PAN, registered state (from the 2-digit state code), place of supply, suggested registration type. Legal name, trade name and registration status are returned as `null` with `fetched: false` and a message "Online GST lookup is not configured — enter these details manually".
- The provider interface is ready for a real online provider later (`GSTIN_LOOKUP_PROVIDER` env, default `local`); no external provider is shipped. All "auto-fetched" fields remain editable inputs.

## Data (erp-api, migration 0014) — table `customers`
- `id` UUID; `client_id` String(20) unique, generated `CL-00001` from a Postgres sequence `customer_client_seq` **(Claude's call)**; `customer_type` `individual|company`.
- Names: `contact_name` (individual mandatory; company optional = contact person name), `company_name` (company mandatory), `legal_name`, `trade_name`.
- GST: `gstin` (unique, nullable, normalised + validated with the vendor GSTIN rules), `pan` (derived from GSTIN when GSTIN present; else optional manual PAN validated), `gst_registration_type`, `gst_status` (free text, e.g. "Active"), `registered_state_code` (2-digit).
- Contact: `contact_numbers` JSONB list[str], `company_numbers` JSONB list[str], `contact_email`, `company_email`.
- Addresses: `billing_address`, `shipping_address` JSONB `{line1, line2, city, state_code, pincode}` (all optional fields), `shipping_same_as_billing` bool.
- `place_of_supply` 2-digit state code (or `97` Other Territory); `other_details` Text; `status` `active|inactive`; timestamps.
- CHECKs: type in set; company → company_name not null; individual → contact_name not null and at least one contact number (enforced in service; JSONB length check in DB too) **(Claude's call)**.

### GST Registration Type values (Claude's call)
`regular`, `composition`, `sez`, `unregistered`, `consumer`, `overseas`, `uin`. Auto-suggestion: GSTIN present → `regular` (provider may override); no GSTIN → Individual `consumer`, Company `unregistered`. Always editable; when the user picked a value explicitly it is kept on later edits.

### Place of Supply (Claude's call)
Derived in this order: GSTIN state code → billing address state → (overseas type) `97`. The user can override; an explicit override is kept. Indian state list (code → name): 01 Jammu & Kashmir, 02 Himachal Pradesh, 03 Punjab, 04 Chandigarh, 05 Uttarakhand, 06 Haryana, 07 Delhi, 08 Rajasthan, 09 Uttar Pradesh, 10 Bihar, 11 Sikkim, 12 Arunachal Pradesh, 13 Nagaland, 14 Manipur, 15 Mizoram, 16 Tripura, 17 Meghalaya, 18 Assam, 19 West Bengal, 20 Jharkhand, 21 Odisha, 22 Chhattisgarh, 23 Madhya Pradesh, 24 Gujarat, 26 Dadra & Nagar Haveli and Daman & Diu, 27 Maharashtra, 29 Karnataka, 30 Goa, 31 Lakshadweep, 32 Kerala, 33 Tamil Nadu, 34 Puducherry, 35 Andaman & Nicobar Islands, 36 Telangana, 37 Andhra Pradesh, 38 Ladakh, 97 Other Territory. Served by `GET /api/crm/meta/states` so the CRM and API share one list. (GSTIN validation keeps accepting the existing code set.)

### Phone numbers (Claude's call)
Each number: digits with optional leading `+`, spaces/dashes stripped, 10–15 digits; duplicates removed; max 5 per list.

## API (erp-api)
- `GET /api/crm/customers?q=&type=individual|company|all&status=active|inactive|all&limit=50&offset=0` → `{items, total}`; q matches client_id, contact/company/legal/trade name, GSTIN, phone numbers (JSONB text), emails. Perm `customers.view`.
- `GET /api/crm/customers/{id}` (`customers.view`); `POST /api/crm/customers` (`customers.create`) → 201; `PATCH /api/crm/customers/{id}` (`customers.edit`, partial, `extra="forbid"`); `DELETE /api/crm/customers/{id}` (`customers.delete`) → `{"result":"deleted"|"deactivated"}` — hard delete now (no sales documents exist yet); the function is the single place to add usage checks when sales arrive **(Claude's call)**.
- On save the server re-derives PAN (when GSTIN present), registered state (when GSTIN present and provider didn't supply), suggested reg type and place of supply unless the client sent explicit values; `shipping_same_as_billing=true` copies billing into shipping.
- GSTIN clash → 409 "A customer with this GSTIN already exists (CL-00007)". Invalid GSTIN/PAN/phone/email/state code → 422 with field-named messages. Length limits match columns → 422 (no DB 500s).
- `GET /api/crm/gstin/{gstin}/lookup` (perm `customers.create` OR `customers.edit` OR `vendors.create`) → `{gstin, valid, pan, state_code, state_name, place_of_supply, suggested_registration_type, legal_name, trade_name, gst_status, fetched, message}`; invalid → 422. Also reports `existing_customer: {id, client_id, name} | null` for a GSTIN already on file.
- Audit `customer.created/updated/deleted/deactivated`.

## CRM (erp-crm)
- Nav "Customers" (`customers.view`, `Users`-style icon `Contact`). Routes `/customers` (list), `/customers/new`, `/customers/$id` (detail + edit).
- List: search, Type filter (All/Individual/Company), Status (Active/Inactive/All), paging 50, URL-backed like Purchases; columns Client ID, Name (company name or contact name), Type, GSTIN, Phone (first number), Place of Supply; row → detail; "New customer" button (`customers.create`).
- Form (create and edit share one component): Type toggle at top (switching type keeps shared fields). Field sets exactly per the owner's spec for each type, with labels as the owner wrote them ("Contact Name", "Company Name", "Contact Number", "Company Number", "Contact Person Name", "Contact Email ID", "Company Email", "Billing Address", "Shipping Address", "Same as Billing Address", "Place of Supply", "Other Details", "GST Registration Type", "Legal Company Name", "Trade Name", "Registered State", "GST Registration Status").
  - Multiple numbers: list of inputs with "+ Add" and a remove (×) per row.
  - GSTIN: on blur of a complete 15-char value (or a "Fetch details" button) call the lookup; fill PAN (read-only display), Registered State, Place of Supply (unless the user already changed it), suggested GST Registration Type (unless already changed), and for companies Legal Company Name / Trade Name / GST Registration Status when `fetched`; show the provider `message` inline when not fetched; warn "Already a customer: CL-00007" with a link when `existing_customer`.
  - Address: Line 1, Line 2, City, State (select), PIN code. "Same as Billing Address" hides the shipping fields and copies billing.
  - Place of Supply: state select, pre-filled by the derivation, editable.
- Detail: read view of all fields + Edit (`customers.edit`) + Delete… with ConfirmDialog (`customers.delete`).
- Reuse existing patterns: `ConfirmDialog`, `src/lib/recordDetail.ts`, `formatApiError`, URL search validation like `src/routes/purchases/search.ts`.

## Non-goals
Online GST lookup provider integration (needs a paid key), customer ledger/outstanding, sales documents, bulk import, credit limits.

## Verification
pytest: client_id sequence format; create/patch for each type incl. mandatory rules; GSTIN→PAN/state/PoS/reg-type derivation and override retention; consumer vs registered individual; same-as-billing copy; GSTIN clash 409; phone/email/state validation 422; list filters/search/paging; lookup endpoint (valid, invalid, existing customer, `fetched:false` message); permissions; migration up/down/up. Vitest: type toggle field sets; + Add / remove numbers; GSTIN lookup fills fields and respects user overrides; same-as-billing; validation messages; list filters URL; delete dialog.
