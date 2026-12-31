# AGENTS.md — AI Maintainer Rules for `aceler-labs/aceler-kb-workbench`

> This cleanroom repository backs the public open-source project `aceler-labs/aceler-kb-workbench`. Any AI agent operating here must follow these invariants:

1. **One-Way Cleanroom Core & Isolated `contrib/`**: Core `src/` modules are exported from an explicit allowlist via `aceler-oss-publish`; standalone contributed tools live strictly under `contrib/<project-slug>/`. Keep documentation, filenames, and descriptions in clean technical English.
2. **Zero-Tolerance Leak Firewall**: Never introduce proprietary company entities, internal server IPs/domains, local usernames, staff/client names, floor costs, or credentials (enforced across local git hooks, `scripts/check_before_pr.py`, and GitHub Actions CI).
3. **Human Review Before Push**: Remote pushes to `git@github-aceler-public:aceler-labs/aceler-kb-workbench.git` require presenting a `preview` diff to the repository owner first and passing `--allow-push`.
