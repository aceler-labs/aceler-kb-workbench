# `contrib/` — Standalone Community & Team Projects

This directory hosts standalone AI utilities, workflow scripts, and productivity integrations contributed by team members and open-source developers.

## Guidelines (4 Rules)
1. **One Directory per Project**: Place your project inside `contrib/<kebab-case-project-name>/` (copy `contrib/_TEMPLATE/` to start), including a dedicated English `README.md` and dependency notes. Do not add loose files to the repository root or modify `src/` unless fixing a core workbench bug.
2. **Zero Secrets & Zero Proprietary Data**: Never commit `.env` files, API keys, tokens, local home paths (e.g., `/Users/...`), internal server hostnames/IPs, real company/client identifiers, or commercial pricing. Document required environment variables via `.env.example`.
3. **Lightweight Source Only**: Files `> 10 MB`, `node_modules/`, `.venv/`, `*.sqlite*`, and archive blobs (`*.zip`, `*.tgz`) are rejected by CI.
4. **Mandatory Local Pre-PR Check**: Always run the local validator before pushing your branch:
   ```bash
   python3 scripts/check_before_pr.py contrib/<your-project-name>
   ```
   Open a Pull Request only after receiving `ALL_CLEAN_READY_FOR_PR`.
