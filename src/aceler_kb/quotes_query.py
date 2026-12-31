"""Shared bilingual option-first normalization, pagination, date-anomaly guard,
and dynamic comparability query engine for MCP `kb_get_quotes_reference`,
Web `/app/quotes`, and `/api/v1/quotes`.

QA-07 architecture upgrades:
- Evaluates EACH option in `price_options[]` simultaneously against active
  incoterm / origin port / destination port / jurisdiction / grade / packaging /
  tonnage qualifiers (eliminating cross-option mixing & parent-field leaks).
- Preserves BOTH exact single representative values AND full range bounds
  (e.g., Tianjin `$657–$722 (代表 $657)`, Shanghai `$599–$624`).
- Dynamic comparable groups & exact Decimal values follow active matched options
  when filters are active (User Decision 2A), while keeping the unfiltered
  baseline reconciliation (`29 anchors + 0 comparisons + 0 trends + 26 excluded = 55`).
- Exposes unfiltered totals & date anomaly counts directly so Web never caps at 200.
"""
from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional

from aceler_kb.web.snapshots import annotate_quote_staleness

PRODUCT_ALIASES: dict[str, tuple[str, ...]] = {
    "sintered_mullite": ("sintered mullite", "烧结莫来石", "sm70"),
    "black_sic": ("black sic", "sic", "碳化硅", "黑碳化硅", "不水洗黑碳化硅", "冶金级黑碳化硅", "silicon carbide"),
    "fused_silica": ("fused silica", "熔融石英", "石英"),
    "fused_spinel": ("fused spinel", "spinel", "电熔尖晶石", "尖晶石", "铝镁尖晶石"),
    "tabular_alumina": ("tabular alumina", "ta", "板状刚玉", "t60", "t64"),
    "fused_magnesia": ("fused magnesia", "fm", "电熔镁", "电熔镁砂"),
    "dbm": ("dbm", "dead burned magnesia", "重烧镁", "重烧镁砂"),
    "ccm": ("ccm", "caustic calcined magnesia", "轻烧镁", "轻烧氧化镁"),
    "chamotte": ("chamotte", "flint clay", "焦宝石", "煅烧焦宝石"),
    "calcined_bauxite": ("calcined bauxite", "bauxite", "矾土", "铝矾土", "煅烧铝矾土"),
    "fused_mullite": ("fused mullite", "mullite", "m70", "莫来石", "电熔莫来石"),
    "wfa_non_eu": ("wfa", "white fused alumina", "白刚玉"),
    "bfa_non_eu": ("bfa", "brown fused alumina", "棕刚玉"),
    "microsilica": ("microsilica", "silica fume", "微硅粉", "加密微硅粉"),
    "graphite_electrode": ("graphite electrode", "石墨电极", "uhp"),
    "carbon_additive": ("carbon additive", "增碳剂", "graphite", "fc 99"),
    "refractory_brick": ("refractory brick", "特种耐火砖", "耐火砖"),
    "magnesia_brick": ("magnesia brick", "镁砖"),
}

PRODUCT_LABELS_ZH: dict[str, str] = {
    "sintered_mullite": "烧结莫来石 (Sintered Mullite)",
    "black_sic": "黑碳化硅 (Black SiC)",
    "fused_silica": "熔融石英 (Fused Silica)",
    "fused_spinel": "电熔尖晶石 (Fused Spinel)",
    "tabular_alumina": "板状刚玉 (Tabular Alumina)",
    "fused_magnesia": "电熔镁砂 (FM)",
    "dbm": "重烧镁砂 (DBM)",
    "ccm": "轻烧氧化镁 (CCM)",
    "chamotte": "煅烧焦宝石 (Chamotte)",
    "calcined_bauxite": "煅烧铝矾土 (Calcined Bauxite)",
    "fused_mullite": "电熔莫来石 (Fused Mullite)",
    "wfa_non_eu": "白刚玉 (WFA · 仅非欧)",
    "bfa_non_eu": "棕刚玉 (BFA · 仅非欧)",
    "microsilica": "加密微硅粉 (Microsilica)",
    "carbon_additive": "增碳剂 (Carbon Additive)",
    "graphite_electrode": "石墨电极 (Graphite Electrode)",
    "refractory_brick": "特种耐火砖",
    "magnesia_brick": "镁砖",
}

RECORD_NATURE_LABEL_ZH: dict[str, str] = {
    "historical_quote_record": "历史报价记录",
    "revised_quote_record": "修订报价记录",
    "historical_outbound_quote": "历史报价记录",
    "revised_quote": "修订报价记录",
    "internal_estimate": "内部测算 / 参考区间",
    "buyer_target": "买方目标价（非我方报盘）",
    "legacy_fx_lesson": "历史教训（勿复用）",
}

OUTBOUND_STAGE_LABEL_ZH: dict[str, str] = {
    "not_our_quote": "非我方报盘（外部/买方参考）",
    "internal_draft": "内部测算草稿（未外发）",
    "internal_approved_band": "内部核定区间（未证实外发）",
    "finalized_send_unverified": "已批定稿（我方发送待查）",
    "group_record_send_unverified": "群内历史记录（发送待查）",
    "sent_confirmed": "已确认我方外发",
}

CUSTOMER_FEEDBACK_LABEL_ZH: dict[str, str] = {
    "none": "暂无客户反馈记录",
    "buyer_target_received": "买方目标/到货参考（非我方已发报价回复）",
    "replied": "客户已回复我方报价",
    "accepted": "客户已接受",
}

SEND_STATUS_LABEL_ZH: dict[str, str] = {
    **OUTBOUND_STAGE_LABEL_ZH,
    "internal_logged": "内部测算草稿（未外发）",
    "approved": "内部核定区间（未证实外发）",
    "finalized": "已批定稿（我方发送待查）",
    "customer_replied": "客户已回复我方报价",
    "customer_accepted": "客户已接受",
    "send_unverified": "群内历史记录（发送待查）",
}

FREIGHT_KIND_LABEL_ZH: dict[str, str] = {
    "forwarder_quote": "货代报价记录",
    "rule_or_guidance": "计费/操作规则",
    "reverse_derived": "倒算参考（非货代直报）",
    "rejected_option": "已否决方案（禁接单/禁入常规报价）",
    "destination_fee_breakdown": "目的港分项费用（估算）",
}

_EU27_EXCLUDED_TAGS = frozenset({
    "uk", "gb", "uk_gb", "ch", "no", "is", "li", "cis", "ru", "kz",
    "europe_non_eu", "europe_unspecified", "cee_mixed", "unknown",
    "unknown_eu_status", "multi_mixed",
})

_ORIGIN_PORT_TOKENS = frozenset({"tianjin", "sampleport", "qingdao", "shanghai"})

INSURANCE_STATUS_LABEL_ZH: dict[str, str] = {
    "included_icc_c_110": "已含 ICC(C) 110% 保险",
    "not_applicable_fob_exw": "不适用（纯 FOB/EXW）",
    "verify_before_cif": "含 CIF 但未单列保费 · 报 CIF 前须单列现核",
    "cfr_buyer_insurance": "CFR 不含货物险（买方自办保险）",
    "ddp_contract_insurance": "DDP 项下按合同/卖方自保核定（Incoterms 2020 无强制对客投保）",
    "unspecified": "未记录",
}

PORT_LABEL_ZH: dict[str, str] = {
    "tianjin": "天津港",
    "sampleport": "示例起运港",
    "qingdao": "青岛港",
    "shanghai": "上海港",
    "产地": "产地 EXW",
    "china_port_unspecified": "中国港未明",
    "multi_port": "多港待定",
    "usa": "美国",
    "long_beach": "美西长滩",
    "rotterdam": "鹿特丹",
    "hamburg": "汉堡",
    "eu27_base_port": "欧盟基本港",
    "koper": "斯洛文尼亚科佩尔",
    "slovenia": "斯洛文尼亚",
    "ancona": "意大利安科纳",
    "venice": "意大利威尼斯",
    "gijon": "西班牙希洪",
    "bilbao": "西班牙毕尔巴鄂",
    "mundra": "西印度蒙德拉",
    "vizag": "东印度维扎格",
    "santos": "巴西桑托斯",
    "busan": "韩国釜山",
    "durban": "南非德班",
    "baltic": "波罗的海港",
    "bahrain": "巴林",
    "iskenderun": "土耳其伊斯肯德伦",
    "duisburg": "德国杜伊斯堡",
    "prague": "捷克布拉格",
    "ossona": "意大利奥索纳",
    "middle_east": "中东",
    "multi_me_cee": "中东/中东欧多地",
    "europe_unspecified": "欧洲未明历史区",
    "uk_non_eu": "英国（非欧盟）",
}

PACKAGING_LABEL_ZH: dict[str, str] = {
    "jumbo_bag": "吨包",
    "jumbo_bag_palletized": "吨包带托盘",
    "jumbo_bag_no_pallet": "吨包无托盘",
    "jumbo_bag_multi_option": "吨包（含无托/带托）",
    "small_bag": "小包",
    "mixed_grit_jumbo_pallet": "混粒吨包+托盘",
    "palletized": "带托盘",
    "small_bag_palletized": "小包带托盘",
    "small_bag_no_pallet": "小包无托盘",
    "no_pallet": "无托盘",
    "crate_or_pallet": "木箱/托盘",
    "bulk": "散装",
    "crate": "木箱",
}

