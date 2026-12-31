"""Markdown sanitization (path/link cleanup, wikilink resolution, noise stripping) and strict DLP gate."""

from __future__ import annotations

import re
from typing import Iterable

from aceler_kb.models import DlpViolation

# Exact local file link suffixes known inside Feishu KB index that map cleanly to valid doc_ids.
_KNOWN_LINK_SUFFIX_MAP = {
    "外贸共享库/公司资料/Aceler 公司资料与对外口径.md": "company/00_公司主体",
    "外贸共享库/公司资料/产品与应用.md": "company/02_产品总表",
    "外贸共享库/开始使用.md": "company/README",
}

# Lines mentioning excluded management-only docs are stripped cleanly from navigation indexes.
_DROP_LINE_SUBSTRINGS = (
    "AI原生外贸服务方向与阶段重点",
    "自动冷发驾驶舱",
    "每日待决策清单",
    "已确认飞书群",
    "草稿索引",
    "妙记补下载清单",
)

# Upstream factory names that appear in internal case footnotes are redacted cleanly in playbook/docs.
_SAFE_REDACTION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"示例合作厂甲"), "[上游合作工厂已脱敏]"),
    (re.compile(r"(?i)SampleMill\s+Beta"), "[上游合作工厂已脱敏]"),
    (re.compile(r"示例合作厂乙"), "[上游合作工厂已脱敏]"),
    (re.compile(r"(?i)SampleRegion\s+SampleMillZeta"), "[上游合作工厂已脱敏]"),
]

# Hard DLP gate patterns: if ANY remain after sanitization, publishing aborts immediately.
_DLP_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("bank_account_ocbc", re.compile("0000" + "1111" + "2222")),
    ("bank_account_generic", re.compile(r"(?i)\bOCBC\s+\d{8,}")),
    ("factory_samplemill_gamma_zh", re.compile(r"示例合作厂丙")),
    ("factory_samplemill_gamma_en", re.compile(r"(?i)SAMPLEMILL\s+GAMMA")),
    ("factory_samplemill_e_zh", re.compile(r"示例合作厂丁")),
    ("factory_samplemill_e_en", re.compile(r"(?i)SampleMill\s+Epsilon")),
    ("factory_samplemill_z_zh", re.compile(r"示例产区示例厂戊")),
    ("factory_samplemill_z_alt_zh", re.compile(r"示例产区示例厂己")),
    ("factory_samplemill_z_en", re.compile(r"(?i)SampleRegion\s+SampleMillZeta")),
    ("factory_samplemill_y_full_zh", re.compile(r"示例新材料厂")),
    ("factory_samplemill_y_short_zh", re.compile(r"示例新材料")),
    ("factory_samplemill_a_zh", re.compile(r"示例合作厂甲")),
    ("factory_samplemill_b_en", re.compile(r"(?i)SampleMill\s+Beta")),
    ("factory_samplemill_b_zh", re.compile(r"示例合作厂乙")),
    ("secret_openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("secret_github_pat", re.compile(r"\bghp_[A-Za-z0-9]{20,}")),
    ("secret_private_key", re.compile(r"BEGIN (?:RSA|OPENSSH|EC|DSA|PRIVATE) KEY")),
    ("secret_kb_token", re.compile(r"\baceler_kb_[a-z0-9_]{10,}")),
    ("personal_mac_path", re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+/")),
    ("internal_only_marker", re.compile(r"内部严禁外发")),
    ("internal_ref_folder", re.compile(r"内部参考原件_禁直发")),
    ("excluded_cockpit", re.compile(r"自动冷发驾驶舱")),
    ("excluded_decision_queue", re.compile(r"每日待决策清单")),
    ("excluded_mgmt_doc", re.compile(r"AI原生外贸服务方向与阶段重点")),
]

_CN_FACTORY_COMPANY_RE = re.compile(
    r"([\u4e00-\u9fff]{2,14}(?:新材料|耐火材料|耐材|矿业|磨料|化工|镁业|碳化硅|实业|工贸)有限公司)"
)
_FACTORY_ALLOW_SUBSTRINGS = ("Aceler", "Aceler")

# Matches markdown links pointing to local macOS/Linux home paths: [label](</Users/<user>/...>)
_LOCAL_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(<?(/(?:Users|home)/[^)>]+)>?\)")
_BARE_LOCAL_PATH_RE = re.compile(r"/(?:Users|home)/[^\s)>\"'`]+")
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]+))?\]\]")
_INTERNAL_REL_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((08_更新日志\.md)\)")
_README_INTERNAL_SECTION_RE = re.compile(r"\n## 三、关联知识库[\s\S]*$", re.MULTILINE)
# C15 Option B (pre-reviewed 2026-12-27, pending final Codex/owner sign-off):
# Authorized internal sales/exec/admin may view already-factory-redacted historical RMB training/case prose
# strictly for cost-to-FOB learning. All outbound carriers (snapshots, assets, previews, docgen PDFs)
# MUST block RMB floor figures and upstream factory names.
DLP_CARRIER_MATRIX: dict[str, dict[str, str]] = {
    "kb_prose": {"policy": "allow_redacted_training_rmb_with_banner", "blocked": "bank/factory/secret/mac_path/mgmt_docs"},
    "kb_search_snippet": {"policy": "inherits_sanitized_kb_prose", "blocked": "bank/factory/secret/mac_path/mgmt_docs"},
    "asset_text": {"policy": "no_local_cost_ledgers", "blocked": "bank/factory/secret/mac_path"},
    "media_preview": {"policy": "watermark_samples_no_internal_cost_sheets", "blocked": "07_*/内部严禁外发/*核价*"},
    "json_snapshots": {"policy": "strict_forbid_rmb_and_email", "blocked": "元/吨|元/托|人民币|采购底价|bank|factory|@"},
    "docgen_pdf": {"policy": "strict_forbid_rmb_and_factory_outbound", "blocked": "元/吨|元/托|人民币|采购底价|CN_factory|old_client|legacy_bank"},
}

