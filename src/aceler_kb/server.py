"""Remote read-only MCP Server (Streamable HTTP) with per-user auth, rate limits, audit & signed asset downloads."""

from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from aceler_kb import auth as _auth_mod
from aceler_kb.auth import AuthStore
from aceler_kb.docgen import (
    ALLOWED_DOC_TYPES,
    ALLOWED_SECTION_KEYS,
    ALLOWED_TOP_SPEC_KEYS,
    SOURCE_EVIDENCE_REQUIRED_TYPES,
    _compute_photo_hashes,
    _compute_style_definition_sha256,
    _parse_strict_iso_date,
    compute_doc_content_fingerprint,
    find_style,
    get_schema_dict,
    normalize_doc_spec,
    render_batch_pdf,
    validate_and_resolve_source_evidence,
)
from aceler_kb.models import UserRecord
from aceler_kb.personalizer import personalize_template_bytes
from aceler_kb.publisher import install_release_tarball_file
from aceler_kb.quotes_query import query_quotes_and_freight
from aceler_kb.search import KBRepository, VALID_SCOPES
from aceler_kb.web.routes import build_web_routes
from aceler_kb.web.snapshots import SHANGHAI_TZ, annotate_quote_staleness, load_media_manifest, load_snapshot, load_styles

_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"

# Per-request authenticated user context shared cleanly with MCP tool functions.
_CURRENT_USER: contextvars.ContextVar[Optional[UserRecord]] = contextvars.ContextVar(
    "aceler_kb_current_user", default=None
)

_SERVER_INSTRUCTIONS = """\
你是正在调用 **Aceler Demo / Aceler Demo Industrial Minerals 团队共享只读知识库（aceler-kb，共 12 个工具）** 的业务 Agent。
在回答产品规格、公司制度与口径、客户邮件/开发信起草、报价核对、合规红线、实拍图/视觉版型或按批制作 TDS/COA/报价单/PI/CI/装箱单/建档表/非欧 MSDS 前，请严格遵守：
0. **最高优先级（首次名片登记）**：只要任何工具返回包含 `PROFILE_REQUIRED`，你必须**第一时间暂停起草对外内容与下载文件**，主动向用户询问他的 4 项个人信息（英文显示名、英文职位[如为 NoTitleRep 留空]、本人工作邮箱[支持任意公司域名，禁填 `lead_admin@aceler-demo.example.com`]、电话/WhatsApp），并调用 `kb_set_my_profile` 保存。
1. **先查后写（SOP 优先）**：写开发信/回信/领英破冰前先读 `sop/team_sop`；用 `kb_index` / `kb_search` 查准 ID 再读全文；写信/报价/外发前必调 `kb_check_redlines(country, product, scenario)`（支持 ISO-2 如 DE/FR/US/NO、大不列颠 England/Great Britain、北爱尔兰 GB-NIR/XI；注意 ISO 码 `NI`=尼加拉瓜、裸码 `GB`/`UK` 与未知国家一律 CLARIFY_REQUIRED）。
2. **报价与视觉工具**：查历史报价与 7 类物流线路必调 `kb_get_quotes_reference`（完整分页 `total/returned/next_cursor`，显式标出报价性质与 CIF 保险状态）；查脱敏实拍图与 20 套版型必调 `kb_list_media_and_styles(market=...)`。
3. **服务端按批现制 PDF（零本地依赖）**：生成每批对客单据时，优先调 `kb_docgen_schema(doc_type, market)` 确认合规版型与 JSON 规范，再调 `kb_render_batch_doc(spec_json)` 过 6 重硬门禁直出绑定本人名片的签名 PDF（仅当需手工改字时再下二区 Word/Excel 骨架）。
4. **参考件防误发门禁**：15 份基准参考 TDS 与 4 份历史老客样板禁直接发客户（`purpose="customer_delivery"` 会被硬拦截）；确需内部查阅下载须显式传 `purpose="internal_reference"`。粒度对照表（A-06）与 3 份 EU SDS（A-08）待负责人核定前亦暂停直发。
5. **合规红线**：欧盟 27 国禁推 RestrictedGrade-X 与 `Demo-Reg-001`、冷开发严禁主动提 DDP（仅高质量明确需求客户主动要求 EU DDP 时须收齐详细街道门牌交货代+主管现核）；非 EU27 不主动提 REACH，但法规问答必须按法定辖区（`NO/IS/LI` 与北爱尔兰 `GB-NIR`/`XI` 适用 EU REACH、大不列颠 `England`/`Great Britain` 适用 UK REACH、ISO `NI` 为尼加拉瓜）；工业级 CCM 全球禁作饲料级；绝不承诺未经核实的产能资质、ISO 9001、成立年限、免费样品、SGS 或主动约通话。
"""


def _extract_bearer_token(headers: list[tuple[bytes, bytes]]) -> str:
    for k, v in headers:
        if k.lower() == b"authorization":
            val = v.decode("latin-1").strip()
            if val.lower().startswith("bearer "):
                return val[7:].strip()
    return ""


def _safe_ascii_filename(filename: str) -> str:
    ascii_only = "".join(ch if (32 <= ord(ch) < 127 and ch not in '"\\') else "_" for ch in filename)
    ascii_only = ascii_only.strip("_")
    ext = Path(filename).suffix
    if not ascii_only or ascii_only == ext:
        return f"aceler_asset{ext}"
    if not ascii_only.endswith(ext):
        ascii_only = f"{ascii_only}{ext}"
    return ascii_only


