#!/usr/bin/env python3
"""aceler-docgen — Unified AI per-batch document generator for Aceler / ADM.

Decouples visual style skin (S1–S20 from styles.yaml) from structured per-batch
document content (JSON spec), so salespeople can freely pick ANY compliant style
with experience-based recommendations while enforcing 6 hard compliance gates.

Subcommands:
  styles  [--doc-type <type>] [--market eu27|non_eu] [--json]
  schema  [--doc-type <type>]
  render  --spec <file_or_-> --out <out.pdf> [--png <preview.png>]
          [--allow-multipage] [--allow-verified-bank] [--html-out <debug.html>]
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import html
import json
import re
import subprocess
import sys
import tempfile
import threading
import unicodedata
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
import yaml

import os
import shutil

MCP_CONFIG = Path(__file__).resolve().parents[2] / "config"
STYLES_YAML = MCP_CONFIG / "styles.yaml"
MEDIA_YAML = MCP_CONFIG / "media_manifest.yaml"
_WS_ENV = os.environ.get("ACELER_WORKSPACE_DIR", "").strip()
WS_ROOT = Path(_WS_ENV) if _WS_ENV else None

def _detect_chrome() -> str:
    env_override = os.environ.get("ACELER_CHROME_BIN", "").strip()
    if env_override:
        return env_override
    for cand in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
    ):
        if cand and Path(cand).exists():
            return cand
    return "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


_RENDER_SEMAPHORE = threading.BoundedSemaphore(1)


class RenderConcurrencyBusyError(RuntimeError):
    """Raised when waiting for the single-slot headless Chrome render lock times out."""


def _get_render_lock_timeout() -> float:
    raw = os.environ.get("ACELER_RENDER_LOCK_TIMEOUT_SEC", "45").strip()
    try:
        return max(0.05, float(raw))
    except ValueError:
        return 45.0

CHROME = _detect_chrome()

BRAND_INFO: dict[str, dict[str, str]] = {
    "ADM": {
        "name": "ACELER DEMO INDUSTRIAL MINERALS",
        "short": "Aceler Demo / Aceler Demo Industrial Minerals",
        "tagline": "REFRACTORY & INDUSTRIAL MINERAL RAW MATERIALS",
        "address": "Suite 800, 100 Harbor Blvd, SamplePort, DemoCountry",
        "website": "www.aceler-demo.example.com",
    },
    "Aceler": {
        "name": "ACELER DEMO",
        "short": "Aceler Demo / Aceler Demo Industrial Minerals",
        "legal_name": "Aceler Demo Industrial Co., Ltd.",
        "tagline": "REFRACTORY & INDUSTRIAL MINERAL RAW MATERIALS",
        "address": "Suite 800, 100 Harbor Blvd, SamplePort, DemoCountry",
        "website": "www.aceler-demo.example.com",
    },
}

DEPRECATED_BRAND_NAMES: tuple[tuple[str, str], ...] = (
    ("deprecated brand name (missing Trading)", "aceler demo (legacy) co., ltd."),
    ("deprecated brand name", "aceler minerals china"),
    ("deprecated brand name", "aceler minerals"),
    ("deprecated brand name", "aceler demo (materials) co., ltd."),
    ("unapproved ADM legal variant", "aceler demo industrial (minerals) co., ltd."),
)

DOC_TYPE_BADGES_EN = {
    "tds": "TDS",
    "quotation": "QUOTATION",
    "coa": "COA",
    "pi_ci": "PI / CI",
    "packing_list": "PACKING LIST",
    "vendor_info": "VENDOR INFO",
    "comparison": "COMPARISON",
    "profile": "PROFILE",
    "eu_sds": "EU SDS",
    "msds_noneu": "MSDS",
}

DOC_TYPE_LABELS = {
    "tds": "TDS 技术规格书",
    "quotation": "正式报价单 Quotation",
    "coa": "化验单 COA（含重金属双拼）",
    "pi_ci": "形式/商业发票 PI / CI",
    "packing_list": "出口装箱单 Packing List",
    "vendor_info": "供应商建档表 Vendor Info",
    "comparison": "指标对标报告 Comparison",
    "profile": "公司简介 / 图文推介",
    "eu_sds": "欧盟 16 节 SDS",
    "msds_noneu": "非欧 16 节精简 MSDS (0 REACH)",
}

CHEM_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(Al2O3|SiO2|Fe2O3|TiO2|K2O|Na2O|P2O5|Cr2O3|H2O|B2O3|ZrO2|CO2)(?![A-Za-z0-9_])"
)
CHEM_HTML_MAP = {
    "Al2O3": "Al<sub>2</sub>O<sub>3</sub>",
    "SiO2": "SiO<sub>2</sub>",
    "Fe2O3": "Fe<sub>2</sub>O<sub>3</sub>",
    "TiO2": "TiO<sub>2</sub>",
    "K2O": "K<sub>2</sub>O",
    "Na2O": "Na<sub>2</sub>O",
    "P2O5": "P<sub>2</sub>O<sub>5</sub>",
    "Cr2O3": "Cr<sub>2</sub>O<sub>3</sub>",
    "H2O": "H<sub>2</sub>O",
    "B2O3": "B<sub>2</sub>O<sub>3</sub>",
    "ZrO2": "ZrO<sub>2</sub>",
    "CO2": "CO<sub>2</sub>",
}

UNIVERSAL_BANNED: list[tuple[str, str]] = [
    ("unverified claim", "unverified-facility-claim"),
    ("unverified claim", "unverified-output-claim"),
    ("unverified claim", "unverified-direct-claim"),
    ("unverified cert", "iso 9001"),
    ("unverified cert", "iso 17025"),
    ("tenure claim", "20 years"),
    ("tenure claim", "since 2006"),
    ("tenure claim", "since 2012"),
    ("tenure claim", "est. 2012"),
    ("third-party claim", "sgs"),
    ("third-party claim", "intertek"),
    ("third-party claim", "bureau veritas"),
    ("old address", "legacy_plaza"),
    ("old room", "9901"),
    ("old email", "foxmail"),
    ("old domain", "legacy-aceler-demo.example.com"),
    ("factory leak", "samplemill_gamma"),
    ("factory leak", "samplemill_delta"),
    ("factory leak", "ningxia"),
    ("old client leak", "legacyclientalpha"),
    ("old client leak", "legacy_buyer_02"),
    ("old client leak", "legacy_buyer_03"),
    ("old client leak", "legacy_buyer_04"),
    ("old client leak", "legacy_buyer_04_tr"),
    ("old client leak", "legacy_buyer_05"),
    ("old client leak", "trl legacyclientbeta"),
    ("old client leak", "legacy_buyer_06"),
    ("old client leak", "legacy_buyer_07"),
    ("old client leak", "legacy_buyer_08"),
    ("old client leak", "legacy_buyer_09"),
    ("legacy bank", "0000" + "1111" + "2222"),
    ("legacy bank", "demobanksg"),
    ("legacy bank", "ocbc"),
]

EU_BANNED: list[tuple[str, str]] = [
    ("EU corundum ban", "wfa"),
    ("EU corundum ban", "bfa"),
    ("EU corundum ban", "white fused alumina"),
    ("EU corundum ban", "brown fused alumina"),
    ("EU regulation ref", "DEMO-001"),
    ("REACH pseudo-claim", "reach certified"),
    ("REACH pseudo-claim", "all grades registered"),
    ("REACH pseudo-claim", "all lots registered"),
    ("REACH DBM error", "reach-registered dbm"),
]


def load_styles() -> list[dict[str, Any]]:
    data = yaml.safe_load(STYLES_YAML.read_text(encoding="utf-8"))
    return list(data.get("styles") or [])


def load_media_map() -> dict[str, dict[str, Any]]:
    if not MEDIA_YAML.exists():
        return {}
    data = yaml.safe_load(MEDIA_YAML.read_text(encoding="utf-8")) or {}
    items = data.get("media") or data.get("items") or []
    return {str(it.get("code") or it.get("media_id")): it for it in items}


def find_style(code_or_id: str) -> dict[str, Any]:
    key = (code_or_id or "").strip().lower()
    for s in load_styles():
        if key in (str(s.get("code") or "").lower(), str(s.get("style_id") or "").lower()):
            return s
    raise SystemExit(f"ERROR: Unknown style '{code_or_id}'. Run 'aceler-docgen styles' to list S1–S20.")


def fmt_text(val: Any) -> str:
    s = str("" if val is None else val)
    s = s.replace(">=", "≥").replace("<=", "≤").replace("alpha-SiC", "α-SiC")
    s = s.replace("—", " | ")
    esc = html.escape(s)
    esc = CHEM_TOKEN_RE.sub(lambda m: CHEM_HTML_MAP[m.group(1)], esc)
    return esc


def _b64_img(path: Path) -> str:
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    if path.suffix.lower() == ".webp":
        mime = "image/webp"
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def _locate_photo_file(code: str, meta: dict[str, Any]) -> Optional[Path]:
    rel = meta.get("file_path") or meta.get("path") or ""
    cand = Path(rel) if (rel and Path(rel).is_absolute()) else ((WS_ROOT / rel) if (WS_ROOT and rel) else Path(""))
    if cand and cand.is_file():
        return cand
    if WS_ROOT:
        hits = list((WS_ROOT / "04_产品包装与装柜实拍素材/已目检可外发图").glob(f"*_{code}.*"))
        if hits:
            return hits[0]
    return None


def _compute_style_definition_sha256(style_obj: Optional[dict[str, Any]]) -> str:
    import hashlib
    if not style_obj:
        return ""
    blob = json.dumps(style_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _compute_photo_hashes(spec: dict[str, Any]) -> list[dict[str, str]]:
    """Compute SHA-256 hashes of actual photo bytes referenced by spec['photos'] (QA-10 · 3A)."""
    import hashlib
    req = spec.get("photos") or []
    if not req:
        return []
    media_map = load_media_map()
    out: list[dict[str, str]] = []
    for item in req:
        code = str(item.get("code") if isinstance(item, dict) else item).strip()
        cap = _norm_ws((item.get("caption") if isinstance(item, dict) else "") or "")
        meta = media_map.get(code)
        if not meta:
            out.append({"code": code, "caption": cap, "sha256": "UNKNOWN_MEDIA_CODE"})
            continue
        cand = _locate_photo_file(code, meta)
        if cand is None or not cand.is_file():
            out.append({"code": code, "caption": cap, "sha256": "MISSING_FILE"})
            continue
        out.append({"code": code, "caption": cap, "sha256": hashlib.sha256(cand.read_bytes()).hexdigest()})
    return out


def _resolve_photos(spec: dict[str, Any], market: str) -> list[dict[str, str]]:
    req = spec.get("photos") or []
    if not req:
        return []
    media_map = load_media_map()
    resolved: list[dict[str, str]] = []
    for item in req:
        code = item.get("code") if isinstance(item, dict) else str(item)
        cap = (item.get("caption") if isinstance(item, dict) else "") or ""
        meta = media_map.get(code)
        if not meta:
            raise ValueError(f"Unknown media photo code: {code}")
        if market == "eu27" and meta.get("eu_blocked"):
            raise ValueError(f"EU27 COMPLIANCE BLOCK: Photo {code} is marked eu_blocked=true and cannot be embedded!")
        cand = _locate_photo_file(code, meta)
        if cand is None or not cand.is_file():
            if WS_ROOT:
                raise ValueError(f"Photo file not found on disk for code {code}")
            raise ValueError(f"Photo file not found on disk for code {code} (set ACELER_WORKSPACE_DIR)")
        resolved.append({"code": code, "caption": cap or str(meta.get("title") or code), "uri": _b64_img(cand)})
    return resolved


# ---------------------------------------------------------------------------
# HTML Builders (Signature Layouts + Universal Cross-Doc Skin Engine)
# ---------------------------------------------------------------------------
def _render_meta_grid(meta: list[list[str]], style_code: str) -> str:
    if not meta:
        return ""
    if style_code == "S16":
        rows = "\n".join(
            f'<tr><th class="meta-k">{fmt_text(k)}</th><td class="meta-v">{fmt_text(v)}</td></tr>'
            for k, v in meta
        )
        return f'<table class="s16-meta">{rows}</table>'
    if style_code in ("S17", "S18", "S19"):
        rows = "\n".join(
            f'<tr><th>{fmt_text(k)}</th><td>{fmt_text(v)}</td></tr>'
            for k, v in meta
        )
        return f'<table class="kv-meta">{rows}</table>'
    if style_code in ("S20", "S8"):
        # 2-column classic bordered pairs
        html_rows = []
        for i in range(0, len(meta), 2):
            k1, v1 = meta[i]
            left = f"<strong>{fmt_text(k1)}</strong><br>{fmt_text(v1).replace(chr(10), '<br>')}"
            if i + 1 < len(meta):
                k2, v2 = meta[i + 1]
                right = f"<strong>{fmt_text(k2)}</strong><br>{fmt_text(v2).replace(chr(10), '<br>')}"
            else:
                right = "&nbsp;"
            html_rows.append(f"<tr><td>{left}</td><td>{right}</td></tr>")
        return f'<table class="box-pairs">{"".join(html_rows)}</table>'
    cells = "\n".join(
        f'<div class="id-item"><div class="id-k">{fmt_text(k)}</div><div class="id-v">{fmt_text(v)}</div></div>'
        for k, v in meta
    )
    return f'<div class="id-strip">{cells}</div>'


def _render_table_block(tbl: dict[str, Any], extra_cls: str = "") -> str:
    headers = tbl.get("headers") or []
    rows = tbl.get("rows") or []
    title = tbl.get("title") or ""
    footnote = tbl.get("footnote") or ""
    aligns = tbl.get("align") or []
    ths = []
    for idx, h in enumerate(headers):
        al = aligns[idx] if idx < len(aligns) else ("c" if idx > 0 and len(headers) >= 3 else "l")
        ths.append(f'<th class="{al}">{fmt_text(h)}</th>')
    trs = []
    for r in rows:
        if isinstance(r, dict) and r.get("subhead"):
            trs.append(
                f'<tr class="subhead"><td colspan="{len(headers)}">{fmt_text(r["subhead"])}</td></tr>'
            )
            continue
        is_total = isinstance(r, dict) and r.get("total")
        vals = r.get("cells") if isinstance(r, dict) else r
        tds = []
        for idx, v in enumerate(vals):
            al = aligns[idx] if idx < len(aligns) else ("c" if idx > 0 and len(headers) >= 3 else "l")
            tds.append(f'<td class="{al}">{fmt_text(v).replace(chr(10), "<br>")}</td>')
        cls = "total-row" if is_total else ""
        trs.append(f'<tr class="{cls}">{"".join(tds)}</tr>')
    head_html = f'<div class="sec-h">{fmt_text(title)}</div>' if title else ""
    foot_html = f'<div class="tbl-fn">{fmt_text(footnote)}</div>' if footnote else ""
    return (
        f'{head_html}<table class="data {extra_cls}">'
        f'<thead><tr>{"".join(ths)}</tr></thead><tbody>{"".join(trs)}</tbody></table>{foot_html}'
    )


def _render_heavy_metal_split(main_tbl: dict[str, Any], hm_tbl: dict[str, Any]) -> str:
    return (
        '<div class="split-2">'
        f'<div>{_render_table_block(main_tbl)}</div>'
        f'<div>{_render_table_block(hm_tbl)}</div>'
        "</div>"
    )


ALLOWED_DOC_TYPES = frozenset({
    "tds", "quotation", "coa", "pi_ci", "packing_list",
    "vendor_info", "comparison", "profile", "eu_sds", "msds_noneu",
})
ALLOWED_APPROVAL_STATUSES = frozenset({
    "approved", "draft", "unapproved", "draft_unapproved", "pending_review",
})
ALLOWED_TOP_SPEC_KEYS = frozenset({
    "style", "brand", "market", "doc_type", "doc_version", "release_mode",
    "approval_record", "approval_id", "prepared_for", "prepared_by", "contact_email",
    "date", "doc_ref", "title", "subtitle", "meta", "intro", "tables", "sections",
    "dual_boxes", "combo_coa", "heavy_metal_split", "photos", "signature_block",
    "compliance_note", "footer_note", "customs_or_contract_use", "qa_synthetic_sample",
    "allow_client_name", "lot_no", "expected_lot_no", "test_method",
    "source_coa_verified", "ccm85_unverified_duplicate", "require_batch_check",
    "approval_status", "reprint_meta", "orientation", "id_strip",
    "bank_details_on_separate_sheet", "source_evidence", "authorized_issuer",
})
ALLOWED_SECTION_KEYS = frozenset({"title", "body", "paragraphs", "bullets", "kvs"})
FORMAL_APPROVAL_REQUIRED_TYPES = frozenset({
    "quotation", "coa", "pi_ci", "packing_list", "tds", "eu_sds", "msds_noneu", "comparison",
})
SOURCE_EVIDENCE_REQUIRED_TYPES = frozenset({
    "tds", "msds_noneu", "eu_sds", "coa",
})
ALLOWED_SOURCE_TYPES = frozenset({
    "product_card_and_ref_tds", "batch_coa", "product_sds", "controlled_qa_synthetic_spec",
})
LEGACY_ADMIN_EMAIL = "lead_admin@aceler-demo.example.com"
_PLACEHOLDER_APPROVAL_TOKENS = (
    "fs-app-yyyy-001", "authorized supervisor", "example buyer",
    "tbd", "pending", "awaiting", "draft", "待批", "待审", "待填", "未批", "草稿", "n/a", "none",
)


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _is_valid_cas_number(raw: str) -> bool:
    """Validate CAS Registry Number format and standard check digit (e.g., 409-21-2)."""
    s = str(raw or "").strip()
    m = re.fullmatch(r"(\d{2,7})-(\d{2})-(\d)", s)
    if not m:
        return False
    digits = m.group(1) + m.group(2)
    check = int(m.group(3))
    total = sum(int(ch) * (idx + 1) for idx, ch in enumerate(reversed(digits)))
    return (total % 10) == check


def _extract_profile_identity(profile: dict[str, Any] | None) -> tuple[str, str]:
    if not profile:
        return "", ""
    name = str(profile.get("display_name_en") or "").strip()
    title = str(profile.get("title_en") or "").strip()
    if "notitle_rep" in name.lower():
        title = ""
    prepared_by = f"{name}, {title}" if (name and title) else name
    email = str(profile.get("email") or "").strip().lower()
    return prepared_by, email


def _is_legacy_dean_identity(name_val: str, email_val: str) -> bool:
    nl = (name_val or "").strip().lower()
    el = (email_val or "").strip().lower()
    return ("dean li" in nl) or (el == LEGACY_ADMIN_EMAIL)


def _is_authorized_for_legacy_dean(
    *,
    profile: dict[str, Any] | None = None,
    authorized_issuer: dict[str, Any] | None = None,
    server_bound_authorized_issuer: bool = False,
) -> bool:
    """QA-10 (1A): Remove unconditional role=='admin' bypass.
    Legacy p01 signer 'Lead Admin' / 'lead_admin@aceler-demo.example.com' is permitted ONLY when:
      1) the caller's own registered profile email IS lead_admin@aceler-demo.example.com, OR
      2) a trusted server approval record explicitly binds authorized_issuer (name + email + authorization_note).
    """
    if profile and str(profile.get("email") or "").strip().lower() == LEGACY_ADMIN_EMAIL:
        return True
    if server_bound_authorized_issuer and authorized_issuer:
        ai_n = _norm_ws(authorized_issuer.get("name") or "")
        ai_e = str(authorized_issuer.get("email") or "").strip().lower()
        ai_note = _norm_ws(authorized_issuer.get("authorization_note") or "")
        if ai_n and ai_e == LEGACY_ADMIN_EMAIL and ai_note:
            return True
    return False


def normalize_doc_spec(
    spec: dict[str, Any],
    *,
    profile: dict[str, Any] | None = None,
    user: Any = None,
    authorized_issuer: dict[str, Any] | None = None,
    server_bound_authorized_issuer: bool = False,
    release_mode_override: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Canonicalize document spec (style, orientation, market, identity) shared identically
    by approval registration, formal rendering, and reprint comparison."""
    errs: list[str] = []
    work = json.loads(json.dumps(spec, ensure_ascii=False))
    if not isinstance(work, dict):
        return {}, ["Gate 5 (INVALID_SPEC): Specification must be a JSON object."]

    rel_mode = str(release_mode_override if release_mode_override is not None else (work.get("release_mode") or "draft")).strip().lower()
    work["release_mode"] = rel_mode
    work["doc_type"] = str(work.get("doc_type") or "").strip().lower()
    work["doc_version"] = str(work.get("doc_version") or "").strip()
    work["brand"] = str(work.get("brand") or "ADM").strip() or "ADM"
    work["date"] = _norm_ws(work.get("date") or "")
    work["prepared_for"] = _norm_ws(work.get("prepared_for") or "")
    work["doc_ref"] = _norm_ws(work.get("doc_ref") or "")
    work["lot_no"] = str(work.get("lot_no") or "").strip()
    work["test_method"] = str(work.get("test_method") or "").strip()
    work["bank_details_on_separate_sheet"] = bool(work.get("bank_details_on_separate_sheet"))
    work["customs_or_contract_use"] = bool(work.get("customs_or_contract_use"))

    raw_style = str(work.get("style") or "S16").strip()
    style_obj: dict[str, Any] | None = None
    try:
        style_obj = find_style(raw_style)
        work["style"] = str(style_obj.get("code") or raw_style).strip().upper()
    except SystemExit:
        errs.append(f"Gate 5 (UNKNOWN_STYLE): Unknown style '{raw_style}'.")
        work["style"] = raw_style.upper()

    raw_ori = str(work.get("orientation") or "").strip().lower()
    if raw_ori and raw_ori not in ("portrait", "landscape"):
        errs.append(f"Gate 5 (INVALID_ORIENTATION): orientation must be 'portrait' or 'landscape' (got '{raw_ori}').")
    style_ori = str((style_obj or {}).get("orientation") or "").strip().lower()
    work["orientation"] = "landscape" if (raw_ori == "landscape" or (not raw_ori and style_ori == "landscape")) else "portrait"

    raw_mkt = str(work.get("market") or "").strip()
    if raw_mkt:
        mk_canon, mk_err = normalize_docgen_market(raw_mkt)
        if mk_canon == "clarify_required":
            errs.append(f"Gate 1 (CLARIFY_REQUIRED): {mk_err}")
        elif mk_canon == "invalid":
            errs.append(f"Gate 1 (INVALID_MARKET): {mk_err}")
        else:
            work["market"] = mk_canon

    work["qa_synthetic_sample"] = bool(work.get("qa_synthetic_sample"))
    is_draft_or_qa = rel_mode == "draft"
    if rel_mode in ("formal", "reprint") and work["qa_synthetic_sample"]:
        errs.append(
            "Gate 5 (SYNTHETIC_SAMPLE_APPROVAL_FORBIDDEN): qa_synthetic_sample=true cannot be used with formal or reprint release_mode."
        )
    raw_app_st = str(work.get("approval_status") or "").strip().lower()
    if rel_mode in ("formal", "reprint") and raw_app_st and raw_app_st != "approved":
        errs.append(
            f"Gate 5 (APPROVAL_PENDING): formal/reprint requires approval_status='approved' when specified (got '{raw_app_st}')."
        )

    # Explicit authorized issuer normalization (QA-10 1A: client-supplied authorized_issuer is NEVER trusted on formal/reprint!)
    eff_auth_issuer: dict[str, str] | None = None
    spec_ai = work.get("authorized_issuer")
    if server_bound_authorized_issuer and isinstance(authorized_issuer, dict):
        ai_name = _norm_ws(authorized_issuer.get("name") or "")
        ai_email = str(authorized_issuer.get("email") or "").strip().lower()
        ai_reason = _norm_ws(authorized_issuer.get("authorization_note") or "")
        if not (ai_name and ai_email):
            errs.append("Gate 5 (SIGNER_IDENTITY_MISMATCH): server-bound authorized_issuer requires both name and email.")
        elif not ai_reason:
            errs.append("Gate 5 (AUTHORIZED_ISSUER_REASON_REQUIRED): server-bound authorized_issuer requires non-empty authorization_note/reason.")
        else:
            eff_auth_issuer = {"name": ai_name, "email": ai_email, "authorization_note": ai_reason}
            if isinstance(spec_ai, dict):
                s_n = _norm_ws(spec_ai.get("name") or "")
                s_e = str(spec_ai.get("email") or "").strip().lower()
                if (s_n and s_n.lower() != ai_name.lower()) or (s_e and s_e != ai_email):
                    errs.append("Gate 5 (SIGNER_IDENTITY_MISMATCH): spec.authorized_issuer conflicts with server-bound approval authorized_issuer.")
            work["authorized_issuer"] = eff_auth_issuer
    elif (authorized_issuer is not None or spec_ai is not None) and not is_draft_or_qa:
        cand_ai = authorized_issuer if authorized_issuer is not None else spec_ai
        if not isinstance(cand_ai, dict):
            errs.append("Gate 5 (SIGNER_IDENTITY_MISMATCH): authorized_issuer must be an object with name and email.")
        else:
            c_n = _norm_ws(cand_ai.get("name") or "")
            c_e = str(cand_ai.get("email") or "").strip().lower()
            if _is_legacy_dean_identity(c_n, c_e):
                errs.append("Gate 5 (FORBIDDEN_LEGACY_SIGNER): Legacy signer in authorized_issuer must be explicitly bound in server approval_records with reason.")
            else:
                errs.append("Gate 5 (SIGNER_IDENTITY_MISMATCH): Client-supplied authorized_issuer is not accepted on formal/reprint without server approval binding.")

    prof_name, prof_email = _extract_profile_identity(profile)
    if eff_auth_issuer:
        exp_name, exp_email = eff_auth_issuer["name"], eff_auth_issuer["email"]
    else:
        exp_name, exp_email = prof_name, prof_email

    sub_name = _norm_ws(work.get("prepared_by") or "")
    sub_email = str(work.get("contact_email") or "").strip().lower()

    # Check if caller tried to spoof someone else's name or email
    if exp_name or exp_email:
        if sub_name and exp_name:
            exp_base = exp_name.split(",", 1)[0].strip().lower()
            sub_base = sub_name.split(",", 1)[0].strip().lower()
            if sub_name.lower() != exp_name.lower() and sub_base != exp_base:
                errs.append(
                    f"Gate 5 (SIGNER_IDENTITY_MISMATCH): prepared_by '{sub_name}' does not match bound identity '{exp_name}'."
                )
        if sub_email and exp_email and sub_email != exp_email:
            errs.append(
                f"Gate 5 (SIGNER_IDENTITY_MISMATCH): contact_email '{sub_email}' does not match bound identity email '{exp_email}'."
            )
        work["prepared_by"] = sub_name if sub_name else exp_name
        work["contact_email"] = sub_email if sub_email else exp_email
    else:
        work["prepared_by"] = sub_name
        work["contact_email"] = sub_email

    # Also validate signature_block.person consistency when present
    sb = work.get("signature_block")
    sb_person = _norm_ws(sb.get("person") or "") if isinstance(sb, dict) else ""
    if sb_person and exp_name:
        exp_base = exp_name.split(",", 1)[0].strip().lower()
        sbp_base = sb_person.split(",", 1)[0].strip().lower()
        if sb_person.lower() != exp_name.lower() and sbp_base != exp_base:
            errs.append(
                f"Gate 5 (SIGNER_IDENTITY_MISMATCH): signature_block.person '{sb_person}' does not match bound identity '{exp_name}'."
            )

    # Global ban on legacy p01 'Lead Admin' / 'lead_admin@aceler-demo.example.com' unless profile IS Lead or server approval explicitly bound authorized_issuer
    if not is_draft_or_qa:
        if (
            _is_legacy_dean_identity(work.get("prepared_by") or "", work.get("contact_email") or "")
            or _is_legacy_dean_identity(sb_person, "")
        ) and not _is_authorized_for_legacy_dean(
            profile=profile,
            authorized_issuer=eff_auth_issuer,
            server_bound_authorized_issuer=server_bound_authorized_issuer,
        ):
            errs.append(
                "Gate 5 (FORBIDDEN_LEGACY_SIGNER): Legacy p01 signer 'Lead Admin' / 'lead_admin@aceler-demo.example.com' is forbidden without Lead's own profile or server-bound authorized_issuer (with reason)."
            )
        elif user is not None and not (exp_name and exp_email):
            errs.append(
                "Gate 5 (PROFILE_REQUIRED): Formal/reprint document requires a registered personal profile or server-bound authorized_issuer (even for admin/exec)."
            )

    return work, errs