_INTERNAL_PRICING_TRAINING_BANNER = (
    "> ⚠️ **【内部核价培训参考 · 严禁外发】** "
    "经业务负责人 2026-12-27 预审确认（选项 B，待终审复核）：本页保留已脱敏厂名的历史人民币培训/案例参考，"
    "仅供内部团队理解「国内到港成本 → FOB USD」折算逻辑；**严禁向任何客户引用或写入报价单、TDS、COA 或 PDF**。"
    "本机实时采购底价表（`internal_floor_costs.yaml`）与 `local_full_kb.sqlite` 严禁同步云端。\n\n"
)

_COMPANY_IDENTITY_NOTE = (
    "> ⚠️ **业务员个人署名提醒**：本页列出的是公司历史/共享发件人设记录。"
    "每位业务员写开发信、报价单、TDS/COA/PI 时，**必须先通过 `kb_get_my_profile` / `kb_set_my_profile` 登记并使用自己本人的英文名、职位、邮箱与电话**，"
    "严禁直接沿用 `lead_admin@aceler-demo.example.com` 或 `Lead Admin`！\n\n"
)


def _rewrite_local_md_link(match: re.Match[str]) -> str:
    label = match.group(1).strip()
    path = match.group(2).strip()
    for suf, logical in _KNOWN_LINK_SUFFIX_MAP.items():
        if suf in path:
            return f"[{label}](`{logical}`)"
    return f"{label}（见公司现行有效原件或 Twenty CRM）"


def sanitize_markdown(text: str, doc_id: str, source_scope: str, *, is_title: bool = False) -> str:
    """Clean local machine paths, excluded index rows, backend-only sections, and factory names.

    Obsidian [[wikilinks]] are intentionally resolved in a second pass via resolve_kb_links()
    once the full set of valid compiled doc_ids is known (preventing all broken links).
    """
    lines = text.splitlines()
    kept_lines: list[str] = []
    is_index_doc = doc_id.endswith(("Agent知识索引", "会议答疑与培训目录"))

    for line in lines:
        if is_index_doc and any(sub in line for sub in _DROP_LINE_SUBSTRINGS):
            continue
        if any(sub in line for sub in ("AI原生外贸服务方向与阶段重点", "自动冷发驾驶舱", "每日待决策清单")):
            continue
        # Drop changelog row in company/README since 08_更新日志 is excluded.
        if doc_id == "company/README" and "08_更新日志" in line:
            continue
        kept_lines.append(line)

    cleaned = "\n".join(kept_lines)

    # Strip internal backend code reference section from company/README.
    if doc_id == "company/README":
        cleaned = _README_INTERNAL_SECTION_RE.sub("", cleaned).rstrip()

    # Strip internal config file pointer in company/00_公司主体 heading and add personal-profile note.
    if doc_id == "company/00_公司主体":
        cleaned = cleaned.replace("（严格对齐 `config/personas.json`）", "（历史/共享参考）")
        cleaned = _COMPANY_IDENTITY_NOTE + cleaned

    # C15 Option B: insert explicit non-external visibility banner AFTER the first H1 heading line
    # so the document title extractor always keeps the real title (never the blockquote banner).
    if not is_title and doc_id.endswith("外贸核价的币种、装柜量与运费"):
        lines_p = cleaned.splitlines()
        insert_idx = 0
        for i_ln, ln_txt in enumerate(lines_p):
            if ln_txt.startswith("# "):
                insert_idx = i_ln + 1
                break
        if insert_idx > 0:
            cleaned = "\n".join(lines_p[:insert_idx]) + "\n\n" + _INTERNAL_PRICING_TRAINING_BANNER + "\n".join(lines_p[insert_idx:]).lstrip("\n")
        else:
            cleaned = _INTERNAL_PRICING_TRAINING_BANNER + cleaned

    # Clean internal changelog links.
    cleaned = _INTERNAL_REL_MD_LINK_RE.sub(r"\1（内部更新日志已精简）", cleaned)

    # Rewrite markdown links containing local home paths
    cleaned = _LOCAL_MD_LINK_RE.sub(_rewrite_local_md_link, cleaned)

    # Rewrite known bare local paths by suffix, then replace any residual personal home paths.
    def _replace_known_bare(m: re.Match[str]) -> str:
        full_p = m.group(0)
        for suf, logical in _KNOWN_LINK_SUFFIX_MAP.items():
            if suf in full_p:
                return logical
        return "(公司内部路径已脱敏)"

    cleaned = _BARE_LOCAL_PATH_RE.sub(_replace_known_bare, cleaned)

    # Sanitize specific footnote factory names permitted to be auto-redacted.
    for pattern, replacement in _SAFE_REDACTION_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)

    # Remove references to excluded index/status files in prose.
    if source_scope == "feishu":
        cleaned = cleaned.replace("`索引/草稿索引.md`", "`公司现行原件/CRM`")
        cleaned = cleaned.replace("`管理/运行状态.json`", "`知识库更新状态（见 kb_index）`")

    return cleaned


