/* Aceler Cockpit lightweight helpers — Feishu WebView safe, zero external deps */
(function () {
  let toastTimer = null;

  function showToast(msg) {
    let el = document.getElementById("aceler-toast");
    if (!el) {
      el = document.createElement("div");
      el.id = "aceler-toast";
      el.className = "toast";
      document.body.appendChild(el);
    }
    el.textContent = msg || "已复制到剪贴板";
    el.classList.add("show");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2000);
  }

  function fallbackCopy(text) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_e) {
      ok = false;
    }
    document.body.removeChild(ta);
    return ok;
  }

  async function copyText(text, label) {
    if (!text) return;
    let ok = false;
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        ok = true;
      } catch (_e) {
        ok = fallbackCopy(text);
      }
    } else {
      ok = fallbackCopy(text);
    }
    showToast(ok ? (label || "已复制，直接粘贴使用") : "复制失败，请长按手动选择");
  }

  function copyById(id, label) {
    const el = document.getElementById(id);
    if (!el) return;
    const text = (el.value !== undefined && el.tagName === "TEXTAREA") ? el.value : (el.textContent || "");
    copyText(text.trim(), label);
  }

  function openPdfModal(title, inlineUrl, downloadUrl) {
    const modal = document.getElementById("pdf-preview-modal");
    if (!modal) return;
    const tEl = document.getElementById("pdf-modal-title");
    const frame = document.getElementById("pdf-modal-frame");
    const dl = document.getElementById("pdf-modal-dl");
    if (tEl) tEl.textContent = title || "文件预览";
    if (frame) frame.src = inlineUrl;
    if (dl) dl.href = downloadUrl;
    modal.classList.remove("hidden");
  }

  function closePdfModal() {
    const modal = document.getElementById("pdf-preview-modal");
    if (!modal) return;
    const frame = document.getElementById("pdf-modal-frame");
    if (frame) frame.src = "about:blank";
    modal.classList.add("hidden");
  }

  function buildCodexTomlSnippet(publicUrl, osKind, tokenVal) {
    const cleanUrl = (publicUrl || "").replace(/\/+$/, "") + "/mcp";
    const tok = (tokenVal || "").trim() || "<在此粘贴总管理员给你的Token>";
    if (osKind === "win") {
      return (
        "# Windows PowerShell 一键写入 ~/.codex/config.toml\n" +
        "# 如需手动配置，请将以下片段加入 %USERPROFILE%\\.codex\\config.toml\n\n" +
        "[mcp_servers.aceler-kb]\n" +
        `url = "${cleanUrl}"\n` +
        `http_headers = { "Authorization" = "Bearer ${tok}" }\n\n` +
        "# 终端快速验证（需替换为真实 Token）：\n" +
        `# codex mcp list`
      );
    }
    return (
      "# macOS / Linux：写入 ~/.codex/config.toml\n" +
      "[mcp_servers.aceler-kb]\n" +
      `url = "${cleanUrl}"\n` +
      `http_headers = { "Authorization" = "Bearer ${tok}" }\n\n` +
      "# 验证命令：\n" +
      "# codex mcp list\n" +
      "# 若提示未登记名片，请对 Codex 说：调用 kb_set_my_profile 登记我的名片"
    );
  }

  window.AcelerUI = {
    showToast,
    copyText,
    copyById,
    openPdfModal,
    closePdfModal,
    buildCodexTomlSnippet,
  };
})();
