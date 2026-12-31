---
name: aceler-quote-check
description: Query sanitized historical USD quote references and main-lane ocean freight benchmarks, enforce 14-day freshness warnings, and format structured supervisor pricing approval requests.
---

# aceler-quote-check Workflow

1. **Reference Lookup**:
   - Call `kb_get_quotes_reference(product=..., region=...)` to retrieve historical USD quotes and 20'GP ocean freight benchmarks.
2. **Freshness & Pricing Guardrails**:
   - Flag records older than 14 days explicitly as historical reference only, never as live bindable offers.
   - Require formal supervisor approval before sending any outbound customer quotation, and verify special tariff/export-license categories separately.
3. **Output Format**:
   - Matched USD quote & freight benchmark summary (with date, Incoterm, and insurance basis) + copy-ready pricing approval request template (grade, destination port, volume, packaging, and CRM conflict-check status).
