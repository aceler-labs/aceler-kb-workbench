---
name: aceler-email
description: Draft and refine B2B industrial cold outreach, follow-up, and technical negotiation emails with automated knowledge base lookup, redline compliance checks, and operator signature binding.
---

# aceler-email Workflow

1. **Mandatory Pre-Flight Checks**:
   - Call `kb_get_my_profile` (prompt user to register if `PROFILE_REQUIRED`), `kb_check_redlines(country, product, scenario="email")`, and `kb_search` for product specifications and SOP playbooks.
2. **Account Qualification**:
   - Flag low-fit inquiries below minimum full-container volume thresholds early rather than over-investing in unviable outreach.
3. **Writing Standards**:
   - Concise, natural American business English focused on downstream process fit; avoid filler clichés, em-dashes, and meta-commentary parentheses.
   - Respect jurisdiction-specific product and regulatory rules (`EU27` vs. non-EU markets) and require supervisor sign-off before quoting prices or sample terms.
4. **Output Format**:
   - Brief qualification & risk notes + copy-ready plain-text ` ```text ` email block with `Subject:` and operator signature.