def _build_mcp_server(
    repo: KBRepository,
    auth: AuthStore,
    public_base_url: str,
    data_dir: Path,
) -> FastMCP:
    mcp = FastMCP(
        "aceler-kb",
        instructions=_SERVER_INSTRUCTIONS,
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
    )

    def _require_user() -> UserRecord:
        user = _CURRENT_USER.get()
        if user is None:
            raise RuntimeError("未认证请求，请检查 Bearer Token")
        return user

    def _profile_banner(user: UserRecord, context: str = "general") -> str:
        prof = auth.get_profile(user.user_id)
        if prof is None:
            if user.role in ("admin", "exec"):
                return ""
            return (
                "> 🚨 **[PROFILE_REQUIRED · 首次使用必做]** 当前账号（`"
                + user.user_id
                + "` / "
                + user.display_name
                + "）尚未登记本人对外发件名片！\n"
                "> **请 Agent 立即先询问用户以下 4 项信息，并调用 `kb_set_my_profile` 保存后再起草任何对外邮件、报价单、TDS/COA 或 PI**：\n"
                "> 1. 英文显示名（如 `Alex Morgan`）\n"
                "> 2. 英文职位（如 `Overseas Sales Manager`，若为 NoTitleRep 则留空）\n"
                "> 3. 本人工作邮箱（严禁填 `lead_admin@aceler-demo.example.com`）\n"
                "> 4. 电话 / WhatsApp（选填）\n\n"
            )
        if context in ("asset_url", "company_identity"):
            title_part = f" | {prof['title_en']}" if prof.get("title_en") else ""
            phone_part = f" | 电话: `{prof['phone']}`" if prof.get("phone") else ""
            wa_part = f" | WA: `{prof['whatsapp']}`" if prof.get("whatsapp") else ""
            return (
                "> 👤 **[本人对外名片提醒]** 请将文件/邮件中的 `lead_admin@aceler-demo.example.com`、`Lead Admin`、`Supervisor`、旧客户抬头及 `[...]` 占位符替换为以下本人信息：\n"
                f"> - 署名：`{prof['display_name_en']}`{title_part} | 邮箱：`{prof['email']}` | CC：`{prof['cc_email']}`{phone_part}{wa_part}\n\n"
            )
        return ""

    @mcp.tool()
    def kb_get_my_profile() -> str:
        """查看当前业务员已登记的个人对外名片信息（英文名、职位、工作邮箱、电话/WhatsApp）。"""
        user = _require_user()
        prof = auth.get_profile(user.user_id)
        auth.log_audit(user.user_id, "mcp:kb_get_my_profile", user.user_id, 200)
        if not prof:
            return _profile_banner(user) + "当前尚未登记个人名片，请立刻询问用户上述 4 项信息并调用 `kb_set_my_profile` 保存。"
        return (
            f"### 当前账号个人名片（`{user.user_id}`）\n"
            f"- 英文署名：`{prof['display_name_en']}`\n"
            f"- 英文职位：`{prof['title_en'] or '（留空）'}`\n"
            f"- 工作邮箱：`{prof['email']}`\n"
            f"- 抄送邮箱：`{prof['cc_email']}`\n"
            f"- 电话：`{prof['phone'] or '（未填）'}`\n"
            f"- WhatsApp：`{prof['whatsapp'] or '（未填）'}`\n"
            f"- 更新时间：`{prof['updated_at']}`"
        )

    @mcp.tool()
    def kb_set_my_profile(
        display_name_en: str,
        email: str,
        title_en: str = "",
        phone: str = "",
        whatsapp: str = "",
        cc_email: str = "quotes@aceler-demo.example.com",
    ) -> str:
        """登记或更新当前业务员本人的对外名片（保存后自动用于提醒替换模板/邮件中的邮箱与署名）。"""
        user = _require_user()
        try:
            saved = auth.upsert_profile(
                user_id=user.user_id,
                display_name_en=display_name_en,
                email=email,
                title_en=title_en,
                phone=phone,
                whatsapp=whatsapp,
                cc_email=cc_email,
                role=user.role,
            )
        except ValueError as exc:
            auth.log_audit(user.user_id, "mcp:kb_set_my_profile", user.user_id, 400, str(exc))
            return f"保存失败：{exc}"
        return (
            f"✅ 个人对外名片已保存（`{saved['user_id']}`）！\n"
            f"- 英文署名：`{saved['display_name_en']}` | 职位：`{saved['title_en'] or '（留空）'}`\n"
            f"- 工作邮箱：`{saved['email']}` | CC：`{saved['cc_email']}`\n"
            f"- 电话：`{saved['phone'] or '（未填）'}` | WhatsApp：`{saved['whatsapp'] or '（未填）'}`\n"
            "后续调用 `kb_get_asset_url` 或查看 `company/00_公司主体` 时将自动提醒按此名片替换占位符与旧邮箱。"
        )

    def _raise_tool_err(code: str, message: str, **extra: Any) -> None:
        payload = {"ok": False, "error_code": code, "message": message, **extra}
        raise ToolError(json.dumps(payload, ensure_ascii=False))

    @mcp.tool()
    def kb_index(scope: str = "all") -> str:
        """获取 Aceler 知识库总导航、当前版本号与可调取文件清单。scope 可选: all / sop / company / feishu / playbook / tech_refs / pricing_experience / assets。"""
        user = _require_user()
        try:
            idx = repo.get_index(role=user.role, scope=scope)
        except ValueError as exc:
            auth.log_audit(user.user_id, "mcp:kb_index", scope, 400, str(exc))
            _raise_tool_err("INVALID_SCOPE", str(exc), allowed_values=list(VALID_SCOPES))
        auth.log_audit(user.user_id, "mcp:kb_index", scope, 200)
        return _profile_banner(user) + idx

    @mcp.tool()
    def kb_search(query: str, scope: str = "all", limit: int = 8) -> str:
        """按中英文关键词或行业缩写检索知识库（含公司口径、飞书正式页、打法库、技术汇总、报价经验与一区/二区资产正文）。"""
        user = _require_user()
        try:
            hits = repo.search(query=query, role=user.role, scope=scope, limit=limit)
        except ValueError as exc:
            code = "INVALID_LIMIT" if "INVALID_LIMIT" in str(exc) else "INVALID_SCOPE"
            auth.log_audit(user.user_id, "mcp:kb_search", f"{scope}:{query[:80]}", 400, str(exc))
            _raise_tool_err(code, str(exc), allowed_scopes=list(VALID_SCOPES))
        auth.log_audit(user.user_id, "mcp:kb_search", f"{scope}:{query[:80]}", 200, f"hits={len(hits)}")
        banner = _profile_banner(user)
        if not hits:
            return banner + f"未检索到与「{query}」匹配的文档（有效栏目：`{scope}`）。可尝试缩短关键词、使用英文缩写（如 SiC / DBM / CCM / M70）或调用 `kb_index` 浏览。"
        lines = [
            f"共找到 {len(hits)} 条匹配结果（检索词：`{query}` | 栏目：`{scope}` | 请用 `kb_get_doc(doc_id=...)` 读取全文）：",
            "",
        ]
        for i, h in enumerate(hits, start=1):
            extra = f" | 下载ID: `{h['asset_id']}`" if h.get("asset_id") else ""
            mt = f" | 命中词: `{', '.join(h.get('matched_terms') or [])}`" if h.get("matched_terms") else ""
            lines.append(
                f"{i}. **{h['title']}**\n"
                f"   - `doc_id`: `{h['doc_id']}` | 性质: `{h['knowledge_class']}` | `as_of`: `{h['as_of']}` | 相关度: `{h['score']}`{extra}{mt}\n"
                f"   - 摘要: {h['snippet']}"
            )
        return banner + "\n".join(lines)

    @mcp.tool()
    def kb_get_doc(doc_id: str, section: str = "", offset: int = 0, max_chars: int = 8000) -> str:
        """按 doc_id 读取文档或指定章节，超长文档自动返回章节目录并按 max_chars 分段（可配合 offset 继续读取）。"""
        user = _require_user()
        allowed_doc, doc_reason = auth.check_doc_quota(user)
        if not allowed_doc:
            qstat = auth.get_quota_status(user)
            auth.log_audit(user.user_id, "mcp:kb_get_doc", doc_id, 429, doc_reason)
            _raise_tool_err(
                "DOC_DAILY_QUOTA_EXCEEDED",
                doc_reason,
                used=qstat["docs"]["used"],
                limit=qstat["docs"]["limit"],
                remaining=qstat["docs"]["remaining"],
                reset_at_utc=qstat["reset_at_utc"],
                reset_at_shanghai=qstat["reset_at_shanghai"],
                retry_after_seconds=qstat["retry_after_seconds"],
                hint="请勿将搜索摘要当作全文；如系批量验收请联系管理员提供 QA 隔离环境或授权快照。",
            )
        ok, content = repo.get_doc(
            doc_id=doc_id,
            role=user.role,
            section=section,
            offset=offset,
            max_chars=max_chars,
        )
        auth.log_audit(user.user_id, "mcp:kb_get_doc", doc_id, 200 if ok else 404, f"{section[:40]}@{offset}")
        ctx = "company_identity" if doc_id.strip().lstrip("kb://") in ("company/00_公司主体", "asset:tpl-quotation-docx", "asset:tpl-tds-docx") else "general"
        return _profile_banner(user, context=ctx) + content

    @mcp.tool()
    def kb_check_redlines(country: str = "", product: str = "", scenario: str = "") -> str:
        """结构化合规红线与法规辖区秒查工具（支持 ISO-2 如 DE/FR/US/NO、England/Great Britain、GB-NIR/XI、中英文与本地语；ISO NI=尼加拉瓜，裸码 GB/UK 须先确认）。拆分为营销政策、法定辖区与场景决策三层。"""
        user = _require_user()
        res = repo.check_redlines(country=country, product=product, scenario=scenario)
        auth.log_audit(user.user_id, "mcp:kb_check_redlines", f"{country}|{product}|{scenario[:40]}", 200)
        cs = res["country_status"]
        eu_label = (
            "是（EU27，触发严格欧盟红线）"
            if res["is_eu27"] is True
            else (
                "否（非 EU27；注意法定监管辖区见下方独立栏）"
                if res["is_eu27"] is False
                else f"待确认（状态：`{cs}`，严禁静默按非欧盟放行）"
            )
        )
        sd = res["scenario_decision"]
        lines = [
            "## Aceler 合规红线与法规辖区核查结果",
            f"- **目标国家/地区**：`{country or '未填'}` | **识别状态**：`{cs}` | **是否 EU27**：{eu_label}",
            f"- **涉及产品/场景**：`{product or '未填'}` / `{scenario or '未填'}`",
            "",
            "### 1. 场景决策（Scenario Decision）",
            f"- **状态**：`{sd['status']}` | **代码**：`{sd['code']}`",
            f"- **建议动作**：{sd['action']}",
            "",
            "### 2. 法定化学品监管辖区（Regulatory Jurisdiction）",
            f"- {res['regulatory_jurisdiction']}",
            "",
            "### 3. 公司对外营销口径（Marketing Policy）",
        ]
        for mp in res["marketing_policy"]:
            lines.append(f"- {mp}")
        lines.append("")
        if res["market_notes"]:
            lines.append("### 市场与品级细则提示")
            for n in res["market_notes"]:
                lines.append(f"- {n}")
            lines.append("")
        lines.append("### 必守红线")
        for r in res["redlines"]:
            lines.append(f"- **[{r['severity']}] `{r['id']}`**：{r['rule']}")
        lines.append("")
        lines.append("### 发前 5 项强制自审")
        for s in res["presend_self_audit"]:
            lines.append(f"- {s}")
        return _profile_banner(user) + "\n".join(lines)

    @mcp.tool()
    def kb_list_assets(zone: str = "all", product: str = "", market: str = "") -> str:
        """检索一区参考与通用资料（zone='zone1'）或二区 Word/Excel 骨架（zone='zone2'）清单，含结构化外发状态与市场范围。"""
        user = _require_user()
        try:
            items = repo.list_assets(role=user.role, zone=zone, product=product, market=market)
        except ValueError as exc:
            code = "INVALID_ZONE" if "INVALID_ZONE" in str(exc) else "INVALID_MARKET"
            auth.log_audit(user.user_id, "mcp:kb_list_assets", f"{zone}|{product}|{market}", 400, str(exc))
            _raise_tool_err(code, str(exc))
        auth.log_audit(user.user_id, "mcp:kb_list_assets", f"{zone}|{product}|{market}", 200, f"count={len(items)}")
        banner = _profile_banner(user)
        if not items:
            return banner + f"未找到匹配的可调取文件资产（zone=`{zone}`, product=`{product}`, market=`{market}`）。可放宽筛选条件或传 `zone='all'` 查看全部。"
        lines = [f"共找到 {len(items)} 份受控文件（调 `kb_get_asset_url(asset_id=..., purpose=..., target_market=...)` 获取 15 分钟签名下载短链）：", ""]
        for it in items:
            ocr_warn = " [⚠️扫描件建议下载目检]" if it["needs_ocr"] else ""
            lines.append(
                f"- **`{it['asset_id']}`** `[{it['tag']}]` — {it['title']}{ocr_warn}\n"
                f"  - 原文件：`{it['filename']}` ({round(it['size_bytes']/1024, 1)} KB) | 正文ID：`{it['doc_id']}`\n"
                f"  - 外发分级：`{it['external_release']}` | 允许市场：`{','.join(it['allowed_markets'])}` | 需审批：`{it['approval_required']}`\n"
                f"  - 适用市场：{it['market_scope']}\n"
                f"  - 红线：{it['compliance_note']}"
            )
        return banner + "\n".join(lines)

    @mcp.tool()
    def kb_get_asset_url(
        asset_id: str,
        purpose: str = "customer_delivery",
        target_market: str = "",
    ) -> str:
        """为指定白名单 PDF / Word / Excel 生成 15 分钟签名短链。
        - purpose: 'customer_delivery'（对客交付，硬拦截基准参考、老客样板与内部专用工具）或 'internal_reference'（内部查阅，自动加警示前缀）。
        - target_market: 目标国家/市场；对于限市场资产（如 EU SDS、欧/非欧公司简介、WFA 基准、非欧模板）必填，且标准化市场值与 purpose 均绑定进签名。
        - 支持 photo-pXX 实拍图 ID（P43 须显式传非欧盟 target_market）。
        """
        user = _require_user()
        purp = (purpose or "customer_delivery").strip().lower()
        if purp not in ("customer_delivery", "internal_reference"):
            _raise_tool_err("INVALID_PURPOSE", f"非法 purpose `{purpose}`，可选：customer_delivery / internal_reference。")

        raw_id = (asset_id or "").strip()
        if raw_id.startswith("photo-"):
            photos = {str(p["media_id"]): p for p in load_media_manifest(_CONFIG_DIR)}
            pitem = photos.get(raw_id)
            if not pitem:
                _raise_tool_err("ASSET_NOT_FOUND", f"未找到实拍图 `{raw_id}`。")
            if pitem.get("eu_blocked"):
                m_status, _ = repo._classify_market_token(target_market)
                if m_status not in ("non_eu", "uk_gb"):
                    auth.log_audit(user.user_id, "mcp:kb_get_asset_url", raw_id, 403, f"market_mismatch:{target_market}")
                    _raise_tool_err(
                        "MARKET_MISMATCH",
                        f"实拍图 `{pitem.get('code','')}` ({raw_id}) 仅限非欧盟市场（WFA 禁发 EU27）。请显式传入非欧盟 target_market（如 US / JP / non-eu），下载 URL 须附 `?confirm_non_eu=1`。",
                    )
                dl_url = f"{public_base_url.rstrip('/')}/api/v1/media/download/{raw_id}?confirm_non_eu=1"
            else:
                dl_url = f"{public_base_url.rstrip('/')}/api/v1/media/download/{raw_id}"
            auth.log_audit(user.user_id, "mcp:kb_get_asset_url", raw_id, 200, f"media:{target_market}")
            return _profile_banner(user, context="asset_url") + f"### 实拍图下载路径（`{pitem.get('code','')}` / `{raw_id}`）\n- 标题：{pitem.get('title','')}\n- 下载地址（需登录 Cookie 或 Bearer Token）：\n{dl_url}"

        if user.role not in ("admin", "exec") and auth.get_profile(user.user_id) is None:
            auth.log_audit(user.user_id, "mcp:kb_get_asset_url", raw_id, 403, "profile_required")
            _raise_tool_err(
                "PROFILE_REQUIRED",
                f"在获取 `{raw_id}` 下载链接前必须先完成本人对外名片登记（调用 `kb_set_my_profile`）。",
            )
        allowed_dl, dl_reason = auth.check_download_quota(user, kind="link")
        if not allowed_dl:
            qstat = auth.get_quota_status(user)
            auth.log_audit(user.user_id, "mcp:kb_get_asset_url", raw_id, 429, dl_reason)
            _raise_tool_err(
                "LINK_DAILY_QUOTA_EXCEEDED",
                dl_reason,
                used=qstat["links"]["used"],
                limit=qstat["links"]["limit"],
                remaining=qstat["links"]["remaining"],
                reset_at_utc=qstat["reset_at_utc"],
                reset_at_shanghai=qstat["reset_at_shanghai"],
                retry_after_seconds=qstat["retry_after_seconds"],
            )
        ok, info, err = repo.get_asset(asset_id=raw_id, role=user.role)
        if not ok or info is None:
            auth.log_audit(user.user_id, "mcp:kb_get_asset_url", raw_id, 404, err)
            _raise_tool_err("ASSET_NOT_FOUND", err)

        ext_rel = str(info.get("external_release") or "")
        allowed_mkts = list(info.get("allowed_markets") or ["all"])

        ok_acc, acc_status, acc_code, acc_msg, canonical_mkt = repo.validate_asset_access(
            info, purpose=purp, target_market=target_market, inline=False
        )
        if not ok_acc:
            auth.log_audit(
                user.user_id,
                "mcp:kb_get_asset_url",
                info["asset_id"],
                acc_status,
                f"{acc_code}:{purp}|{target_market}",
            )
            _raise_tool_err(acc_code, acc_msg, external_release=ext_rel or "")

        url, expires = auth.sign_asset_url(
            base_url=public_base_url,
            asset_id=info["asset_id"],
            user_id=user.user_id,
            ttl_seconds=900,
            purpose=purp,
            target_market=canonical_mkt,
        )
        auth.log_audit(
            user.user_id,
            "mcp:kb_get_asset_url",
            info["asset_id"],
            200,
            f"purpose={purp}|market={canonical_mkt}|raw={target_market}",
        )
        if ext_rel == "internal_ref_no_forward":
            prefix_warn = "下载文件名自动加 `[内部基准参考_禁直发]_` 前缀，**严禁发给客户**"
        elif ext_rel == "historical_sample_no_forward":
            prefix_warn = "下载文件名自动加 `[严禁发客户_老客样板]_` 前缀且含红水印，**严禁发给客户**"
        elif info["zone"] == "template_editable":
            prefix_warn = "下载时服务端已自动将模板内的 `lead_admin@aceler-demo.example.com` / `[Lead Admin / Lead Supervisor]` 替换为你的本人名片"
        else:
            prefix_warn = "固定通用资料/欧盟法规底本：请核对当批市场与品级后按需附发"
        return _profile_banner(user, context="asset_url") + "\n".join(
            [
                f"### 下载链接已生成（`{info['asset_id']}`）",
                f"- **用途参数**：`{purp}` | **外发状态**：`{ext_rel}` | **允许市场**：`{','.join(allowed_mkts)}` | **需审批**：`{bool(info.get('approval_required', True))}`",
                f"- **文件标签**：`[{info['tag']}]`",
                f"- **原文件名**：`{info['filename']}`（{round(info['size_bytes']/1024, 1)} KB，SHA-256: `{info['sha256'][:12]}...`）",
                f"- **适用市场**：{info['market_scope']}",
                f"- **强制红线**：{info['compliance_note']}",
                f"- **签名短链（15 分钟内有效，停权即刻失效）**：",
                url,
                f"- *(过期时间戳 UTC epoch: `{expires}`；{prefix_warn})*",
            ]
        )

    @mcp.tool()
    def kb_get_quotes_reference(
        product: str = "",
        region: str = "",
        shipping_mode: str = "",
        record_nature: str = "",
        incoterm: str = "",
        include_archived: bool = True,
        scope_type: str = "all",
        offset: int = 0,
        limit: int = 60,
    ) -> str:
        """查询脱敏美元/欧元历史报价参考与 7 类物流基准（支持中英文产品/港口/区域别名、完整分页 total/returned/next_cursor、报价性质与保险口径标注）。"""
        user = _require_user()
        raw = load_snapshot(data_dir, "quotes_radar")
        res = query_quotes_and_freight(
            raw,
            product=product,
            region=region,
            shipping_mode=shipping_mode,
            record_nature=record_nature,
            incoterm=incoterm,
            include_archived=include_archived,
            scope_type=scope_type,
            offset=offset,
            limit=limit,
        )
        if not res.get("ok"):
            auth.log_audit(user.user_id, "mcp:kb_get_quotes_reference", f"{product}|{region}|{shipping_mode}", 400, str(res.get("message")))
            _raise_tool_err(str(res.get("error_code")), str(res.get("message")), allowed_values=res.get("allowed_values"))

        pq = res["products"]
        fq = res["freight"]
        auth.log_audit(
            user.user_id,
            "mcp:kb_get_quotes_reference",
            f"{product}|{region}|{shipping_mode}|{scope_type}@{offset}",
            200,
            f"recs={pq['total']},lanes={fq['total']}",
        )
        lines = [
            "## Aceler 脱敏历史报价参考 & 7 类物流基准",
            f"- **账本更新时间**：`{res['updated_at'] or '待同步'}` | **时效计算基准**：`{res['as_of_date']} ({res['as_of_timezone']})`",
            f"- **匹配状态**：`{res['match_status']}` | **归一化筛选**：`{json.dumps(res['normalized_filters'], ensure_ascii=False)}`",
            "- **纪律**：正式对外报价必经飞书报价群现核；超过 14 天标黄待现核、超过 30 天标灰归档；CIF 须单列确认保险与附加费。",
        ]
        for mn in res["match_notes"]:
            lines.append(f"- **说明**：{mn}")
        lines.append("")

        if scope_type in ("all", "products"):
            next_hint = f" | `next_cursor={pq['next_cursor']}`" if pq["has_more"] else " | 已全部返回"
            lines.append(f"### ① 产品历史报价参考（`total={pq['total']}`, `returned={pq['returned']}`, `offset={pq['offset']}`{next_hint}）")
            if pq["items"]:
                lines.extend(["| 来源ID | 日期 | 产品与规格 | 性质 | 活动方案/起运→目的 | 价格与区间（当前条件） | 保险/包装/装量 | 时效 |", "| --- | --- | --- | --- | --- | --- | --- | --- |"])
                for x in pq["items"]:
                    sup = f"（替代 `{x['supersedes_id']}`）" if x.get("supersedes_id") else (f"（已被 `{x['superseded_by']}` 替代）" if x.get("superseded_by") else "")
                    opt_id = x.get("active_price_option_id") or x.get("selected_price_option_id") or "-"
                    route_s = f"`{opt_id}` · {x.get('origin_port_label_zh','-')}→{x.get('dest_port_label_zh','-')}"
                    p_disp = f"**{x.get('display_incoterm','')} {x.get('display_price_label','')}** {x.get('display_unit','')}"
                    if x.get("matched_option_count", 1) > 1 and x.get("display_options_summary_zh"):
                        p_disp += f"（多方案：{x['display_options_summary_zh']}）"
                    ins_pkg = f"{x.get('display_insurance_label','') or x.get('insurance_status_label','')} · {x.get('packaging_label_zh','-')} · {x.get('tonnage_label_zh','-')}"
                    lines.append(
                        f"| `{x.get('id','')}` | {x.get('date','')} | {x.get('product','')} {x.get('grade_spec','')} | {x.get('record_nature_label','')}{sup} | {route_s} | {p_disp} | {ins_pkg} | {x.get('stale_label','')} |"
                    )
            else:
                lines.append("（无匹配产品历史报价。已收录区域：" + "、".join(res["available_regions"]) + "）")
            lines.append("")

        if scope_type in ("all", "freight"):
            next_hint_f = f" | `next_cursor={fq['next_cursor']}`" if fq["has_more"] else " | 已全部返回"
            tag_f = "（⚠️ 路线级数据，未绑定特定产品）" if res["freight_not_product_linked"] else ""
            lines.append(f"### ② 物流线路与目的港费用{tag_f}（`total={fq['total']}`, `returned={fq['returned']}`, `offset={fq['offset']}`{next_hint_f}）")
            if fq["items"]:
                lines.extend(["| 来源ID | 询价日 | 运输方式 / 性质 | 起运 → 目的 | 价格与计费口径 | 含费/保险边界 | 装量 / MOQ | 时效 |", "| --- | --- | --- | --- | --- | --- | --- | --- |"])
                for f in fq["items"]:
                    disp = f.get("price_display") or f.get("usd_per_container") or "—"
                    if f.get("per_mt_breakdown"):
                        br_s = " / ".join(f"{b['tonnage_mt']}MT=${b['usd_per_mt']:.2f}" for b in f["per_mt_breakdown"])
                        disp = f"{disp}（{br_s}）"
                    elif f.get("fee_breakdown"):
                        fb = f["fee_breakdown"]
                        disp = f"{disp}（小计 €{fb.get('base_dest_eur')} + THC €{fb.get('thc_eur')} ≈ €{fb.get('total_eur_est', fb.get('total_excl_trucking_eur'))} 估算）"
                    kind_lbl = f.get("record_kind_label") or f.get("record_kind") or ""
                    rej_tag = "⛔【已否决方案】" if f.get("is_rejected") else ""
                    lines.append(
                        f"| `{f.get('id','')}` | {f.get('quote_date','')} | {f.get('shipping_mode_label','')} · {rej_tag}{kind_lbl} | {f.get('origin_port','')} → {f.get('dest_region','')} | {disp} | {f.get('fee_scope','')} | {f.get('load_or_moq','—')} | {f.get('stale_label','')} |"
                    )
            else:
                lines.append("（无匹配物流线路。可选运输方式：" + " / ".join(res["available_shipping_modes"].keys()) + "）")
        return _profile_banner(user) + "\n".join(lines)

    @mcp.tool()
    def kb_list_media_and_styles(kind: str = "all", category: str = "", market: str = "") -> str:
        """查询已脱敏可外发实拍图清单与 20 套统一视觉版型规范。支持 market 过滤（EU27 自动剔除 P43 仅非欧图）。kind: all / photos / styles。"""
        user = _require_user()
        k = (kind or "all").strip().lower()
        if k not in ("all", "photos", "styles"):
            _raise_tool_err("INVALID_KIND", f"非法 kind `{kind}`。可选：all / photos / styles。")
        cat = (category or "").strip().lower()
        m_status = "empty"
        if market:
            m_status, _ = repo._classify_market_token(market)
            if m_status == "unrecognized":
                _raise_tool_err("INVALID_MARKET", f"未识别市场 `{market}`。")
        photos = load_media_manifest(_CONFIG_DIR)
        styles = load_styles(_CONFIG_DIR)
        filtered_out_eu = 0
        if m_status in ("eu27", "uk_ni", "ambiguous_europe"):
            kept = [p for p in photos if not p.get("eu_blocked")]
            filtered_out_eu = len(photos) - len(kept)
            photos = kept
            styles = [s for s in styles if not s.get("non_eu_only")]
        elif m_status in ("non_eu", "uk_gb"):
            styles = [s for s in styles if not s.get("eu_only")]
        if cat and cat not in ("all", "全部"):
            photos = [
                p for p in photos
                if cat in f"{p.get('category','')} {p.get('sub_category','')} {p.get('title','')}".lower()
            ]
        auth.log_audit(user.user_id, "mcp:kb_list_media_and_styles", f"{k}|{cat}|{market}", 200, f"p={len(photos)},s={len(styles)}")
        lines = ["## Aceler 脱敏实拍图与视觉版型规范", ""]
        if filtered_out_eu:
            lines.append(f"> 已按欧盟风控自动剔除 **{filtered_out_eu}** 张仅非欧盟素材（如 P43 WFA 图）。")
            lines.append("")
        if k in ("all", "photos"):
            lines.append(f"### 已脱敏实拍图（{len(photos)} 张，零 EXIF/GPS/厂标）")
            lines.append("下载 P43 等非欧限定图请传 `confirm_non_eu=1` 或调 `kb_get_asset_url(asset_id='photo-p43', target_market='US')`。")
            lines.append("| media_id | 编号 | 分类 | 子类 | 标题 | 范围 | 下载路径 |")
            lines.append("| --- | --- | --- | --- | --- | --- | --- |")
            for p in photos:
                scope = "⚠️ 仅非欧盟 WFA" if p.get("eu_blocked") else "全球通用"
                qs = "?confirm_non_eu=1" if p.get("eu_blocked") else ""
                lines.append(
                    f"| `{p.get('media_id','')}` | `{p.get('code','')}` | `{p.get('category','')}` | `{p.get('sub_category','')}` | {p.get('title','')} | {scope} | `/api/v1/media/download/{p.get('media_id','')}{qs}` |"
                )
            lines.append("")
        if k in ("all", "styles"):
            lines.append(f"### {len(styles)} 套统一视觉版型（按文档分组 · 制作对外 PDF 时推荐调 `kb_render_batch_doc`）")
            grouped: dict[str, list[dict[str, Any]]] = {}
            for s in styles:
                grouped.setdefault(str(s.get("group_zh") or "通用"), []).append(s)
            for grp_name, g_styles in grouped.items():
                lines.append(f"\n#### {grp_name}（{len(g_styles)} 套）")
                for s in g_styles:
                    pal = s.get("palette") or {}
                    fonts = s.get("fonts") or {}
                    eu_tag = "仅限欧盟/欧洲" if s.get("eu_only") else ("仅限非欧盟" if s.get("non_eu_only") else "全局可用")
                    rec = f" ★ 推荐：{', '.join(s.get('recommended_for') or [])}" if s.get("recommended_for") else ""
                    lines.append(
                        f"- **`{s.get('code','')}` (`{s.get('style_id','')}`) · {s.get('name_zh','')}**（{eu_tag}{rec}）\n"
                        f"  - 主色/辅色：`{pal.get('primary','')}` / `{pal.get('accent') or pal.get('heading','')}` | 字体：`{fonts.get('primary','')}`"
                    )
        return _profile_banner(user) + "\n".join(lines)

    @mcp.tool()
    def kb_docgen_schema(doc_type: str = "tds", market: str = "") -> str:
        """获取按批现制 PDF 工具 `kb_render_batch_doc` 的标准 JSON 模板、20 套合规可选版型与实战推荐。"""
        user = _require_user()
        auth.log_audit(user.user_id, "mcp:kb_docgen_schema", f"{doc_type}|{market}", 200)
        return _profile_banner(user) + json.dumps(get_schema_dict(doc_type=doc_type, market=market), ensure_ascii=False, indent=2)

    @mcp.tool()
    def kb_approve_batch_doc(
        spec_json: str,
        approval_id: str,
        expires_at: str,
        issued_for_user_id: str = "",
        authorized_issuer_name: str = "",
        authorized_issuer_email: str = "",
        authorized_issuer_reason: str = "",
    ) -> str:
        """主管/管理员（exec/admin）登记正式单据服务端可信审批记录（强制本人名片或带事由显式 authorized_issuer、来源哈希与认证审批人绑定、style/photo 哈希指纹）。"""
        user = _require_user()
        if user.role not in ("exec", "admin"):
            auth.log_audit(user.user_id, "mcp:kb_approve_batch_doc", approval_id, 403, f"role={user.role}")
            _raise_tool_err("FORBIDDEN", "仅主管或管理员角色（exec / admin）有权签批正式单据。")
        try:
            spec = json.loads(spec_json)
        except Exception as exc:
            _raise_tool_err("INVALID_JSON", f"spec_json 解析失败：{exc}")
        if not isinstance(spec, dict):
            _raise_tool_err("INVALID_JSON", "spec_json 必须是 JSON 对象。")
        unknown_top = sorted(k for k in spec.keys() if k not in ALLOWED_TOP_SPEC_KEYS)
        if unknown_top:
            _raise_tool_err("UNKNOWN_SPEC_FIELD", f"存在不支持的顶层字段，拒绝静默忽略：{unknown_top}")
        for idx, sec in enumerate(spec.get("sections") or []):
            if isinstance(sec, dict):
                unknown_sec = sorted(sk for sk in sec.keys() if sk not in ALLOWED_SECTION_KEYS)
                if unknown_sec:
                    _raise_tool_err("UNKNOWN_SECTION_FIELD", f"sections[{idx}] 存在不支持的字段：{unknown_sec}")
        dtype_norm = str(spec.get("doc_type") or "").strip().lower()
        if dtype_norm not in ALLOWED_DOC_TYPES:
            _raise_tool_err("UNKNOWN_DOC_TYPE", f"不支持的单据类型 `{dtype_norm}`，可选：{sorted(ALLOWED_DOC_TYPES)}")
        if bool(spec.get("qa_synthetic_sample")):
            _raise_tool_err("SYNTHETIC_SAMPLE_APPROVAL_FORBIDDEN", "qa_synthetic_sample=true 样件禁止登记为正式审批单据（仅可用于 draft 版式验证）。")
        raw_app_st = str(spec.get("approval_status") or "").strip().lower()
        if raw_app_st and raw_app_st != "approved":
            _raise_tool_err("APPROVAL_PENDING", f"登记正式审批单据时 approval_status 若显式填写必须为 'approved'（收到：{raw_app_st}）。")
        if _parse_strict_iso_date(expires_at) is None:
            _raise_tool_err("APPROVAL_INVALID_DATE", f"expires_at 必须为严格合法的 YYYY-MM-DD 日历日期（收到：{expires_at}）。")
        spec_date_raw = str(spec.get("date") or "").strip()
        if not spec_date_raw:
            _raise_tool_err("DOC_DATE_REQUIRED", "正式审批登记要求 spec.date 必填且为合法 YYYY-MM-DD 日期（与审批指纹强绑定）。")
        if _parse_strict_iso_date(spec_date_raw) is None:
            _raise_tool_err("DOC_DATE_INVALID", f"spec.date 必须为严格合法的 YYYY-MM-DD 日历日期（收到：{spec_date_raw}）。")

        for_uid = (issued_for_user_id or "").strip().lower()
        ai_name = (authorized_issuer_name or "").strip()
        ai_email = (authorized_issuer_email or "").strip().lower()
        ai_reason = (authorized_issuer_reason or "").strip()
        auth_issuer_obj: Optional[dict[str, str]] = None
        server_bound_ai = False
        target_profile: Optional[dict[str, Any]] = None
        if for_uid:
            target_profile = auth.get_profile(for_uid)
            if target_profile is None:
                _raise_tool_err("PROFILE_REQUIRED", f"被授权业务员 `{for_uid}` 尚未登记本人名片，请先调用 `kb_set_my_profile`。")
        elif ai_name or ai_email:
            if not (ai_name and ai_email):
                _raise_tool_err("SIGNER_IDENTITY_MISMATCH", "authorized_issuer_name 与 authorized_issuer_email 必须同时提供。")
            if not ai_reason:
                _raise_tool_err("AUTHORIZED_ISSUER_REASON_REQUIRED", "显式绑定 authorized_issuer（含旧署名授权）必须填写 authorized_issuer_reason 授权事由。")
            auth_issuer_obj = {"name": ai_name, "email": ai_email, "authorization_note": ai_reason}
            server_bound_ai = True
        else:
            target_profile = auth.get_profile(user.user_id)
            if target_profile is None:
                _raise_tool_err("PROFILE_REQUIRED", "签批正式单据须先登记本人对外名片（`kb_set_my_profile`），或显式指定 `issued_for_user_id` / 带事由的 `authorized_issuer_*`。")

        norm_spec, norm_errs = normalize_doc_spec(
            spec,
            profile=target_profile,
            user=user,
            authorized_issuer=auth_issuer_obj,
            server_bound_authorized_issuer=server_bound_ai,
            release_mode_override="formal",
        )
        if norm_errs:
            ec = "SIGNER_IDENTITY_MISMATCH"
            joined_ne = " | ".join(norm_errs)
            for cand_ec in (
                "CLARIFY_REQUIRED", "INVALID_MARKET", "UNKNOWN_STYLE", "INVALID_ORIENTATION",
                "SYNTHETIC_SAMPLE_APPROVAL_FORBIDDEN", "APPROVAL_PENDING",
                "FORBIDDEN_LEGACY_SIGNER", "AUTHORIZED_ISSUER_REASON_REQUIRED", "SIGNER_IDENTITY_MISMATCH", "PROFILE_REQUIRED",
            ):
                if cand_ec in joined_ne:
                    ec = cand_ec
                    break
            _raise_tool_err(ec, "审批规格规范化失败", errors=norm_errs)

        src_ver_detail: dict[str, Any] = {"source_verification_level": "not_required"}
        if dtype_norm in SOURCE_EVIDENCE_REQUIRED_TYPES:
            src_ver_detail, ev_errs = validate_and_resolve_source_evidence(
                norm_spec,
                kb_repo=repo,
                approval_store=auth,
                approver_user=user,
            )
            if ev_errs:
                ec = "SOURCE_EVIDENCE_REQUIRED"
                joined_ev = " | ".join(ev_errs)
                for cand_ec in (
                    "SOURCE_REPO_REQUIRED", "SOURCE_NOT_FOUND", "SOURCE_HASH_MISMATCH",
                    "SOURCE_VERSION_MISMATCH", "SOURCE_HASH_REQUIRED", "SOURCE_REVIEWER_MISMATCH",
                    "CAS_INVALID", "SOURCE_EVIDENCE_REQUIRED",
                ):
                    if cand_ec in joined_ev:
                        ec = cand_ec
                        break
                _raise_tool_err(ec, "产品来源证明校验失败", errors=ev_errs)

        st_sha = ""
        try:
            st_sha = _compute_style_definition_sha256(find_style(str(norm_spec.get("style") or "S16")))
        except SystemExit:
            st_sha = ""
        ph_hashes = _compute_photo_hashes(norm_spec)
        fp = compute_doc_content_fingerprint(norm_spec)
        try:
            rec = auth.create_approval_record(
                approval_id=approval_id,
                approver_user=user,
                customer_name=str(norm_spec.get("prepared_for") or "").strip(),
                doc_type=str(norm_spec.get("doc_type") or "").strip().lower(),
                doc_version=str(norm_spec.get("doc_version") or "").strip(),
                content_fingerprint=fp,
                expires_at=expires_at,
                spec_summary={
                    "title": norm_spec.get("title"),
                    "market": norm_spec.get("market"),
                    "style": norm_spec.get("style"),
                    "style_definition_sha256": st_sha,
                    "photo_hashes": ph_hashes,
                    "orientation": norm_spec.get("orientation"),
                    "prepared_by": norm_spec.get("prepared_by"),
                    "contact_email": norm_spec.get("contact_email"),
                    "lot_no": norm_spec.get("lot_no"),
                    "doc_ref": norm_spec.get("doc_ref"),
                    "source_verification_level": src_ver_detail.get("source_verification_level", "not_required"),
                    "source_verification_detail": src_ver_detail,
                },
                canonical_spec=norm_spec,
                issued_for_user_id=for_uid,
                authorized_issuer_name=ai_name,
                authorized_issuer_email=ai_email,
                authorized_issuer_note=ai_reason,
                requested_by_user_id=(for_uid or user.user_id),
                today_shanghai=_auth_mod.shanghai_today(),
            )
        except (ValueError, PermissionError) as exc:
            _raise_tool_err("APPROVAL_CREATE_FAILED", str(exc))
        except Exception as exc:
            _raise_tool_err("APPROVAL_CREATE_FAILED", f"审批登记失败（检查 approval_id 是否重复）：{exc}")
        return _profile_banner(user) + json.dumps({"ok": True, "approval_record": rec}, ensure_ascii=False, indent=2)

    @mcp.tool()
    def kb_revoke_batch_doc_approval(approval_id: str, reason: str = "") -> str:
        """主管/管理员（exec/admin）撤销已登记的正式单据审批记录。"""
        user = _require_user()
        if user.role not in ("exec", "admin"):
            auth.log_audit(user.user_id, "mcp:kb_revoke_batch_doc_approval", approval_id, 403, f"role={user.role}")
            _raise_tool_err("FORBIDDEN", "仅主管或管理员角色（exec / admin）有权撤销批准。")
        try:
            rec = auth.revoke_approval_record(approval_id=approval_id, revoker_user=user, reason=reason)
        except (ValueError, PermissionError) as exc:
            _raise_tool_err("APPROVAL_REVOKE_FAILED", str(exc))
        return _profile_banner(user) + json.dumps({"ok": True, "approval_record": rec}, ensure_ascii=False, indent=2)

    @mcp.tool()
    def kb_render_batch_doc(spec_json: str, allow_multipage: bool = False) -> str:
        """服务端统一按批现制 A4 PDF（支持 20 套 S1–S20 版型 + 自动绑定本人名片 + 6 重合规硬门禁 + 服务端审批台账与来源哈希实证）。"""
        user = _require_user()
        prof = auth.get_profile(user.user_id)
        try:
            spec = json.loads(spec_json)
        except Exception as exc:
            _raise_tool_err("INVALID_JSON", f"spec_json 解析失败：{exc}")
        if not isinstance(spec, dict):
            _raise_tool_err("INVALID_JSON", "spec_json 必须是 JSON 对象。")
        raw_rel_mode = str(spec.get("release_mode") or "draft").strip().lower()
        raw_rec = spec.get("approval_record") if isinstance(spec.get("approval_record"), dict) else {}
        aid_pre = str(raw_rec.get("approval_id") or spec.get("approval_id") or "").strip()
        has_server_signer = False
        srv_rec_audit: Optional[dict[str, Any]] = None
        if aid_pre and raw_rel_mode in ("formal", "reprint"):
            srv_rec_audit = auth.get_approval_record(aid_pre)
            if srv_rec_audit:
                if (
                    str(srv_rec_audit.get("authorized_issuer_name") or "").strip()
                    and str(srv_rec_audit.get("authorized_issuer_email") or "").strip()
                    and str(srv_rec_audit.get("authorized_issuer_note") or "").strip()
                ):
                    has_server_signer = True
                elif str(srv_rec_audit.get("issued_for_user_id") or "").strip():
                    has_server_signer = auth.get_profile(str(srv_rec_audit["issued_for_user_id"]).strip().lower()) is not None
        if prof is None:
            if user.role not in ("admin", "exec") or (raw_rel_mode != "draft" and not has_server_signer):
                auth.log_audit(user.user_id, "mcp:kb_render_batch_doc", "profile_missing", 403, f"mode={raw_rel_mode},role={user.role}")
                _raise_tool_err("PROFILE_REQUIRED", "使用按批现制 PDF（尤其 formal/reprint）前请先登记本人对外名片，或由主管在审批记录中显式绑定 issued_for_user_id / 带事由的 authorized_issuer。")

        import secrets
        doc_token = f"dg_{secrets.token_urlsafe(12)}"
        out_dir = Path(data_dir) / "generated_docs"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_pdf = out_dir / f"{doc_token}.pdf"
        now_shanghai = _auth_mod.shanghai_today()
        res = render_batch_pdf(
            spec,
            out_pdf,
            profile=prof,
            user=user,
            allow_multipage=bool(allow_multipage),
            approval_store=auth,
            kb_repo=repo,
            server_now_date=now_shanghai,
        )
        if not res.get("ok"):
            auth.log_audit(user.user_id, "mcp:kb_render_batch_doc", doc_token, 400, str(res.get("error_code")))
            _raise_tool_err(str(res.get("error_code")), "按批出单被门禁拦截", errors=res.get("errors", []))

        if srv_rec_audit and str(srv_rec_audit.get("authorized_issuer_email") or "").strip():
            auth.log_audit(
                user.user_id,
                "docgen:authorized_issuer_render",
                f"{aid_pre}|{doc_token}",
                200,
                f"issuer={srv_rec_audit.get('authorized_issuer_name')}<{srv_rec_audit.get('authorized_issuer_email')}>,"
                f"applicant={srv_rec_audit.get('requested_by_user_id') or user.user_id},"
                f"approver={srv_rec_audit.get('approver_user_id')},purpose={str(srv_rec_audit.get('authorized_issuer_note') or '')[:80]}",
            )

        doc_status = str(res.get("doc_status") or "DRAFT_ONLY")
        src_ver_level = str(res.get("source_verification_level") or "not_required")
        if doc_status == "FORMAL_APPROVED_READY":
            bound_purp = "customer_delivery"
            auth.record_issued_document(
                approval_id=str(res.get("approval_id") or ""),
                doc_token=doc_token,
                content_fingerprint=str(res.get("content_fingerprint") or ""),
                pdf_sha256=str(res.get("sha256") or ""),
                release_mode="formal",
                issued_by_user_id=user.user_id,
                canonical_spec=res.get("canonical_spec"),
                original_issue_date=now_shanghai.isoformat(),
            )
        elif doc_status == "SYNTHETIC_DEMO_ONLY":
            bound_purp = "internal_reference"
            auth.record_issued_document(
                approval_id=str(res.get("approval_id") or ""),
                doc_token=doc_token,
                content_fingerprint=str(res.get("content_fingerprint") or ""),
                pdf_sha256=str(res.get("sha256") or ""),
                release_mode="formal",
                issued_by_user_id=user.user_id,
                canonical_spec=res.get("canonical_spec"),
                original_issue_date=now_shanghai.isoformat(),
            )
        elif doc_status == "HISTORICAL_REPRINT":
            bound_purp = "historical_reprint"
        else:
            bound_purp = "internal_reference"
        bound_mkt = str(res.get("canonical_market") or res.get("market") or "non_eu")
        sig_url, exp = auth.sign_asset_url(
            base_url=public_base_url,
            asset_id=f"docgen:{doc_token}",
            user_id=user.user_id,
            ttl_seconds=900,
            purpose=bound_purp,
            target_market=bound_mkt,
        )
        parsed_sig = sig_url.split("?", 1)[1] if "?" in sig_url else ""
        dl_url = f"{public_base_url.rstrip('/')}/api/v1/docgen/download/{doc_token}?{parsed_sig}"
        auth.log_audit(user.user_id, "mcp:kb_render_batch_doc", doc_token, 200, f"style={res['style_code']},status={doc_status},src={src_ver_level},market={bound_mkt},pages={res['pages']}")
        return _profile_banner(user) + "\n".join([
            f"### 按批 PDF 现制完成（`{res['style_code']}` · 6/6 硬门禁通过）",
            f"- **文档状态**：`{doc_status}` | **来源核验层级**：`{src_ver_level}` | **审批绑定**：`{res.get('approval_ref') or '无（草稿仅限内部核对）'}` | **用途签名**：`{bound_purp}` | **指纹**：`{str(res.get('content_fingerprint',''))[:16]}...`",
            f"- **版型**：`{res['style_code']}` (`{res['style_id']}`) | **抬头**：`{res['brand']}` | **辖区**：`{bound_mkt}`",
            f"- **页数**：{res['pages']} 页 | **大小**：{round(res['size_bytes']/1024, 1)} KB | **SHA-256**：`{res['sha256']}`",
            f"- **签名下载短链（15 分钟内有效，发客户前须完成主管核审与逐页目检）**：",
            dl_url,
            f"- *(过期时间 UTC epoch: `{exp}`)*",
        ])

    return mcp


