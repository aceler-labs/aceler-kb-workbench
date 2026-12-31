"""Codex Task Launcher catalog (19 active products, countries, presets) & deterministic prompt builder."""

from __future__ import annotations

from typing import Any, Optional

from aceler_kb.search import KBRepository

PRODUCTS_19: list[dict[str, str]] = [
    {"code": "P01", "label": "P01 碳化硅 Silicon Carbide (SiC)", "query": "SiC 碳化硅", "note": "工业陶瓷禁写高纯；EU27 分 A/C 档核 REACH"},
    {"code": "P02", "label": "P02 重烧镁 Dead Burned Magnesite (DBM)", "query": "DBM 重烧镁", "note": "EU27 Annex V.10 豁免（禁写 REACH-registered DBM）"},
    {"code": "P03", "label": "P03 电熔镁 Fused Magnesia (FM)", "query": "FM 电熔镁", "note": "EU27 Annex V.10 豁免；BD 指标以现行 TDS 为准"},
    {"code": "P04", "label": "P04 轻烧镁 Caustic Calcined Magnesite (CCM)", "query": "CCM 轻烧镁", "note": "无欧盟 GMP+/FAMI-QS，严禁作饲料级承诺"},
    {"code": "P05", "label": "P05 镁砖/镁碳砖 Magnesia / MgO-C Bricks", "query": "镁碳砖 MgO-C", "note": "水泥/玻璃窑禁推 MgO-C，一律不寄样"},
    {"code": "P06", "label": "P06 熔融石英 Fused Silica", "query": "熔融石英 Fused Silica", "note": "美标 SDS 必用 CAS 60676-86-0"},
    {"code": "P09", "label": "P09 铝硅陶瓷坩埚 Alumina-Silica Crucible", "query": "铝硅陶瓷坩埚", "note": "有色/压铸主推品；不承诺通用所有感应炉"},
    {"code": "P10", "label": "P10 陶瓷型芯 Ceramic Core", "query": "陶瓷型芯", "note": "按客户图纸逐项核实；排除首饰牙科"},
    {"code": "P11", "label": "P11 板状刚玉 Tabular Alumina (TA)", "query": "TA 板状刚玉", "note": "欧盟替代 RestrictedGrade-X 核心非涉案原料"},
    {"code": "P12", "label": "P12 棕/白刚玉 RestrictedGrade-X（仅限非欧盟！）", "query": "RestrictedGradeX 棕白刚玉", "note": "欧盟 27 国绝对禁推"},
    {"code": "P13", "label": "P13 煅烧矾土 Calcined Bauxite", "query": "矾土 Bauxite", "note": "区分竖窑/回转窑/均化料；BS 8870 需核物理值"},
    {"code": "P14", "label": "P14 焦宝石/耐火黏土熟料 Chamotte", "query": "焦宝石 Chamotte", "note": "特殊税则监管品类，按专项核算规则执行"},
    {"code": "P15", "label": "P15 莫来石 Mullite (M60/M70)", "query": "莫来石 Mullite M70", "note": "提 M70 需区分莫来石与尖晶石"},
    {"code": "P16", "label": "P16 高铝水泥 High Alumina Cement (HAC)", "query": "高铝水泥 HAC", "note": "浇注料结合剂；与 P18 冶金造渣区分"},
    {"code": "P17", "label": "P17 钢丝纤维 Steel Fiber", "query": "钢丝纤维", "note": "耐火浇注料抗裂用，不做掺量指导"},
    {"code": "P18", "label": "P18 铝酸钙 Calcium Aluminate", "query": "铝酸钙", "note": "钢厂造渣用；耐材结合仅收主动询盘"},
    {"code": "P19", "label": "P19 尖晶石 Spinel (M70/M90)", "query": "尖晶石 Spinel", "note": "提 M70 需区分尖晶石与莫来石"},
    {"code": "P20", "label": "P20 石墨电极 Graphite Electrode (RP/HP/UHP)", "query": "石墨电极", "note": "严格按图加工，无现货，一律不寄样"},
    {"code": "P21", "label": "P21 氮化硅铁 Ferro Silicon Nitride", "query": "氮化硅铁", "note": "区分于氮化硅陶瓷粉"},
]

