# Team Workflow & Contribution Guide

> Practical runbook for team members and open-source adopters setting up the client kit, troubleshooting requests, and contributing standalone tools.
> **Security Notice**: Production endpoint URLs and personal Bearer tokens are **never** stored in this public repository. Obtain connection credentials from your internal workbench (`/app/profile`) or administrator.

---

## 1. Client Installation & Non-Destructive Upgrades (macOS & Windows)

1. Sign in to your internal workbench, open **`/app/profile`**, and save your outbound business card (English display name and corporate email).
2. Download **`Aceler_Codex_Kit.zip`** and extract it to your Desktop.
3. Run the platform installer (validates connectivity and MCP tools before committing changes, and preserves your personal custom skill notes):
   - **Windows PowerShell**: Hold `Shift` + right-click inside the extracted folder -> *Open in Terminal*, then run:
     ```powershell
     powershell -ExecutionPolicy Bypass -File .\install_aceler_codex.ps1
     ```
   - **macOS / Linux**:
     ```bash
     cd ~/Desktop/Aceler_Codex_Kit
     bash install_aceler_codex.sh
     ```
4. **Proxy Routing Tip**: Add your internal workbench domain to your proxy client's **`DIRECT`** rule list to avoid unnecessary tunnel latency or disconnects.

---

## 2. Daily Operational Conventions

1. **Historical Quote & Freight Lookups**: Always distinguish record nature (historical outbound quote vs. buyer target vs. internal approved reference) and Incoterm basis (`FOB` vs. `CIF`, verifying insurance inclusion explicitly).
2. **Asset Previews vs. Per-Batch Document Generation**: Assets flagged with `customer_delivery_hold` or `internal_reference` are available for inline preview only and blocked from direct outbound download. Formal customer-facing batch documents (TDS, COA, Quotation, PI/CI) must be generated per batch and approved by a supervisor.
3. **Troubleshooting Errors**: When encountering `403` or `429` responses, share the returned **`request_id`** (and `Retry-After` value) with your administrator for instant audit-log correlation.

---

## 3. Contributing Your Own Standalone Project (3-Step Safe Workflow)

> **Routing Rule**:
> - **Reusable, industry-generic tools, scripts, and templates** (containing zero real client data, zero real pricing, zero internal server IPs, and zero secrets): submit via Fork + Pull Request under **`contrib/<kebab-case-project-name>/`**.
> - **Internal projects coupled to private company systems or real business data**: create a **`Private`** repository inside the `aceler-labs` organization instead. Remember that code pushed to a public PR is immediately visible worldwide.

### Copy-Paste Prompt for Your Coding Agent (Codex / Claude / Antigravity)

```text
Please package and validate my local tool for contribution to https://github.com/aceler-labs/aceler-kb-workbench under the contrib/ directory:
1. Read contrib/README.md and contrib/_TEMPLATE/README.md.
2. Place all project files inside a dedicated contrib/<project-slug>/ subfolder (do not modify root files or src/), include a clear English README.md and .env.example, and strip all real API keys, tokens, .env files, local user paths, internal hostnames/IPs, client names, and files >10MB.
3. Before running git push, execute:
     python3 scripts/check_before_pr.py contrib/<project-slug>
   Only push and open a Pull Request after the check prints ALL_CLEAN_READY_FOR_PR.
```