class RequestIDMiddleware:
    """Outermost ASGI middleware assigning a validated X-Request-ID to every request & response (incl. 401/403/429)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        req_id = _resolve_request_id(scope.get("headers") or [])
        state = scope.setdefault("state", {})
        state["request_id"] = req_id
        tok = _CURRENT_REQUEST_ID.set(req_id)

        async def send_with_req_id(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                hdrs = list(message.get("headers") or [])
                if not any(k.lower() == b"x-request-id" for k, _ in hdrs):
                    hdrs.append((b"x-request-id", req_id.encode("ascii")))
                message = {**message, "headers": hdrs}
            await send(message)

        try:
            await self.app(scope, receive, send_with_req_id)
        finally:
            _CURRENT_REQUEST_ID.reset(tok)


_CURRENT_REQUEST_ID: contextvars.ContextVar[str] = contextvars.ContextVar("aceler_request_id", default="")
_REQ_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")
_RL_LOGGER = logging.getLogger("aceler_kb.rate_limit")


def current_request_id() -> str:
    return _CURRENT_REQUEST_ID.get()


def _resolve_request_id(headers: list[tuple[bytes, bytes]]) -> str:
    for hk, hv in headers:
        if hk.lower() == b"x-request-id":
            cand = hv.decode("latin-1").strip()
            if _REQ_ID_RE.match(cand):
                return cand
            break
    return f"req_{secrets.token_hex(6)}"


class AuthGateMiddleware:
    """ASGI middleware enforcing Bearer auth + rate limit on /mcp and admin role on /admin."""

    def __init__(self, app: ASGIApp, auth: AuthStore) -> None:
        self.app = app
        self.auth = auth

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        is_mcp = path == "/mcp" or path.startswith("/mcp/")
        is_admin = path == "/admin" or path.startswith("/admin/")

        if not (is_mcp or is_admin):
            await self.app(scope, receive, send)
            return

        raw_token = _extract_bearer_token(scope.get("headers") or [])
        user = self.auth.verify_token(raw_token)
        if not user:
            self.auth.log_audit(None, "auth_reject", path, 401, "missing_or_invalid_token")
            resp = JSONResponse({"error": "Unauthorized: invalid or revoked token"}, status_code=401)
            await resp(scope, receive, send)
            return

        if is_admin and user.role != "admin":
            self.auth.log_audit(user.user_id, "admin_denied", path, 403, f"role={user.role}")
            resp = JSONResponse({"error": "Forbidden: admin role required"}, status_code=403)
            await resp(scope, receive, send)
            return

        if is_mcp:
            allowed, reason = self.auth.check_rate_limit(user)
            if not allowed:
                m_sec = re.search(r"约\s*(\d+)\s*秒", reason)
                retry_after = m_sec.group(1) if m_sec else "60"
                req_id = scope.get("state", {}).get("request_id") or current_request_id() or f"req_{secrets.token_hex(6)}"
                self.auth.log_audit(user.user_id, "rate_limited", path, 429, f"req_id={req_id}|{reason}")
                _RL_LOGGER.warning("rate_limited req_id=%s user=%s path=%s retry_after=%s", req_id, user.user_id, path, retry_after)
                resp = JSONResponse(
                    {
                        "error": f"Too Many Requests: {reason}",
                        "error_code": "RATE_LIMIT_EXCEEDED",
                        "retry_after_seconds": int(retry_after),
                        "request_id": req_id,
                    },
                    status_code=429,
                    headers={"Retry-After": retry_after, "X-Request-ID": req_id},
                )
                await resp(scope, receive, send)
                return

        # Normalize /mcp/ -> /mcp and ensure Accept header supports Streamable HTTP (fixes 406 on Accept: */*).
        if path == "/mcp/" or (is_mcp and scope.get("method") == "POST"):
            scope = dict(scope)
            if path == "/mcp/":
                scope["path"] = "/mcp"
            if is_mcp and scope.get("method") == "POST":
                orig_headers = list(scope.get("headers") or [])
                accept_val = ""
                for hk, hv in orig_headers:
                    if hk.lower() == b"accept":
                        accept_val = hv.decode("latin-1").lower()
                        break
                if ("application/json" not in accept_val) or ("text/event-stream" not in accept_val):
                    new_headers = [(hk, hv) for hk, hv in orig_headers if hk.lower() != b"accept"]
                    new_headers.append((b"accept", b"application/json, text/event-stream"))
                    scope["headers"] = new_headers

        state = scope.setdefault("state", {})
        state["user"] = user

        token = _CURRENT_USER.set(user)
        try:
            await self.app(scope, receive, send)
        finally:
            _CURRENT_USER.reset(token)


def create_app(
    data_dir: Optional[Path] = None,
    public_base_url: Optional[str] = None,
) -> Starlette:
    resolved_data_dir = Path(
        data_dir or os.environ.get("ACELER_KB_DATA_DIR", "/app/data")
    ).resolve()
    resolved_base_url = (
        public_base_url
        or os.environ.get("ACELER_KB_PUBLIC_URL", "http://127.0.0.1:8000")
    ).rstrip("/")

    repo = KBRepository(resolved_data_dir)
    auth = AuthStore(resolved_data_dir)
    mcp = _build_mcp_server(repo=repo, auth=auth, public_base_url=resolved_base_url, data_dir=resolved_data_dir)
    mcp_http_app = mcp.streamable_http_app()

    async def healthz(_request: Request) -> JSONResponse:
        try:
            status = repo.get_status()
            return JSONResponse({"ok": True, **status})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)

    async def download_asset(request: Request) -> Response:
        asset_id = request.query_params.get("asset_id", "")
        uid = request.query_params.get("uid", "")
        exp = request.query_params.get("exp", "")
        purpose_q = (request.query_params.get("purpose") or "").strip().lower()
        market_q = (request.query_params.get("market") or "").strip().lower()
        sig = request.query_params.get("sig", "")
        if not purpose_q or not market_q:
            auth.log_audit(uid or None, "asset_download", asset_id, 401, "missing_bound_purpose_or_market")
            return JSONResponse({"error": "下载链接缺少受绑定的 purpose 或 market 签名参数", "error_code": "INVALID_SIGNATURE"}, status_code=401)
        ok, err, user = auth.verify_asset_signature(
            asset_id, uid, exp, sig, purpose=purpose_q, target_market=market_q
        )
        if not ok or user is None:
            auth.log_audit(uid or None, "asset_download", asset_id, 401, err)
            return JSONResponse({"error": err, "error_code": "INVALID_SIGNATURE"}, status_code=401)

        # Defense-in-depth: also enforce profile completion gate at download endpoint for sales.
        if user.role not in ("admin", "exec") and auth.get_profile(user.user_id) is None:
            auth.log_audit(user.user_id, "asset_download", asset_id, 403, "profile_required")
            return JSONResponse({"error": "PROFILE_REQUIRED: 下载文件前必须先完成本人对外名片登记", "error_code": "PROFILE_REQUIRED"}, status_code=403)

        found, info, get_err = repo.get_asset(asset_id=asset_id, role=user.role)
        if not found or info is None:
            auth.log_audit(user.user_id, "asset_download", asset_id, 404, get_err)
            return JSONResponse({"error": get_err}, status_code=404)

        # Second authoritative server-side enforcement of release + market rules on actual download.
        ok_acc, acc_status, acc_code, acc_msg, canonical_mkt = repo.validate_asset_access(
            info, purpose=purpose_q, target_market=market_q, inline=False
        )
        if not ok_acc:
            auth.log_audit(user.user_id, "asset_download", asset_id, acc_status, f"{acc_code}:{purpose_q}|{market_q}")
            return JSONResponse(
                {
                    "error": f"{acc_code}: {acc_msg}",
                    "error_code": acc_code,
                    "external_release": str(info.get("external_release") or ""),
                    "allowed_markets": list(info.get("allowed_markets") or ["all"]),
                },
                status_code=acc_status,
            )

        allowed_dl, dl_reason = auth.check_download_quota(user, kind="download")
        if not allowed_dl:
            qstat = auth.get_quota_status(user)
            req_id = getattr(request.state, "request_id", "") or current_request_id()
            auth.log_audit(user.user_id, "asset_download", asset_id, 429, f"req_id={req_id}|{dl_reason}")
            _RL_LOGGER.warning("rate_limited req_id=%s user=%s path=/assets/download asset=%s retry_after=%s", req_id, user.user_id, asset_id, qstat["retry_after_seconds"])
            return JSONResponse(
                {"error": dl_reason, "error_code": "DOWNLOAD_DAILY_QUOTA_EXCEEDED", "request_id": req_id, "quota": qstat},
                status_code=429,
                headers={"Retry-After": str(qstat["retry_after_seconds"]), "X-Request-ID": req_id},
            )

        ext_rel = str(info.get("external_release") or "")
        file_path: Path = info["abs_path"]
        download_filename = str(info["filename"])
        release_policy_hdr = ext_rel or "controlled"
        if info["tag"] == "历史客户样板_禁原件直转" and not download_filename.startswith("[严禁发客户_老客样板]_"):
            download_filename = f"[严禁发客户_老客样板]_{download_filename}"
            release_policy_hdr = "internal_reference_only_do_not_forward"
        elif ext_rel == "internal_ref_no_forward" and not download_filename.startswith("[内部基准参考_禁直发]_"):
            download_filename = f"[内部基准参考_禁直发]_{download_filename}"
            release_policy_hdr = "internal_reference_only_do_not_forward"
        elif "internal_only" in list(info.get("allowed_markets") or []) and not download_filename.startswith("[仅限内部_禁外发]_"):
            download_filename = f"[仅限内部_禁外发]_{download_filename}"
            release_policy_hdr = "internal_only_do_not_forward"
        mime, _ = mimetypes.guess_type(download_filename)
        ascii_name = _safe_ascii_filename(download_filename)
        utf8_name = quote(download_filename)

        # Dynamic per-user template personalization for Zone 2 editable DOCX/XLSX templates.
        if info["zone"] == "template_editable":
            prof = auth.get_profile(user.user_id)
            if prof:
                out_bytes, personalized = personalize_template_bytes(file_path, prof)
                out_sha = hashlib.sha256(out_bytes).hexdigest()
                headers = {
                    "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}",
                    "X-Asset-Zone": str(info["zone"]),
                    "X-Asset-SHA256": out_sha,
                    "X-Asset-Personalized": "true" if personalized else "false",
                    "X-Aceler-Release-Policy": release_policy_hdr,
                    "X-Aceler-Bound-Market": canonical_mkt,
                    "Cache-Control": "private, no-store",
                }
                auth.log_audit(
                    user.user_id,
                    "asset_download",
                    info["asset_id"],
                    200,
                    f"{info['filename']} personalized={personalized} purpose={purpose_q} market={canonical_mkt}",
                )
                return Response(
                    content=out_bytes,
                    media_type=mime or "application/octet-stream",
                    headers=headers,
                )

        headers = {
            "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}",
            "X-Asset-Zone": str(info["zone"]),
            "X-Asset-SHA256": str(info["sha256"]),
            "X-Asset-Personalized": "false",
            "X-Aceler-Release-Policy": release_policy_hdr,
            "X-Aceler-Bound-Market": canonical_mkt,
            "Cache-Control": "private, no-store",
        }
        auth.log_audit(user.user_id, "asset_download", info["asset_id"], 200, f"{info['filename']} purpose={purpose_q} market={canonical_mkt}")
        return FileResponse(
            path=str(file_path),
            media_type=mime or "application/octet-stream",
            headers=headers,
        )

    async def admin_publish(request: Request) -> JSONResponse:
        user: UserRecord = request.state.user
        max_bytes = 100 * 1024 * 1024  # 100 MB safety cap
        expected_sha = request.headers.get("x-release-sha256", "").strip().lower()
        staging_root = resolved_data_dir / "staging"
        staging_root.mkdir(parents=True, exist_ok=True)
        fd, tmp_tar = tempfile.mkstemp(dir=str(staging_root), prefix="upload-", suffix=".tgz")
        total = 0
        hasher = hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as out_f:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        return JSONResponse({"error": "Release tarball exceeds 100MB limit"}, status_code=413)
                    out_f.write(chunk)
                    hasher.update(chunk)
            if expected_sha and hasher.hexdigest() != expected_sha:
                return JSONResponse({"ok": False, "error": "压缩包 SHA-256 校验不匹配"}, status_code=400)
            result = install_release_tarball_file(Path(tmp_tar), expected_sha, resolved_data_dir)
            repo.ensure_loaded()
            auth.log_audit(user.user_id, "admin:publish", result["version"], 200, f"bytes={total}")
            return JSONResponse({"ok": True, **result})
        except Exception as exc:
            auth.log_audit(user.user_id, "admin:publish", "", 400, str(exc))
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        finally:
            try:
                os.unlink(tmp_tar)
            except OSError:
                pass

    async def admin_rollback(request: Request) -> JSONResponse:
        user: UserRecord = request.state.user
        payload = await request.json()
        target_ver = str(payload.get("version") or "").strip()
        if not target_ver or "/" in target_ver or ".." in target_ver:
            return JSONResponse({"error": "非法版本号"}, status_code=400)
        target_dir = resolved_data_dir / "releases" / target_ver
        if not (target_dir / "kb.sqlite").exists():
            return JSONResponse({"error": f"目标版本不存在：{target_ver}"}, status_code=404)
        tmp_ptr = resolved_data_dir / "current_release.txt.tmp"
        tmp_ptr.write_text(target_ver, encoding="utf-8")
        os.replace(tmp_ptr, resolved_data_dir / "current_release.txt")
        status = repo.get_status()
        auth.log_audit(user.user_id, "admin:rollback", target_ver, 200)
        return JSONResponse({"ok": True, **status})

    async def admin_create_token(request: Request) -> JSONResponse:
        user: UserRecord = request.state.user
        payload = await request.json()
        try:
            created, raw_token = auth.create_user(
                user_id=str(payload["user_id"]),
                display_name=str(payload.get("display_name") or payload["user_id"]),
                role=str(payload.get("role") or "sales"),
                rpm_limit=int(payload.get("rpm_limit") or 60),
                daily_limit=int(payload.get("daily_limit") or 300),
                replace=bool(payload.get("replace", False)),
                is_test=bool(payload.get("is_test", False)),
            )
            auth.log_audit(user.user_id, "admin:create_token", created.user_id, 200, f"role={created.role},is_test={created.is_test}")
            return JSONResponse(
                {
                    "ok": True,
                    "user_id": created.user_id,
                    "display_name": created.display_name,
                    "role": created.role,
                    "is_test": created.is_test,
                    "token": raw_token,
                    "warning": "Token 明文仅显示这一次，请安全发给对应同事！",
                }
            )
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def admin_update_token(request: Request) -> JSONResponse:
        user: UserRecord = request.state.user
        target_uid = request.path_params["user_id"]
        payload = await request.json()
        try:
            is_test_arg = None if "is_test" not in payload or payload["is_test"] is None else bool(payload["is_test"])
            role_arg = str(payload["role"]) if payload.get("role") else None
            dn_arg = str(payload["display_name"]) if payload.get("display_name") else None
            if target_uid.strip().lower() == user.user_id and role_arg and role_arg != "admin":
                return JSONResponse({"ok": False, "error": "禁止降级当前正在使用的管理员自身角色"}, status_code=400)
            updated = auth.update_user(
                target_uid,
                display_name=dn_arg,
                role=role_arg,
                is_test=is_test_arg,
            )
            auth.log_audit(user.user_id, "admin:update_user", updated["user_id"], 200, f"role={updated['role']},is_test={updated['is_test']}")
            return JSONResponse({"ok": True, "user": updated})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def admin_list_tokens(request: Request) -> JSONResponse:
        user: UserRecord = request.state.user
        auth.log_audit(user.user_id, "admin:list_tokens", "", 200)
        return JSONResponse({"ok": True, "users": auth.list_users()})

    async def admin_revoke_token(request: Request) -> JSONResponse:
        user: UserRecord = request.state.user
        target_uid = request.path_params["user_id"]
        if target_uid.strip().lower() == user.user_id:
            return JSONResponse({"ok": False, "error": "禁止吊销当前正在使用的管理员自身 Token"}, status_code=400)
        changed = auth.revoke_user(target_uid)
        auth.log_audit(user.user_id, "admin:revoke_token", target_uid, 200 if changed else 404)
        return JSONResponse({"ok": changed, "user_id": target_uid, "revoked": changed}, status_code=200 if changed else 404)

    async def admin_audit(request: Request) -> JSONResponse:
        limit = int(request.query_params.get("limit", "100"))
        uid = request.query_params.get("user_id") or None
        hours = int(request.query_params.get("hours", "24"))
        summary = auth.get_usage_summary(hours=hours, include_test=True)
        formal_usage_count = sum(1 for r in summary if not r.get("is_test"))
        return JSONResponse(
            {
                "ok": True,
                "formal_usage_count": formal_usage_count,
                "summary": summary,
                "logs": auth.get_audit_logs(limit=limit, user_id=uid),
            }
        )

    async def admin_create_magic_link(request: Request) -> JSONResponse:
        payload = await request.json()
        target_uid = str(payload.get("user_id") or "").strip().lower()
        ttl_raw = int(payload.get("ttl_seconds") or 3600)
        ttl_clamped = max(60, min(ttl_raw, 86400))
        try:
            raw_code, exp_iso = auth.create_magic_link(target_uid, ttl_seconds=ttl_clamped)
            return JSONResponse(
                {
                    "ok": True,
                    "user_id": target_uid,
                    "url": f"{resolved_base_url}/app/login?m={raw_code}",
                    "expires_at": exp_iso,
                    "warning": "免密链接仅生效一次，请单独发给对应同事（防飞书预览误消耗确认页已启用）。",
                }
            )
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def admin_releases(request: Request) -> JSONResponse:
        rel_root = resolved_data_dir / "releases"
        versions = sorted([d.name for d in rel_root.iterdir() if d.is_dir()], reverse=True) if rel_root.exists() else []
        active = ""
        ptr = resolved_data_dir / "current_release.txt"
        if ptr.exists():
            active = ptr.read_text(encoding="utf-8").strip()
        return JSONResponse({"ok": True, "active": active, "releases": versions})

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        # Ensure active KB loads fast if already published, without crashing empty boot.
        try:
            repo.ensure_loaded()
        except RuntimeError:
            pass
        async with mcp.session_manager.run():
            yield

    web_routes = build_web_routes(
        repo=repo,
        auth=auth,
        data_dir=resolved_data_dir,
        public_base_url=resolved_base_url,
    )
    async def download_docgen(request: Request) -> Response:
        doc_token = request.path_params["doc_token"].strip()
        uid = (request.query_params.get("uid") or request.query_params.get("u") or "").strip()
        exp_raw = request.query_params.get("exp", "")
        purpose_q = (request.query_params.get("purpose") or "").strip().lower()
        market_q = (request.query_params.get("market") or "").strip().lower()
        sig = request.query_params.get("sig", "")
        if not doc_token or not doc_token.startswith("dg_") or "/" in doc_token or ".." in doc_token:
            return JSONResponse({"error": "Invalid doc token", "error_code": "INVALID_DOC_TOKEN"}, status_code=400)
        ok_sig, reason, user = auth.verify_asset_signature(
            asset_id=f"docgen:{doc_token}",
            user_id=uid,
            exp_str=exp_raw,
            sig=sig,
            purpose=purpose_q,
            target_market=market_q,
        )
        if not ok_sig or user is None:
            auth.log_audit(uid or None, "docgen_download", doc_token, 401, reason or "invalid_signature")
            return JSONResponse({"error": reason or "签名无效或已过期", "error_code": "INVALID_SIGNATURE"}, status_code=401)
        pdf_path = (resolved_data_dir / "generated_docs" / f"{doc_token}.pdf").resolve()
        gen_root = (resolved_data_dir / "generated_docs").resolve()
        if not pdf_path.exists() or not str(pdf_path).startswith(str(gen_root)):
            return JSONResponse({"error": "生成文件不存在或已清理"}, status_code=404)
        if purpose_q == "internal_reference":
            pol_hdr = "draft_only_do_not_send_to_customer"
        elif purpose_q == "historical_reprint":
            pol_hdr = "historical_reprint_unchanged_terms"
        else:
            pol_hdr = "formal_approved_batch_verify_before_send"
        auth.log_audit(user.user_id, "docgen_download", doc_token, 200, f"purpose={purpose_q}|market={market_q}")
        return FileResponse(
            path=str(pdf_path),
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="Aceler_Batch_{doc_token}.pdf"',
                "X-Aceler-Release-Policy": pol_hdr,
                "X-Aceler-Bound-Market": market_q,
                "Cache-Control": "private, no-store",
            },
        )

    routes = [
        Route("/healthz", healthz, methods=["GET"]),
        Route("/assets/download", download_asset, methods=["GET"]),
        Route("/api/v1/docgen/download/{doc_token}", download_docgen, methods=["GET"]),
        Route("/admin/publish", admin_publish, methods=["POST"]),
        Route("/admin/rollback", admin_rollback, methods=["POST"]),
        Route("/admin/releases", admin_releases, methods=["GET"]),
        Route("/admin/tokens", admin_create_token, methods=["POST"]),
        Route("/admin/tokens", admin_list_tokens, methods=["GET"]),
        Route("/admin/tokens/{user_id}/update", admin_update_token, methods=["POST"]),
        Route("/admin/tokens/{user_id}/revoke", admin_revoke_token, methods=["POST"]),
        Route("/admin/magic-links", admin_create_magic_link, methods=["POST"]),
        Route("/admin/audit", admin_audit, methods=["GET"]),
        *web_routes,
        Mount("/", app=mcp_http_app),
    ]

    starlette_app = Starlette(routes=routes, lifespan=lifespan)
    # Wrap Starlette with AuthGateMiddleware, then RequestIDMiddleware outermost so 401/403/429 also carry X-Request-ID.
    starlette_app.add_middleware(AuthGateMiddleware, auth=auth)
    starlette_app.add_middleware(RequestIDMiddleware)
    return starlette_app


def _default_app() -> Starlette:
    return create_app()