COUNTRY_GROUPS: list[dict[str, Any]] = [
    {
        "group": "欧盟 27 国（EU27 · 严禁 RestrictedGrade-X · 三档 REACH）",
        "options": [
            {"value": "Germany", "label": "德国 Germany (EU27)"},
            {"value": "Italy", "label": "意大利 Italy (EU27)"},
            {"value": "France", "label": "法国 France (EU27)"},
            {"value": "Spain", "label": "西班牙 Spain (EU27)"},
            {"value": "Poland", "label": "波兰 Poland (EU27)"},
            {"value": "Netherlands", "label": "荷兰 Netherlands (EU27)"},
            {"value": "Belgium", "label": "比利时 Belgium (EU27)"},
            {"value": "Austria", "label": "奥地利 Austria (EU27)"},
            {"value": "Czechia", "label": "捷克 Czechia (EU27)"},
            {"value": "Sweden", "label": "瑞典 Sweden (EU27)"},
            {"value": "Slovenia", "label": "斯洛文尼亚 Slovenia (EU27)"},
            {"value": "Croatia", "label": "克罗地亚 Croatia (EU27)"},
            {"value": "Romania", "label": "罗马尼亚 Romania (EU27)"},
            {"value": "EU", "label": "其他欧盟国家 EU27"},
        ],
    },
    {
        "group": "非欧盟市场（Non-EU · 禁提 REACH / 禁附 EU SDS）",
        "options": [
            {"value": "United Kingdom", "label": "英国 United Kingdom (Non-EU)"},
            {"value": "Switzerland", "label": "瑞士 Switzerland (Non-EU)"},
            {"value": "Norway", "label": "挪威 Norway (Non-EU)"},
            {"value": "USA", "label": "美国 USA (Non-EU)"},
            {"value": "Japan", "label": "日本 Japan (Non-EU)"},
            {"value": "South Korea", "label": "韩国 South Korea (Non-EU)"},
            {"value": "India", "label": "印度 India (Non-EU)"},
            {"value": "Turkey", "label": "土耳其 Turkey (Non-EU)"},
            {"value": "UAE", "label": "阿联酋/迪拜 UAE (Non-EU)"},
            {"value": "Saudi Arabia", "label": "沙特 Saudi Arabia (Non-EU)"},
            {"value": "Brazil", "label": "巴西 Brazil (Non-EU)"},
            {"value": "South Africa", "label": "南非 South Africa (Non-EU)"},
            {"value": "Ukraine", "label": "乌克兰/中亚高风险区 (Non-EU)"},
            {"value": "Russia", "label": "高风控辖区（须先执行合规与结算路径筛查）"},
        ],
    },
]

DOC_TYPES: list[dict[str, Any]] = [
    {"value": "cold_email", "label": "冷开发信 Cold Email", "default_style": "okg_warm_gold", "needs_style": False},
    {"value": "follow_up", "label": "进阶跟进信 Follow-up", "default_style": "okg_warm_gold", "needs_style": False},
    {"value": "reply_analysis", "label": "客户回信分析与谈判策略", "default_style": "okg_warm_gold", "needs_style": False},
    {"value": "linkedin", "label": "领英新好友破冰气泡", "default_style": "okg_warm_gold", "needs_style": False},
    {"value": "quotation", "label": "正式报价单 Quotation (PDF/Word)", "default_style": "okg_warm_gold", "needs_style": True},
    {"value": "tds", "label": "单页技术规格书 TDS", "default_style": "navy_m70", "needs_style": True},
    {"value": "coa", "label": "参考批次化验单 COA", "default_style": "okg_warm_gold", "needs_style": True},
    {"value": "eu_sds", "label": "欧盟 16 节合规 EU SDS（仅 EU27）", "default_style": "eu_sds_slate", "needs_style": True},
    {"value": "pi_ci", "label": "商业发票 / 形式发票 PI & CI", "default_style": "minimal_mono", "needs_style": True},
]

QUICK_PRESETS: list[dict[str, str]] = [
    {
        "id": "eu_cold_email",
        "title": "欧盟冷开发信",
        "desc": "自动锁禁 RestrictedGrade-X、0 DDP、三档 REACH",
        "country": "Germany",
        "product": "P01",
        "doc_type": "cold_email",
        "style_id": "okg_warm_gold",
    },
    {
        "id": "non_eu_quotation",
        "title": "非欧报价单草稿",
        "desc": "ADM 暖金版 + 7 天有效期 + 核价主管审批提示",
        "country": "India",
        "product": "P02",
        "doc_type": "quotation",
        "style_id": "okg_warm_gold",
    },
    {
        "id": "eu_tds_sds",
        "title": "欧盟 TDS / SDS",
        "desc": "欧标 SDS 版 + Guaranteed/Typical 分栏",
        "country": "Italy",
        "product": "P01",
        "doc_type": "eu_sds",
        "style_id": "eu_sds_slate",
    },
    {
        "id": "reply_analysis",
        "title": "客户回信分析",
        "desc": "拆解买家真需求 + 止损评估 + 建议回复",
        "country": "USA",
        "product": "P06",
        "doc_type": "reply_analysis",
        "style_id": "okg_warm_gold",
    },
    {
        "id": "linkedin_icebreaker",
        "title": "领英破冰气泡",
        "desc": "两句零推销暖场 + 本土化问候",
        "country": "Brazil",
        "product": "P15",
        "doc_type": "linkedin",
        "style_id": "okg_warm_gold",
    },
]