TONNAGE_LABEL_ZH: dict[str, str] = {
    "20mt": "20 MT",
    "20mt_fcl": "20 MT 整柜",
    "21mt": "21 MT",
    "21mt_fcl": "21 MT 整柜",
    "24mt": "24 MT",
    "24mt_fcl": "24 MT 整柜",
    "25mt": "25 MT",
    "25mt_fcl": "25 MT 整柜",
    "26mt": "26 MT",
    "26mt_fcl": "26 MT 整柜",
    "27mt": "27 MT",
    "27mt_fcl": "27 MT 整柜",
    "27.5mt": "27.5 MT",
    "10mt": "10 MT",
    "5mt": "5 MT",
    "1000mt_bbk": "1,000 MT 件杂船",
    "20-25mt": "20–25 MT",
    "20-25mt_range": "20–25 MT 范围",
    "20–25mt_range": "20–25 MT 范围",
    "lcl": "拼箱 LCL",
    "breakbulk": "件杂货散船",
}

_INVALID_DIM_TOKENS = frozenset({
    "", "unspecified", "unknown", "unclassified", "multi_port",
    "china_port_unspecified", "all_ports", "tbd", "n/a", "none",
    "europe_unspecified",
})

VERIFICATION_STATUS_LABEL_ZH: dict[str, str] = {
    "approved_final_rev_send_unverified": "已批定稿（发送/接受待查邮件）",
    "historical_group_record_send_unverified": "群内历史记录（发送待查）",
    "internal_approved_band": "内部核定参考区间（非对客实报）",
    "draft_internal_estimate": "内部测算草稿（未审批）",
    "buyer_target_not_our_quote": "买方目标价（非我方报盘）",
    "legacy_lesson_do_not_reuse": "历史教训（勿复用）",
}

SHIPPING_MODE_ALIASES: dict[str, tuple[str, ...]] = {
    "fcl": ("fcl", "整柜", "集装箱", "整柜集装箱", "20gp", "20'gp", "container"),
    "lcl": ("lcl", "拼箱", "海运拼箱"),
    "breakbulk": ("breakbulk", "bbk", "件杂", "件杂货", "散杂", "散船", "散杂船"),
    "courier": ("courier", "dhl", "fedex", "快递", "国际快递", "寄样"),
    "rail_truck": ("rail_truck", "rail", "truck", "铁路", "陆运", "铁路陆运", "铁路与陆运", "车皮", "汽运"),
    "air": ("air", "空运", "air freight"),
    "destination_charges": ("destination_charges", "dest", "thc", "目的港", "目的港杂费", "清关拖车", "拖车"),
}

SHIPPING_MODE_LABELS_ZH: dict[str, str] = {
    "fcl": "整柜集装箱 FCL",
    "lcl": "海运拼箱 LCL",
    "breakbulk": "件杂货 / 散杂船",
    "courier": "国际快递 / 寄样",
    "rail_truck": "铁路与陆运",
    "air": "空运 Air",
    "destination_charges": "目的港杂费与清关拖车",
}

REGION_ALIAS_MAP: dict[str, tuple[str, ...]] = {
    "eu27": ("eu27", "eu", "欧盟", "欧盟27国"),
    "europe": ("europe", "欧洲", "欧陆", "european"),
    "western_europe": ("western europe", "西欧", "德法荷", "west europe"),
    "southern_europe": ("southern europe", "南欧", "意西葡"),
    "cee": ("cee", "中东欧", "东欧", "独联体", "cis", "eastern europe", "central europe"),
    "north_america": ("north america", "北美"),
    "usa": ("usa", "us", "美国", "united states"),
    "south_america": ("south america", "南美", "拉美", "latam"),
    "brazil": ("brazil", "巴西"),
    "middle_east": ("middle east", "中东"),
    "turkey": ("turkey", "türkiye", "turkiye", "土耳其"),
    "bahrain": ("bahrain", "bahrein", "巴林"),
    "uae": ("uae", "阿联酋", "dubai", "迪拜"),
    "south_asia": ("south asia", "南亚"),
    "india": ("india", "印度"),
    "africa": ("africa", "非洲"),
    "south_africa": ("south africa", "南非"),
    "east_asia": ("east asia", "东亚"),
    "korea": ("south korea", "korea", "韩国"),
    "japan": ("japan", "日本"),
    "uk": ("uk", "gb", "britain", "英国"),
    "spain": ("spain", "西班牙", "es"),
    "italy": ("italy", "意大利", "it"),
    "germany": ("germany", "德国", "de"),
    "france": ("france", "法国", "fr"),
    "czech": ("czech", "czechia", "捷克", "cz"),
    "prague": ("prague", "布拉格"),
    "long beach": ("long beach", "long_beach", "长滩", "美西", "usw"),
    "rotterdam": ("rotterdam", "鹿特丹", "rtm"),
    "hamburg": ("hamburg", "汉堡"),
    "duisburg": ("duisburg", "杜伊斯堡"),
    "koper": ("koper", "科佩尔"),
    "slovenia": ("slovenia", "斯洛文尼亚"),
    "ancona": ("ancona", "安科纳", "亚得里亚海", "adriatic"),
    "venice": ("venice", "威尼斯"),
    "gijon": ("gijon", "希洪"),
    "bilbao": ("bilbao", "毕尔巴鄂"),
    "barcelona": ("barcelona", "巴塞罗那"),
    "mundra": ("mundra", "西印度", "蒙德拉"),
    "vizag": ("vizag", "东印度", "维扎格"),
    "santos": ("santos", "桑托斯"),
    "busan": ("busan", "釜山"),
    "durban": ("durban", "德班"),
    "poland": ("poland", "波兰", "gdansk", "gdynia"),
    "baltic": ("baltic", "波罗的海"),
    "sampleport": ("sampleport", "示例港"),
    "tianjin": ("tianjin", "xingang", "天津", "新港"),
    "qingdao": ("qingdao", "青岛"),
    "shanghai": ("shanghai", "上海"),
}

# Canonical country-to-port expansion helper for option matching (spain -> gijon/bilbao/barcelona)
_COUNTRY_PORT_MAP: dict[str, frozenset[str]] = {
    "spain": frozenset({"gijon", "bilbao", "barcelona", "es"}),
    "italy": frozenset({"ancona", "venice", "ossona", "it"}),
    "germany": frozenset({"hamburg", "duisburg", "de"}),
    "czech": frozenset({"prague", "cz"}),
    "slovenia": frozenset({"koper", "slovenia", "si"}),
    "india": frozenset({"mundra", "vizag", "in"}),
    "usa": frozenset({"long_beach", "usa", "us"}),
    "brazil": frozenset({"santos", "br"}),
    "turkey": frozenset({"iskenderun", "tr"}),
    "bahrain": frozenset({"bahrain", "bh"}),
    "uk": frozenset({"uk_non_eu", "felixstowe", "uk", "gb", "uk_gb"}),
}

_ORIGIN_NORM_ALIAS: dict[str, str] = {
    "tianjin": "tianjin", "天津": "tianjin", "天津港": "tianjin", "xingang": "tianjin", "新港": "tianjin",
    "sampleport": "sampleport", "示例港": "sampleport", "示例起运港": "sampleport",
    "qingdao": "qingdao", "青岛": "qingdao", "青岛港": "qingdao",
    "shanghai": "shanghai", "上海": "shanghai", "上海港": "shanghai",
}

ALLOWED_AVAILABLE_REGIONS = [
    "欧盟27国严格口径 (eu27)", "欧洲地理大区 (europe)", "西欧/南欧",
    "中东欧与独联体 (cee)", "北美 (north_america)", "南美 (south_america)",
    "中东 (middle_east)", "南亚 (south_asia)", "非洲 (africa)",
]
ALLOWED_SHIPPING_MODES = list(SHIPPING_MODE_LABELS_ZH.keys())