def resolve_kb_links(text: str, valid_doc_ids: set[str], scope: str = "feishu") -> str:
    """Resolve all [[wikilinks]] against the exact compiled doc_id set (zero broken kb:// links)."""
    suffix_map: dict[str, str] = {}
    for did in valid_doc_ids:
        stem = did.split("/")[-1]
        suffix_map.setdefault(stem, did)

    def _replace_wiki(match: re.Match[str]) -> str:
        raw_target = match.group(1).strip()
        if raw_target.endswith(".md"):
            raw_target = raw_target[:-3]
        alias = match.group(2).strip() if match.group(2) else raw_target.split("/")[-1]

        candidates = [
            raw_target,
            f"{scope}/{raw_target}",
            f"feishu/{raw_target}",
            f"company/{raw_target}",
            f"playbook/{raw_target}",
        ]
        for cand in candidates:
            if cand in valid_doc_ids:
                return f"{alias}（`{cand}`）"

        stem = raw_target.split("/")[-1]
        if stem in suffix_map:
            return f"{alias}（`{suffix_map[stem]}`）"

        return f"{alias}（仅内部原始留档，如需核对请联系管理员）"

    cleaned = _WIKILINK_RE.sub(_replace_wiki, text)

    # Also clean any lingering kb://... link pointing to a missing doc_id.
    def _check_kb_uri(match: re.Match[str]) -> str:
        target = match.group(1)
        if target in valid_doc_ids:
            return match.group(0)
        return "（内部资料，见现行原件/CRM）"

    cleaned = re.sub(r"kb://([^\s`)\]>\"'，。；]+)", _check_kb_uri, cleaned)
    return cleaned


def scan_dlp(
    text: str,
    label: str,
    filename: str = "",
    extra_rules: Iterable[tuple[str, re.Pattern[str]]] = (),
) -> list[DlpViolation]:
    """Scan text and filename for sensitive terms; returns violations (empty means PASS)."""
    violations: list[DlpViolation] = []
    rules = list(_DLP_RULES) + list(extra_rules)
    haystacks = [("filename", filename)] if filename else []
    haystacks.append(("content", text))

    for kind, content in haystacks:
        if not content:
            continue
        for rule_name, pattern in rules:
            for m in pattern.finditer(content):
                start = max(0, m.start() - 18)
                end = min(len(content), m.end() + 18)
                snippet = content[start:end].replace("\n", " ")
                if rule_name.startswith("secret_"):
                    snippet = f"[REDACTED:{rule_name}]"
                violations.append(
                    DlpViolation(
                        label=f"{label} ({kind})",
                        rule_name=rule_name,
                        snippet=snippet,
                    )
                )
                break
        for m in _CN_FACTORY_COMPANY_RE.finditer(content):
            name = m.group(1)
            if any(ok in name for ok in _FACTORY_ALLOW_SUBSTRINGS):
                continue
            start = max(0, m.start() - 12)
            end = min(len(content), m.end() + 12)
            snippet = content[start:end].replace("\n", " ")
            violations.append(
                DlpViolation(
                    label=f"{label} ({kind})",
                    rule_name="factory_cn_company_suspect",
                    snippet=snippet,
                )
            )
            break
    return violations
