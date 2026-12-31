---
name: aceler-doc-maker
description: Generate and validate customer-facing B2B batch documents (TDS, COA, Quotation, PI, CI, Packing List, Vendor Form, SDS) using the 3-tier asset policy, 20 layout styles (S1-S20), and server-side kb_render_batch_doc.
---

# aceler-doc-maker Workflow (Server-Side Per-Batch PDF Engine)

Customer-facing batch documents vary per shipment and lot; never forward static reference PDFs or legacy client samples as live batch documents.

1. **Distinguish Reusable Profiles vs. Per-Batch Documents**:
   - Call `kb_list_assets(zone="zone1", product=..., market=...)` with an explicit market code (`DE`, `US`, `England`, `GB-NIR`, `XI`, `NO`).
   - Market-matched general profiles may be reused; pending-review assets (`APPROVAL_HOLD_PENDING_REVIEW`) and benchmark reference files (`internal_reference`) are blocked from `purpose="customer_delivery"`.
2. **Render Per-Batch PDFs via Server-Side MCP**:
   - Call `kb_docgen_schema(doc_type=..., market=...)` to inspect required fields and available `S1-S20` layout skins.
   - Confirm target market, verified lot parameters, layout code, header brand, and optional sanitized product photos with the operator.
   - Call `kb_render_batch_doc(spec_json=..., allow_multipage=...)` to bind the operator's profile, run compliance gates, and obtain a signed PDF download URL.
3. **Editable Word/Excel Fallback (Zone 2)**:
   - When editable `.docx`/`.xlsx` templates are required, request `zone="zone2"` via `kb_get_asset_url` and remove all internal guidance banners and placeholders before export.
4. **Pre-Delivery Checklist**:
   - Confirm zero placeholders, zero upstream supplier identifiers, zero cross-market restricted terms, explicit CIF insurance breakdown, and valid supervisor approval ID.