def _extract_qualifiers(raw_tokens: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Split leftover tokens into (grade_tokens, pkg_tokens, ton_tokens)."""
    grade_t: list[str] = []
    pkg_t: list[str] = []
    ton_t: list[str] = []
    joined = " ".join(raw_tokens).lower()
    if any(k in joined for k in ("无托", "no pallet", "no_pallet")):
        pkg_t.append("no_pallet")
    elif any(k in joined for k in ("带托", "有托", "palletized", "pallet")):
        pkg_t.append("palletized")
    if any(k in joined for k in ("吨包", "jumbo", "big bag", "big_bag")):
        pkg_t.append("jumbo_bag")
    if any(k in joined for k in ("小包", "small", "25kg", "25 kg")):
        pkg_t.append("small_bag")

    consumed = {"无托", "无托盘", "带托", "带托盘", "有托", "托盘", "吨包", "小包", "pallet", "palletized", "no", "jumbo", "small", "bag"}
    for t in raw_tokens:
        tl = t.lower().strip()
        if not tl or tl in consumed:
            continue
        m_ton = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:mt|t|吨)", tl)
        if m_ton:
            ton_t.append(m_ton.group(1))
            continue
        # Handle split "20" + "吨" or "25mt"
        grade_t.append(tl)
    # Collapse e.g. ["20", "吨"] -> ton_t=["20"]
    final_grade: list[str] = []
    skip_next = False
    for i, tok in enumerate(grade_t):
        if skip_next:
            skip_next = False
            continue
        if i + 1 < len(grade_t) and re.fullmatch(r"\d+(?:\.\d+)?", tok) and grade_t[i + 1] in ("mt", "t", "吨"):
            ton_t.append(tok)
            skip_next = True
            continue
        if tok in ("mt", "t", "吨"):
            continue
        final_grade.append(tok)
    return final_grade, pkg_t, ton_t


def _normalize_product_with_tokens(query: str) -> tuple[Optional[str], list[str], bool]:
    raw = (query or "").strip().lower()
    if not raw or raw in ("all", "全部"):
        return None, [], True
    norm = re.sub(r"[_-]+", " ", raw)
    norm = re.sub(r"\s+", " ", norm).strip()
    if norm in PRODUCT_ALIASES or raw in PRODUCT_ALIASES:
        key = raw if raw in PRODUCT_ALIASES else norm
        return key, [], True
    candidates: list[tuple[int, str, str]] = []
    for canon, aliases in PRODUCT_ALIASES.items():
        canon_sp = canon.replace("_", " ")
        candidates.append((len(canon_sp), canon, canon_sp))
        for a in aliases:
            a_norm = re.sub(r"[_-]+", " ", a.lower()).strip()
            candidates.append((len(a_norm), canon, a_norm))
    candidates.sort(key=lambda t: (-t[0], t[1]))
    for _, canon, alias in candidates:
        matched_span: Optional[tuple[int, int]] = None
        if re.fullmatch(r"[a-z0-9 ]+", alias):
            m = re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", norm)
            if m:
                matched_span = m.span()
        else:
            idx = norm.find(alias)
            if idx >= 0:
                matched_span = (idx, idx + len(alias))
        if matched_span is not None:
            leftover = (norm[: matched_span[0]] + " " + norm[matched_span[1] :]).strip()
            raw_left = [
                t for t in re.split(r"[\s,;/]+", leftover)
                if t and t not in ("%", "grade", "级", "型", "目", "的", "and", "or")
            ]
            # Handle trailing/adjacent Chinese packaging words like "ccm85无托" -> split
            expanded: list[str] = []
            for tok in raw_left:
                sub = re.findall(r"无托盘?|带托盘?|吨包|小包|\d+(?:\.\d+)?(?:mt|t|吨)?|f\d+|[a-z0-9.#]+|[^\s]+", tok)
                expanded.extend(sub if sub else [tok])
            return canon, expanded, True
    return None, [], False


def _normalize_product(query: str) -> tuple[Optional[str], bool]:
    canon, _, ok = _normalize_product_with_tokens(query)
    return canon, ok


def _normalize_shipping_mode(query: str) -> tuple[list[str], bool, str]:
    q = (query or "").strip().lower()
    if not q or q in ("all", "全部"):
        return [], True, ""
    if q == "air_ddp":
        return ["air", "destination_charges"], True, "旧分类 air_ddp 已拆分为空运 (air) 与目的港杂费 (destination_charges)，本次兼容返回两类。"
    for canon, aliases in SHIPPING_MODE_ALIASES.items():
        if q == canon or any(a in q for a in aliases):
            return [canon], True, ""
    return [], False, f"未识别的运输方式 `{query}`。可选：{', '.join(ALLOWED_SHIPPING_MODES)}"


def _normalize_region_or_port(query: str) -> tuple[list[str], bool, str]:
    q = (query or "").strip().lower()
    if not q or q in ("all", "全部"):
        return [], True, ""
    q_norm = re.sub(r"[_-]+", " ", q)
    q_norm = re.sub(r"\s+", " ", q_norm).strip()
    candidates: list[tuple[int, str, str]] = []
    for canon, aliases in REGION_ALIAS_MAP.items():
        candidates.append((len(canon), canon, canon))
        for a in aliases:
            candidates.append((len(a), canon, a.lower()))
    candidates.sort(key=lambda t: (-t[0], t[1]))
    used_spans: list[tuple[int, int]] = []
    matched_tokens: list[str] = []

    def _overlaps(s: int, e: int) -> bool:
        return any(not (e <= us or s >= ue) for us, ue in used_spans)

    for _, canon, alias in candidates:
        span: Optional[tuple[int, int]] = None
        if re.fullmatch(r"[a-z0-9 ]+", alias):
            for m in re.finditer(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", q_norm):
                if not _overlaps(m.start(), m.end()):
                    span = m.span()
                    break
        else:
            start = 0
            while True:
                idx = q_norm.find(alias, start)
                if idx < 0:
                    break
                if not _overlaps(idx, idx + len(alias)):
                    span = (idx, idx + len(alias))
                    break
                start = idx + 1
        if span is not None:
            used_spans.append(span)
            if canon not in matched_tokens:
                matched_tokens.append(canon)

    note = ""
    if "eu27" in matched_tokens:
        note = "严格法规口径 EU27：仅返回已核实属于欧盟 27 国的记录；已硬性排除 UK/GB、CH、NO、IS、LI、CIS、未知及多地混合记录。具体法规合规仍以 `kb_check_redlines`（按具体国家）为准。"
    elif "europe" in matched_tokens:
        note = "地理大区 Europe：已展开匹配欧洲地理范围已收录记录（含非 EU27 历史参考及中东欧混合记录）；如需严格欧盟 27 国口径请查询 `EU27` 或 `欧盟`。"

    if matched_tokens:
        return matched_tokens, True, note
    return [q], False, ""


def _token_matches_item(item: dict[str, Any], tok: str, is_lane: bool = False) -> bool:
    if tok == "eu27":
        jtags = {str(t).lower() for t in (item.get("jurisdiction_tags") or [])}
        return ("eu27" in jtags) and not bool(jtags & _EU27_EXCLUDED_TAGS)
    tags = {str(t).lower() for t in (item.get("region_tags") or [])}
    aliases = {str(a).lower() for a in (item.get("port_aliases") or [])}
    jtags = {str(t).lower() for t in (item.get("jurisdiction_tags") or [])}
    text_blob = (
        f"{item.get('dest_region','')} {item.get('origin_port','')} {item.get('lane_key','')} {item.get('fee_scope','')} {item.get('price_display','')} {item.get('note_zh','')} {' '.join(aliases)}"
        if is_lane
        else f"{item.get('region','')} {item.get('port_group','')} {item.get('origin_port_norm','')} {item.get('dest_market_or_port_norm','')} {item.get('price_detail','')} {item.get('notes_zh','')} {' '.join(aliases)}"
    ).lower()
    if tok in tags or tok in aliases or tok in jtags:
        return True
    if tok in _COUNTRY_PORT_MAP and (jtags & _COUNTRY_PORT_MAP[tok]):
        return True
    syn_list = [tok] + [a.lower() for a in REGION_ALIAS_MAP.get(tok, ())]
    for s in syn_list:
        if len(s) <= 2 and s.isascii():
            if re.search(rf"(?<![a-z0-9]){re.escape(s)}(?![a-z0-9])", text_blob):
                return True
        elif s in text_blob:
            return True
    return False


def _record_matches_region(item: dict[str, Any], tokens: list[str], raw_q: str, is_lane: bool = False) -> bool:
    if not tokens:
        return True
    # Special freight keyword check (e.g. CIFFO, THC, ENS, AMS)
    if is_lane:
        rl = raw_q.strip().lower()
        lane_blob = f"{item.get('fee_scope','')} {item.get('price_display','')} {item.get('note_zh','')} {item.get('lane_key','')} {item.get('dest_region','')} {item.get('origin_port','')}".lower()
        if rl and len(tokens) == 1 and tokens[0] == rl and rl in lane_blob:
            return True
    return all(_token_matches_item(item, tok, is_lane=is_lane) for tok in tokens)


def _norm_origin(val: Any) -> str:
    s = str(val or "").strip().lower()
    return _ORIGIN_NORM_ALIAS.get(s, s)


def _opt_matches_dest_token(opt: dict[str, Any], parent: dict[str, Any], tok: str) -> bool:
    """Strictly check a single destination/jurisdiction token against THIS option only."""
    odest = str(opt.get("dest_port") or "").strip().lower()
    omtags = {str(t).lower() for t in (opt.get("market_tags") or [])}
    term_u = str(opt.get("term") or "").upper()
    if tok == "eu27":
        if omtags:
            return ("eu27" in omtags) and not bool(omtags & _EU27_EXCLUDED_TAGS)
        jtags = {str(t).lower() for t in (parent.get("jurisdiction_tags") or [])}
        return ("eu27" in jtags) and not bool(jtags & _EU27_EXCLUDED_TAGS)

    # Option has explicit dest_port or explicit market_tags -> evaluate ONLY on this option!
    if odest:
        opt_blob = f"{odest} {' '.join(omtags)}".lower()
        if tok in omtags or tok == odest or tok.replace(" ", "_") == odest:
            return True
        if tok in _COUNTRY_PORT_MAP and (odest in _COUNTRY_PORT_MAP[tok] or bool(omtags & _COUNTRY_PORT_MAP[tok])):
            return True
        for syn in REGION_ALIAS_MAP.get(tok, ()):
            sl = syn.lower()
            if len(sl) <= 2 and sl.isascii():
                if re.search(rf"(?<![a-z0-9]){re.escape(sl)}(?![a-z0-9])", opt_blob):
                    return True
            elif sl in opt_blob:
                return True
        return False

    # Option leaves dest_port empty (e.g. pure FOB/EXW): check option market_tags first, else parent inquiry destination
    if omtags:
        if tok in omtags:
            return True
        if tok in _COUNTRY_PORT_MAP and bool(omtags & _COUNTRY_PORT_MAP[tok]):
            return True
        if term_u in ("FOB", "EXW", "FAS", "FCA"):
            # Pure FOB inquiry destination port check against parent dest_market_or_port_norm (e.g. M70 FOB + Mundra)
            p_dest = str(parent.get("dest_market_or_port_norm") or "").lower()
            if tok.replace(" ", "_") in p_dest or any(s.lower() in p_dest for s in REGION_ALIAS_MAP.get(tok, ()) if len(s) > 2):
                return True
        return False
    return _token_matches_item(parent, tok, is_lane=False)


def _match_text_tok(blob: str, tok: str) -> bool:
    bl = blob.lower()
    tl = tok.lower()
    if re.fullmatch(r"[0-9.]+", tl):
        return bool(re.search(rf"(?<![0-9.]){re.escape(tl)}(?![0-9.])", bl))
    if tl.isascii():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(tl)}(?![a-z0-9])", bl))
    return tl in bl


def _opt_matches_pkg(opt: dict[str, Any], pkg_tokens: list[str]) -> bool:
    pk = str(opt.get("packaging") or "").lower()
    sp = str(opt.get("spec") or "").lower()
    for pt in pkg_tokens:
        if pt == "no_pallet":
            if not ("no_pallet" in pk or "无托" in sp or (pk == "jumbo_bag" and "带托" not in sp and "pallet" not in pk)):
                return False
        elif pt == "palletized":
            if not ("pallet" in pk or "带托" in sp):
                return False
        elif pt == "jumbo_bag":
            if "jumbo" not in pk and "吨包" not in sp:
                return False
        elif pt == "small_bag":
            if "small" not in pk and "25kg" not in pk and "小包" not in sp and "25kg" not in sp:
                return False
    return True


def _opt_matches_ton(opt: dict[str, Any], ton_tokens: list[str]) -> bool:
    ot = str(opt.get("tonnage") or "").lower()
    for tt in ton_tokens:
        if re.search(rf"(?<![0-9.]){re.escape(tt)}(?![0-9.])", ot):
            # Reject broad "20-25mt" when user explicitly requested "20mt" or "25mt" if a specific option exists
            if "-" in ot or "–" in ot:
                return False
        else:
            return False
    return True


def _filter_options_for_record(
    rec: dict[str, Any],
    *,
    inc_u: str,
    reg_tokens: list[str],
    grade_tokens: list[str],
    pkg_tokens: list[str],
    ton_tokens: list[str],
) -> list[dict[str, Any]]:
    opts = [o for o in (rec.get("price_options") or []) if isinstance(o, dict)]
    if not opts:
        return []
    origin_reqs = [t for t in reg_tokens if t in _ORIGIN_PORT_TOKENS]
    dest_reqs = [t for t in reg_tokens if t not in _ORIGIN_PORT_TOKENS]

    # Step 1: strict incoterm + origin port + destination/jurisdiction intersection per option
    out: list[dict[str, Any]] = []
    for o in opts:
        if inc_u and inc_u not in ("ALL", "全部") and str(o.get("term") or "").upper() != inc_u:
            continue
        if origin_reqs:
            o_orig = _norm_origin(o.get("origin_port") or rec.get("origin_port_norm"))
            if not any(o_orig == req for req in origin_reqs):
                continue
        if dest_reqs:
            if not all(_opt_matches_dest_token(o, rec, tok) for tok in dest_reqs):
                continue
        out.append(o)

    if not out:
        return []

    # Step 2: grade tokens (filter strictly at option level if options distinguish the token)
    for tok in grade_tokens:
        opt_hits = [o for o in out if _match_text_tok(f"{o.get('spec','')} {o.get('option_id','')}", tok)]
        if opt_hits:
            out = opt_hits
        else:
            # Verify parent identity matches before keeping (exclude broad multi-grade grade_bucket like "FM 97/98"!)
            p_blob = f"{rec.get('product','')} {rec.get('grade_spec','')} {rec.get('exact_spec_key','')}"
            if not _match_text_tok(p_blob, tok):
                return []

    # Step 3: packaging tokens
    if pkg_tokens:
        pkg_hits = [o for o in out if _opt_matches_pkg(o, pkg_tokens)]
        if pkg_hits:
            out = pkg_hits
        else:
            p_pkg_blob = f"{rec.get('packaging_norm','')} {rec.get('grade_spec','')}"
            if not _opt_matches_pkg({"packaging": rec.get("packaging_norm", ""), "spec": p_pkg_blob}, pkg_tokens):
                return []

    # Step 4: tonnage tokens
    if ton_tokens:
        ton_hits = [o for o in out if _opt_matches_ton(o, ton_tokens)]
        if ton_hits:
            out = ton_hits
        else:
            # Allow range match like 20-25MT only when no exact option exists
            r_hits = [
                o for o in out
                if any(re.search(rf"(?<![0-9.]){re.escape(tt)}(?![0-9.])", str(o.get("tonnage") or "").lower()) for tt in ton_tokens)
            ]
            if r_hits:
                out = r_hits
            else:
                return []

    return out


def _resolve_selected_price_option(rec: dict[str, Any]) -> Optional[dict[str, Any]]:
    sel_id = str(rec.get("selected_price_option_id") or "").strip()
    opts = rec.get("price_options") or []
    if not sel_id or not isinstance(opts, list):
        return None
    matches = [o for o in opts if isinstance(o, dict) and str(o.get("option_id") or "") == sel_id]
    return matches[0] if len(matches) == 1 else None


def _dedupe_exclusion_reasons(reasons: list[str]) -> list[str]:
    tokens: list[str] = []
    for raw in reasons:
        for part in str(raw or "").split("；"):
            clean = part.strip()
            if clean and clean not in tokens:
                tokens.append(clean)
    final: list[str] = []
    for t in tokens:
        if any(other != t and other.startswith(t) for other in tokens):
            continue
        final.append(t)
    return final


def _to_decimal(val: Any) -> Optional[Decimal]:
    if val in (None, ""):
        return None
    try:
        return Decimal(str(val).strip())
    except (InvalidOperation, ValueError):
        return None


def _decimal_exact_str(val: Any) -> str:
    d = _to_decimal(val)
    if d is None:
        return ""
    if d == d.to_integral_value():
        return str(int(d))
    return format(d.normalize(), "f")


def _fmt_price_val(val: Any, currency: str) -> str:
    sym = "€" if str(currency or "USD").upper() == "EUR" else "$"
    d = _to_decimal(val)
    if d is None:
        return ""
    if d == d.to_integral_value():
        return f"{sym}{int(d):,}"
    s = format(d.normalize(), "f")
    whole, frac = s.split(".", 1)
    return f"{sym}{int(whole):,}.{frac}"


def _parse_range_bounds(rng: str) -> Optional[tuple[Decimal, Decimal]]:
    if not rng:
        return None
    nums = re.findall(r"[0-9]+(?:\.[0-9]+)?", str(rng).replace(",", ""))
    if len(nums) >= 2:
        a, b = _to_decimal(nums[0]), _to_decimal(nums[1])
        if a is not None and b is not None:
            return min(a, b), max(a, b)
    return None


def _option_price_bounds_and_label(opt: dict[str, Any], currency: str) -> tuple[Optional[Decimal], Optional[Decimal], Optional[Decimal], str, bool]:
    amt = _to_decimal(opt.get("amount"))
    rng_str = str(opt.get("amount_range") or "").strip()
    rb = _parse_range_bounds(rng_str)
    if rb is not None:
        lo, hi = rb
        if amt is not None:
            lo = min(lo, amt)
            hi = max(hi, amt)
            return amt, lo, hi, f"{_fmt_price_val(lo, currency)}–{_fmt_price_val(hi, currency)}（代表 {_fmt_price_val(amt, currency)}）", True
        return None, lo, hi, f"{_fmt_price_val(lo, currency)}–{_fmt_price_val(hi, currency)}", True
    if amt is not None:
        return amt, amt, amt, _fmt_price_val(amt, currency), False
    return None, None, None, "无单一金额", False


def _derive_opt_insurance(opt: dict[str, Any], parent_ins: str) -> tuple[str, str]:
    ins = str(opt.get("insurance_status") or "").strip()
    if not ins:
        t = str(opt.get("term") or "").upper()
        if t in ("FOB", "EXW", "FAS", "FCA"):
            ins = "not_applicable_fob_exw"
        elif t == "CFR":
            ins = "cfr_buyer_insurance"
        elif t in ("DDP", "DAP", "DPU"):
            ins = "ddp_contract_insurance"
        elif t in ("CIF", "CIFFO", "CIP"):
            ins = parent_ins if parent_ins in ("included_icc_c_110", "verify_before_cif") else "verify_before_cif"
        else:
            ins = parent_ins or "unspecified"
    return ins, str(opt.get("insurance_label") or INSURANCE_STATUS_LABEL_ZH.get(ins, "未记录"))


def _format_option_dict(opt: dict[str, Any], rec: dict[str, Any]) -> dict[str, Any]:
    parent_ins = str(rec.get("insurance_status") or "unspecified")
    cur = str(opt.get("currency") or rec.get("currency") or "USD").upper()
    unit = str(opt.get("unit") or rec.get("unit_basis") or f"{cur}/MT")
    term = str(opt.get("term") or rec.get("primary_incoterm") or "")
    orig = str(opt.get("origin_port") or rec.get("origin_port_norm") or "")
    dest = str(opt.get("dest_port") or "")
    ton_raw = str(opt.get("tonnage") or rec.get("tonnage_class") or "")
    pkg_raw = str(opt.get("packaging") or rec.get("packaging_norm") or "")
    spec = str(opt.get("spec") or rec.get("grade_spec") or "")
    ins_code, ins_label = _derive_opt_insurance(opt, parent_ins)
    rep, lo, hi, p_lbl, is_rng = _option_price_bounds_and_label(opt, cur)
    return {
        "option_id": str(opt.get("option_id") or ""),
        "term": term,
        "origin_port": orig,
        "origin_port_label_zh": PORT_LABEL_ZH.get(_norm_origin(orig), PORT_LABEL_ZH.get(orig, orig or "-")),
        "dest_port": dest,
        "dest_port_label_zh": PORT_LABEL_ZH.get(dest.lower(), dest) if dest else "",
        "spec": spec,
        "tonnage": ton_raw,
        "tonnage_label_zh": TONNAGE_LABEL_ZH.get(ton_raw.lower(), ton_raw or "-"),
        "packaging": pkg_raw,
        "packaging_label_zh": PACKAGING_LABEL_ZH.get(pkg_raw.lower(), pkg_raw or "-"),
        "currency": cur,
        "unit": unit,
        "amount": opt.get("amount"),
        "amount_exact": _decimal_exact_str(rep) if rep is not None else "",
        "amount_range": str(opt.get("amount_range") or ""),
        "amount_min": _decimal_exact_str(lo) if lo is not None else "",
        "amount_max": _decimal_exact_str(hi) if hi is not None else "",
        "price_label": p_lbl,
        "is_range": is_rng,
        "insurance_status": ins_code,
        "insurance_label": ins_label,
        "valid_until": str(opt.get("valid_until") or rec.get("valid_until") or ""),
        "market_tags": list(opt.get("market_tags") or []),
        "internal_historical_exception": bool(opt.get("internal_historical_exception")),
    }


def _bind_display_from_matched_options(
    rec: dict[str, Any],
    matched_opts: list[dict[str, Any]],
    *,
    has_active_filter: bool,
) -> None:
    sel_opt = _resolve_selected_price_option(rec)
    parent_ins = str(rec.get("parent_insurance_status") or rec.get("insurance_status") or "unspecified")
    if "parent_insurance_status" not in rec:
        rec["parent_insurance_status"] = parent_ins
    if "parent_selected_price_option_id" not in rec:
        rec["parent_selected_price_option_id"] = (
            str(sel_opt.get("option_id") or "") if sel_opt else str(rec.get("selected_price_option_id") or "")
        )
    if "parent_default_option" not in rec:
        rec["parent_default_option"] = _format_option_dict(sel_opt, rec) if sel_opt else None
    parent_dest_norm = str(rec.get("parent_dest_market_or_port_norm") or rec.get("dest_market_or_port_norm") or "")
    if "parent_dest_market_or_port_norm" not in rec:
        rec["parent_dest_market_or_port_norm"] = parent_dest_norm
    fmt_opts = [_format_option_dict(o, rec) for o in matched_opts]

    chosen_raw: Optional[dict[str, Any]] = None
    chosen_fmt: Optional[dict[str, Any]] = None
    if matched_opts:
        sel_id = str(rec.get("parent_selected_price_option_id") or "")
        idx_sel = next((i for i, o in enumerate(matched_opts) if str(o.get("option_id") or "") == sel_id), None)
        pick_idx = idx_sel if idx_sel is not None else 0
        chosen_raw = matched_opts[pick_idx]
        chosen_fmt = fmt_opts[pick_idx]

    rec["matched_options"] = fmt_opts
    rec["matched_option_count"] = len(fmt_opts)
    rec["has_active_filter_binding"] = bool(has_active_filter)
    rec["active_option_source"] = "filtered_match" if has_active_filter else "parent_default"
    rec["active_price_option"] = chosen_raw
    rec["active_price_option_id"] = chosen_fmt["option_id"] if chosen_fmt else ""

    if has_active_filter and chosen_raw and chosen_fmt:
        rec["selected_price_option"] = chosen_raw
        rec["selected_price_option_id"] = chosen_fmt["option_id"]
    elif not has_active_filter:
        rec["selected_price_option"] = sel_opt

    if chosen_fmt:
        # Compute honest range across matched_opts ONLY when same currency, unit, and term!
        same_cur_unit_term = (
            len({(o["currency"], o["unit"], o["term"]) for o in fmt_opts}) == 1
        )
        all_mins = [_to_decimal(o["amount_min"]) for o in fmt_opts if _to_decimal(o["amount_min"]) is not None]
        all_maxs = [_to_decimal(o["amount_max"]) for o in fmt_opts if _to_decimal(o["amount_max"]) is not None]
        cur = chosen_fmt["currency"]

        if len(fmt_opts) == 1:
            price_lbl = chosen_fmt["price_label"]
            is_rng = chosen_fmt["is_range"]
            p_min, p_max = chosen_fmt["amount_min"], chosen_fmt["amount_max"]
        elif same_cur_unit_term and all_mins and all_maxs:
            lo, hi = min(all_mins), max(all_maxs)
            if lo != hi:
                price_lbl = f"{_fmt_price_val(lo, cur)}–{_fmt_price_val(hi, cur)}"
                is_rng = True
            else:
                price_lbl = _fmt_price_val(lo, cur)
                is_rng = False
            p_min, p_max = _decimal_exact_str(lo), _decimal_exact_str(hi)
        else:
            price_lbl = chosen_fmt["price_label"]
            is_rng = chosen_fmt["is_range"]
            p_min, p_max = chosen_fmt["amount_min"], chosen_fmt["amount_max"]

        # Human-readable breakdown summary so multi-port / multi-tonnage / multi-spec differences are NEVER hidden
        summary_parts: list[str] = []
        for fo in fmt_opts:
            loc = fo["dest_port_label_zh"] or fo["origin_port_label_zh"]
            ton_s = f" {fo['tonnage_label_zh']}" if len({x["tonnage"] for x in fmt_opts}) > 1 else ""
            spec_s = f" {fo['spec']}" if len({x["spec"] for x in fmt_opts}) > 1 else ""
            pkg_s = f" {fo['packaging_label_zh']}" if len({x["packaging"] for x in fmt_opts}) > 1 else ""
            summary_parts.append(f"{loc} {fo['term']}{spec_s}{ton_s}{pkg_s} {fo['price_label']}")
        rec["display_options_summary_zh"] = " / ".join(summary_parts)

        # Synchronize ALL canonical top-level fields with the active matched option when filtered
        # (prevents stale parent CIF/price/port/insurance leaking to MCP, JSON, charts, or exports!)
        amt_raw = chosen_raw.get("amount") if chosen_raw else None
        amt_dec = _to_decimal(amt_raw if amt_raw not in (None, "") else chosen_fmt["amount_exact"])
        amt_num: Any = None
        if amt_dec is not None:
            amt_num = int(amt_dec) if amt_dec == amt_dec.to_integral_value() else float(amt_dec)

        eff_dest_norm = (
            chosen_fmt["dest_port"]
            if (chosen_fmt["dest_port"] or chosen_fmt["term"] in ("FOB", "EXW"))
            else ("" if has_active_filter else parent_dest_norm)
        )
        eff_dest_label = (
            chosen_fmt["dest_port_label_zh"]
            if chosen_fmt["dest_port"]
            else (
                "-"
                if (has_active_filter and chosen_fmt["term"] in ("FOB", "EXW"))
                else (
                    PORT_LABEL_ZH.get(parent_dest_norm, parent_dest_norm or "-")
                    if not has_active_filter
                    else "-"
                )
            )
        )

        if has_active_filter:
            rec["primary_incoterm"] = chosen_fmt["term"]
            rec["currency"] = cur
            rec["unit_basis"] = chosen_fmt["unit"]
            rec["price_exact"] = chosen_fmt["amount_exact"]
            rec["price_amount"] = amt_raw
            rec["price_amount_range"] = chosen_fmt["amount_range"]
            rec["price_display_label"] = price_lbl
            if cur == "USD":
                rec["price_usd_mt"] = amt_num
                rec["price_eur_mt"] = None
            elif cur == "EUR":
                rec["price_eur_mt"] = amt_num
                rec["price_usd_mt"] = None
            else:
                rec["price_usd_mt"] = None
                rec["price_eur_mt"] = None
            rec["insurance_status"] = chosen_fmt["insurance_status"]
            rec["cif_insurance_status"] = chosen_fmt["insurance_status"]
            rec["insurance_status_label"] = chosen_fmt["insurance_label"]
            rec["origin_port_norm"] = chosen_fmt["origin_port"]
            rec["origin_port"] = chosen_fmt["origin_port"]
            rec["dest_port"] = chosen_fmt["dest_port"]
            rec["dest_market_or_port_norm"] = eff_dest_norm
            rec["packaging_norm"] = chosen_fmt["packaging"]
            rec["tonnage_class"] = chosen_fmt["tonnage"]
            rec["tonnage_basis"] = chosen_fmt["tonnage"]
            rec["valid_until"] = chosen_fmt["valid_until"]
            if chosen_fmt["spec"]:
                rec["active_spec"] = chosen_fmt["spec"]

        rec["display_incoterm"] = chosen_fmt["term"]
        rec["display_currency"] = cur
        rec["display_unit"] = chosen_fmt["unit"]
        rec["display_price"] = amt_raw
        rec["display_price_exact"] = chosen_fmt["amount_exact"]
        rec["display_price_min"] = p_min
        rec["display_price_max"] = p_max
        rec["display_price_is_range"] = is_rng
        rec["display_price_label"] = price_lbl
        rec["display_origin_port"] = chosen_fmt["origin_port"]
        rec["display_dest_port"] = chosen_fmt["dest_port"]
        rec["display_option_port"] = chosen_fmt["dest_port"] or chosen_fmt["origin_port"]
        rec["display_insurance_status"] = chosen_fmt["insurance_status"]
        rec["display_insurance_label"] = chosen_fmt["insurance_label"]
        rec["display_valid_until"] = chosen_fmt["valid_until"]
        rec["origin_port_label_zh"] = chosen_fmt["origin_port_label_zh"]
        rec["dest_port_label_zh"] = eff_dest_label
        rec["packaging_label_zh"] = chosen_fmt["packaging_label_zh"]
        rec["tonnage_label_zh"] = chosen_fmt["tonnage_label_zh"]
        rec["insurance_status_label_active"] = chosen_fmt["insurance_label"]
        rec["two_level_insurance_differs"] = chosen_fmt["insurance_status"] != parent_ins
    else:
        cur = str(rec.get("currency") or "USD").upper()
        pval = rec.get("original_amount") if cur == "EUR" else rec.get("price_usd_mt")
        rec["display_options_summary_zh"] = ""
        rec["display_incoterm"] = str(rec.get("primary_incoterm") or "")
        rec["display_currency"] = cur
        rec["display_unit"] = str(rec.get("unit_basis") or f"{cur}/MT")
        rec["display_price"] = pval
        rec["display_price_exact"] = _decimal_exact_str(pval)
        rec["display_price_min"] = rec["display_price_exact"]
        rec["display_price_max"] = rec["display_price_exact"]
        rec["display_price_is_range"] = False
        rec["display_price_label"] = _fmt_price_val(pval, cur) or "待核"
        rec["display_origin_port"] = str(rec.get("origin_port_norm") or "")
        rec["display_dest_port"] = str(rec.get("dest_market_or_port_norm") or "")
        rec["display_option_port"] = str(rec.get("dest_market_or_port_norm") or rec.get("origin_port_norm") or "")
        rec["display_insurance_status"] = parent_ins
        rec["display_insurance_label"] = str(rec.get("insurance_status_label") or INSURANCE_STATUS_LABEL_ZH.get(parent_ins, "未记录"))
        rec["display_valid_until"] = str(rec.get("valid_until") or "")
        rec["origin_port_label_zh"] = PORT_LABEL_ZH.get(str(rec.get("origin_port_norm") or ""), str(rec.get("origin_port_norm") or "-"))
        rec["dest_port_label_zh"] = PORT_LABEL_ZH.get(str(rec.get("dest_market_or_port_norm") or ""), str(rec.get("dest_market_or_port_norm") or "-"))
        rec["packaging_label_zh"] = PACKAGING_LABEL_ZH.get(str(rec.get("packaging_norm") or ""), str(rec.get("packaging_norm") or "-"))
        rec["tonnage_label_zh"] = TONNAGE_LABEL_ZH.get(str(rec.get("tonnage_class") or ""), str(rec.get("tonnage_basis") or rec.get("tonnage_class") or "-"))
        rec["insurance_status_label_active"] = rec["display_insurance_label"]
        rec["two_level_insurance_differs"] = False


def build_comparable_groups_with_exclusions(
    records: list[dict[str, Any]],
    *,
    use_active_option: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Group strictly comparable historical quote records across 9 dimensions.

    When `use_active_option=True` and a record was filtered by active criteria
    (Decision 2A), points follow `matched_options` directly with exact Decimal
    precision (never mixing left FOB with right CIF). On unfiltered records,
    uses `selected_price_option_id` so the baseline 29/0/0/26 reconciliation holds.
    """
    groups: dict[tuple[str, str, str, str, str, str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    excluded: list[dict[str, str]] = []
    valid_natures = ("historical_quote_record", "revised_quote_record", "historical_outbound_quote", "revised_quote")

    for r in records:
        rid = str(r.get("id") or "")
        reasons: list[str] = []
        if r.get("superseded_by"):
            reasons.append(f"已被 {r['superseded_by']} 替代")
        if r.get("record_nature") not in valid_natures:
            reasons.append(f"非历史报价记录（{r.get('record_nature')}）")
        if r.get("fx_converted"):
            reasons.append("含 EUR/USD 汇率折算，禁混入纯 USD 折线")
        if r.get("date_anomaly"):
            reasons.append(f"日期异常：{r.get('date_anomaly_reason') or r.get('date_anomaly')}")

        if r.get("chart_eligible") is False:
            if isinstance(r.get("chart_exclusion_reasons"), list) and r["chart_exclusion_reasons"]:
                reasons.extend(str(x) for x in r["chart_exclusion_reasons"] if str(x).strip())
            else:
                r_reason = str(r.get("chart_exclusion_reason") or "").strip()
                reasons.append(r_reason if r_reason else "标记为 chart_eligible=false（未注明原因，已安全排除）")

        use_filtered_opts = bool(use_active_option and r.get("has_active_filter_binding") and r.get("matched_options"))
        if use_filtered_opts:
            deduped = _dedupe_exclusion_reasons(reasons)
            if deduped:
                excluded.append({"id": rid, "date": str(r.get("date") or ""), "product": str(r.get("product") or ""), "reason": "；".join(deduped)})
                continue
            emitted_any = False
            opt_excl: list[str] = []
            cp = str(r.get("canonical_product") or "").strip()
            for fo in r["matched_options"]:
                amt_d = _to_decimal(fo.get("amount"))
                if amt_d is None or fo.get("amount_range"):
                    opt_excl.append(f"方案 {fo['option_id']} 为区间价/无单一数值点")
                    continue
                term = str(fo.get("term") or "").strip()
                cur = str(fo.get("currency") or "").strip()
                unit = str(fo.get("unit") or "").strip()
                origin = _norm_origin(fo.get("origin_port") or r.get("origin_port_norm"))
                dest_k = str(fo.get("dest_port") or r.get("dest_market_or_port_norm") or ("fob_origin" if term in ("FOB", "EXW") else "")).strip().lower()
                spec_k = str(fo.get("spec") or r.get("exact_spec_key") or "").strip()
                ton_k = str(fo.get("tonnage") or r.get("tonnage_class") or "").strip()
                pack = str(fo.get("packaging") or r.get("packaging_norm") or "").strip()
                bad_dims = [
                    f"{lbl}缺失/未明({val or '空'})"
                    for lbl, val in [("产品", cp), ("精确规格", spec_k), ("装量级", ton_k), ("贸易术语", term), ("起运港", origin), ("目的市场/港", dest_k), ("包装", pack), ("币种", cur), ("计价单位", unit)]
                    if val.lower() in _INVALID_DIM_TOKENS
                ]
                if bad_dims:
                    opt_excl.extend(bad_dims)
                    continue
                pt = dict(r)
                amt_num = int(amt_d) if amt_d == amt_d.to_integral_value() else float(amt_d)
                pt["parent_selected_price_option_id"] = str(r.get("parent_selected_price_option_id") or r.get("selected_price_option_id") or "")
                pt["active_option_source"] = "filtered_match"
                pt["active_price_option_id"] = fo["option_id"]
                pt["selected_price_option_id"] = fo["option_id"]
                pt["selected_price_option"] = fo
                pt["active_price_option"] = fo
                pt["primary_incoterm"] = term
                pt["display_incoterm"] = term
                pt["currency"] = cur
                pt["display_currency"] = cur
                pt["unit_basis"] = unit
                pt["display_unit"] = unit
                pt["price_exact"] = _decimal_exact_str(amt_d)
                pt["display_price_exact"] = pt["price_exact"]
                pt["price_amount"] = fo.get("amount")
                pt["price_numeric"] = float(amt_d)
                pt["price_usd_mt"] = amt_num if cur == "USD" else None
                pt["price_eur_mt"] = amt_num if cur == "EUR" else None
                pt["price_display_label"] = _fmt_price_val(amt_d, cur)
                pt["display_price_label"] = pt["price_display_label"]
                pt["insurance_status"] = fo["insurance_status"]
                pt["cif_insurance_status"] = fo["insurance_status"]
                pt["display_insurance_status"] = fo["insurance_status"]
                pt["insurance_status_label"] = fo["insurance_label"]
                pt["display_insurance_label"] = fo["insurance_label"]
                pt["origin_port_norm"] = origin
                pt["origin_port"] = fo["origin_port"]
                pt["origin_port_label_zh"] = fo["origin_port_label_zh"]
                pt["dest_port"] = fo["dest_port"]
                pt["dest_market_or_port_norm"] = dest_k
                pt["dest_port_label_zh"] = fo["dest_port_label_zh"] or ("-" if term in ("FOB", "EXW") else dest_k)
                pt["exact_spec_key"] = spec_k
                pt["tonnage_class"] = ton_k
                pt["tonnage_basis"] = ton_k
                pt["tonnage_label_zh"] = fo["tonnage_label_zh"]
                pt["packaging_norm"] = pack
                pt["packaging_label_zh"] = fo["packaging_label_zh"]
                pt["valid_until"] = fo.get("valid_until") or r.get("valid_until")
                groups[(cp, spec_k, ton_k, term, origin, dest_k, pack, cur, unit)].append(pt)
                emitted_any = True
            if not emitted_any:
                excluded.append({"id": rid, "date": str(r.get("date") or ""), "product": str(r.get("product") or ""), "reason": "；".join(_dedupe_exclusion_reasons(opt_excl) or ["无符合可比条件的单一数值方案"])})
            continue

        # Default (unfiltered) path: strict binding check on canonical selected_price_option_id
        sel_opt = _resolve_selected_price_option(r)
        if sel_opt is None:
            reasons.append("缺少唯一 selected_price_option_id 绑定")
        else:
            if str(sel_opt.get("term") or "") != str(r.get("primary_incoterm") or ""):
                reasons.append("主术语与 selected_price_option 术语不一致")
            if str(sel_opt.get("currency") or "") != str(r.get("currency") or "USD"):
                reasons.append("币种与 selected_price_option 不一致")
            if str(sel_opt.get("unit") or "") != str(r.get("unit_basis") or "USD/MT"):
                reasons.append("计价单位与 selected_price_option 不一致")
            if "amount" not in sel_opt or sel_opt.get("amount") in (None, ""):
                reasons.append("所选价格方案仅为区间价，无单一数值点")
            elif str(r.get("currency") or "USD").upper() == "USD":
                opt_dec = _to_decimal(sel_opt.get("amount"))
                rec_dec = _to_decimal(r.get("price_usd_mt"))
                if opt_dec is None or rec_dec is None:
                    reasons.append(f"USD 金额无法解析（opt={sel_opt.get('amount')}, price_usd_mt={r.get('price_usd_mt')}）")
                elif opt_dec != rec_dec:
                    reasons.append(f"USD 金额错绑（opt={sel_opt['amount']} != price_usd_mt={r.get('price_usd_mt')}）")

        deduped = _dedupe_exclusion_reasons(reasons)
        if deduped:
            excluded.append({"id": rid, "date": str(r.get("date") or ""), "product": str(r.get("product") or ""), "reason": "；".join(deduped)})
            continue

        cp = str(r.get("canonical_product") or "").strip()
        spec_k = str(r.get("exact_spec_key") or r.get("grade_bucket") or "").strip()
        ton_k = str(r.get("tonnage_class") or r.get("tonnage_basis") or "").strip()
        term = str(r.get("primary_incoterm") or "").strip()
        origin = str(r.get("origin_port_norm") or "").strip()
        dest_k = str(r.get("dest_market_or_port_norm") or r.get("dest_port_norm") or "").strip()
        pack = str(r.get("packaging_norm") or "").strip()
        cur = str(r.get("currency") or "").strip()
        unit = str(r.get("unit_basis") or "").strip()
        bad_dims = [
            f"{lbl}缺失/未明({val or '空'})"
            for lbl, val in [("产品", cp), ("精确规格", spec_k), ("装量级", ton_k), ("贸易术语", term), ("起运港", origin), ("目的市场/港", dest_k), ("包装", pack), ("币种", cur), ("计价单位", unit)]
            if val.lower() in _INVALID_DIM_TOKENS
        ]
        if bad_dims:
            excluded.append({"id": rid, "date": str(r.get("date") or ""), "product": str(r.get("product") or ""), "reason": "；".join(bad_dims)})
            continue

        pt = dict(r)
        opt_amt = _to_decimal(sel_opt.get("amount")) if sel_opt else _to_decimal(r.get("price_usd_mt"))
        pt["price_exact"] = _decimal_exact_str(opt_amt)
        pt["price_numeric"] = float(opt_amt) if opt_amt is not None else 0.0
        pt["price_display_label"] = _fmt_price_val(opt_amt, cur)
        groups[(cp, spec_k, ton_k, term, origin, dest_k, pack, cur, unit)].append(pt)

    out: list[dict[str, Any]] = []
    for (cp, spec_k, ton_k, term, origin, dest_k, pack, cur, unit), rows in groups.items():
        rows_sorted = sorted(rows, key=lambda x: (str(x.get("date") or ""), str(x.get("id") or "")))
        distinct_dates = len({str(x.get("date") or "")[:10] for x in rows_sorted if str(x.get("date") or "").strip()})
        if distinct_dates >= 3:
            series_kind, series_kind_label, has_line, is_trend = "comparable_trend", "同口径趋势（≥3 期）", True, True
            line_note = ""
        elif distinct_dates == 2:
            series_kind, series_kind_label, has_line, is_trend = "historical_comparison", "同口径 2 点历史对照（非趋势）", True, False
            line_note = "仅 2 个同口径日期样本：以虚线作历史对照，不构成价格趋势结论"
        else:
            series_kind, series_kind_label, has_line, is_trend = "historical_anchor", "单期历史锚点（不连线）", False, False
            line_note = "按 9 个跨记录可比字段及当前活动方案绑定校验，同口径仅 1 个日期样本，不连线（同日重复/修订不增加期数）"
        out.append({
            "series_key": f"{cp}|{spec_k}|{ton_k}|{term}|{origin}|{dest_k}|{pack}|{cur}|{unit}",
            "canonical_product": cp,
            "product_label": PRODUCT_LABELS_ZH.get(cp, cp),
            "grade_bucket": str(rows_sorted[0].get("grade_bucket") or spec_k),
            "exact_spec_key": spec_k,
            "tonnage_class": ton_k,
            "primary_incoterm": term,
            "origin_port_norm": origin,
            "dest_market_or_port_norm": dest_k,
            "packaging_norm": pack,
            "currency": cur,
            "unit_basis": unit,
            "point_count": len(rows_sorted),
            "distinct_date_count": distinct_dates,
            "series_kind": series_kind,
            "series_kind_label": series_kind_label,
            "has_line": has_line,
            "is_trend": is_trend,
            "line_note": line_note,
            "date_min": str(rows_sorted[0].get("date") or ""),
            "date_max": str(rows_sorted[-1].get("date") or ""),
            "points": rows_sorted,
        })
    out.sort(key=lambda g: (0 if g["is_trend"] else (1 if g["has_line"] else 2), -g["distinct_date_count"], g["series_key"]))
    return out, excluded


def query_quotes_and_freight(
    raw_snapshot: dict[str, Any],
    *,
    product: str = "",
    region: str = "",
    shipping_mode: str = "",
    record_nature: str = "",
    incoterm: str = "",
    packaging: str = "",
    tonnage: str = "",
    include_archived: bool = True,
    scope_type: str = "all",
    offset: int = 0,
    limit: int = 60,
    today: Optional[dt.date] = None,
) -> dict[str, Any]:
    """Run normalized bilingual option-first quote/freight query with full pagination metadata."""
    safe_scope = (scope_type or "all").strip().lower()
    if safe_scope not in ("all", "products", "freight"):
        safe_scope = "all"
    safe_offset = max(0, int(offset or 0))
    safe_limit = max(1, min(200, int(limit or 60)))

    p_raw = (product or "").strip()
    r_raw = (region or "").strip()
    sm_raw = (shipping_mode or "").strip()
    rn_raw = (record_nature or "").strip().lower()
    inc_raw = (incoterm or "").strip().upper()
    pkg_raw = (packaging or "").strip()
    ton_raw = (tonnage or "").strip()

    canon_prod, raw_left_tokens, prod_recognized = _normalize_product_with_tokens(p_raw)
    grade_tokens, q_pkg_tokens, q_ton_tokens = _extract_qualifiers(raw_left_tokens)
    if pkg_raw:
        _, extra_pkg, _ = _extract_qualifiers([pkg_raw])
        q_pkg_tokens = list(dict.fromkeys(q_pkg_tokens + extra_pkg))
    if ton_raw:
        m_t = re.search(r"(\d+(?:\.\d+)?)", ton_raw)
        if m_t and m_t.group(1) not in q_ton_tokens:
            q_ton_tokens.append(m_t.group(1))

    reg_tokens, reg_recognized, reg_note = _normalize_region_or_port(r_raw)
    mode_list, mode_recognized, mode_note = _normalize_shipping_mode(sm_raw)

    if sm_raw and not mode_recognized:
        return {
            "ok": False,
            "error_code": "INVALID_SHIPPING_MODE",
            "message": mode_note,
            "allowed_values": ALLOWED_SHIPPING_MODES,
        }

    recs_all = annotate_quote_staleness(raw_snapshot.get("records") or [], date_field="date", today=today)
    lanes_all = annotate_quote_staleness(raw_snapshot.get("freight_lanes") or [], date_field="quote_date", today=today)

    recs_all.sort(key=lambda x: (str(x.get("date") or ""), str(x.get("id") or "")), reverse=True)
    lanes_all.sort(key=lambda x: (str(x.get("quote_date") or ""), str(x.get("id") or "")), reverse=True)

    total_unfiltered_products = len(recs_all)
    total_unfiltered_freight = len(lanes_all)
    date_anomaly_products = sum(1 for x in recs_all if x.get("date_anomaly"))
    date_anomaly_freight = sum(1 for x in lanes_all if x.get("date_anomaly"))

    for r in recs_all:
        r.setdefault("source_ref", f"ledger:quote_freight_ledger.yaml#{r.get('id','')}")
        nat = str(r.get("record_nature") or "")
        r["record_nature_label"] = RECORD_NATURE_LABEL_ZH.get(nat, "未分类")
        r["insurance_status_label"] = INSURANCE_STATUS_LABEL_ZH.get(str(r.get("insurance_status") or ""), "未记录")
        r["verification_status_label"] = VERIFICATION_STATUS_LABEL_ZH.get(str(r.get("verification_status") or ""), "历史记录（待查）")
        out_stage = str(r.get("outbound_stage") or (
            "not_our_quote" if nat == "buyer_target" else str(r.get("send_status") or "group_record_send_unverified")
        ))
        cust_fb = str(r.get("customer_feedback_status") or (
            "buyer_target_received" if nat == "buyer_target" else "none"
        ))
        r["outbound_stage"] = out_stage
        r["outbound_stage_label"] = OUTBOUND_STAGE_LABEL_ZH.get(out_stage, "群内历史记录（发送待查）")
        r["customer_feedback_status"] = cust_fb
        r["customer_feedback_label"] = CUSTOMER_FEEDBACK_LABEL_ZH.get(cust_fb, "暂无客户反馈记录")
        r["send_status"] = out_stage
        r["send_status_label"] = r["outbound_stage_label"]
        r["send_confirmed"] = out_stage == "sent_confirmed"
        raw_opts = [o for o in (r.get("price_options") or []) if isinstance(o, dict)]
        _bind_display_from_matched_options(r, raw_opts, has_active_filter=False)

    for l in lanes_all:
        l.setdefault("source_ref", f"ledger:quote_freight_ledger.yaml#{l.get('id','')}")
        l["shipping_mode_label"] = SHIPPING_MODE_LABELS_ZH.get(str(l.get("shipping_mode") or ""), str(l.get("shipping_mode_label") or "未分类"))
        rk = str(l.get("record_kind") or "")
        l["record_kind_label"] = FREIGHT_KIND_LABEL_ZH.get(rk, rk or "未分类")
        l["is_rejected"] = rk == "rejected_option"
        l.setdefault("lane_key", l.get("corridor_key") or l.get("id"))

    recs = list(recs_all)
    lanes = list(lanes_all)
    if not include_archived:
        recs = [x for x in recs if bool(x.get("is_within_30d")) and not x.get("date_anomaly")]
        lanes = [x for x in lanes if bool(x.get("is_within_30d")) and not x.get("date_anomaly")]

    freight_not_product_linked = False
    if p_raw:
        if canon_prod:
            recs = [x for x in recs if x.get("canonical_product") == canon_prod]
        else:
            pl = p_raw.lower()
            recs = [
                x for x in recs
                if pl in f"{x.get('product','')} {x.get('grade_spec','')} {x.get('exact_spec_key','')} {x.get('notes_zh','')}".lower()
            ]
        if safe_scope == "all":
            freight_not_product_linked = True

    if rn_raw and rn_raw not in ("all", "全部"):
        _rn_equiv = {
            "historical_outbound_quote": ("historical_quote_record", "historical_outbound_quote"),
            "historical_quote_record": ("historical_quote_record", "historical_outbound_quote"),
            "revised_quote": ("revised_quote_record", "revised_quote"),
            "revised_quote_record": ("revised_quote_record", "revised_quote"),
        }.get(rn_raw, (rn_raw,))
        recs = [x for x in recs if str(x.get("record_nature") or "").lower() in _rn_equiv]

    has_active_option_filter = bool(
        (inc_raw and inc_raw not in ("ALL", "全部"))
        or (r_raw and r_raw.lower() not in ("all", "全部"))
        or grade_tokens
        or q_pkg_tokens
        or q_ton_tokens
    )
    eff_inc = "" if inc_raw in ("", "ALL", "全部") else inc_raw
    eff_reg_tokens = [] if r_raw.lower() in ("", "all", "全部") else reg_tokens

    if has_active_option_filter:
        filtered_recs: list[dict[str, Any]] = []
        for x in recs:
            raw_opts = [o for o in (x.get("price_options") or []) if isinstance(o, dict)]
            if raw_opts:
                matched_opts = _filter_options_for_record(
                    x,
                    inc_u=eff_inc,
                    reg_tokens=eff_reg_tokens,
                    grade_tokens=grade_tokens,
                    pkg_tokens=q_pkg_tokens,
                    ton_tokens=q_ton_tokens,
                )
                if not matched_opts:
                    continue
                xc = dict(x)
                _bind_display_from_matched_options(xc, matched_opts, has_active_filter=True)
                filtered_recs.append(xc)
            else:
                if eff_inc and str(x.get("primary_incoterm") or "").upper() != eff_inc:
                    continue
                if eff_reg_tokens and not _record_matches_region(x, eff_reg_tokens, r_raw.lower(), is_lane=False):
                    continue
                if grade_tokens:
                    blob = f"{x.get('product','')} {x.get('grade_spec','')} {x.get('exact_spec_key','')} {x.get('grade_bucket','')}"
                    if not all(_match_text_tok(blob, t) for t in grade_tokens):
                        continue
                if q_pkg_tokens and not _opt_matches_pkg({"packaging": x.get("packaging_norm", ""), "spec": x.get("grade_spec", "")}, q_pkg_tokens):
                    continue
                if q_ton_tokens and not _opt_matches_ton({"tonnage": x.get("tonnage_class", "")}, q_ton_tokens):
                    continue
                filtered_recs.append(x)
        recs = filtered_recs

    if r_raw and r_raw.lower() not in ("all", "全部"):
        lanes = [x for x in lanes if _record_matches_region(x, reg_tokens, r_raw.lower(), is_lane=True)]

    if mode_list:
        lanes = [l for l in lanes if str(l.get("shipping_mode") or "") in mode_list]

    if safe_scope == "products":
        lanes = []
    elif safe_scope == "freight":
        recs = []

    prod_total = len(recs)
    lane_total = len(lanes)
    # Clamp offset safely only if caller passed >= total? Keep deterministic slice so cursor checks work; Web clamps UI page!
    prod_page = recs[safe_offset : safe_offset + safe_limit]
    lane_page = lanes[safe_offset : safe_offset + safe_limit]

    match_notes: list[str] = []
    if reg_note:
        match_notes.append(reg_note)
    if mode_note:
        match_notes.append(mode_note)
    if p_raw and not prod_recognized and prod_total == 0:
        match_notes.append(f"未识别产品词 `{p_raw}`；请使用中文品名或缩写（如 SiC / DBM / FM / CCM / TA / M70 / 熔融石英 / 焦宝石）。")
    if r_raw and not reg_recognized and prod_total == 0 and lane_total == 0:
        match_notes.append(f"未识别区域/港口 `{r_raw}`；可选已收录区域：{', '.join(ALLOWED_AVAILABLE_REGIONS)}。")
    if freight_not_product_linked:
        match_notes.append("说明：物流线路按航线/运输方式建账，不与特定产品绑定。以下物流表为当前区域/运输方式参考，请勿默认视作该产品专属运费。")

    match_status = "matched"
    if prod_total == 0 and lane_total == 0:
        match_status = "unknown_filter_value" if ((p_raw and not prod_recognized) or (r_raw and not reg_recognized)) else "empty_valid_filter"
    elif "eu27" in reg_tokens:
        match_status = "eu27_strict_filtered"
    elif reg_note:
        match_status = "region_broad_expanded"

    comp_groups, excluded_from_chart = build_comparable_groups_with_exclusions(recs, use_active_option=True)
    as_of_date = (today.isoformat() if today else str(raw_snapshot.get("as_of_date") or dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date().isoformat()))
    return {
        "ok": True,
        "scope_type": safe_scope,
        "match_status": match_status,
        "match_notes": match_notes,
        "normalized_filters": {
            "product_input": p_raw,
            "canonical_product": canon_prod or "",
            "grade_tokens": grade_tokens,
            "packaging_tokens": q_pkg_tokens,
            "tonnage_tokens": q_ton_tokens,
            "region_input": r_raw,
            "region_tokens": reg_tokens,
            "shipping_mode_input": sm_raw,
            "shipping_modes": mode_list,
            "record_nature": rn_raw,
            "incoterm": inc_raw,
            "include_archived": include_archived,
        },
        "freight_not_product_linked": freight_not_product_linked,
        "total_unfiltered_products": total_unfiltered_products,
        "total_unfiltered_freight": total_unfiltered_freight,
        "date_anomaly_products": date_anomaly_products,
        "date_anomaly_freight": date_anomaly_freight,
        "updated_at": str(raw_snapshot.get("updated_at") or ""),
        "generated_at": str(raw_snapshot.get("generated_at") or ""),
        "as_of_date": as_of_date,
        "as_of_timezone": "Asia/Shanghai",
        "chart_scope_disclaimer": "仅反映本公司脱敏历史报价记录（非市场行情大盘）；含不同起运港、包装、粒段、币种或未证实对客实盘之记录已拆组或移出折线。",
        "products": {
            "total": prod_total,
            "returned": len(prod_page),
            "offset": safe_offset,
            "limit": safe_limit,
            "has_more": (safe_offset + len(prod_page)) < prod_total,
            "next_cursor": (safe_offset + safe_limit) if (safe_offset + len(prod_page)) < prod_total else None,
            "items": prod_page,
            "comparable_groups": comp_groups,
            "excluded_from_chart": excluded_from_chart,
        },
        "freight": {
            "total": lane_total,
            "returned": len(lane_page),
            "offset": safe_offset,
            "limit": safe_limit,
            "has_more": (safe_offset + len(lane_page)) < lane_total,
            "next_cursor": (safe_offset + safe_limit) if (safe_offset + len(lane_page)) < lane_total else None,
            "items": lane_page,
        },
        "available_shipping_modes": SHIPPING_MODE_LABELS_ZH,
        "available_regions": ALLOWED_AVAILABLE_REGIONS,
    }


def calculate_cif_per_mt(
    *,
    fob_per_mt: float,
    net_mt: float,
    ocean_per_container: Optional[float] = None,
    insurance_per_container: Optional[float] = None,
    surcharges_per_container: float = 0.0,
    all_in_freight_per_container: Optional[float] = None,
    freight_includes_insurance: bool = False,
    freight_currency: str = "USD",
) -> dict[str, Any]:
    """Deterministic CIF-per-MT calculator rejecting double-insurance, missing insurance, zero MT, or FX mismatch."""
    cur = (freight_currency or "USD").strip().upper()
    if cur != "USD":
        return {"ok": False, "error_code": "NEEDS_VERIFICATION", "reason": f"币种不一致（{cur} vs USD），禁止直接相加"}
    try:
        mt = Decimal(str(net_mt))
        fob = Decimal(str(fob_per_mt))
    except InvalidOperation:
        return {"ok": False, "error_code": "NEEDS_VERIFICATION", "reason": "无效的 FOB 或装量数值"}
    if mt <= 0 or fob < 0:
        return {"ok": False, "error_code": "NEEDS_VERIFICATION", "reason": "装柜净重必须 > 0 且 FOB 单价不可为负"}

    if all_in_freight_per_container is not None:
        if freight_includes_insurance and insurance_per_container is not None:
            return {"ok": False, "error_code": "NEEDS_VERIFICATION", "reason": "全包海运费已含保险，同时传入独立保险费会重复计费"}
        if (not freight_includes_insurance) and insurance_per_container is None:
            return {"ok": False, "error_code": "NEEDS_VERIFICATION", "reason": "缺少保险费口径，须核实是否含保"}
        total_fr = Decimal(str(all_in_freight_per_container)) + (Decimal(str(insurance_per_container)) if (not freight_includes_insurance and insurance_per_container is not None) else Decimal("0"))
    else:
        if ocean_per_container is None or insurance_per_container is None:
            return {"ok": False, "error_code": "NEEDS_VERIFICATION", "reason": "分项模式须同时明确海运费与独立保险费（禁止默认 0）"}
        total_fr = Decimal(str(ocean_per_container)) + Decimal(str(insurance_per_container)) + Decimal(str(surcharges_per_container or 0))

    cif = (fob + total_fr / mt).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {
        "ok": True,
        "cif_per_mt": float(cif),
        "cif_exact": str(cif),
        "freight_per_mt": float((total_fr / mt).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "total_freight_container_usd": float(total_fr),
        "currency": "USD",
    }