def compute_doc_content_fingerprint(spec: dict[str, Any]) -> str:
    """Deterministic SHA-256 fingerprint binding approval strictly to ALL PDF-visible content,
    including style code, style definition hash, photo byte hashes, orientation, date,
    sender identity, authorized issuer, source evidence, and qa_synthetic_sample banner state.

    Contract note (QA-11 P2):
      - `qa_synthetic_sample` alters the visible top banner on the PDF and IS included here.
      - `release_mode` is intentionally excluded (listed in REPRINT_ALLOWED_DIFF_FIELDS) so an
        approved formal issuance and its exact historical reprint share the same business fingerprint.
      - `approval_status` is enforced via the trusted server approval_records table and state
        consistency checks in normalize_doc_spec() / kb_approve_batch_doc().
    """
    import hashlib

    raw_mkt = str(spec.get("market") or "").strip()
    mk_canon, _ = normalize_docgen_market(raw_mkt) if raw_mkt else ("", "")
    raw_style = str(spec.get("style") or "S16").strip()
    style_def_sha = ""
    try:
        st_obj = find_style(raw_style)
        style_code = str(st_obj.get("code") or raw_style).strip().upper()
        style_ori = str(st_obj.get("orientation") or "").strip().lower()
        style_def_sha = _compute_style_definition_sha256(st_obj)
    except SystemExit:
        style_code = raw_style.upper()
        style_ori = ""
    raw_ori = str(spec.get("orientation") or "").strip().lower()
    eff_ori = "landscape" if (raw_ori == "landscape" or (not raw_ori and style_ori == "landscape")) else "portrait"

    payload = {
        "style": style_code,
        "style_definition_sha256": style_def_sha,
        "orientation": eff_ori,
        "qa_synthetic_sample": bool(spec.get("qa_synthetic_sample")),
        "doc_type": str(spec.get("doc_type") or "").strip().lower(),
        "doc_version": str(spec.get("doc_version") or "").strip(),
        "date": _norm_ws(spec.get("date") or ""),
        "prepared_by": _norm_ws(spec.get("prepared_by") or ""),
        "contact_email": str(spec.get("contact_email") or "").strip().lower(),
        "authorized_issuer": spec.get("authorized_issuer") or None,
        "source_evidence": spec.get("source_evidence") or None,
        "bank_details_on_separate_sheet": bool(spec.get("bank_details_on_separate_sheet")),
        "market": mk_canon or raw_mkt.lower(),
        "brand": str(spec.get("brand") or "ADM").strip(),
        "prepared_for": _norm_ws(spec.get("prepared_for") or ""),
        "doc_ref": _norm_ws(spec.get("doc_ref") or ""),
        "lot_no": str(spec.get("lot_no") or "").strip(),
        "test_method": str(spec.get("test_method") or "").strip(),
        "customs_or_contract_use": bool(spec.get("customs_or_contract_use")),
        "title": _norm_ws(spec.get("title") or ""),
        "subtitle": _norm_ws(spec.get("subtitle") or ""),
        "intro": _norm_ws(spec.get("intro") or ""),
        "meta": spec.get("meta") or [],
        "id_strip": spec.get("id_strip") or None,
        "tables": spec.get("tables") or [],
        "heavy_metal_split": spec.get("heavy_metal_split") or None,
        "sections": spec.get("sections") or [],
        "dual_boxes": spec.get("dual_boxes") or [],
        "combo_coa": spec.get("combo_coa") or None,
        "photos": spec.get("photos") or [],
        "photo_hashes": _compute_photo_hashes(spec),
        "signature_block": spec.get("signature_block") or None,
        "compliance_note": _norm_ws(spec.get("compliance_note") or ""),
        "footer_note": _norm_ws(spec.get("footer_note") or ""),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


REPRINT_ALLOWED_DIFF_FIELDS = frozenset({"release_mode", "reprint_meta"})


def compare_reprint_payload(original_spec: dict[str, Any], reprint_spec: dict[str, Any]) -> dict[str, Any]:
    """Normalized field-level diff report proving reprint preserves 100% of business payload."""
    all_keys = sorted(set(original_spec.keys()) | set(reprint_spec.keys()))
    allowed_diffs: list[dict[str, Any]] = []
    disallowed_diffs: list[dict[str, Any]] = []
    for k in all_keys:
        ov = original_spec.get(k)
        rv = reprint_spec.get(k)
        if json.dumps(ov, ensure_ascii=False, sort_keys=True) != json.dumps(rv, ensure_ascii=False, sort_keys=True):
            entry = {"field": k, "original": ov, "reprint": rv}
            if k in REPRINT_ALLOWED_DIFF_FIELDS:
                allowed_diffs.append(entry)
            else:
                disallowed_diffs.append(entry)
    return {
        "business_fields_identical": len(disallowed_diffs) == 0,
        "allowed_diff_whitelist": sorted(REPRINT_ALLOWED_DIFF_FIELDS),
        "allowed_diffs": allowed_diffs,
        "disallowed_diffs": disallowed_diffs,
        "original_fingerprint": compute_doc_content_fingerprint(original_spec),
        "reprint_fingerprint": compute_doc_content_fingerprint(reprint_spec),
    }


def _render_sections(sections: list[dict[str, Any]], style_code: str) -> str:
    out = []
    for sec in sections:
        stitle = sec.get("title") or ""
        body_raw = sec.get("body")
        bullets = sec.get("bullets") or []
        paragraphs = sec.get("paragraphs") or []
        kvs = sec.get("kvs") or []
        body_parts = []
        if isinstance(body_raw, str) and body_raw.strip():
            for ln in body_raw.splitlines():
                if ln.strip():
                    body_parts.append(f'<p class="sec-p">{fmt_text(ln.strip())}</p>')
        elif isinstance(body_raw, list):
            for ln in body_raw:
                if str(ln or "").strip():
                    body_parts.append(f'<p class="sec-p">{fmt_text(str(ln).strip())}</p>')
        for p in paragraphs:
            body_parts.append(f'<p class="sec-p">{fmt_text(p)}</p>')
        if bullets:
            items = []
            for b in bullets:
                if ":" in b and len(b.split(":", 1)[0]) < 34:
                    k, rest = b.split(":", 1)
                    items.append(f"<li><strong>{fmt_text(k)}:</strong>{fmt_text(rest)}</li>")
                else:
                    items.append(f"<li>{fmt_text(b)}</li>")
            body_parts.append(f'<ul class="sec-ul">{"".join(items)}</ul>')
        if kvs:
            rows = "".join(
                f'<tr><th class="kv-k">{fmt_text(k)}</th><td>{fmt_text(v)}</td></tr>'
                for k, v in kvs
            )
            body_parts.append(f'<table class="kv-sec">{rows}</table>')
        cls = "reg-block" if style_code == "S19" else "sec-block"
        out.append(f'<div class="{cls}"><div class="sec-h">{fmt_text(stitle)}</div>{"".join(body_parts)}</div>')
    return "\n".join(out)


def _render_photos_strip(photos: list[dict[str, str]]) -> str:
    if not photos:
        return ""
    cards = "".join(
        f'<div class="photo-cell"><img src="{p["uri"]}" alt="{html.escape(p["caption"])}">'
        f'<div class="photo-cap">{fmt_text(p["caption"])}</div></div>'
        for p in photos
    )
    return f'<div class="photo-strip">{cards}</div>'


def build_html(spec: dict[str, Any], style: dict[str, Any], photos: list[dict[str, str]]) -> str:
    code = str(style.get("code") or "S1")
    pal = style.get("palette") or {}
    primary = pal.get("primary") or "#122B4A"
    accent = pal.get("accent") or pal.get("heading") or primary
    tint = pal.get("tint") or "#F4F6F9"
    tint_alt = pal.get("tint_alt") or "#FBFBFD"
    border = pal.get("border") or "#CBD5E1"
    body_text = pal.get("body_text") or "#1A2433"
    th_text = pal.get("table_header_text")
    if not th_text:
        th_text = "#111827" if code in ("S16", "S8", "S20") else "#FFFFFF"

    brand_key = str(spec.get("brand") or "ADM")
    if brand_key not in BRAND_INFO:
        brand_key = "ADM"
    brand = dict(BRAND_INFO[brand_key])
    doc_type_norm = str(spec.get("doc_type") or "").strip().lower()
    if (
        brand_key == "Aceler"
        and doc_type_norm in ("pi_ci", "packing_list")
        and spec.get("customs_or_contract_use") is True
    ):
        legal = brand.get("legal_name", "")
        if legal:
            brand["name"] = legal.upper()
            brand["short"] = legal

    qa_banner_html = ""
    rel_mode_low = str(spec.get("release_mode") or "draft").strip().lower()
    src_ev = spec.get("source_evidence") if isinstance(spec.get("source_evidence"), dict) else {}
    is_synth_demo_src = str(src_ev.get("source_type") or "").strip().lower() == "controlled_qa_synthetic_spec"
    if spec.get("qa_synthetic_sample"):
        qa_banner_html = (
            '<div class="qa-synth-banner">'
            "SYNTHETIC QA SAMPLE — FOR LAYOUT &amp; GATE VERIFICATION ONLY · DO NOT ISSUE TO CUSTOMERS "
            "（合成 QA 样件，仅用于版式与门禁验证，不得对外使用）"
            "</div>"
        )
    elif is_synth_demo_src:
        qa_banner_html = (
            '<div class="qa-synth-banner">'
            "CONTROLLED SYNTHETIC DEMO | NOT FOR CUSTOMER DISTRIBUTION · PENDING PRODUCT-LEVEL SDS / COA VERIFICATION "
            "（受控合成门禁演示样件 · 禁对客外发 · 待真实产品级安全资料核准）"
            "</div>"
        )
    elif rel_mode_low == "reprint":
        rmeta = spec.get("reprint_meta") or {}
        orig_d = html.escape(str(rmeta.get("original_issue_date") or "Recorded"))
        orig_tok = html.escape(str(rmeta.get("original_doc_token") or ""))
        rep_ts = html.escape(str(rmeta.get("reprinted_at_utc") or ""))
        app_id_s = html.escape(str(rmeta.get("approval_id") or ""))
        tok_part = f" · Orig Ref: {orig_tok}" if orig_tok else ""
        ts_part = f" · Reprinted: {rep_ts}" if rep_ts else ""
        qa_banner_html = (
            '<div class="qa-synth-banner" style="background:#EFF6FF;color:#1E3A8A;border-color:#1D4ED8;">'
            f"HISTORICAL REPRINT · Original Issue Date: {orig_d}{tok_part}{ts_part} · Approval: {app_id_s} · Terms Unchanged "
            "（历史原件重印 · 原条款未变更 · 不可作为新报价使用）"
            "</div>"
        )
    elif rel_mode_low == "draft":
        qa_banner_html = (
            '<div class="qa-synth-banner">'
            "DRAFT ONLY — PENDING SUPERVISOR APPROVAL · DO NOT SEND TO CUSTOMERS "
            "（草稿件 · 未绑定主管终审批准 · 严禁对客发送）"
            "</div>"
        )

    title = spec.get("title") or DOC_TYPE_LABELS.get(str(spec.get("doc_type") or ""), "Document")
    subtitle = spec.get("subtitle") or ""
    prepared_for = spec.get("prepared_for") or ""
    doc_ref = spec.get("doc_ref") or ""
    date_str = spec.get("date") or ""
    contact_email = spec.get("contact_email") or "quotes@aceler-demo.example.com"
    prepared_by = spec.get("prepared_by") or ""
    intro = spec.get("intro") or ""
    footer_note = spec.get("compliance_note") or ""
    if (
        str(spec.get("doc_type") or "").strip().lower() == "pi_ci"
        and spec.get("bank_details_on_separate_sheet") is True
    ):
        sep_clause = "Bank details will be provided separately upon contract confirmation."
        if sep_clause.lower() not in footer_note.lower():
            footer_note = f"{footer_note} {sep_clause}".strip() if footer_note else sep_clause
    orientation = "landscape" if (spec.get("orientation") == "landscape" or style.get("orientation") == "landscape") else "portrait"

    # Font pairing (explicit Simplified Chinese Noto CJK SC fallbacks for Linux/Ubuntu Chrome)
    if code in ("S16", "S3", "S5"):
        body_font = 'Georgia, "Times New Roman", "Noto Serif CJK SC", "Noto Sans CJK SC", "Songti SC", serif'
        head_font = (
            '"Helvetica Neue", Arial, "Noto Sans CJK SC", "PingFang SC", sans-serif'
            if code == "S16"
            else 'Georgia, "Times New Roman", "Noto Serif CJK SC", "Noto Sans CJK SC", serif'
        )
    elif code in ("S8", "S20"):
        body_font = '"Times New Roman", Georgia, "Noto Serif CJK SC", "Noto Sans CJK SC", serif'
        head_font = '"Times New Roman", Georgia, "Noto Serif CJK SC", "Noto Sans CJK SC", serif'
    elif code == "S12":
        body_font = '"Hiragino Kaku Gothic ProN", "Noto Sans CJK JP", "Noto Sans CJK SC", "Helvetica Neue", Arial, sans-serif'
        head_font = '"Hiragino Mincho ProN", "Noto Serif CJK JP", "Noto Serif CJK SC", Georgia, serif'
    else:
        body_font = '"Helvetica Neue", Helvetica, Arial, "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif'
        head_font = '"Helvetica Neue", Helvetica, Arial, "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif'

    # S16 / S8 / S20 pure B&W crisp styles; S17 white + navy top rule; S19 steel-blue registration banner
    if code == "S16":
        meta_line = "  |  ".join(
            [x for x in (f"Prepared for: {prepared_for}" if prepared_for else "", f"Date: {date_str}" if date_str else "", doc_ref) if x]
        )
        header_html = f"""
        <div class="hd-s16">
          <div class="hd-s16-brand">{html.escape(brand["name"])}</div>
          <div class="hd-s16-title">{fmt_text(title)}</div>
          {f'<div class="hd-s16-sub">{fmt_text(subtitle)}</div>' if subtitle else ''}
          {f'<div class="hd-s16-meta">{fmt_text(meta_line)}</div>' if meta_line else ''}
        </div>"""
    elif code == "S17":
        header_html = f"""
        <div class="hd-s17">
          <div class="hd-s17-top">
            <span class="hd-s17-brand">{html.escape(brand["short"])}</span>
            <span class="hd-s17-right">{html.escape(brand["website"])}{('  |  ' + html.escape(doc_ref)) if doc_ref else ''}</span>
          </div>
          <div class="hd-s17-title">{fmt_text(title)}</div>
          {f'<div class="hd-s17-sub">{fmt_text(subtitle)}</div>' if subtitle else ''}
        </div>"""
    elif code == "S18":
        meta_r = "  |  ".join(x for x in (doc_ref, date_str) if x)
        header_html = f"""
        <div class="hd-s18">
          <div class="hd-s18-left">
            <div class="hd-s18-brand">{html.escape(brand["name"])}</div>
            <div class="hd-s18-tag">{html.escape(brand["tagline"])}</div>
          </div>
          <div class="hd-s18-right">
            <div class="hd-s18-badge">{fmt_text(spec.get("badge") or "TDS + COA SUMMARY")}</div>
            <div class="hd-s18-meta">{fmt_text(meta_r)}</div>
          </div>
        </div>
        <div class="hd-s18-prod">
          <div class="hd-s18-title">{fmt_text(title)}</div>
          {f'<div class="hd-s18-sub">{fmt_text(subtitle)}</div>' if subtitle else ''}
        </div>"""
    elif code == "S19":
        header_html = f"""
        <div class="hd-s19">
          <div class="hd-s19-title">{fmt_text(title)}</div>
          <div class="hd-s19-brand">{html.escape(brand["name"])}</div>
        </div>"""
    elif code in ("S8", "S20"):
        header_html = f"""
        <div class="hd-mono">
          <div class="hd-mono-brand">{html.escape(brand["name"])}</div>
          <div class="hd-mono-addr">{html.escape(brand["address"])}  |  {html.escape(contact_email)}</div>
          <div class="hd-mono-title">{fmt_text(title)}</div>
          {f'<div class="hd-mono-sub">{fmt_text(subtitle)}</div>' if subtitle else ''}
        </div>"""
    else:
        meta_r = "  |  ".join(x for x in (doc_ref, date_str) if x)
        header_html = f"""
        <div class="hd-bar">
          <div>
            <div class="hd-bar-brand">{html.escape(brand["name"])}</div>
            <div class="hd-bar-tag">{html.escape(brand["tagline"])}</div>
          </div>
          <div class="hd-bar-right">
            <div class="hd-bar-doc">{fmt_text(spec.get("doc_badge") or DOC_TYPE_BADGES_EN.get(str(spec.get("doc_type") or ""), "DOCUMENT"))}</div>
            <div class="hd-bar-meta">{fmt_text(meta_r)}</div>
          </div>
        </div>
        <div class="title-area">
          <h1>{fmt_text(title)}</h1>
          {f'<div class="t-sub">{fmt_text(subtitle)}</div>' if subtitle else ''}
        </div>"""

    # Build main body blocks
    meta_html = _render_meta_grid(spec.get("meta") or [], code)
    # Guarantee prepared_for is never silently dropped on non-S16/S19 layouts (QA-07 D06)
    meta_vals_blob = " ".join(str(v) for pair in (spec.get("meta") or []) if isinstance(pair, (list, tuple)) for v in pair).lower()
    if prepared_for and code not in ("S16", "S19") and prepared_for.lower() not in meta_vals_blob:
        meta_html = f'<div class="pf-line"><strong>Prepared for:</strong> {fmt_text(prepared_for)}</div>' + meta_html
    intro_html = f'<p class="intro">{fmt_text(intro)}</p>' if intro else ""

    tables = spec.get("tables") or []
    hm_split = spec.get("heavy_metal_split")
    tables_html_parts = []
    if hm_split and isinstance(hm_split, dict):
        tables_html_parts.append(_render_heavy_metal_split(hm_split["main"], hm_split["heavy_metal"]))
    for t in tables:
        tables_html_parts.append(_render_table_block(t))
    tables_html = "\n".join(tables_html_parts)

    # S18 optional dual info cards (applications / packing) + embedded combo COA table
    dual_boxes_html = ""
    if spec.get("dual_boxes"):
        boxes = spec["dual_boxes"][:2]
        items_html = []
        for bx in boxes:
            lis = "".join(f"<li>{fmt_text(x)}</li>" for x in (bx.get("bullets") or []))
            items_html.append(f'<div class="dual-box"><div class="dual-h">{fmt_text(bx.get("title") or "")}</div><ul>{lis}</ul></div>')
        dual_boxes_html = f'<div class="dual-grid">{"".join(items_html)}</div>'

    combo_coa_html = ""
    if spec.get("combo_coa"):
        cc = spec["combo_coa"]
        meta_bar = "  |  ".join(f"{k}: {v}" for k, v in (cc.get("meta") or []))
        combo_coa_html = (
            '<div class="combo-coa">'
            f'<div class="combo-head"><span>{fmt_text(cc.get("title") or "2. Reference / Batch Certificate of Analysis (COA)")}</span>'
            f'<span class="combo-tag">{fmt_text(cc.get("tag") or "REFERENCE / LOT BASIS")}</span></div>'
            + (f'<div class="combo-meta">{fmt_text(meta_bar)}</div>' if meta_bar else "")
            + _render_table_block({"headers": cc.get("headers") or [], "rows": cc.get("rows") or [], "footnote": cc.get("footnote") or ""})
            + "</div>"
        )

    sections_list = spec.get("sections") or []
    photos_html = _render_photos_strip(photos)

    # Non-EU 16-section MSDS renders strictly in 1 -> 2 (+ Composition table) -> 3..16 order
    if doc_type_norm == "msds_noneu" and sections_list and tables_html:
        if len(sections_list) >= 2 and re.match(r"^(?:section\s+)?2\.", str((sections_list[1] or {}).get("title") or "").strip(), re.I):
            lead_sec_html = _render_sections(sections_list[:2], code)
            tail_sec_html = _render_sections(sections_list[2:], code)
        else:
            lead_sec_html = _render_sections(sections_list[:1], code)
            tail_sec_html = _render_sections(sections_list[1:], code)
        body_flow_html = f"{lead_sec_html}\n{tables_html}\n{dual_boxes_html}\n{combo_coa_html}\n{tail_sec_html}"
    else:
        sections_html = _render_sections(sections_list, code)
        body_flow_html = f"{tables_html}\n{dual_boxes_html}\n{combo_coa_html}\n{sections_html}"

    # Signature / footer
    sig_html = ""
    if spec.get("signature_block"):
        sb = spec["signature_block"]
        sig_html = (
            '<div class="sig-area">'
            f'<div class="sig-left">{fmt_text(sb.get("left") or "").replace(chr(10), "<br>")}</div>'
            f'<div class="sig-right"><strong>{fmt_text(sb.get("title") or "Authorized Signature")}</strong>'
            '<div class="sig-line"></div>'
            f'<div>{fmt_text(sb.get("entity") or brand["short"])}</div>'
            f'<div>{fmt_text(sb.get("person") or prepared_by or "")}</div>'
            "</div></div>"
        )

    if code == "S16":
        ft_line = "  |  ".join(x for x in (brand["short"], contact_email) if x)
        footer_html = f'<div class="ft-s16">{html.escape(ft_line)}</div>'
    elif code == "S19":
        footer_html = f'<div class="ft-s19">This document is issued for supplier registration purposes only.  |  Issued: {html.escape(date_str or "Current")}</div>'
    else:
        right_parts = [brand["website"], contact_email]
        if prepared_by:
            right_parts.append(f"Prepared by: {prepared_by}")
        footer_html = (
            f'<div class="ft-std"><span>{html.escape(brand["short"])} | {html.escape(brand["address"])}</span>'
            f'<span>{html.escape(" | ".join(right_parts))}</span></div>'
        )

    note_html = f'<div class="comp-note">{fmt_text(footer_note)}</div>' if footer_note else ""
    page_size = "A4 landscape" if orientation == "landscape" else "A4 portrait"

    css = f"""
    @page {{ size: {page_size}; margin: {"10mm 14mm 10mm 14mm" if code != "S16" else "11mm 16mm 10mm 16mm"}; }}
    * {{ box-sizing: border-box; }}
    body {{
      font-family: {body_font};
      color: {body_text};
      font-size: 8.5pt;
      line-height: 1.32;
      margin: 0;
      padding: 0;
    }}
    sub {{ font-size: 70%; line-height: 0; }}
    .hd-bar {{
      background: {primary};
      color: #FFFFFF;
      padding: 11px 16px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      border-bottom: 3pt solid {accent};
      margin-bottom: 10px;
    }}
    .hd-bar-brand {{ font-family: {head_font}; font-size: 12.5pt; font-weight: 700; letter-spacing: 0.4px; }}
    .hd-bar-tag {{ font-size: 7.0pt; color: #CBD5E1; letter-spacing: 0.6px; margin-top: 2px; }}
    .hd-bar-right {{ text-align: right; }}
    .hd-bar-doc {{ font-size: 10pt; font-weight: 700; letter-spacing: 0.8px; text-transform: uppercase; }}
    .hd-bar-meta {{ font-size: 7.2pt; color: #E2E8F0; margin-top: 2px; }}
    .title-area {{ margin: 4px 0 8px 0; }}
    .title-area h1 {{ font-family: {head_font}; font-size: 15.5pt; margin: 0 0 2px 0; color: {primary}; }}
    .t-sub {{ font-size: 8.5pt; color: #475569; }}

    /* S16 Minimal Pure B&W Classic Engineering */
    .hd-s16 {{ text-align: center; border-bottom: 0.8pt solid #9CA3AF; padding-bottom: 6px; margin-bottom: 9px; }}
    .hd-s16-brand {{ font-family: "Helvetica Neue", Arial, "Noto Sans CJK SC", "PingFang SC", sans-serif; font-size: 14.5pt; font-weight: 800; letter-spacing: 0.5px; color: #000; }}
    .hd-s16-title {{ font-family: Georgia, "Noto Serif CJK SC", "Noto Sans CJK SC", serif; font-size: 11.5pt; font-weight: 700; color: #000; margin-top: 3px; }}
    .hd-s16-sub {{ font-size: 8.2pt; color: #374151; margin-top: 1px; }}
    .hd-s16-meta {{ font-size: 7.8pt; color: #4B5563; margin-top: 3px; }}
    table.s16-meta {{ width: 100%; border-collapse: collapse; margin-bottom: 9px; font-size: 8.4pt; }}
    table.s16-meta th.meta-k {{ width: 24%; text-align: left; font-weight: 700; padding: 2.2px 6px 2.2px 0; vertical-align: top; color: #000; }}
    table.s16-meta td.meta-v {{ padding: 2.2px 0; color: #111827; vertical-align: top; }}

    /* S17 Aceler White + Thin Navy Top Rule */
    .hd-s17 {{ margin-bottom: 8px; }}
    .hd-s17-top {{ display: flex; justify-content: space-between; align-items: baseline; border-bottom: 1.5pt solid {primary}; padding-bottom: 4px; margin-bottom: 10px; }}
    .hd-s17-brand {{ font-size: 10.5pt; font-weight: 700; color: {primary}; }}
    .hd-s17-right {{ font-size: 7.8pt; color: {primary}; }}
    .hd-s17-title {{ text-align: center; font-size: 15pt; font-weight: 700; color: {primary}; margin: 0 0 2px 0; }}
    .hd-s17-sub {{ text-align: center; font-size: 9pt; color: #475569; }}

    /* S18 TDS + COA Combo */
    .hd-s18 {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 2pt solid {primary}; padding-bottom: 5px; margin-bottom: 7px; }}
    .hd-s18-brand {{ font-size: 11.5pt; font-weight: 800; color: {primary}; letter-spacing: 0.3px; }}
    .hd-s18-tag {{ font-size: 7.2pt; color: #475569; margin-top: 2px; }}
    .hd-s18-right {{ text-align: right; }}
    .hd-s18-badge {{ display: inline-block; background: {primary}; color: #FFF; font-size: 7pt; font-weight: 700; padding: 2px 7px; letter-spacing: 0.5px; }}
    .hd-s18-meta {{ font-size: 7.2pt; color: #475569; margin-top: 2px; }}
    .hd-s18-prod {{ border-left: 3pt solid {accent}; background: {tint_alt}; padding: 5px 10px; margin-bottom: 7px; }}
    .hd-s18-title {{ font-size: 11.5pt; font-weight: 700; color: {primary}; }}
    .hd-s18-sub {{ font-size: 7.6pt; color: #374151; margin-top: 1px; }}

    /* S19 Steel-Blue Vendor Registration */
    .hd-s19 {{ background: {primary}; color: #FFF; text-align: center; padding: 14px 16px; margin-bottom: 12px; }}
    .hd-s19-title {{ font-size: 14.5pt; font-weight: 800; letter-spacing: 0.6px; }}
    .hd-s19-brand {{ font-size: 9.2pt; font-weight: 600; color: #E2E8F0; margin-top: 4px; letter-spacing: 0.4px; }}
    .reg-block {{ margin-bottom: 11px; break-inside: avoid; page-break-inside: avoid; }}
    .reg-block .sec-h {{ background: {primary}; color: #FFF; padding: 5px 10px; font-size: 8.6pt; font-weight: 700; letter-spacing: 0.4px; margin: 0; border: none; break-after: avoid; page-break-after: avoid; }}
    table.kv-sec {{ width: 100%; border-collapse: collapse; font-size: 8.4pt; }}
    table.kv-sec th.kv-k {{ width: 32%; background: {tint}; color: #1E293B; text-align: left; padding: 5px 10px; border: 0.6pt solid {border}; font-weight: 700; }}
    table.kv-sec td {{ padding: 5px 10px; border: 0.6pt solid {border}; background: #FFF; }}

    /* S8 / S20 Mono Customs / Packing List */
    .hd-mono {{ text-align: center; margin-bottom: 8px; }}
    .hd-mono-brand {{ font-size: 14.5pt; font-weight: 700; letter-spacing: 0.3px; color: #000; }}
    .hd-mono-addr {{ font-size: 7.6pt; color: #374151; border-bottom: 1.2pt solid #000; padding-bottom: 4px; margin-top: 2px; }}
    .hd-mono-title {{ font-size: 12.5pt; font-weight: 700; letter-spacing: 1px; margin-top: 6px; color: #000; }}
    .hd-mono-sub {{ font-size: 8pt; color: #374151; margin-top: 1px; }}
    table.box-pairs {{ width: 100%; border-collapse: collapse; font-size: 8pt; margin-bottom: 8px; }}
    table.box-pairs td {{ width: 50%; border: 0.7pt solid #000; padding: 5px 7px; vertical-align: top; line-height: 1.38; }}

    .id-strip {{ display: flex; flex-wrap: wrap; border-top: 1.2pt solid {primary}; border-bottom: 0.8pt solid {border}; background: {tint}; padding: 5px 8px; margin-bottom: 8px; gap: 6px 14px; }}
    .id-item {{ min-width: 18%; }}
    .id-k {{ font-size: 6.4pt; text-transform: uppercase; letter-spacing: 0.4px; color: #475569; font-weight: 700; }}
    .id-v {{ font-size: 8pt; color: {body_text}; font-weight: 600; }}

    table.kv-meta {{ width: 100%; border-collapse: collapse; margin: 7px 0 9px 0; font-size: 8.3pt; }}
    table.kv-meta th {{ width: 25%; background: {tint}; border: 0.6pt solid {border}; padding: 4px 8px; text-align: left; font-weight: 700; color: {body_text}; }}
    table.kv-meta td {{ border: 0.6pt solid {border}; padding: 4px 8px; }}

    .intro {{ font-size: 8.2pt; margin: 4px 0 8px 0; color: {body_text}; line-height: 1.38; }}
    .pf-line {{ font-size: 8.2pt; margin: 0 0 6px 0; color: {body_text}; padding: 2px 0; }}
    .sec-h {{ font-family: {head_font}; font-size: 9.0pt; font-weight: 700; color: {primary if code not in ("S16", "S8", "S20") else "#000"}; margin: 8px 0 3px 0; padding-bottom: 1.5px; border-bottom: {"none" if code in ("S16", "S17", "S18", "S20") else f"0.7pt solid {border}"}; break-after: avoid; page-break-after: avoid; }}

    table.data {{ width: 100%; border-collapse: collapse; font-size: 8.0pt; margin-bottom: 2px; }}
    table.data th {{
      background: {"#F3F4F6" if code == "S16" else ("#EFEFEF" if code in ("S8", "S20") else primary)};
      color: {th_text};
      border: {"0.7pt solid #111827" if code in ("S16", "S8", "S20") else f"0.6pt solid {primary}"};
      padding: 4px 6px;
      font-weight: 700;
    }}
    table.data td {{
      border: {"0.6pt solid #111827" if code in ("S16", "S8", "S20") else f"0.6pt solid {border}"};
      padding: 3.5px 6px;
      vertical-align: middle;
    }}
    table.data tbody tr:nth-child(even) td {{ background: {"#FFFFFF" if code in ("S16", "S8", "S20") else tint}; }}
    table.data tr.subhead td {{ background: {"#E5E7EB" if code in ("S16", "S8", "S20") else tint_alt} !important; font-weight: 700; font-size: 7.4pt; letter-spacing: 0.25px; text-transform: uppercase; }}
    table.data tr.total-row td {{ background: {"#F3F4F6" if code in ("S16", "S8", "S20") else tint_alt} !important; font-weight: 700; border-top: 1.2pt solid #000; }}
    th.l, td.l {{ text-align: left; }}
    th.c, td.c {{ text-align: center; }}
    th.r, td.r {{ text-align: right; }}
    .tbl-fn {{ font-size: 7.1pt; font-style: italic; color: #4B5563; margin: 2px 0 6px 0; }}

    .split-2 {{ display: grid; grid-template-columns: 1.12fr 0.88fr; gap: 10px; align-items: start; }}
    .dual-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 9px; margin: 7px 0; }}
    .dual-box {{ border: 0.7pt solid {border}; background: {tint}; padding: 6px 9px; }}
    .dual-h {{ font-size: 7.8pt; font-weight: 700; color: {primary}; margin-bottom: 3px; border-bottom: 0.5pt solid {border}; padding-bottom: 2px; }}
    .dual-box ul {{ margin: 0; padding-left: 14px; font-size: 7.4pt; line-height: 1.32; }}
    .combo-coa {{ border: 0.9pt solid {primary}; padding: 7px 9px; margin-top: 7px; background: #FFF; }}
    .combo-head {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; font-size: 8.4pt; font-weight: 700; color: {primary}; }}
    .combo-tag {{ font-size: 6.7pt; background: {tint_alt}; color: #7C5214; border: 0.6pt solid {accent}; padding: 1.5px 6px; letter-spacing: 0.3px; }}
    .combo-meta {{ font-size: 7.2pt; color: #374151; margin-bottom: 4px; }}

    .sec-block {{ margin-top: 6px; break-inside: avoid; page-break-inside: avoid; }}
    .sec-p {{ font-size: 7.9pt; margin: 2px 0 4px 0; line-height: 1.34; }}
    .sec-ul {{ margin: 2px 0 4px 0; padding-left: 16px; font-size: 7.8pt; line-height: 1.34; }}
    .sec-ul li {{ margin-bottom: 1.6px; }}
    .photo-strip {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 8px; margin-top: 8px; }}
    .photo-cell {{ border: 0.6pt solid {border}; padding: 4px; text-align: center; background: #FFF; }}
    .photo-cell img {{ max-width: 100%; max-height: 130px; object-fit: cover; display: block; margin: 0 auto 3px; }}
    .photo-cap {{ font-size: 6.9pt; color: #4B5563; }}

    .sig-area {{ display: flex; justify-content: space-between; align-items: flex-end; margin-top: 16px; font-size: 7.9pt; }}
    .sig-right {{ text-align: right; min-width: 210px; }}
    .sig-line {{ border-bottom: 0.8pt solid #111827; height: 24px; margin-bottom: 3px; }}
    .comp-note {{ margin-top: 8px; padding-top: 5px; border-top: 0.6pt solid {border}; font-size: 7.0pt; color: #4B5563; line-height: 1.32; }}
    .ft-s16 {{ margin-top: 12px; padding-top: 5px; border-top: 0.6pt solid #9CA3AF; text-align: center; font-size: 7.4pt; color: #4B5563; }}
    .ft-s19 {{ margin-top: 14px; padding-top: 6px; border-top: 0.8pt solid {primary}; text-align: center; font-size: 7.5pt; color: #4B5563; font-style: italic; }}
    .ft-std {{ margin-top: 10px; padding-top: 4px; border-top: 0.8pt solid {primary}; display: flex; justify-content: space-between; gap: 10px; font-size: 6.35pt; color: #4B5563; white-space: nowrap; }}
    .qa-synth-banner {{ background: #FEF2F2; color: #991B1B; border: 1.2pt solid #DC2626; padding: 4px 8px; margin-bottom: 8px; text-align: center; font-size: 7.4pt; font-weight: 700; letter-spacing: 0.02em; }}
    """

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{html.escape(str(title))}</title>
<style>{css}</style>
</head>
<body>
{qa_banner_html}
{header_html}
{meta_html}
{intro_html}
{body_flow_html}
{photos_html}
{sig_html}
{note_html}
{footer_html}
{qa_banner_html}
</body>
</html>"""


# ---------------------------------------------------------------------------
# 6-Gate Compliance Validator
# ---------------------------------------------------------------------------
def normalize_docgen_market(raw_market: str) -> tuple[str, str]:
    """Normalize market/country to canonical jurisdiction key.

    Canonical keys: eu27 | eea_non_eu | uk_ni | uk_gb | non_eu.
    Ambiguous UK/GB returns ('clarify_required', message).
    ISO NI is strictly Nicaragua -> ('non_eu', '').
    """
    mk = (raw_market or "").strip().lower()
    if not mk:
        return "invalid", "market 字段必填（支持 eu27 / eea_non_eu / uk_ni / uk_gb / non_eu，或 DE/FR/NO/GB-NIR/XI/England/US/NI）。"
    if mk in ("eu", "eu27", "de", "fr", "it", "es", "nl", "be", "pl", "pt", "cz", "sk", "si", "bg", "at", "se", "fi", "dk", "ie", "hu", "ro", "hr", "gr", "lt", "lv", "ee", "cy", "lu", "mt", "france", "germany", "italy", "spain", "poland"):
        return "eu27", ""
    if mk in ("eea_non_eu", "no", "norway", "is", "iceland", "li", "liechtenstein"):
        return "eea_non_eu", ""
    if mk in ("uk_ni", "gb-nir", "xi", "uk-ni", "northern ireland", "北爱", "北爱尔兰"):
        return "uk_ni", ""
    if mk in ("uk_gb", "england", "scotland", "wales", "great britain", "gb-eng", "gb-sct", "gb-wls", "大不列颠"):
        return "uk_gb", ""
    if mk in ("uk", "gb", "united kingdom", "britain", "英国"):
        return "clarify_required", "目标市场无法区分大不列颠（请传 England / Great Britain）与北爱尔兰（请传 GB-NIR / XI）；注意 ISO 代码 NI 为尼加拉瓜，切勿误填。"
    if mk in ("non_eu", "noneu", "us", "usa", "jp", "japan", "kr", "korea", "br", "brazil", "in", "india", "tr", "turkey", "ch", "switzerland", "ru", "kz", "ni", "nicaragua", "ae", "uae", "za", "south africa", "ca", "au", "mx"):
        return "non_eu", ""
    return "invalid", f"无法识别目标市场 `{raw_market}`（可选 eu27 / eea_non_eu / uk_ni / uk_gb / non_eu 或具体国家码）。"


def _parse_strict_iso_date(raw: Any) -> Optional[dt.date]:
    s = str(raw or "").strip()
    if len(s) != 10 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return None
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        return None


_FORMAL_CUSTOMER_VIEW_BLACKLIST: tuple[tuple[str, str], ...] = (
    ("QA synthetic wording", r"\bsynthetic\b"),
    ("QA round identifier", r"\bqa0?[1-9]\b|\bqa[1-9][0-9]\b"),
    ("test email domain", r"example\.(?:invalid|com|org|net)\b"),
    ("test/verification artifact", r"\b(?:test|verification)\s+artifact\b"),
    ("internal template box note", r"delete\s+this\s+box|internal\s+note|internal\s+qa\s+sample|not\s+for\s+customer\s+use"),
    ("internal bank reminder", r"confirm\s+(?:verified\s+)?bank\s+details|confirm\s+with\s+finance|verify\s+bank\s+details"),
    ("internal workflow prompt", r"prior\s+to\s+issuing|confirm\s+per\s+lot|verify\s+before\s+issuing|verify\s+final\s+seal|subject\s+to\s+approved\s+quotation|verify\s+statutory|check\s+lot\s+coa|draft\s+default|requires\s+server-registered"),
)


def _check_customer_view_blacklist(text: str, *, context_label: str) -> list[str]:
    low = unicodedata.normalize("NFKC", text).lower()
    errs: list[str] = []
    for label, pat in _FORMAL_CUSTOMER_VIEW_BLACKLIST:
        m = re.search(pat, low)
        if m:
            errs.append(f"Gate 4 (CUSTOMER_VIEW_BLACKLIST_BLOCKED): {label} ('{m.group(0)}') forbidden in {context_label}.")
    return errs


def shanghai_today() -> dt.date:
    """Delegate to aceler_kb.auth.shanghai_today so all approval/clock checks share one clock."""
    try:
        from aceler_kb import auth as _auth_mod
        return _auth_mod.shanghai_today()
    except Exception:
        return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()


def _validate_approval_record(
    spec: dict[str, Any],
    *,
    approval_store: Any = None,
    server_now_date: Optional[dt.date] = None,
) -> list[str]:
    """Validate formal issuance approval binding strictly against server time & optional trusted registry (Decision 1A)."""
    errs: list[str] = []
    ref_day = server_now_date or shanghai_today()

    doc_ver = str(spec.get("doc_version") or "").strip()
    if not doc_ver:
        errs.append("Gate 5 (DOC_VERSION_MISSING): Formal document requires top-level doc_version.")

    raw_doc_date = str(spec.get("date") or "").strip()
    if not raw_doc_date:
        errs.append("Gate 5 (DOC_DATE_REQUIRED): Formal document requires explicit YYYY-MM-DD spec.date bound to approval.")
    elif _parse_strict_iso_date(raw_doc_date) is None:
        errs.append(f"Gate 5 (DOC_DATE_INVALID): spec.date '{raw_doc_date}' is not a valid YYYY-MM-DD calendar date.")

    rec = spec.get("approval_record") if isinstance(spec.get("approval_record"), dict) else {}
    aid = str(rec.get("approval_id") or spec.get("approval_id") or "").strip()

    # If trusted server approval_store is wired, ALWAYS verify against authoritative SQLite record!
    if approval_store is not None:
        if not aid:
            return errs + ["Gate 5 (APPROVAL_MISSING): Formal document requires approval_id registered in server approval_records."]
        srv_rec = approval_store.get_approval_record(aid)
        if not srv_rec:
            return errs + [f"Gate 5 (APPROVAL_NOT_FOUND): approval_id '{aid}' not found in trusted approval registry."]
        if srv_rec.get("approver_role") not in ("exec", "admin"):
            errs.append(f"Gate 5 (APPROVAL_UNAUTHORIZED_APPROVER): approver_role '{srv_rec.get('approver_role')}' cannot sign formal documents.")
        st = str(srv_rec.get("status") or "").strip().lower()
        if st == "revoked" or srv_rec.get("revoked_at_utc"):
            return errs + [f"Gate 5 (APPROVAL_REVOKED): approval_id '{aid}' has been revoked."]
        if st != "approved":
            return errs + [f"Gate 5 (APPROVAL_PENDING): approval_id '{aid}' status is '{st}'."]
        exp_d = _parse_strict_iso_date(srv_rec.get("expires_at"))
        if exp_d is None:
            errs.append(f"Gate 5 (APPROVAL_EXPIRY_REQUIRED): approval_id '{aid}' lacks valid YYYY-MM-DD expires_at.")
        elif exp_d < ref_day:
            errs.append(f"Gate 5 (APPROVAL_EXPIRED): approval expired on {exp_d.isoformat()} (server date {ref_day.isoformat()}).")
        if doc_ver and str(srv_rec.get("doc_version") or "").strip() != doc_ver:
            errs.append(f"Gate 5 (APPROVAL_VERSION_MISMATCH): registry doc_version '{srv_rec.get('doc_version')}' != spec.doc_version '{doc_ver}'.")
        doc_type = str(spec.get("doc_type") or "").strip().lower()
        if str(srv_rec.get("doc_type") or "").strip().lower() != doc_type:
            errs.append(f"Gate 5 (APPROVAL_CONTENT_MISMATCH): registry doc_type '{srv_rec.get('doc_type')}' != spec.doc_type '{doc_type}'.")
        cust = _norm_ws(spec.get("prepared_for") or "")
        if cust and _norm_ws(srv_rec.get("customer_name") or "") != cust:
            errs.append(f"Gate 5 (APPROVAL_CONTENT_MISMATCH): customer '{cust}' does not match approved customer '{srv_rec.get('customer_name')}'.")
        fp = compute_doc_content_fingerprint(spec)
        if str(srv_rec.get("content_fingerprint") or "") != fp:
            errs.append("Gate 5 (APPROVAL_CONTENT_MISMATCH): document content differs from approved content_fingerprint.")
        return errs

    # Offline structural validation (no registry attached): strictly rejects sample defaults, invalid dates, missing expires_at, and uses server_now_date!
    if not rec:
        return errs + ["Gate 5 (APPROVAL_MISSING): Formal document requires approval_record (approval_id, approver, approved_date, expires_at, doc_version, status='approved')."]
    st = str(rec.get("status") or "").strip().lower()
    if st in ("pending", "pending_review", "unapproved", "awaiting", "待批", "待审", "draft"):
        return errs + [f"Gate 5 (APPROVAL_PENDING): approval_record.status is '{st}'; supervisor approval is not complete."]
    if st == "revoked":
        return errs + ["Gate 5 (APPROVAL_REVOKED): approval_record.status is 'revoked'."]
    if st != "approved":
        return errs + [f"Gate 5 (APPROVAL_MISSING): approval_record.status must be 'approved' (got '{st}')."]
    for req_k in ("approval_id", "approver", "approved_date", "doc_version", "expires_at"):
        val = str(rec.get(req_k) or "").strip()
        if not val:
            code_k = "APPROVAL_EXPIRY_REQUIRED" if req_k == "expires_at" else "APPROVAL_MISSING"
            errs.append(f"Gate 5 ({code_k}): approval_record.{req_k} is required (no permanent formal approvals allowed).")
        elif any(bad in val.lower() for bad in _PLACEHOLDER_APPROVAL_TOKENS):
            errs.append(f"Gate 5 (APPROVAL_MISSING): approval_record.{req_k} contains placeholder/sample token ('{val}').")
    if rec.get("approved_date") and _parse_strict_iso_date(rec.get("approved_date")) is None:
        errs.append(f"Gate 5 (APPROVAL_INVALID_DATE): invalid calendar approved_date '{rec.get('approved_date')}'.")
    exp_d = _parse_strict_iso_date(rec.get("expires_at"))
    if rec.get("expires_at") and exp_d is None:
        errs.append(f"Gate 5 (APPROVAL_INVALID_DATE): invalid calendar expires_at '{rec.get('expires_at')}'.")
    elif exp_d is not None and exp_d < ref_day:
        errs.append(f"Gate 5 (APPROVAL_EXPIRED): approval expired on {exp_d.isoformat()} (server date {ref_day.isoformat()}, never judged by backdated spec.date).")
    app_ver = str(rec.get("doc_version") or "").strip()
    if doc_ver and app_ver and doc_ver != app_ver:
        errs.append(f"Gate 5 (APPROVAL_VERSION_MISMATCH): approval_record.doc_version '{app_ver}' != spec.doc_version '{doc_ver}'.")
    return errs


def _normalize_source_version(raw: str) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip().lower()


def _is_exact_source_version_match(raw_ver: str, *, ref_as_of: str, ref_rel: str) -> bool:
    """QA-11 (P1): Strict exact normalized version match (NO substring containment!).
    Accepts only exact normalized:
      - `ref_as_of`, `as_of <ref_as_of>`, `as_of:<ref_as_of>` (when ref_as_of non-empty)
      - `ref_rel` (when ref_rel non-empty)
    """
    ver_norm = _normalize_source_version(raw_ver)
    if not ver_norm:
        return False
    allowed: set[str] = set()
    as_of_norm = _normalize_source_version(ref_as_of)
    if as_of_norm:
        allowed.update({as_of_norm, f"as_of {as_of_norm}", f"as_of:{as_of_norm}", f"as_of: {as_of_norm}"})
    rel_norm = _normalize_source_version(ref_rel)
    if rel_norm:
        allowed.add(rel_norm)
    return ver_norm in allowed


def _spec_visible_text_for_cas(spec: dict[str, Any]) -> str:
    parts: list[str] = [str(spec.get("title") or ""), str(spec.get("subtitle") or ""), str(spec.get("intro") or "")]
    for k, v in (spec.get("meta") or []):
        parts.extend([str(k), str(v)])
    for t in (spec.get("tables") or []):
        if isinstance(t, dict):
            parts.append(str(t.get("title") or ""))
            for r in (t.get("rows") or []):
                cells = r.get("cells") if isinstance(r, dict) else (r if isinstance(r, (list, tuple)) else [])
                parts.extend(str(c) for c in cells)
    for s in (spec.get("sections") or []):
        if isinstance(s, dict):
            parts.append(str(s.get("title") or ""))
            parts.append(str(s.get("body") or ""))
            parts.extend(str(x) for x in (s.get("bullets") or []))
            parts.extend(str(x) for x in (s.get("paragraphs") or []))
    return " ".join(parts)


def validate_and_resolve_source_evidence(
    spec: dict[str, Any],
    *,
    html_text: str = "",
    kb_repo: Any = None,
    approval_store: Any = None,
    approver_user: Any = None,
) -> tuple[dict[str, Any], list[str]]:
    """QA-10 (2A) / QA-12 (3A): Authoritative source_evidence validation WITHOUT mutating spec['source_evidence'].
    Distinguishes three explicit verification levels:
      - kb_hash_verified (product_card_and_ref_tds / product_sds resolved against KBRepository + approver binding;
        server-authoritative resolution computes & returns resolved_source_sha256 even when client omits source_sha256,
        while enforcing SOURCE_HASH_MISMATCH whenever client supplies a non-matching digest)
      - human_attested_with_approver_binding (batch_coa requires mandatory 64-hex source_sha256 + authenticated
        exec/admin reviewer; missing/invalid digest returns SOURCE_HASH_REQUIRED)
      - synthetic_demo_only (controlled_qa_synthetic_spec, always downgraded & non-customer-deliverable)
    """
    errs: list[str] = []
    detail: dict[str, Any] = {"source_verification_level": "unverified"}
    doc_type = str(spec.get("doc_type") or "").strip().lower()
    ev = spec.get("source_evidence")
    if not isinstance(ev, dict) or not ev:
        errs.append(
            f"Gate 5 (SOURCE_EVIDENCE_REQUIRED): Formal '{doc_type}' requires structured source_evidence "
            "(source_type, source_id, source_version, reviewer, reviewed_date)."
        )
        return detail, errs

    st_type = str(ev.get("source_type") or "").strip().lower()
    if st_type not in ALLOWED_SOURCE_TYPES:
        errs.append(
            f"Gate 5 (SOURCE_EVIDENCE_REQUIRED): source_evidence.source_type '{st_type}' invalid; "
            f"allowed={sorted(ALLOWED_SOURCE_TYPES)}."
        )
        return detail, errs

    for req_ev_k in ("source_id", "source_version", "reviewer", "reviewed_date"):
        if not str(ev.get(req_ev_k) or "").strip():
            errs.append(f"Gate 5 (SOURCE_EVIDENCE_REQUIRED): source_evidence.{req_ev_k} is required.")
    rev_d = str(ev.get("reviewed_date") or "").strip()
    if rev_d and _parse_strict_iso_date(rev_d) is None:
        errs.append(f"Gate 5 (SOURCE_EVIDENCE_REQUIRED): source_evidence.reviewed_date '{rev_d}' must be valid YYYY-MM-DD.")

    source_id = str(ev.get("source_id") or "").strip()
    source_ver = str(ev.get("source_version") or "").strip()
    reviewer_txt = _norm_ws(ev.get("reviewer") or "")
    reviewer_uid = str(ev.get("reviewer_user_id") or "").strip().lower()
    supplied_sha = str(ev.get("source_sha256") or ev.get("source_file_sha256") or "").strip().lower()

    # Resolve authenticated approver identity (from direct approver_user or DB approval record)
    auth_uid = ""
    auth_name = ""
    auth_role = ""
    if approver_user is not None:
        auth_uid = str(getattr(approver_user, "user_id", "") or "").strip().lower()
        auth_name = _norm_ws(getattr(approver_user, "display_name", "") or "")
        auth_role = str(getattr(approver_user, "role", "") or "").strip().lower()
    elif approval_store is not None:
        rec_in = spec.get("approval_record") if isinstance(spec.get("approval_record"), dict) else {}
        aid_in = str(rec_in.get("approval_id") or spec.get("approval_id") or "").strip()
        if aid_in:
            srv_r = approval_store.get_approval_record(aid_in)
            if srv_r:
                auth_uid = str(srv_r.get("approver_user_id") or "").strip().lower()
                auth_name = _norm_ws(srv_r.get("approver_name") or "")
                auth_role = str(srv_r.get("approver_role") or "").strip().lower()

    def _check_reviewer_binding(required: bool) -> bool:
        if not auth_uid and not auth_name:
            if required:
                errs.append(
                    "Gate 5 (SOURCE_REVIEWER_MISMATCH): Authenticated exec/admin approver binding is required to verify source_evidence.reviewer."
                )
            return False
        if auth_role and auth_role not in ("exec", "admin"):
            errs.append(f"Gate 5 (SOURCE_REVIEWER_MISMATCH): Approver role '{auth_role}' is not authorized to verify source_evidence.")
            return False
        ok_uid = bool(reviewer_uid and auth_uid and reviewer_uid == auth_uid)
        ok_txt = bool(
            reviewer_txt and (
                (auth_uid and reviewer_txt.lower() == auth_uid)
                or (auth_name and reviewer_txt.lower() == auth_name.lower())
            )
        )
        if not (ok_uid or ok_txt):
            errs.append(
                f"Gate 5 (SOURCE_REVIEWER_MISMATCH): source_evidence.reviewer '{reviewer_txt or reviewer_uid}' "
                f"does not match authenticated approver '{auth_name}' ({auth_uid})."
            )
            return False
        return True

    # CAS & GHS basis checks for SDS / MSDS
    no_tags = re.sub(r"<[^>]+>", " ", html_text) if html_text else _spec_visible_text_for_cas(spec)
    if doc_type in ("msds_noneu", "eu_sds"):
        cas_entries = ev.get("cas_entries")
        if not isinstance(cas_entries, list) or not cas_entries:
            errs.append("Gate 5 (CAS_INVALID): MSDS/SDS source_evidence.cas_entries must list verified CAS entries.")
        else:
            ev_cas_set: set[str] = set()
            for idx_c, ce in enumerate(cas_entries):
                cas_val = str((ce.get("cas") if isinstance(ce, dict) else ce) or "").strip()
                if not _is_valid_cas_number(cas_val):
                    errs.append(f"Gate 5 (CAS_INVALID): source_evidence.cas_entries[{idx_c}] invalid CAS or check digit: '{cas_val}'.")
                else:
                    ev_cas_set.add(cas_val)
            body_cas_hits = set(re.findall(r"\b\d{2,7}-\d{2}-\d\b", no_tags))
            for bcas in sorted(body_cas_hits):
                if not _is_valid_cas_number(bcas):
                    errs.append(f"Gate 5 (CAS_INVALID): Document body contains invalid CAS check digit: '{bcas}'.")
                elif ev_cas_set and bcas not in ev_cas_set:
                    errs.append(f"Gate 5 (CAS_INVALID): Document body CAS '{bcas}' is not declared in source_evidence.cas_entries.")
        if not str(ev.get("ghs_source_basis") or "").strip():
            errs.append("Gate 5 (SOURCE_EVIDENCE_REQUIRED): MSDS/SDS requires source_evidence.ghs_source_basis covering sections 2/3/8/9/11/14/15.")

    # Verification tier enforcement (QA-10 2A)
    if st_type == "controlled_qa_synthetic_spec":
        detail = {
            "source_verification_level": "synthetic_demo_only",
            "resolved_source_id": source_id,
            "resolved_source_version": source_ver,
            "verified_reviewer_user_id": auth_uid,
            "verified_reviewer_role": auth_role,
        }
    elif st_type in ("product_card_and_ref_tds", "product_sds"):
        if kb_repo is None or not hasattr(kb_repo, "resolve_source_reference"):
            errs.append(
                f"Gate 5 (SOURCE_REPO_REQUIRED): source_type '{st_type}' requires active KBRepository to resolve & hash-verify '{source_id}'."
            )
        else:
            ref = kb_repo.resolve_source_reference(source_id) if source_id else None
            if not ref:
                errs.append(
                    f"Gate 5 (SOURCE_NOT_FOUND): source_evidence.source_id '{source_id}' not found in controlled KB docs/assets."
                )
            else:
                ref_sha = str(ref.get("sha256") or "").strip().lower()
                ref_as_of = str(ref.get("as_of") or "").strip()
                ref_rel = str(ref.get("release_version") or "").strip()
                if supplied_sha and ref_sha and supplied_sha != ref_sha:
                    errs.append(
                        f"Gate 5 (SOURCE_HASH_MISMATCH): supplied source_sha256 '{supplied_sha[:12]}...' "
                        f"does not match KB hash '{ref_sha[:12]}...' for '{ref['canonical_id']}'."
                    )
                if source_ver:
                    if not _is_exact_source_version_match(source_ver, ref_as_of=ref_as_of, ref_rel=ref_rel):
                        errs.append(
                            f"Gate 5 (SOURCE_VERSION_MISMATCH): source_evidence.source_version '{source_ver}' "
                            f"must exactly match normalized KB as_of='{ref_as_of}' (or 'as_of {ref_as_of}' / 'as_of:{ref_as_of}') "
                            f"or release='{ref_rel}' for '{ref['canonical_id']}'."
                        )
                rev_ok = _check_reviewer_binding(required=True)
                detail = {
                    "source_verification_level": "kb_hash_verified" if (not errs and rev_ok) else "unverified",
                    "resolved_source_id": ref["canonical_id"],
                    "resolved_source_kind": ref["kind"],
                    "resolved_source_sha256": ref_sha,
                    "resolved_source_version": ref_as_of or ref_rel,
                    "verified_reviewer_user_id": auth_uid if rev_ok else "",
                    "verified_reviewer_role": auth_role if rev_ok else "",
                }
    elif st_type == "batch_coa":
        if not re.fullmatch(r"[0-9a-f]{64}", supplied_sha):
            errs.append(
                "Gate 5 (SOURCE_HASH_REQUIRED): batch_coa source_evidence requires a 64-hex SHA-256 digest in source_sha256 (or source_file_sha256)."
            )
        rev_ok = _check_reviewer_binding(required=True)
        detail = {
            "source_verification_level": "human_attested_with_approver_binding" if (not errs and rev_ok) else "unverified",
            "resolved_source_id": source_id,
            "resolved_source_sha256": supplied_sha,
            "resolved_source_version": source_ver,
            "verified_reviewer_user_id": auth_uid if rev_ok else "",
            "verified_reviewer_role": auth_role if rev_ok else "",
        }
    return detail, errs


def compliance_gate(
    spec: dict[str, Any],
    style: dict[str, Any],
    html_text: str,
    *,
    allow_verified_bank: bool = False,
    approval_store: Any = None,
    kb_repo: Any = None,
    approver_user: Any = None,
    server_now_date: Optional[dt.date] = None,
) -> list[str]:
    errs: list[str] = []
    # Reject unknown fields to prevent silent data drops (e.g., notes dropped!)
    for k in sorted(spec.keys()):
        if k not in ALLOWED_TOP_SPEC_KEYS:
            errs.append(f"Gate 5 (UNKNOWN_SPEC_FIELD): Unsupported top-level field '{k}' (refusing to silently drop).")
    for idx, sec in enumerate(spec.get("sections") or []):
        if isinstance(sec, dict):
            for sk in sorted(sec.keys()):
                if sk not in ALLOWED_SECTION_KEYS:
                    errs.append(f"Gate 5 (UNKNOWN_SECTION_FIELD): Unsupported sections[{idx}].{sk} (refusing to silently drop).")

    raw_mkt = str(spec.get("market") or "").strip()
    market, mkt_err = normalize_docgen_market(raw_mkt)
    if market == "clarify_required":
        errs.append(f"Gate 1 (CLARIFY_REQUIRED): {mkt_err}")
        return errs
    if market == "invalid":
        errs.append(f"Gate 1 (INVALID_MARKET): {mkt_err}")
        return errs

    rel_mode = str(spec.get("release_mode") or "draft").strip().lower()
    if rel_mode not in ("draft", "formal", "reprint"):
        errs.append(f"Gate 5 (INVALID_RELEASE_MODE): release_mode must be 'draft', 'formal', or 'reprint' (got '{rel_mode}').")
        return errs

    is_draft_or_qa = bool(spec.get("qa_synthetic_sample")) or rel_mode == "draft"
    is_reprint = rel_mode == "reprint"
    is_eu_reg_scope = market in ("eu27", "eea_non_eu", "uk_ni")

    code = str(style.get("code") or "")
    if market == "eu27" and style.get("non_eu_only"):
        errs.append(f"Gate 2: Style {code} is non_eu_only and BLOCKED for EU27.")
    if market in ("non_eu", "uk_gb") and style.get("eu_only"):
        errs.append(f"Gate 3: Style {code} is eu_only (EU REACH SDS) and BLOCKED for {market}.")

    if "<svg" in html_text.lower():
        errs.append("Gate 4: Forbidden <svg> detected.")
    if "border-radius" in html_text.lower():
        errs.append("Gate 4: Forbidden SaaS border-radius detected.")

    plain = re.sub(r"<style[^>]*>.*?</style>", " ", html_text, flags=re.S | re.I)
    no_tags = html.unescape(re.sub(r"<[^>]+>", " ", plain))
    low = no_tags.lower()

    if "—" in no_tags and not is_draft_or_qa:
        errs.append("Gate 4: Em-dash '—' is forbidden.")
    if not is_draft_or_qa:
        if re.search(r"\[[A-Za-z0-9_\u4e00-\u9fff /.,:-]{2,}\]", no_tags):
            errs.append("Gate 4 (PLACEHOLDER_BLOCKED): Unfilled bracket placeholder [...] detected in formal document.")
        if re.search(r"(\bTBD\b|\bTODO\b|XX\.X|X\.XX|\{\{|待填|待补)", no_tags, re.I):
            errs.append("Gate 4 (PLACEHOLDER_BLOCKED): Placeholder token (TBD/TODO/XX.X/待填/待补) detected in formal document.")

    for label, tok in DEPRECATED_BRAND_NAMES:
        if tok in low:
            errs.append(f"Gate 4 (Brand): Forbidden {label} ('{tok}') detected.")

    for label, tok in UNIVERSAL_BANNED:
        if allow_verified_bank and label == "legacy bank":
            continue
        if label == "old client leak" and spec.get("allow_client_name") is True:
            continue
        if re.search(r"(?<![a-z0-9])" + re.escape(tok) + r"(?![a-z0-9])", low):
            errs.append(f"Gate 4: Forbidden {label} ('{tok}') detected.")

    if is_eu_reg_scope and market in ("eu27", "uk_ni"):
        for label, tok in EU_BANNED:
            if re.search(r"(?<![a-z0-9])" + re.escape(tok) + r"(?![a-z0-9])", low):
                errs.append(f"Gate 2 ({market}): Forbidden {label} ('{tok}') detected.")
    if market in ("non_eu", "uk_gb"):
        if re.search(r"\breach\b", low):
            errs.append(f"Gate 3 ({market}): Word 'REACH' is strictly forbidden in non-EU/GB documents.")

    # Gate 4 (Outbound RMB & CN factory DLP — C15 Option B hard block on all customer PDFs)
    rmb_hits = re.findall(r"(元/吨|元/托|元/袋|人民币|采购底价|出厂底价|到港底价|SYNTH_RMB_[A-Za-z0-9_]*)", no_tags)
    if rmb_hits:
        errs.append(f"Gate 4 (DLP): Internal RMB/cost term forbidden in outbound PDF: {sorted(set(rmb_hits))}")
    cn_factory_hits = re.findall(
        r"([\u4e00-\u9fffA-Za-z0-9_]{2,18}(?:新材料|耐火材料|耐材|矿业|磨料|化工|镁业|碳化硅|实业|工贸)有限公司)",
        no_tags,
    )
    cn_factory_hits = [h for h in cn_factory_hits if not any(a in h for a in ("Aceler", "Aceler"))]
    if cn_factory_hits:
        errs.append(f"Gate 4 (DLP): Upstream CN factory name forbidden in outbound PDF: {sorted(set(cn_factory_hits))}")

    # Gate 4b (Unified sanitizer.scan_dlp inheritance + local path & unauthorized email blocks for outbound PDFs)
    from aceler_kb.sanitizer import scan_dlp as _scan_dlp
    for _v in _scan_dlp(no_tags, label="docgen_outbound_pdf"):
        if allow_verified_bank and _v.rule_name.startswith("bank_account"):
            continue
        errs.append(f"Gate 4 (DLP): {_v.rule_name} forbidden in outbound PDF.")
    if re.search(r"(/(?:Users|home)/[A-Za-z0-9._-]+)", no_tags):
        errs.append("Gate 4 (DLP): Local filesystem path (/Users/ or /home/) forbidden in outbound PDF.")
    allowed_emails = {
        em for em in (
            str(spec.get("contact_email") or "").strip().lower(),
            "quotes@aceler-demo.example.com",
        ) if em
    }
    for em_hit in set(m.lower() for m in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", no_tags)):
        if em_hit not in allowed_emails:
            errs.append(f"Gate 4 (DLP): Unauthorized/unconfigured email '{em_hit}' forbidden in outbound PDF.")

    # Gate 4c (Customer-view blacklist across ALL formal & reprint doc types — DOC-02/DOC-03)
    src_ev_blk = spec.get("source_evidence") if isinstance(spec.get("source_evidence"), dict) else {}
    is_synth_demo_src = str(src_ev_blk.get("source_type") or "").strip().lower() == "controlled_qa_synthetic_spec"
    if not is_draft_or_qa:
        chk_txt = no_tags
        if is_synth_demo_src:
            # Strip our own intentional synthetic-demo warning banner so body checks stay strict
            chk_txt = re.sub(
                r"CONTROLLED SYNTHETIC DEMO\s*—\s*NOT FOR CUSTOMER DISTRIBUTION.*?核准）",
                " ",
                chk_txt,
                flags=re.S | re.I,
            )
            chk_txt = re.sub(
                r"CONTROLLED SYNTHETIC DEMO\s*[-–—|]+\s*NOT FOR CUSTOMER DISTRIBUTION.*?核准）",
                " ",
                chk_txt,
                flags=re.S | re.I,
            )
        errs.extend(_check_customer_view_blacklist(chk_txt, context_label="formal/reprint customer output"))

    # Gate 5 (Per-batch COA / verification / formal approval / reprint / source_evidence / MSDS-16 / PI bank / CIF destination guards)
    doc_type = str(spec.get("doc_type") or "").strip().lower()
    if doc_type and doc_type not in ALLOWED_DOC_TYPES:
        errs.append(f"Gate 5 (UNKNOWN_DOC_TYPE): Unsupported doc_type '{doc_type}'. Allowed: {sorted(ALLOWED_DOC_TYPES)}.")
    raw_app_status = str(spec.get("approval_status") or "").strip().lower()
    if raw_app_status and raw_app_status not in ALLOWED_APPROVAL_STATUSES:
        errs.append(f"Gate 5 (INVALID_APPROVAL_STATUS): Unsupported approval_status '{raw_app_status}'.")
    if raw_app_status in ("unapproved", "draft_unapproved", "pending_review"):
        errs.append("Gate 5 (APPROVAL_PENDING): Document approval_status is unapproved; supervisor sign-off required before final PDF.")
    if is_reprint:
        raw_d_rep = str(spec.get("date") or "").strip()
        if not raw_d_rep:
            errs.append("Gate 5 (DOC_DATE_REQUIRED): Historical reprint requires original spec.date matching approval.")
        elif _parse_strict_iso_date(raw_d_rep) is None:
            errs.append(f"Gate 5 (DOC_DATE_INVALID): Historical reprint spec.date '{raw_d_rep}' is not a valid YYYY-MM-DD date.")
        if approval_store is None:
            errs.append("Gate 5 (REPRINT_STORE_REQUIRED): Historical reprint requires trusted server issued_documents registry.")
        else:
            rec = spec.get("approval_record") if isinstance(spec.get("approval_record"), dict) else {}
            aid = str(rec.get("approval_id") or spec.get("approval_id") or "").strip()
            srv_rec = approval_store.get_approval_record(aid) if aid else None
            if srv_rec and (str(srv_rec.get("status") or "").strip().lower() == "revoked" or srv_rec.get("revoked_at_utc")):
                errs.append(f"Gate 5 (APPROVAL_REVOKED): approval_id '{aid}' has been revoked; reprint is blocked.")
            else:
                any_for_id = approval_store.find_issued_document_for_reprint(approval_id=aid)
                if not any_for_id:
                    errs.append(f"Gate 5 (REPRINT_SOURCE_NOT_FOUND): No issued formal document found for approval_id '{aid}'.")
                else:
                    # Production reprint path MUST execute full-spec comparison (compare_reprint_payload)
                    orig_canon_raw = any_for_id.get("canonical_spec_json") or ""
                    orig_canon: dict[str, Any] = {}
                    if orig_canon_raw and orig_canon_raw != "{}":
                        try:
                            parsed_orig = json.loads(orig_canon_raw)
                            if isinstance(parsed_orig, dict):
                                orig_canon = parsed_orig
                        except Exception:
                            orig_canon = {}
                    if orig_canon:
                        diff_rep = compare_reprint_payload(orig_canon, spec)
                        if not diff_rep["business_fields_identical"]:
                            changed_fields = [d["field"] for d in diff_rep["disallowed_diffs"]]
                            errs.append(
                                f"Gate 5 (REPRINT_CONTENT_MODIFIED): Historical reprint modified non-whitelisted field(s): {changed_fields}."
                            )
                    else:
                        fp = compute_doc_content_fingerprint(spec)
                        if str(any_for_id.get("content_fingerprint") or "") != fp:
                            errs.append("Gate 5 (REPRINT_CONTENT_MODIFIED): Historical reprint content differs from originally issued document.")
    elif not is_draft_or_qa and (rel_mode == "formal" or doc_type in FORMAL_APPROVAL_REQUIRED_TYPES):
        if approval_store is None:
            errs.append(
                "Gate 5 (APPROVAL_STORE_REQUIRED): Formal document compliance requires a trusted server "
                "approval_store; direct offline calls only support draft mode."
            )
        else:
            errs.extend(_validate_approval_record(spec, approval_store=approval_store, server_now_date=server_now_date))

    # Decision 2A (QA-10): Product-level source_evidence resolution, KB hash & approver binding, CAS checksum hard gate
    if not is_draft_or_qa and doc_type in SOURCE_EVIDENCE_REQUIRED_TYPES:
        _, ev_errs = validate_and_resolve_source_evidence(
            spec,
            html_text=html_text,
            kb_repo=kb_repo,
            approval_store=approval_store,
            approver_user=approver_user,
        )
        errs.extend(ev_errs)

    # Decision 2A: Formal PI/CI bank details hard gate
    if not is_draft_or_qa and doc_type == "pi_ci":
        if spec.get("bank_details_on_separate_sheet") is True:
            if "bank details will be provided separately" not in low:
                errs.append("Gate 5 (BANK_DETAILS_REQUIRED): Separate-sheet bank clause missing from rendered PI/CI.")
        else:
            has_bank_info = bool(
                re.search(r"\b(swift|iban|account\s+no\.?|account\s+number|beneficiary\s+bank|bank\s+account)\b", low)
                and re.search(r"[0-9]{6,}|[A-Z]{6}[A-Z0-9]{2}(?:[A-Z0-9]{3})?", no_tags)
            )
            if not has_bank_info:
                errs.append(
                    "Gate 5 (BANK_DETAILS_REQUIRED): Formal PI/CI requires verified bank details (bank/account/SWIFT) "
                    "OR explicit bank_details_on_separate_sheet=true."
                )

    # Decision 1A: Complete 16-section Non-EU GHS MSDS hard gate
    if not is_draft_or_qa and doc_type == "msds_noneu":
        sec_headers = [str(s.get("title") or "") for s in (spec.get("sections") or []) if isinstance(s, dict)]
        sec_blob = "\n".join(sec_headers)
        missing_secs: list[int] = []
        for n in range(1, 17):
            if not re.search(rf"(?:^|\n|\s)(?:section\s+)?{n}\.\s*[A-Za-z]", sec_blob, re.I):
                missing_secs.append(n)
        if missing_secs:
            errs.append(
                f"Gate 5 (MSDS_SECTIONS_INCOMPLETE): Non-EU 16-Section GHS MSDS missing section(s): {missing_secs}."
            )
        if "emergency" not in low:
            errs.append("Gate 5 (MSDS_SECTIONS_INCOMPLETE): Non-EU MSDS missing emergency contact information.")
        if not re.search(r"\bcas\b", low):
            errs.append("Gate 5 (MSDS_SECTIONS_INCOMPLETE): Non-EU MSDS missing CAS number composition entry.")

    # DOC-05: Formal CIF/CFR/CIP/CPT/DAP/DPU/DDP named destination, currency, validity & insurance gate
    if not is_draft_or_qa and doc_type in ("quotation", "pi_ci"):
        meta_txt = " ".join(f"{k} {v}" for k, v in (spec.get("meta") or []) if isinstance(k, str) or isinstance(v, str))
        tbl_rows_txt = " ".join(
            str(c)
            for t in (spec.get("tables") or []) if isinstance(t, dict)
            for r in (t.get("rows") or [])
            for c in (r.get("cells") if isinstance(r, dict) else (r if isinstance(r, (list, tuple)) else []))
        )
        sec_txt = " ".join(
            " ".join([str(s.get("title") or ""), str(s.get("body") or ""), " ".join(str(x) for x in (s.get("bullets") or [])), " ".join(str(x) for x in (s.get("paragraphs") or []))])
            for s in (spec.get("sections") or []) if isinstance(s, dict)
        )
        biz_txt = f"{spec.get('title') or ''} {spec.get('subtitle') or ''} {meta_txt} {tbl_rows_txt} {sec_txt}"
        dest_terms = re.findall(r"\b(CIF|CFR|CIP|CPT|DAP|DPU|DDP)\b", biz_txt)
        if dest_terms:
            bad_named = re.search(
                r"\b(?:CIF|CFR|CIP|CPT|DAP|DPU|DDP)\s+(?:Port|Destination(?:\s+Port)?|Port\s+Name|TBD|TBC|N/A|XXX)\b",
                biz_txt,
                re.I,
            )
            good_named = re.search(
                r"\b(?:CIF|CFR|CIP|CPT|DAP|DPU|DDP)\s+(?!Port\b|Destination\b|TBD\b|TBC\b|N/A\b|USD\b|EUR\b|MT\b|per\b|basis\b|terms?\b|insurance\b|price\b|value\b|or\b|and\b)[A-Z][A-Za-z0-9.,'-]{2,}",
                meta_txt + " " + tbl_rows_txt + " " + sec_txt,
            )
            if bad_named or not good_named:
                errs.append(
                    "Gate 5 (NAMED_DESTINATION_REQUIRED): Formal CIF/CFR/CIP/CPT/DAP/DPU/DDP document requires a specific named destination port/place (e.g., 'CIF Rotterdam, Netherlands'; 'CIF Port' is blocked)."
                )
            if not re.search(r"\b(USD|EUR|GBP|JPY|CNY)\b", biz_txt):
                errs.append("Gate 5 (CIF_TERMS_INCOMPLETE): Formal CIF/destination-term document requires explicit currency (USD/EUR).")
            if doc_type == "quotation" and not re.search(r"\bvalid(?:ity|\s+until|\s+through)?\b", biz_txt, re.I):
                errs.append("Gate 5 (CIF_TERMS_INCOMPLETE): Formal CIF/destination-term quotation requires explicit validity period.")
            if "CIF" in dest_terms and not re.search(r"\b(insurance|insured|icc\s*\(?[abc]\)?)\b", biz_txt, re.I):
                errs.append("Gate 5 (CIF_TERMS_INCOMPLETE): Formal CIF document requires explicit cargo insurance basis (e.g., ICC (C) 110%).")
    if spec.get("ccm85_unverified_duplicate") or spec.get("source_coa_verified") is False:
        errs.append("Gate 5 (BATCH_VERIFICATION_REQUIRED): Source COA is unverified or has conflicting versions (e.g., C09 CCM85).")
    if spec.get("expected_lot_no") and spec.get("lot_no") and str(spec["expected_lot_no"]).strip() != str(spec["lot_no"]).strip():
        errs.append(f"Gate 5 (BATCH_MISMATCH): Spec lot_no '{spec['lot_no']}' does not match expected lot '{spec['expected_lot_no']}'.")
    if doc_type == "coa" or spec.get("require_batch_check"):
        meta_blob = " ".join(f"{k} {v}" for k, v in (spec.get("meta") or []))
        has_lot = bool(str(spec.get("lot_no") or "").strip()) or bool(re.search(r"\b(lot|batch)\s*(no\.?|#|:)", meta_blob, re.I))
        if not has_lot:
            errs.append("Gate 5 (COA): Missing batch/lot number (lot_no or meta Lot/Batch No.).")
        tbl_blob = json.dumps(spec.get("tables") or [], ensure_ascii=False)
        has_method = bool(str(spec.get("test_method") or "").strip()) or bool(re.search(r"\b(gb/t|iso|astm|xrf|icp|xrd|en\s+\d+|jis|method)\b", f"{tbl_blob} {meta_blob} {spec.get('compliance_note','')}", re.I))
        if not has_method:
            errs.append("Gate 5 (COA): Missing test method / standard (e.g., GB/T, ISO, ASTM, XRF, ICP).")
        has_unit = bool(re.search(r"(%|g/cm|mm|µm|um|ppm|mg/kg|wt\.)", tbl_blob, re.I))
        if not has_unit:
            errs.append("Gate 5 (COA): Missing measurement units (%, g/cm3, mm, ppm, etc.) in COA tables.")

    return errs


def compile_pdf(html_text: str, out_pdf: Path, out_png: Path | None = None) -> int:
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    if not _RENDER_SEMAPHORE.acquire(timeout=_get_render_lock_timeout()):
        raise RenderConcurrencyBusyError("PDF 渲染引擎繁忙，排队等待超时，请稍后重试。")
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".html", encoding="utf-8", delete=False) as tf:
            tf.write(html_text)
            hp = Path(tf.name)
        try:
            with tempfile.TemporaryDirectory(prefix="aceler_chrome_") as tmp_dir:
                tmp_root = Path(tmp_dir)
                home_dir = tmp_root / "home"
                cfg_dir = tmp_root / "config"
                cache_dir = tmp_root / "cache"
                profile_dir = tmp_root / "profile"
                for d in (home_dir, cfg_dir, cache_dir, profile_dir):
                    d.mkdir(parents=True, exist_ok=True)
                chrome_env = dict(os.environ)
                cur_home = chrome_env.get("HOME", "").strip()
                home_writable = bool(cur_home) and Path(cur_home).is_dir() and os.access(cur_home, os.W_OK)
                if not home_writable:
                    chrome_env["HOME"] = str(home_dir)
                if not (chrome_env.get("XDG_CONFIG_HOME") or "").strip() or not home_writable:
                    chrome_env["XDG_CONFIG_HOME"] = str(cfg_dir)
                if not (chrome_env.get("XDG_CACHE_HOME") or "").strip() or not home_writable:
                    chrome_env["XDG_CACHE_HOME"] = str(cache_dir)
                subprocess.run(
                    [
                        _detect_chrome(), "--headless=new", "--disable-gpu", "--no-sandbox",
                        "--disable-dev-shm-usage", "--no-first-run", "--no-default-browser-check",
                        "--disable-background-networking", "--disable-breakpad", "--disable-component-update",
                        f"--user-data-dir={profile_dir}",
                        "--no-pdf-header-footer", f"--print-to-pdf={out_pdf}", hp.as_uri(),
                    ],
                    check=True, capture_output=True, timeout=60, env=chrome_env,
                )
        finally:
            hp.unlink(missing_ok=True)
        doc = pdfium.PdfDocument(str(out_pdf))
        try:
            pages = len(doc)
            if out_png is not None:
                out_png.parent.mkdir(parents=True, exist_ok=True)
                doc[0].render(scale=2.0).to_pil().convert("RGB").save(str(out_png), "PNG")
        finally:
            doc.close()
        return pages
    finally:
        _RENDER_SEMAPHORE.release()


# ---------------------------------------------------------------------------
# CLI Commands
# ---------------------------------------------------------------------------
def cmd_styles(args: argparse.Namespace) -> int:
    styles = load_styles()
    dt = (args.doc_type or "").strip().lower()
    mk = (args.market or "").strip().lower()

    visible = []
    for s in styles:
        if mk in ("eu", "eu27") and s.get("non_eu_only"):
            continue
        if mk in ("non_eu", "noneu") and s.get("eu_only"):
            continue
        is_rec = bool(dt and dt in (s.get("recommended_for") or []))
        visible.append((0 if is_rec else 1, is_rec, s))

    visible.sort(key=lambda x: x[0])
    if args.json:
        payload = [
            {
                "code": s.get("code"),
                "style_id": s.get("style_id"),
                "name_zh": s.get("name_zh"),
                "group_zh": s.get("group_zh"),
                "recommended": is_rec,
                "recommend_reason_zh": s.get("recommend_reason_zh", ""),
                "eu_only": bool(s.get("eu_only")),
                "non_eu_only": bool(s.get("non_eu_only")),
                "brands": s.get("brands") or [],
            }
            for _, is_rec, s in visible
        ]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    label = f" | 单据={dt}" if dt else ""
    label += f" | 市场={mk}" if mk else ""
    print(f"=== Aceler 全部可选版型（共 {len(visible)} 套自由选，硬合规自动防呆{label}）===")
    for _, is_rec, s in visible:
        star = "★ 实战推荐 | " if is_rec else "           | "
        flag = " [仅欧盟]" if s.get("eu_only") else (" [仅非欧]" if s.get("non_eu_only") else "")
        print(f"{star}{s.get('code'):3s} ({s.get('style_id')}){flag} — {s.get('name_zh')}")
        if is_rec and s.get("recommend_reason_zh"):
            print(f"              理由：{s['recommend_reason_zh']}")
    return 0


def cmd_schema(args: argparse.Namespace) -> int:
    dt = (args.doc_type or "tds").strip().lower()
    base: dict[str, Any] = {
        "style": "S16" if dt in ("tds", "msds_noneu") else ("S15" if dt == "quotation" else ("S6" if dt == "coa" else ("S19" if dt == "vendor_info" else ("S20" if dt == "packing_list" else "S8")))),
        "brand": "ADM",
        "market": "non_eu",
        "doc_type": dt,
        "title": "Technical Data Sheet",
        "subtitle": "Grade / Product Name",
        "prepared_for": "Buyer Legal Name",
        "date": "2026-12-26",
        "doc_ref": "Doc. REF-001",
        "contact_email": "",
        "prepared_by": "",
        "meta": [["Material:", "Example Mineral"], ["Chemical Formula:", "SiC"]],
        "tables": [
            {
                "title": "1. Chemical Specifications (%)",
                "headers": ["Item", "Formula", "Guaranteed Limit"],
                "rows": [["Silicon Carbide", "SiC", ">= 98.5%"], ["Iron Oxide", "Fe2O3", "<= 0.30%"]],
                "footnote": "Lot-specific COA issued prior to shipment.",
            }
        ],
        "sections": [
            {
                "title": "Packaging & Storage",
                "bullets": ["Packaging: 1,000 kg woven jumbo bags with PE liner", "Storage: Dry, cool warehouse"],
            }
        ],
        "compliance_note": "Non-dangerous industrial mineral cargo.",
        "photos": [],
    }
    print(json.dumps(base, ensure_ascii=False, indent=2))
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    if args.spec == "-":
        spec = json.loads(sys.stdin.read())
    else:
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))

    style = find_style(str(spec.get("style") or "S16"))
    market = str(spec.get("market") or "").strip().lower()
    photos = _resolve_photos(spec, market)
    html_text = build_html(spec, style, photos)

    if args.html_out:
        Path(args.html_out).write_text(html_text, encoding="utf-8")

    errs = compliance_gate(spec, style, html_text, allow_verified_bank=bool(args.allow_verified_bank))
    if errs:
        print("DOCGEN COMPLIANCE GATE BLOCKED:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 2

    out_pdf = Path(args.out)
    out_png = Path(args.png) if args.png else None
    pages = compile_pdf(html_text, out_pdf, out_png)
    if not args.allow_multipage and pages != 1:
        print(f"DOCGEN PAGE GUARD BLOCKED: Expected 1 page, got {pages} pages ({out_pdf}). Use --allow-multipage for SDS/MSDS.", file=sys.stderr)
        return 3

    kb = round(out_pdf.stat().st_size / 1024, 1)
    # Also add library-friendly programmatic wrappers for MCP server integration.
    print(f"[OK] aceler-docgen [{style.get('code')}] {out_pdf.name}: {pages} page(s), {kb} KB" + (f" | PNG: {out_png}" if out_png else ""))
    return 0


def get_schema_dict(doc_type: str = "tds", market: str = "") -> dict[str, Any]:
    dt_norm = (doc_type or "tds").strip().lower()
    raw_mk = (market or "").strip()
    mk_canon, mk_err = normalize_docgen_market(raw_mk) if raw_mk else ("non_eu", "")
    if mk_canon in ("clarify_required", "invalid"):
        return {"ok": False, "error_code": mk_canon.upper(), "message": mk_err}
    styles = load_styles()
    recs = []
    for s in styles:
        if mk_canon in ("eu27", "uk_ni") and s.get("non_eu_only"):
            continue
        if mk_canon in ("non_eu", "uk_gb") and s.get("eu_only"):
            continue
        is_rec = bool(dt_norm and dt_norm in (s.get("recommended_for") or []))
        recs.append({
            "code": s.get("code"),
            "style_id": s.get("style_id"),
            "name_zh": s.get("name_zh"),
            "recommended": is_rec,
            "reason": s.get("recommend_reason_zh", ""),
            "eu_only": bool(s.get("eu_only")),
            "non_eu_only": bool(s.get("non_eu_only")),
        })
    recs.sort(key=lambda x: (0 if x["recommended"] else 1, str(x["code"])))
    default_style = (
        "S16" if dt_norm in ("tds", "msds_noneu")
        else ("S15" if dt_norm == "quotation"
        else ("S6" if dt_norm == "coa"
        else ("S19" if dt_norm == "vendor_info"
        else ("S20" if dt_norm == "packing_list" else "S8"))))
    )

    templates_by_type: dict[str, dict[str, Any]] = {
        "quotation": {
            "title": "Commercial Quotation",
            "subtitle": "Product & Freight Separated",
            "meta": [["Incoterms:", "[Fill FOB Loading Port / CIF Named Destination Port]"], ["Validity:", "[Fill YYYY-MM-DD]"], ["Payment:", "T/T per contract"]],
            "tables": [
                {"title": "1. Product Unit Prices (USD/MT)", "headers": ["Item", "Grade / Size", "Qty (MT)", "FOB (USD/MT)", "CIF (USD/MT)"], "rows": [["01", "[Fill Grade / Size]", "22", "900.00", "1,103.00"]]},
                {"title": "2. Container Freight & Insurance Breakdown (USD/20'GP)", "headers": ["Charge Item", "Unit", "Amount (USD)", "Notes"], "rows": [["Ocean Freight", "USD/20'GP", "4,400.00", "[Fill validity date]"], ["Cargo Insurance (ICC C 110%)", "USD/20'GP", "44.00", "Quoted separately"], ["AMS / ENS / Surcharges", "USD/20'GP", "22.00", "Port & carrier filing"]]},
            ],
            "sections": [{"title": "Commercial Notes", "bullets": ["Container freight & insurance are itemized separately from per-MT product prices."]}],
        },
        "coa": {
            "title": "Certificate of Analysis",
            "subtitle": "Lot-Specific Pre-Shipment Inspection Report",
            "lot_no": "",
            "expected_lot_no": "",
            "test_method": "",
            "source_coa_verified": False,
            "meta": [["Lot / Batch No.:", "[Fill actual lot no.]"], ["Test Method:", "[Fill GB/T / ISO / XRF]"], ["Quantity:", "[Fill MT]"]],
            "tables": [{"title": "1. Lot Inspection Results", "headers": ["Parameter", "Unit", "Method", "Result"], "rows": [["[Component]", "%", "[Method]", "[Measured value]"]]}],
            "sections": [{"title": "Quality Declaration", "bullets": ["Results apply strictly to the stated Lot/Batch No. only."]}],
        },
        "packing_list": {
            "title": "Packing List",
            "subtitle": "Export Packing Details",
            "customs_or_contract_use": False,
            "meta": [["Port of Loading:", "SamplePort, China"], ["Port of Discharge:", "[Fill Named Destination Port]"], ["Container / Seal No.:", "[Fill CNTR / SEAL]"]],
            "tables": [{"title": "1. Package & Weight Breakdown", "headers": ["Container", "Description", "Packages", "Net Wt (MT)", "Gross Wt (MT)"], "rows": [["CNTR-01", "[Fill Product Name & Grade]", "25 jumbo bags", "25.00", "25.08"]]}],
            "sections": [{"title": "Shipping Notes", "bullets": ["Net and gross weights reflect final tally at loading."]}],
        },
        "pi_ci": {
            "title": "Proforma Invoice",
            "subtitle": "Contract / Customs / L/C Commercial Document",
            "customs_or_contract_use": True,
            "bank_details_on_separate_sheet": False,
            "meta": [["Seller Legal Name:", "Aceler Demo Industrial Co., Ltd."], ["Terms:", "[Fill FOB Loading Port / CIF Named Destination Port]"], ["Payment:", "T/T or L/C"]],
            "tables": [{"title": "1. Invoice Items", "headers": ["Item", "Description", "Qty (MT)", "Unit Price (USD/MT)", "Amount (USD)"], "rows": [["01", "[Fill Product & Grade]", "25.00", "900.00", "22,500.00"]]}],
            "sections": [{"title": "Bank Details", "bullets": ["[Fill verified Beneficiary Bank, Account No., and SWIFT — OR set bank_details_on_separate_sheet=true]"]}],
        },
        "vendor_info": {
            "title": "Vendor Information Sheet",
            "subtitle": "Supplier Profile & Contact Registration",
            "meta": [["Company Name:", "Aceler Demo / Aceler Demo Industrial Minerals"], ["Address:", "Suite 800, 100 Harbor Blvd, SamplePort, DemoCountry"], ["Website:", "www.aceler-demo.example.com"]],
            "tables": [{"title": "1. Core Product Scope", "headers": ["Category", "Typical Forms", "Lead Standards"], "rows": [["Refractory & Abrasive Minerals", "Grains / Powders", "FEPA / ASTM / ISO"]]}],
            "sections": [{"title": "Contact Notes", "bullets": ["Official trade desk: quotes@aceler-demo.example.com."]}],
        },
        "comparison": {
            "title": "Technical Spec Comparison",
            "subtitle": "Customer Requirement vs. Product Reference",
            "meta": [["Reference Basis:", "Typical guaranteed grade"], ["Market:", mk_canon]],
            "tables": [{"title": "1. Side-by-Side Comparison", "headers": ["Item", "Unit", "Buyer Target", "Reference Spec", "Remark"], "rows": [["Main Oxide / Component", "%", "[Fill Target]", "[Fill Ref.]", "Lot COA issued on shipment"]]}],
            "sections": [{"title": "Notes", "bullets": ["Final specification follows purchase order confirmation."]}],
        },
        "profile": {
            "title": "Company Profile",
            "subtitle": "Aceler Demo / Aceler Demo Industrial Minerals",
            "meta": [["Location:", "SamplePort, China"], ["Focus:", "Refractory & Industrial Mineral Raw Materials"]],
            "tables": [{"title": "1. Supply Portfolio", "headers": ["Segment", "Representative Materials"], "rows": [["Refractories & Abrasives", "SiC, Magnesia, Alumina, Mullite, Bauxite, Chamotte"]]}],
            "sections": [{"title": "Overview", "bullets": ["Direct export supply of refractory, metallurgical, and abrasive mineral raw materials."]}],
        },
        "eu_sds": {
            "title": "Safety Data Sheet (EU Format)",
            "subtitle": "16-Section Regulation Format",
            "meta": [["Jurisdiction:", "EU27 / EEA / Northern Ireland (GB-NIR)"], ["Version:", "v2.0"]],
            "tables": [{"title": "1. Identification Summary", "headers": ["Section", "Field", "Value"], "rows": [["1", "Product Identifier", "[Fill Exact Grade Name]"], ["3", "CAS No.", "409-21-2"]]}],
            "sections": [{"title": "Statutory Contact", "bullets": ["[Fill EU statutory contact on page 2]"]}],
        },
        "msds_noneu": {
            "title": "Material Safety Data Sheet (Non-EU · 16-Section GHS)",
            "subtitle": "Non-EU Global Edition · Compact 16-Section Format",
            "meta": [["Market Scope:", "Non-EU Export Markets"], ["Version:", "v1.0"], ["Emergency Phone:", "[Fill Emergency Phone]"]],
            "tables": [{"title": "Composition / Information on Ingredients", "headers": ["Component", "CAS No.", "EC No.", "Content (%)"], "rows": [["[Fill Mineral Component]", "[Fill CAS]", "[Fill EC]", "[Fill %]"]]}],
            "sections": [
                {"title": "1. Identification of the Substance / Product and Company", "bullets": ["Product Name / Grade: [Fill Product Name & Grade]", "Supplier: Aceler Demo / Aceler Demo Industrial Minerals", "Address: Suite 800, 100 Harbor Blvd, SamplePort, DemoCountry", "Emergency Contact: [Fill Emergency Phone / quotes@aceler-demo.example.com]"]},
                {"title": "2. Composition / Information on Ingredients", "bullets": ["Primary mineral composition and CAS numbers are listed in the table above."]},
                {"title": "3. Hazards Identification", "bullets": ["GHS Classification: Not classified as hazardous under general GHS criteria; fine dust may cause mechanical irritation."]},
                {"title": "4. First-Aid Measures", "bullets": ["Inhalation: Move to fresh air. Skin: Wash with soap and water. Eyes: Rinse cautiously with water for 15 minutes. Ingestion: Rinse mouth and seek medical advice if unwell."]},
                {"title": "5. Fire-Fighting Measures", "bullets": ["Extinguishing Media: Water spray, foam, dry powder, or CO2 suitable for surrounding fire. Wear SCBA and full protective gear."]},
                {"title": "6. Accidental Release Measures", "bullets": ["Avoid dust generation. Sweep or vacuum into sealed containers; wear dust mask, goggles, and gloves."]},
                {"title": "7. Handling and Storage", "bullets": ["Use local exhaust ventilation. Store in a dry, cool, well-ventilated warehouse in tightly sealed bags away from moisture and strong oxidants."]},
                {"title": "8. Exposure Controls / Personal Protection", "bullets": ["Respiratory: P2/N95 particulate respirator when airborne dust exceeds local limits. Eyes/Hands: Safety goggles and industrial gloves."]},
                {"title": "9. Physical and Chemical Properties", "bullets": ["Appearance: Solid grains/powder, odorless. Water Solubility: Insoluble."]},
                {"title": "10. Stability and Reactivity", "bullets": ["Stable under normal ambient storage. Avoid excessive moisture and strong oxidizing agents."]},
                {"title": "11. Toxicological Information", "bullets": ["Avoid prolonged inhalation of airborne particulates. Low acute oral/dermal toxicity for standard refractory grades."]},
                {"title": "12. Ecological Information", "bullets": ["Inert inorganic mineral; prevent bulk discharge into waterways or drains."]},
                {"title": "13. Disposal Considerations", "bullets": ["Dispose in accordance with local, regional, and national environmental regulations."]},
                {"title": "14. Transport Information", "bullets": ["Not regulated as dangerous goods under IMDG/IATA/ADR. Keep dry and protect bags during transit."]},
                {"title": "15. Regulatory Information", "bullets": ["Prepared for non-EU destination markets under general GHS communication guidelines."]},
                {"title": "16. Other Information", "bullets": ["Issued by Aceler Demo / Aceler Demo Industrial Minerals. Data applies to the stated product grade only."]},
            ],
        },
    }
    base_tpl = templates_by_type.get(dt_norm) or {
        "title": "Technical Data Sheet",
        "subtitle": "Grade / Product Name (per current lot)",
        "meta": [["Material:", "Example Mineral"], ["Chemical Formula:", "SiC"]],
        "tables": [{"title": "1. Chemical Specifications (%)", "headers": ["Item", "Formula", "Guaranteed Limit"], "rows": [["Silicon Carbide", "SiC", ">= 98.5%"], ["Iron Oxide", "Fe2O3", "<= 0.30%"]], "footnote": "Lot-specific COA issued prior to shipment."}],
        "sections": [{"title": "Packaging & Storage", "bullets": ["Packaging: [Fill bag weight, liner & palletization per order]", "Storage: Dry, cool warehouse"]}],
    }

    internal_guidance = [
        "默认 release_mode 为 'draft'（草稿禁止外发）；正式签发必须先由主管/管理员在服务端登记批准记录（kb_approve_batch_doc），并传 release_mode='formal' + approval_id。",
        "所有正式审批均须设明确 YYYY-MM-DD expires_at 到期日（禁止永久有效）；历史原件补打须用 release_mode='reprint'，严禁改动任何条款。",
    ]
    if dt_norm == "msds_noneu":
        internal_guidance.append("非欧安全数据表正文严禁提及欧盟法规词汇（请仅在内部说明与客户市场核查中区分 EU27/EEA/GB-NIR 与非欧/大不列颠）。")
    if dt_norm == "coa":
        internal_guidance.append("COA 必须填入当批实测 lot_no、检测标准 test_method 及带单位结果，并在核验原件后设置 source_coa_verified=true。")

    return {
        "ok": True,
        "doc_type": dt_norm,
        "canonical_market": mk_canon,
        "recommended_default_style": default_style,
        "internal_guidance": internal_guidance,
        "schema_example": {
            "style": default_style,
            "brand": "ADM",
            "market": mk_canon,
            "doc_type": dt_norm,
            "doc_version": "v1.0",
            "release_mode": "draft",
            "approval_record": None,
            "prepared_for": "Customer Legal Name",
            "date": shanghai_today().isoformat(),
            "doc_ref": "Doc. REF-001",
            "compliance_note": "Draft pending lot confirmation and supervisor approval prior to release.",
            "photos": [],
            **base_tpl,
        },
        "available_styles": recs,
    }


def _verify_pdf_contains_key_content(out_pdf: Path, spec: dict[str, Any]) -> list[str]:
    """Post-render check verifying zero silent field drops (sections[].body/paragraphs/bullets, title, prepared_for)."""
    try:
        import pdfplumber
    except ImportError:
        return []
    chunks: list[str] = []
    with pdfplumber.open(str(out_pdf)) as pdf:
        for pg in pdf.pages:
            chunks.append(pg.extract_text() or "")
    # Also include pypdfium2 text stream so HTML <sub> chemical formulas (e.g. Fe2O3) remain in logical order
    try:
        pdoc = pdfium.PdfDocument(str(out_pdf))
        try:
            for i in range(len(pdoc)):
                tp = pdoc[i].get_textpage()
                chunks.append(tp.get_text_range() or "")
                tp.close()
        finally:
            pdoc.close()
    except Exception:
        pass
    hay = unicodedata.normalize("NFKC", _norm_ws(" ".join(chunks))).lower()
    compact_hay = re.sub(r"[\s]+", "", hay)
    missing: list[str] = []

    def _chk(label: str, raw_val: Any) -> None:
        s = unicodedata.normalize("NFKC", _norm_ws(str(raw_val or "")))
        if not s or len(s) < 3:
            return
        needle = s.lower()
        if needle not in hay:
            compact_nd = re.sub(r"[\s]+", "", needle)
            if compact_nd not in compact_hay:
                # Chemical formula fallback for subscript baseline shift in PDF extractors (e.g. FeO 2 3 -> Fe2O3)
                if re.fullmatch(r"(?:[A-Z][a-z]?\d*){2,}(?:\s*\([^)]+\))?", s):
                    base_alpha = re.sub(r"\d+", "", compact_nd)
                    digits = re.findall(r"\d", compact_nd)
                    if base_alpha in compact_hay and all(d in compact_hay for d in digits):
                        return
                missing.append(f"{label}: '{s[:60]}'")

    _chk("title", spec.get("title"))
    if spec.get("prepared_for") and str(spec.get("style") or "").upper() != "S19":
        _chk("prepared_for", spec.get("prepared_for"))
    for pair in spec.get("meta") or []:
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            _chk("meta.val", pair[1])
    for tidx, tbl in enumerate(spec.get("tables") or []):
        if not isinstance(tbl, dict):
            continue
        _chk(f"tables[{tidx}].title", tbl.get("title"))
        for ridx, row in enumerate(tbl.get("rows") or []):
            vals = row.get("cells") if isinstance(row, dict) else (row if isinstance(row, (list, tuple)) else [])
            if isinstance(row, dict) and row.get("subhead"):
                _chk(f"tables[{tidx}].subhead", row.get("subhead"))
            for cell in vals:
                cs = _norm_ws(str(cell or ""))
                # Check numeric/spec tokens and substantive text cells (skip short dashes or single letters)
                if len(cs) >= 3 and re.search(r"[0-9A-Za-z\u4e00-\u9fff]{2,}", cs):
                    # Normalize ASCII inequalities to match fmt_text replacement (>= -> ≥, <= -> ≤)
                    cs_fmt = cs.replace(">=", "≥").replace("<=", "≤").replace("alpha-SiC", "α-SiC").replace("—", " | ")
                    _chk(f"tables[{tidx}].row[{ridx}]", cs_fmt)
    for idx, sec in enumerate(spec.get("sections") or []):
        if not isinstance(sec, dict):
            continue
        _chk(f"sections[{idx}].title", sec.get("title"))
        b = sec.get("body")
        if isinstance(b, str):
            for ln in b.splitlines():
                _chk(f"sections[{idx}].body", ln)
        elif isinstance(b, list):
            for ln in b:
                _chk(f"sections[{idx}].body", ln)
        for p in sec.get("paragraphs") or []:
            _chk(f"sections[{idx}].paragraphs", p)
        for bl in sec.get("bullets") or []:
            _chk(f"sections[{idx}].bullets", bl)
    return missing


def render_batch_pdf(
    spec: dict[str, Any],
    out_pdf: Path,
    *,
    profile: dict[str, Any] | None = None,
    user: Any = None,
    authorized_issuer: dict[str, Any] | None = None,
    allow_multipage: bool = False,
    allow_verified_bank: bool = False,
    approval_store: Any = None,
    kb_repo: Any = None,
    server_now_date: Optional[dt.date] = None,
) -> dict[str, Any]:
    """Programmatic entry for MCP `kb_render_batch_doc`. Enforces shared normalization, strict signer
    binding (1A), full-field fingerprint incl. style definition & photo hashes (3A), production reprint diff,
    product source_evidence KB hash / approver binding & CAS check (2A/3A), 6 hard gates, and zero-silent-drop PDF check.

    QA-12 (1A) offline contract: direct calls without `approval_store` ONLY support `release_mode="draft"`.
    Formal issuance without `approval_store` is rejected with `APPROVAL_STORE_REQUIRED`; historical reprint
    without `approval_store` is rejected with `REPRINT_STORE_REQUIRED`. `approver_user` is intentionally NOT
    overridden from the rendering caller `user` so sales callers stay bound to the trusted DB exec approver.
    """
    import hashlib

    raw_rel_mode = str(spec.get("release_mode") or "draft").strip().lower()
    raw_rec = spec.get("approval_record") if isinstance(spec.get("approval_record"), dict) else {}
    aid_in = str(raw_rec.get("approval_id") or spec.get("approval_id") or "").strip()

    # Load DB-bound authorized_issuer / issued_for_user_id from trusted approval_records when available (QA-10 1A)
    eff_auth_issuer = authorized_issuer
    server_bound_ai = False
    eff_profile = profile
    if approval_store is not None and aid_in and raw_rel_mode in ("formal", "reprint"):
        srv_rec_pre = approval_store.get_approval_record(aid_in)
        if srv_rec_pre:
            ai_n = str(srv_rec_pre.get("authorized_issuer_name") or "").strip()
            ai_e = str(srv_rec_pre.get("authorized_issuer_email") or "").strip().lower()
            ai_note = str(srv_rec_pre.get("authorized_issuer_note") or "").strip()
            if ai_n and ai_e:
                if eff_auth_issuer is None:
                    eff_auth_issuer = {"name": ai_n, "email": ai_e, "authorization_note": ai_note}
                    server_bound_ai = bool(ai_note)
                elif (
                    _norm_ws(eff_auth_issuer.get("name") or "").lower() != ai_n.lower()
                    or str(eff_auth_issuer.get("email") or "").strip().lower() != ai_e
                ):
                    return {
                        "ok": False,
                        "error_code": "SIGNER_IDENTITY_MISMATCH",
                        "errors": ["Gate 5 (SIGNER_IDENTITY_MISMATCH): Provided authorized_issuer conflicts with server approval record."],
                    }
                else:
                    eff_auth_issuer = {
                        "name": ai_n,
                        "email": ai_e,
                        "authorization_note": ai_note or _norm_ws(eff_auth_issuer.get("authorization_note") or ""),
                    }
                    server_bound_ai = bool(ai_note)
            else:
                for_uid = str(srv_rec_pre.get("issued_for_user_id") or "").strip().lower()
                if for_uid:
                    bound_prof = approval_store.get_profile(for_uid)
                    if bound_prof:
                        eff_profile = bound_prof

    work, norm_errs = normalize_doc_spec(
        spec,
        profile=eff_profile,
        user=user,
        authorized_issuer=eff_auth_issuer,
        server_bound_authorized_issuer=server_bound_ai,
        release_mode_override=raw_rel_mode,
    )
    if norm_errs:
        ec = "COMPLIANCE_GATE_BLOCKED"
        joined_n = " | ".join(norm_errs)
        for cand_ec in (
            "CLARIFY_REQUIRED", "INVALID_MARKET", "UNKNOWN_STYLE", "INVALID_ORIENTATION",
            "SYNTHETIC_SAMPLE_APPROVAL_FORBIDDEN", "APPROVAL_PENDING",
            "FORBIDDEN_LEGACY_SIGNER", "AUTHORIZED_ISSUER_REASON_REQUIRED", "SIGNER_IDENTITY_MISMATCH", "PROFILE_REQUIRED",
        ):
            if cand_ec in joined_n:
                ec = cand_ec
                break
        return {"ok": False, "error_code": ec, "errors": norm_errs}

    rel_mode = work["release_mode"]
    if rel_mode == "formal" and approval_store is None:
        return {
            "ok": False,
            "error_code": "APPROVAL_STORE_REQUIRED",
            "errors": [
                "Gate 5 (APPROVAL_STORE_REQUIRED): Formal PDF rendering requires a trusted server approval_store; "
                "direct offline render_batch_pdf() calls only support release_mode='draft'."
            ],
        }
    if rel_mode == "reprint" and approval_store is None:
        return {
            "ok": False,
            "error_code": "REPRINT_STORE_REQUIRED",
            "errors": [
                "Gate 5 (REPRINT_STORE_REQUIRED): Historical reprint requires a trusted server issued_documents "
                "registry; direct offline render_batch_pdf() calls only support release_mode='draft'."
            ],
        }

    # Attach immutable original issue metadata + execute full compare_reprint_payload diff when reprinting
    reprint_orig: Optional[dict[str, Any]] = None
    reprint_diff: Optional[dict[str, Any]] = None
    if rel_mode == "reprint" and approval_store is not None:
        reprint_orig = approval_store.find_issued_document_for_reprint(approval_id=aid_in)
        if reprint_orig:
            orig_canon_raw = reprint_orig.get("canonical_spec_json") or ""
            if orig_canon_raw and orig_canon_raw != "{}":
                try:
                    orig_canon = json.loads(orig_canon_raw)
                    if isinstance(orig_canon, dict):
                        reprint_diff = compare_reprint_payload(orig_canon, work)
                except Exception:
                    reprint_diff = None
            work["reprint_meta"] = {
                "original_issue_date": reprint_orig.get("original_issue_date"),
                "original_doc_token": reprint_orig.get("doc_token"),
                "reprinted_at_utc": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                "approval_id": aid_in,
            }

    style = find_style(str(work.get("style") or "S16"))
    market, mkt_err = normalize_docgen_market(str(work.get("market") or ""))
    if market == "clarify_required":
        return {"ok": False, "error_code": "CLARIFY_REQUIRED", "errors": [mkt_err]}
    if market == "invalid":
        return {"ok": False, "error_code": "INVALID_MARKET", "errors": [mkt_err]}
    work["market"] = market
    photo_mkt = "eu27" if market in ("eu27", "eea_non_eu", "uk_ni") else "non_eu"
    photos = _resolve_photos(work, photo_mkt)
    html_text = build_html(work, style, photos)
    errs = compliance_gate(
        work, style, html_text,
        allow_verified_bank=allow_verified_bank,
        approval_store=approval_store,
        kb_repo=kb_repo,
        server_now_date=server_now_date,
    )
    if errs:
        err_code = "COMPLIANCE_GATE_BLOCKED"
        joined = " | ".join(errs)
        for specific in (
            "UNKNOWN_SPEC_FIELD", "UNKNOWN_SECTION_FIELD", "UNKNOWN_DOC_TYPE",
            "INVALID_APPROVAL_STATUS", "INVALID_RELEASE_MODE", "SYNTHETIC_SAMPLE_APPROVAL_FORBIDDEN",
            "FORBIDDEN_LEGACY_SIGNER", "AUTHORIZED_ISSUER_REASON_REQUIRED", "SIGNER_IDENTITY_MISMATCH", "PROFILE_REQUIRED",
            "REPRINT_CONTENT_MODIFIED", "REPRINT_SOURCE_NOT_FOUND", "APPROVAL_STORE_REQUIRED", "REPRINT_STORE_REQUIRED",
            "DOC_DATE_REQUIRED", "DOC_DATE_INVALID",
            "APPROVAL_REVOKED", "APPROVAL_CONTENT_MISMATCH", "APPROVAL_UNAUTHORIZED_APPROVER",
            "APPROVAL_NOT_FOUND", "APPROVAL_EXPIRY_REQUIRED", "APPROVAL_INVALID_DATE",
            "APPROVAL_VERSION_MISMATCH", "APPROVAL_EXPIRED", "APPROVAL_PENDING",
            "APPROVAL_MISSING", "DOC_VERSION_MISSING",
            "SOURCE_REPO_REQUIRED", "SOURCE_NOT_FOUND", "SOURCE_HASH_MISMATCH",
            "SOURCE_VERSION_MISMATCH", "SOURCE_HASH_REQUIRED", "SOURCE_REVIEWER_MISMATCH",
            "SOURCE_EVIDENCE_REQUIRED", "CAS_INVALID",
            "CUSTOMER_VIEW_BLACKLIST_BLOCKED", "BANK_DETAILS_REQUIRED",
            "MSDS_SECTIONS_INCOMPLETE", "NAMED_DESTINATION_REQUIRED", "CIF_TERMS_INCOMPLETE",
            "PLACEHOLDER_BLOCKED", "BATCH_MISMATCH", "BATCH_VERIFICATION_REQUIRED",
        ):
            if specific in joined:
                err_code = specific
                break
        res_err: dict[str, Any] = {"ok": False, "error_code": err_code, "errors": errs}
        if reprint_diff is not None:
            res_err["reprint_diff"] = reprint_diff
        return res_err

    chrome_bin = _detect_chrome()
    if not Path(chrome_bin).exists():
        return {
            "ok": False,
            "error_code": "RENDER_ENGINE_UNAVAILABLE",
            "errors": [
                f"服务端未检测到 Chrome/Chromium（期望路径：{chrome_bin}）。请改用二区可编辑 Word/Excel 母版或由管理员在 Ubuntu 服务器安装 google-chrome 或 chromium 与 fonts-noto-cjk。"
            ],
            "fallback_action": "请改调 kb_list_assets(zone='zone2') 下载对应可编辑 Word/Excel 骨架手动出稿；管理员可执行安装官方 google-chrome (.deb) 或 chromium 及 fonts-noto-cjk 并设置 ACELER_CHROME_BIN。",
        }

    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    try:
        pages = compile_pdf(html_text, out_pdf, None)
    except RenderConcurrencyBusyError as exc:
        return {
            "ok": False,
            "error_code": "RENDER_ENGINE_BUSY",
            "errors": [str(exc)],
        }
    if not allow_multipage and pages != 1:
        out_pdf.unlink(missing_ok=True)
        return {
            "ok": False,
            "error_code": "MULTIPAGE_GUARD_BLOCKED",
            "errors": [f"单页防溢出拦截：生成了 {pages} 页（预期 1 页）。若为多页 SDS/MSDS 请显式传 allow_multipage=true。"],
        }

    missing_items = _verify_pdf_contains_key_content(out_pdf, work)
    if missing_items:
        out_pdf.unlink(missing_ok=True)
        return {
            "ok": False,
            "error_code": "RENDER_CONTENT_MISSING",
            "errors": [f"PDF 回抽核验发现输入内容未呈现（拒绝静默丢字段）：{missing_items}"],
        }

    src_ev_out = work.get("source_evidence") if isinstance(work.get("source_evidence"), dict) else {}
    is_synth_demo_src = str(src_ev_out.get("source_type") or "").strip().lower() == "controlled_qa_synthetic_spec"
    is_draft = bool(work.get("qa_synthetic_sample")) or rel_mode == "draft"
    if not is_draft:
        import pypdfium2 as _pdfium_chk
        _pdf_doc = _pdfium_chk.PdfDocument(str(out_pdf))
        try:
            _pdf_text = "\n".join(_pdf_doc[i].get_textpage().get_text_range() or "" for i in range(len(_pdf_doc)))
        finally:
            _pdf_doc.close()
        chk_pdf_text = _pdf_text
        if is_synth_demo_src:
            chk_pdf_text = re.sub(
                r"CONTROLLED SYNTHETIC DEMO\s*[-–—|•·]+\s*NOT FOR CUSTOMER DISTRIBUTION.*?核准）",
                " ",
                chk_pdf_text,
                flags=re.S | re.I,
            )
        bl_errs = _check_customer_view_blacklist(chk_pdf_text, context_label="rendered formal/reprint PDF")
        if bl_errs:
            out_pdf.unlink(missing_ok=True)
            return {
                "ok": False,
                "error_code": "CUSTOMER_VIEW_BLACKLIST_BLOCKED",
                "errors": bl_errs,
            }

    raw_bytes = out_pdf.read_bytes()
    content_fp = compute_doc_content_fingerprint(work)
    style_def_sha = _compute_style_definition_sha256(style)
    photo_hashes = _compute_photo_hashes(work)
    src_ver_detail: dict[str, Any] = {"source_verification_level": "not_required"}
    if not is_draft and str(work.get("doc_type") or "").strip().lower() in SOURCE_EVIDENCE_REQUIRED_TYPES:
        src_ver_detail, _ = validate_and_resolve_source_evidence(
            work,
            html_text=html_text,
            kb_repo=kb_repo,
            approval_store=approval_store,
        )
    app_rec = work.get("approval_record") if isinstance(work.get("approval_record"), dict) else {}
    aid_out = str(app_rec.get("approval_id") or work.get("approval_id") or "").strip()
    if rel_mode == "reprint":
        doc_status = "SYNTHETIC_DEMO_ONLY" if is_synth_demo_src else "HISTORICAL_REPRINT"
        app_ref = f"{aid_out}/reprint:{(reprint_orig or {}).get('original_issue_date','')}"
    elif is_draft:
        doc_status = "DRAFT_ONLY"
        app_ref = ""
    elif is_synth_demo_src:
        doc_status = "SYNTHETIC_DEMO_ONLY"
        app_ref = f"{aid_out}/synthetic-demo"
    else:
        doc_status = "FORMAL_APPROVED_READY"
        app_ref = f"{aid_out}/{work.get('doc_version','')}"
    canon_to_save = {k: v for k, v in work.items() if k != "reprint_meta"}
    return {
        "ok": True,
        "style_code": style.get("code"),
        "style_id": style.get("style_id"),
        "style_definition_sha256": style_def_sha,
        "photo_hashes": photo_hashes,
        "orientation": work.get("orientation"),
        "brand": work.get("brand", "ADM"),
        "market": market,
        "canonical_market": market,
        "release_mode": rel_mode,
        "doc_status": doc_status,
        "source_verification_level": src_ver_detail.get("source_verification_level", "not_required"),
        "source_verification_detail": src_ver_detail,
        "approval_id": aid_out if not is_draft else "",
        "approval_ref": app_ref,
        "content_fingerprint": content_fp,
        "canonical_spec": canon_to_save,
        "reprint_diff": reprint_diff,
        "original_issue_date": (reprint_orig or {}).get("original_issue_date", "") if rel_mode == "reprint" else "",
        "original_doc_token": (reprint_orig or {}).get("doc_token", "") if rel_mode == "reprint" else "",
        "pages": pages,
        "size_bytes": len(raw_bytes),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "gates_passed": 6,
    }


def main() -> int:
    parser = argparse.ArgumentParser(prog="aceler-docgen", description="Aceler / ADM unified per-batch document generator (S1–S20).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("styles", help="List all compliant styles (S1–S20) with ★ recommendations.")
    ps.add_argument("--doc-type", default="", help="tds|quotation|coa|pi_ci|packing_list|vendor_info|comparison|profile|eu_sds|msds_noneu")
    ps.add_argument("--market", default="", help="eu27|non_eu")
    ps.add_argument("--json", action="store_true")
    ps.set_defaults(func=cmd_styles)

    psc = sub.add_parser("schema", help="Print sample JSON spec for a doc_type.")
    psc.add_argument("--doc-type", default="tds")
    psc.set_defaults(func=cmd_schema)

    pr = sub.add_parser("render", help="Render PDF (+ preview PNG) from JSON spec with 6 hard compliance gates.")
    pr.add_argument("--spec", required=True, help="JSON spec path or '-' for stdin")
    pr.add_argument("--out", required=True, help="Output PDF path")
    pr.add_argument("--png", default="", help="Optional preview PNG path")
    pr.add_argument("--allow-multipage", action="store_true")
    pr.add_argument("--allow-verified-bank", action="store_true")
    pr.add_argument("--html-out", default="")
    pr.set_defaults(func=cmd_render)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
