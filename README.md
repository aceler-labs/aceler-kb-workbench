# Aceler KB Workbench (`aceler-labs/aceler-kb-workbench`)

**Read-Only Knowledge Base, Remote MCP Server, Per-Batch Document Compliance Engine, and Cross-Platform Client Installer for B2B Industrial Teams**

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

---

## Overview

`aceler-kb-workbench` is an engineering workbench built for industrial and B2B commercial teams running AI coding and operations agents (Codex, Claude Code, Antigravity). It solves four recurring production challenges:

1. **Strict Data Loss Prevention (DLP)**: Serve technical specifications, historical USD price references, and ocean freight benchmarks to sales reps while keeping internal purchase floor costs, upstream supplier identities, and unredacted legacy client records strictly isolated.
2. **9-Axis Quote Comparability**: Prevent misleading price trendlines by grouping historical quotes strictly across nine comparability dimensions (product, grade, particle size, chemical spec, Incoterm, port of loading, destination market, packaging, and pricing unit), rendering trendlines only when `>= 3` homogeneous data points exist.
3. **Regulatory Market Isolation (`EU27` vs. Geographic Europe)**: Separate EU regulatory jurisdictions (`EU27`, EEA, and Northern Ireland `XI` under the Windsor Framework) from non-EU European markets (`GB`, `CH`, `NO`), and enforce server-side `customer_delivery_hold` blocks on pending-review regulatory files while keeping internal inline previews available.
4. **Atomic Rollback Client Installers (macOS & Windows)**: Pre-validate remote health and MCP tool handshakes before mutating local configs, preserve user-authored custom skill notes across upgrades, and roll back cleanly on mid-upgrade interruptions.

All data included in `demo_data/` is **100% synthetic** for local testing and CI verification.

---

## Key Capabilities

- **Unified Web Workbench & 12-Tool Remote MCP**: Backed by an immutable, atomic SQLite FTS5 release store serving both an HTMX web portal and a stateless Streamable HTTP MCP endpoint.
- **Per-Account Isolation & Full-Chain Auditing**: Hashed Bearer tokens, instant account revocation, anti-prefetch one-time login links, and 60 RPM per-user rate limiting with standard `429`, `Retry-After`, and `X-Request-ID` audit correlation.
- **Per-Batch A4 PDF Document Engine (`docgen`)**: Decouples 20 visual layout skins (`S1–S20`) from structured batch parameters, enforcing placeholder removal, market-specific term gates, supervisor approval fingerprinting (CAS), and reprint tamper checks.
- **Cross-Platform Client Kit**: `src/aceler_kb/codex_kit/install_aceler_codex.sh` (macOS/Linux) and `install_aceler_codex.ps1` (Windows PowerShell 5.1 & 7+).

---

## 1-Minute Local Quickstart

```bash
git clone https://github.com/aceler-labs/aceler-kb-workbench.git
cd aceler-kb-workbench
python3 -m venv .venv
source .venv/bin/activate
pip install -e . pytest pyyaml

# Run the pre-PR disinfectant and test suite
python scripts/check_before_pr.py
pytest -q
```

---

## Repository Layout

- `src/aceler_kb/` — Core search, auth, rate-limiting, DLP sanitization, 9-axis quote query, per-batch PDF docgen, and web routes
- `src/aceler_kb/codex_kit/` — Cross-platform atomic client installers and reference agent skills
- `skills_generic/` — Reusable office document skills (`docx`, `pdf`, `xlsx`)
- `contrib/` — Isolated compartment for team and community standalone tools (one directory per project)
- `scripts/check_before_pr.py` — Zero-dependency local pre-PR secret, identifier, and size validator
- `demo_data/` — Purely synthetic demonstration dataset
- `docs/TEAM_WORKFLOW_GUIDE.md` — Team onboarding, client upgrade workflow, and contribution runbook

---

## Discussions & Contributing

- **Ideas, Q&A, and Announcements**: Join **[GitHub Discussions](https://github.com/aceler-labs/aceler-kb-workbench/discussions)**.
- **Adding a Standalone Tool**: Place new tools under `contrib/<project-slug>/` and run `python3 scripts/check_before_pr.py contrib/<project-slug>` locally before opening a Pull Request. See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).