_DOC_STYLE_DEFAULTS = {d["value"]: d["default_style"] for d in DOC_TYPES}
_DOC_LABELS = {d["value"]: d["label"] for d in DOC_TYPES}
_PRODUCT_BY_CODE = {p["code"]: p for p in PRODUCTS_19}


def build_codex_prompt(
    repo: KBRepository,
    styles: list[dict[str, Any]],
    *,
    role: str,
    country: str,
    product_code: str,
    doc_type: str,
    style_id: str = "",
    custom_context: str = "",
    user_profile: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build deterministic compliance-locked Codex task prompt + 10s self-audit prompt."""
    clean_country = (country or "").strip()
    prod = _PRODUCT_BY_CODE.get(product_code, PRODUCTS_19[0])
    dt_val = doc_type if doc_type in _DOC_LABELS else "cold_email"
    dt_label = _DOC_LABELS[dt_val]

    redline_res = repo.check_redlines(country=clean_country, product=prod["label"], scenario=dt_val)
    is_eu = redline_res.get("is_eu27")

    # Resolve style with safe auto-recommendation.
    style_map = {str(s["style_id"]): s for s in styles}
    chosen_style_id = (style_id or "").strip() or _DOC_STYLE_DEFAULTS.get(dt_val, "okg_warm_gold")
    if chosen_style_id not in style_map:
        chosen_style_id = "okg_warm_gold"
    chosen_style = style_map[chosen_style_id]

    # Hard compliance locks.
    blocked_reasons: list[str] = []
    if is_eu is True and prod["code"] == "P12":
        blocked_reasons.append(
            "欧盟 27 国严禁推荐或提及白刚玉/棕刚玉（RestrictedGrade-X，特定辖区贸易合规限制）！请改选 P11 板状刚玉（TA）、P01 碳化硅（SiC）、P13 煅烧矾土或 P15 莫来石。"
        )
    if is_eu is False and (dt_val == "eu_sds" or chosen_style_id == "eu_sds_slate"):
        blocked_reasons.append(
            f"目标国家「{clean_country or '非欧盟'}」属于非欧盟市场，严禁提及 EU REACH 或使用欧标 EU SDS 版型！请改选「TDS 规格书」+「深蓝 M70 工业技术版」或「ADM 暖金商务版」。"
        )

    assets = repo.list_assets(
        role=role,
        zone="all",
        product=prod["query"].split()[0],
        market=clean_country,
    )
    # Also surface templates matching chosen style.
    style_tpl_ids = set(chosen_style.get("template_asset_ids") or [])
    matching_templates = []
    all_assets = repo.list_assets(role=role, zone="zone2")
    for a in all_assets:
        if a["asset_id"] in style_tpl_ids:
            matching_templates.append(a["asset_id"])

    if user_profile:
        title_str = user_profile.get("title_en") or "（不填职位）"
        sender_block = (
            f"- 署名：{user_profile['display_name_en']} | 职位：{title_str}\n"
            f"- 邮箱：{user_profile['email']} | CC：{user_profile.get('cc_email') or 'quotes@aceler-demo.example.com'}\n"
            f"- 电话/WA：{user_profile.get('phone') or user_profile.get('whatsapp') or '（未填）'}"
        )
    else:
        sender_block = (
            "- 当前尚未登记个人名片！请先调用 kb_set_my_profile 保存我的英文名、职位（如为 NoTitleRep 必须留空）、"
            "本人工作邮箱（严禁 lead_admin@aceler-demo.example.com）与电话，再生成对外内容。"
        )

    eu_status_zh = (
        "欧盟 27 国（EU27）— 触发严格欧盟红线"
        if is_eu is True
        else ("非欧盟市场（Non-EU）— 全文严禁提及 REACH" if is_eu is False else "待确认国家（请先核实是否 EU27）")
    )

    rule_lines = [f"  - [{r['severity']}] {r['id']}: {r['rule']}" for r in redline_res.get("redlines") or []]
    note_lines = [f"  - {n}" for n in redline_res.get("market_notes") or []]
    asset_hint = ", ".join(a["asset_id"] for a in assets[:5]) or "（先调用 kb_list_assets 核对）"
    tpl_hint = ", ".join(matching_templates) or "（按场景选二区母版）"

    pal = chosen_style.get("palette") or {}
    fonts = chosen_style.get("fonts") or {}
    style_block = (
        f"## 视觉版型要求：{chosen_style['name_zh']}（`{chosen_style['style_id']}`）\n"
        f"- 配色：主色 `{pal.get('primary', '')}` / 辅色 `{pal.get('accent') or pal.get('heading') or pal.get('border', '')}` / 浅底 `{pal.get('tint', '')}`\n"
        f"- 字体：{fonts.get('primary', 'Arial')}（回退：{fonts.get('fallback', 'sans-serif')}）\n"
        f"- 建议调用母版：`{tpl_hint}`\n"
        f"- 参考禁止项：{'；'.join(chosen_style.get('forbidden_items') or [])}\n"
    )

    ctx_clean = (custom_context or "").strip()
    ctx_section = f"\n## 客户背景与补充要求\n{ctx_clean}\n" if ctx_clean else "\n## 客户背景与补充要求\n（我会在下一条贴入客户官网、原邮件或具体规格参数）\n"

    prompt_text = (
        f"你是 Aceler Demo / Aceler Demo Industrial Minerals 的外贸实战助理。\n"
        f"请先严格执行以下 MCP 启动与熔断指令，再完成「{dt_label}」任务：\n\n"
        f"## 第 1 步：强制连接共享知识库（含熔断保护）\n"
        f"1. 立即调用 `kb_check_redlines(country=\"{clean_country or '未填'}\", product=\"{prod['label']}\", scenario=\"{dt_val}\")`\n"
        f"2. 调用 `kb_get_doc(doc_id=\"sop/team_sop\")` 与 `kb_search(\"{prod['query']}\")`\n"
        f"3. 熔断保护：**如果 `aceler-kb` MCP 连接失败、报错 401 或超时，请立刻停止生成并提示我检查本机 Codex MCP 配置或联系总管理员，严禁凭记忆盲写产品参数、价格或合规声明！**\n\n"
        f"## 任务参数\n"
        f"- 目标市场：{clean_country or '未指定'} | {eu_status_zh}\n"
        f"- 涉及产品：{prod['label']}\n"
        f"- 输出类型：{dt_label}\n"
        f"- 匹配参考资产 ID：`{asset_hint}`\n"
        f"{ctx_section}\n"
        f"## 发件人本人名片\n{sender_block}\n\n"
        f"{style_block if _DOC_LABELS.get(dt_val) and any(d['value'] == dt_val and d['needs_style'] for d in DOC_TYPES) else ''}"
        f"## 必须遵守的合规红线（系统已自动判定）\n"
        + ("\n".join(note_lines) + "\n" if note_lines else "")
        + "\n".join(rule_lines)
        + "\n\n## 交付格式要求\n"
        "- 所有可复制外发英文/外文正文必须放在独立的 ` ```text ` 纯文本代码块中保留换行，并紧随中文对照。\n"
        "- 禁用长破折号 `—` 与 AI 旁白式括号（如 `(no obligation)`）；允许技术指标/化学式括号（如 `SiC (88–90%)`）。\n"
        "- 禁止未核实产能/交期/认证/代理承诺；正式报价、TDS、COA、EU SDS 与新抬头必提示我先提交飞书报价群核价主管审批。\n"
    )

    audit_lines = "\n".join(redline_res.get("presend_self_audit") or [])
    self_audit_prompt = (
        "请把下面准备发给客户的定稿做「发前 10 秒严格自审」，逐项输出【通过 / 风险 / 必改】与修改建议，禁止客套：\n"
        f"- 目标国家：{clean_country or '[填国家]'}（{eu_status_zh}）\n"
        f"- 产品：{prod['label']}\n\n"
        f"必查 5 项：\n{audit_lines}\n\n"
        "额外核查：是否存在原厂名泄密、人民币底价、`[...]` 占位符、长破折号 `—`、AI 味括号、错拼域名（aceler-demo.example.com vs aceler-demo.example.org）或 NoTitleRep 出现职位头衔。\n\n"
        "【在此粘贴待发正文或附件摘要】"
    )

    return {
        "blocked": bool(blocked_reasons),
        "blocked_reasons": blocked_reasons,
        "is_eu27": is_eu,
        "eu_status_zh": eu_status_zh,
        "product": prod,
        "doc_type": dt_val,
        "doc_label": dt_label,
        "chosen_style": chosen_style,
        "recommended_style_id": _DOC_STYLE_DEFAULTS.get(dt_val, "okg_warm_gold"),
        "market_notes": redline_res.get("market_notes") or [],
        "redlines": redline_res.get("redlines") or [],
        "matching_assets": assets[:6],
        "prompt_text": prompt_text,
        "self_audit_prompt": self_audit_prompt,
    }
