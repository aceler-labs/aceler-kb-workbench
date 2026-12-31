# Aceler Codex 1-Minute Setup Guide (v2.0 · 12 MCP Tools + 20 Styles + Server-Side Batch PDF)

## 1. One-Command Installation

- **macOS / Linux**:
  ```bash
  cd ~/Desktop/Aceler_Codex_Kit
  bash install_aceler_codex.sh
  ```
- **Windows PowerShell (5.1 & 7+)**:
  ```powershell
  cd "$HOME\Desktop\Aceler_Codex_Kit"
  powershell -ExecutionPolicy Bypass -File .\install_aceler_codex.ps1
  ```

The installer uses a **validate-before-commit** transaction: it verifies `AGENTS.md`, the 4 bundled skills, `/healthz`, `POST /mcp initialize`, and `tools/list` (12 tools including `kb_render_batch_doc`). If the token is invalid, the network is unreachable, or the package is incomplete, it aborts with a non-zero exit code without touching your existing Codex config or custom personal notes.

## 2. Included Components (see `kit_manifest.json`)

- **12 Remote MCP Tools**: `kb_get_my_profile`, `kb_set_my_profile`, `kb_index`, `kb_search`, `kb_get_doc`, `kb_check_redlines`, `kb_list_assets`, `kb_get_asset_url`, `kb_get_quotes_reference`, `kb_list_media_and_styles`, `kb_docgen_schema`, `kb_render_batch_doc`.
- **4 Workflow Skills**: `aceler-email`, `aceler-doc-maker` (aligned with `S1–S20` layouts and 3-tier asset policy), `aceler-quote-check`, `aceler-linkedin`.

## 3. Troubleshooting

- **Tool execution prompt**: On first MCP invocation after restarting Codex, click **Allow** when prompted by your client.
- **`PROFILE_REQUIRED`**: Save your outbound English display name and corporate email on `/app/profile`, or ask Codex to invoke `kb_set_my_profile`.
- **Quota / Rate Limits**: When `RATE_LIMIT_EXCEEDED` or `DOC_DAILY_QUOTA_EXCEEDED` is returned, check the `Retry-After` or `Asia/Shanghai` reset timestamp and share `request_id` with your administrator if needed.
