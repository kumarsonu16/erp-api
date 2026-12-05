# Selling price ↔ margin on products, editable GST % on quote/order lines — short design

Date: 2026-12-05 · Status: draft for owner review · Repos: erp-api, erp-crm · Branch: feat/invoice-intake

## Intent
Staff set a selling price on every product, and quotations already fill each line from it (editable). The owner wants to **see and set the margin** next to the selling price in the Inventory section, with the two linked, and wants the **GST % on each quote/order line** to default from the product but be editable, like the price.

## Decisions (owner)
- Margin is **margin on selling price**: margin % = (selling price − cost) ÷ selling price × 100. This is the same definition as the "Margin %" column on quote/order lines.
- Selling prices are set per product by staff; no fallback to cost when a product has no selling price.
- GST % per line: default from the product, editable.

## Calls Claude made (owner can correct)
- **Selling price is what's stored; margin is always calculated** from the current cost (weighted average purchase cost on the MAIN balance). When the cost changes on a new purchase, the price stays and the margin shown moves. Nothing changes prices automatically.
- Prices and margin are before GST.
- GST % allowed range 0–100, 2 decimals; the field suggests 0, 0.25, 3, 5, 12, 18, 28, 40 and accepts any other value.

## Design
### Inventory (CRM only; no API change for margin)
- Product page (detail edit and New product): "Selling price" and "Margin %" side by side, with "Cost" shown read-only next to them (`avg_cost`).
  - Typing a price fills margin = (price − cost) ÷ price × 100, shown to 2 dp.
  - Typing a margin fills price = cost ÷ (1 − margin ÷ 100), rounded to 2 dp. Margin must be below 100 (else "Margin must be below 100%").
  - No cost yet (nothing bought, cost 0): Margin % is disabled with the hint "Margin appears once the product has a purchase cost"; only the price is editable.
  - Only `selling_price` is saved (existing PATCH / POST field).
- Inventory list: new "Margin %" column next to "Selling price" ("—" when no price or no cost). A negative margin shows in red.

### Editable GST % on lines (API + CRM)
- Line input (quote and order) gains optional `gst_rate: Decimal | None` (0–100, 2 dp).
  - Given → that rate is used and the line is marked manual (`gst_rate_manual = true`).
  - Omitted/null → the rate comes from the product's HSN rate on the document date (fallback product `gst_rate`), exactly as today, and `gst_rate_manual = false`.
  - A manual rate stays on later saves, through convert to an order, and (next round) onto the tax invoice. Clearing the field (sending null) goes back to the HSN rate.
- New warning when a manual rate differs from the HSN rate: `{code: "rate_mismatch", line_no, message: "GST 12% differs from HSN 8471 rate 18%"}` (not blocking).
- Migration 0021: `gst_rate_manual BOOLEAN NOT NULL DEFAULT false` on `quotation_lines` and `sales_order_lines`.
- CRM LinesEditor: the GST % column becomes an input (shown only when GST is on), pre-filled from the server's priced line; editing it sends `gst_rate`; a small "reset" control clears it back to the HSN rate. Totals still come only from the server preview.
- PDFs unchanged (they already print each line's stored rate).

## Verification
- API: manual rate used in totals (intra and inter state); omitted → HSN rate; cleared → HSN rate; kept across PUT and convert; rate_mismatch warning; 0–100 bounds 422; migration up/down/up.
- CRM: price ↔ margin both directions with exact rounding; margin disabled without cost; margin ≥ 100 rejected; list column; GST input sends `gst_rate`, reset clears it, hidden when GST off.
- Manual check on a copy of the dev DB.
