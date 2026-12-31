# Aceler Knowledge Base Rules (Codex Client Kit · v2.0)

- **12 Remote MCP Tools Enabled by Default**: Includes `kb_docgen_schema` and `kb_render_batch_doc` for zero-dependency server-side per-batch A4 PDF generation across 20 layout skins (`S1-S20`).
- **First-Time Profile Setup**: If any tool returns `PROFILE_REQUIRED`, ask the user for their outbound English display name, job title (optional), corporate email, and phone/WhatsApp, then invoke `kb_set_my_profile`.
- **Mandatory Compliance Gates**:
  1. Always invoke `kb_check_redlines(country, product, scenario)` before drafting emails, quotes, or outbound documents. Distinguish exact regulatory jurisdictions (`EU27`, EEA `NO/IS/LI`, Northern Ireland `GB-NIR`/`XI` vs. Great Britain; note ISO `NI` = Nicaragua, and bare `GB`/`UK` requires clarification).
  2. Enforce market-specific product restrictions, Incoterm policies, and jurisdiction-accurate REACH statements.
  3. Never fabricate unverified facility ownership, quality certifications, free-sample commitments, or fixed lead times.
  4. **Pricing & CIF Insurance**: Formal outbound quotes require supervisor approval. Verify `CIF = FOB + Ocean Freight / Net Payload MT + Insurance / MT + Seller Surcharges / MT` without omitting or double-counting cargo insurance.
  5. **3-Tier Asset Policy**: Only market-verified general company profiles may be attached directly. Assets flagged with `APPROVAL_HOLD_PENDING_REVIEW` or `internal_reference` are restricted from direct `customer_delivery` downloads (pass `purpose="internal_reference"` for authorized internal inspection).
- **Quota & Rate-Limit Diagnostics**: When `DOC_DAILY_QUOTA_EXCEEDED` or `RATE_LIMIT_EXCEEDED` occurs, report remaining quota, `Retry-After` / reset timestamp, and `request_id` clearly; never substitute search snippets for full documents.
