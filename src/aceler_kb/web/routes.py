"""Web routes for the Hong Kong public read-only cockpit (/app + /api/v1/*)."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import io
import logging
import math
import mimetypes
import re
import time
import zipfile
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlparse

from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from aceler_kb.auth import AuthStore
from aceler_kb.models import UserRecord
from aceler_kb.personalizer import personalize_template_bytes
from aceler_kb.search import KBRepository
from aceler_kb.web.markdown_render import render_markdown
from aceler_kb.web.prompts import COUNTRY_GROUPS, DOC_TYPES, PRODUCTS_19, QUICK_PRESETS, build_codex_prompt
from aceler_kb.quotes_query import query_quotes_and_freight
from aceler_kb.web.snapshots import annotate_quote_staleness, load_media_manifest, load_snapshot, load_styles

SESSION_COOKIE = "aceler_session"
SESSION_MAX_AGE = 7 * 86400
_RL_LOGGER = logging.getLogger("aceler_kb.rate_limit")


def _req_id(request: Request) -> str:
    return str(getattr(request.state, "request_id", "") or "")

_WEB_DIR = Path(__file__).resolve().parent
_TEMPLATES_DIR = _WEB_DIR / "templates"
_STATIC_DIR = _WEB_DIR / "static"
_CONFIG_DIR = _WEB_DIR.parents[2] / "config"

_CODEX_KIT_DIR = _WEB_DIR.parent / "codex_kit"

_SCOPE_LABELS = {
    "sop": "团队 SOP",
    "company": "公司制度与产品卡",
    "feishu": "飞书业务沉淀",
    "pricing_experience": "报价与物流实战经验",
    "playbook": "实战打法与避雷",
    "tech_refs": "内部技术参数底稿",
    "assets": "文件正文索引",
}

_PRODUCT_FAMILY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("碳化硅系", ("sic", "碳化硅", "silicon carbide")),
    ("刚玉与尖晶石系", ("tabular", "板状刚玉", "wfa", "bfa", "mullite", "莫来石", "spinel", "尖晶石")),
    ("镁质系", ("dbm", "fm", "ccm", "镁", "magnes")),
    ("矾土焦宝石与石英系", ("bauxite", "矾土", "chamotte", "焦宝石", "fused silica", "熔融石英", "microsilica", "微硅粉")),
    ("其他特种品", ("graphite", "石墨", "电极", "brick", "耐火砖", "crucible", "坩埚", "fiber", "纤维", "捣打料")),
]

_PRODUCT_CLUSTER_META: dict[str, dict[str, str]] = {
    "碳化硅系": {"label": "碳化硅系 (SiC)", "sub": "黑/绿碳化硅 · 冶金 88–90 / 磨料 97–98.5%"},
    "镁质系": {"label": "镁质系 (DBM / FM / CCM)", "sub": "重烧 90–97 · 电熔 FM97 · 轻烧 CCM85"},
    "刚玉与尖晶石系": {"label": "刚玉与尖晶石系", "sub": "板状刚玉 TA · 电熔莫来石 M70 · 尖晶石"},
    "矾土焦宝石与石英系": {"label": "矾土、焦宝石与石英系", "sub": "铝矾土 · 焦宝石 · 熔融石英 · 微硅粉"},
    "其他特种品": {"label": "其他特种品", "sub": "石墨电极 · 特种耐火砖"},
}

_FREIGHT_GROUPS: list[tuple[str, str, tuple[str, ...]]] = [
    ("全部", "全部物流", ()),
    ("fcl_group", "整柜海运 (FCL)", ("fcl",)),
    ("non_fcl_sea", "非整柜海运 (件杂 / 拼箱)", ("breakbulk", "lcl")),
    ("land_express", "铁路 / 快递 / 空运港杂", ("rail_truck", "courier", "air_ddp")),
]

_SHIPPING_MODES: list[tuple[str, str]] = [
    ("全部", "全部方式"),
    ("fcl", "整柜集装箱 (20'/40'GP)"),
    ("breakbulk", "件杂货 / 散杂船"),
    ("lcl", "海运拼箱 LCL"),
    ("courier", "国际快递 / 寄样"),
    ("rail_truck", "铁路与陆运"),
    ("air_ddp", "空运与目的港杂费"),
]


def _classify_kb_hierarchy(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build clean KB navigation: 21 product cards flat (P01-P21), tech_refs #2, then rules/feishu/playbook."""
    buckets: dict[str, dict[str, list[dict[str, Any]]]] = {
        "products": {"21 品产品卡 (P01–P21)": []},
        "tech_refs": {"35 份历史技术底稿（仅查数）": []},
        "company_rules": {"核心制度与主体": [], "供应链与术语 FAQ": [], "团队 SOP": []},
        "feishu": {"产品与询价": [], "市场开发": [], "分区域案例": [], "规则与索引": []},
        "playbook": {"打法与避雷": [], "报价与物流实战经验": []},
    }
    for d in docs:
        did = str(d.get("doc_id") or "")
        sc = str(d.get("scope") or "")
        if sc == "assets":
            continue
        if sc == "sop":
            buckets["company_rules"]["团队 SOP"].append(d)
        elif sc == "pricing_experience":
            buckets["playbook"]["报价与物流实战经验"].append(d)
        elif sc == "company":
            if "03_产品卡/" in did:
                buckets["products"]["21 品产品卡 (P01–P21)"].append(d)
            elif any(k in did for k in ("00_公司主体", "01_口径", "02_产品总表", "03_优势", "README")):
                buckets["company_rules"]["核心制度与主体"].append(d)
            else:
                buckets["company_rules"]["供应链与术语 FAQ"].append(d)
        elif sc == "feishu":
            if "产品与报价/" in did:
                buckets["feishu"]["产品与询价"].append(d)
            elif "市场与客户/" in did:
                buckets["feishu"]["市场开发"].append(d)
            elif "客户与案例/" in did:
                buckets["feishu"]["分区域案例"].append(d)
            else:
                buckets["feishu"]["规则与索引"].append(d)
        elif sc == "playbook":
            buckets["playbook"]["打法与避雷"].append(d)
        elif sc == "tech_refs":
            buckets["tech_refs"]["35 份历史技术底稿（仅查数）"].append(d)

    # Sort P01..P21 strictly by numeric filename prefix
    buckets["products"]["21 品产品卡 (P01–P21)"].sort(
        key=lambda x: str(x.get("doc_id") or "").rsplit("/", 1)[-1]
    )

    defs = [
        ("products", "产品卡"),
        ("tech_refs", "内部技术参数底稿"),
        ("company_rules", "公司制度与规则"),
        ("feishu", "飞书业务沉淀"),
        ("playbook", "实战打法与避雷"),
    ]
    sections: list[dict[str, Any]] = []
    for key, label in defs:
        subs = [
            {"key": f"{key}_{i}", "label": slabel, "docs": sdocs}
            for i, (slabel, sdocs) in enumerate(buckets[key].items())
            if sdocs
        ]
        if subs:
            sections.append(
                {
                    "key": key,
                    "label": label,
                    "count": sum(len(s["docs"]) for s in subs),
                    "subgroups": subs,
                }
            )
    return sections


def _classify_product_cluster(rec: dict[str, Any]) -> str:
    blob = f"{rec.get('product','')} {rec.get('grade_spec','')}".lower()
    for fname, kws in _PRODUCT_FAMILY_KEYWORDS:
        if any(k in blob for k in kws):
            return fname
    return "其他特种品"


def _match_product_family(rec: dict[str, Any], family: str) -> bool:
    if not family or family == "全部":
        return True
    return _classify_product_cluster(rec) == family


def _build_sparkline_svg(vals: list[int]) -> tuple[str, list[dict[str, float]]]:
    """Compute inline SVG polyline points (viewBox 0 0 100 28) for real multi-date series."""
    if len(vals) < 2:
        return "", []
    lo, hi = min(vals), max(vals)
    span = (hi - lo) if hi > lo else 1
    pts: list[str] = []
    dots: list[dict[str, float]] = []
    n = len(vals)
    for i, v in enumerate(vals):
        x = round(6.0 + (88.0 * i / (n - 1)), 1)
        y = round(23.0 - (18.0 * (v - lo) / span), 1) if hi > lo else 14.0
        pts.append(f"{x},{y}")
        dots.append({"x": x, "y": y})
    return " ".join(pts), dots


def _build_product_trend_cards(recs_all: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build 5 honest executive summary cards with real multi-date trendlines where data exists."""
    grouped: dict[str, list[dict[str, Any]]] = {k: [] for k, _ in _PRODUCT_FAMILY_KEYWORDS}
    for r in recs_all:
        ck = _classify_product_cluster(r)
        grouped.setdefault(ck, []).append(r)

    def _series_info(items: list[dict[str, Any]], label: str) -> Optional[dict[str, Any]]:
        dated = sorted(
            [it for it in items if int(it.get("price_usd_mt") or 0) > 0 and it.get("date")],
            key=lambda x: str(x["date"]),
        )
        # Aggregate per exact date using average so same-day multi-grade quotes plot cleanly
        by_day: dict[str, list[int]] = {}
        for it in dated:
            d = str(it["date"])[:10]
            by_day.setdefault(d, []).append(int(it["price_usd_mt"]))
        if len(by_day) < 2:
            return None
        days = sorted(by_day.keys())
        vals = [round(sum(by_day[d]) / len(by_day[d])) for d in days]
        first_v, last_v = vals[0], vals[-1]
        pct = round((last_v - first_v) * 100.0 / first_v) if first_v > 0 else 0
        pts, dots = _build_sparkline_svg(vals)
        direction = "up" if pct >= 5 else ("down" if pct <= -5 else "flat")
        return {
            "label": label,
            "span": f"{days[0][5:].replace('-', '/')} ${first_v:,} → {days[-1][5:].replace('-', '/')} ${last_v:,}",
            "pct": pct,
            "direction": direction,
            "badge": f"{'+' if pct > 0 else ''}{pct}% {'▲' if direction == 'up' else ('▼' if direction == 'down' else '≈')}",
            "svg_points": pts,
            "svg_dots": dots,
        }

    cards: list[dict[str, Any]] = []
    for ck, _ in _PRODUCT_FAMILY_KEYWORDS:
        items = grouped.get(ck, [])
        meta = _PRODUCT_CLUSTER_META[ck]
        prices = [int(r.get("price_usd_mt") or 0) for r in items if int(r.get("price_usd_mt") or 0) > 0]
        dates = sorted([str(r.get("date") or "") for r in items if r.get("date")])
        lo, hi = (min(prices), max(prices)) if prices else (0, 0)
        range_label = f"${lo:,}" if lo == hi else f"${lo:,} – ${hi:,}"

        trends: list[dict[str, Any]] = []
        if ck == "矾土焦宝石与石英系":
            baux86 = [r for r in items if "bauxite" in str(r.get("product", "")).lower() and "86" in str(r.get("grade_spec", ""))]
            si_b = [r for r in items if "fused silica" in str(r.get("product", "")).lower() and "b" in str(r.get("grade_spec", "")).lower()]
            t1 = _series_info(baux86, "铝矾土 86%")
            t2 = _series_info(si_b, "熔融石英 B 级")
            if t1:
                trends.append(t1)
            if t2:
                trends.append(t2)
        elif ck == "碳化硅系":
            sic90p = [r for r in items if any(k in f"{r.get('grade_spec','')}".lower() for k in ("90", "97", "98", "fepa"))]
            t1 = _series_info(sic90p, "黑 SiC (90–98.5%)")
            if t1:
                trends.append(t1)
        elif ck == "镁质系":
            ccm = [r for r in items if "ccm" in str(r.get("product", "")).lower()]
            t1 = _series_info(ccm, "轻烧镁 CCM 85%")
            if t1:
                trends.append(t1)
        elif ck == "刚玉与尖晶石系":
            sp = [r for r in items if "spinel" in str(r.get("product", "")).lower()]
            t1 = _series_info(sp, "电熔尖晶石")
            if t1:
                trends.append(t1)

        primary = trends[0] if trends else None
        secondary_note = trends[1] if len(trends) > 1 else None
        cards.append(
            {
                "key": ck,
                "label": meta["label"],
                "sub": meta["sub"],
                "count": len(items),
                "latest_date": dates[-1] if dates else "—",
                "range_label": range_label if prices else "—",
                "primary_trend": primary,
                "secondary_trend": secondary_note,
            }
        )
    return cards


def _build_fcl_route_bars(freight_all: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract clean 20'GP FCL route comparison bars sorted ascending by USD/20'GP.
    Uses live valid_expired (never hardcoded date cutoffs) and excludes rejected/rule rows."""
    bars: list[dict[str, Any]] = []
    for f in freight_all:
        if f.get("shipping_mode") != "fcl":
            continue
        if f.get("record_kind") in ("rejected_option", "rule_or_guidance"):
            continue
        pdisp = str(f.get("price_display") or f.get("usd_per_container") or "")
        m = re.search(r"\$([0-9][0-9,]{2,5})", pdisp)
        if not m:
            continue
        usd = int(m.group(1).replace(",", ""))
        if not (1000 <= usd <= 20000):
            continue
        dest = str(f.get("dest_region") or "").strip()
        short_dest = re.sub(r"\s*\(.*?\)", "", dest).strip()
        if "基本港" in short_dest:
            short_dest = short_dest.replace("基本港", "").strip()
        date_s = str(f.get("quote_date") or "")[:10]
        is_derived = f.get("record_kind") == "reverse_derived"
        valid_expired = bool(f.get("valid_expired"))
        is_hist = is_derived or ("历史" in pdisp) or ("待核" in pdisp) or valid_expired
        route_lbl = f"{short_dest}（反推）" if is_derived else f"{short_dest}"
        bars.append(
            {
                "route": route_lbl,
                "origin": str(f.get("origin_port") or ""),
                "date": date_s[5:].replace("-", "/") if len(date_s) >= 10 else date_s,
                "usd": usd,
                "usd_label": f"${usd:,}",
                "is_hist": is_hist,
                "valid_expired": valid_expired,
                "valid_until": str(f.get("valid_until") or ""),
                "stale_label": str(f.get("stale_label") or ""),
                "record_kind_label": str(f.get("record_kind_label") or ""),
            }
        )
    bars.sort(key=lambda x: x["usd"])
    mx = max([b["usd"] for b in bars] + [1])
    for b in bars:
        b["pct"] = round(b["usd"] * 100.0 / mx, 1)
    return bars


def _compute_axis_ticks(vals: list[int | float], y_top: float = 28.0, y_bot: float = 218.0) -> tuple[int, int, list[dict[str, Any]]]:
    """Compute crisp rounded Y-axis bounds and 5 horizontal tick lines."""
    raw_lo = int(math.floor(min(vals)))
    raw_hi = int(math.ceil(max(vals)))
    step_base = 500 if raw_hi >= 2500 else (200 if raw_hi >= 1000 else (100 if raw_hi >= 400 else 50))
    lo = max(0, (raw_lo // step_base) * step_base - step_base)
    hi = ((raw_hi + step_base - 1) // step_base) * step_base + step_base
    if hi <= lo:
        hi = lo + step_base * 2
    ticks = []
    for i in range(5):
        v = round(lo + (hi - lo) * i / 4)
        y = round(y_bot - (y_bot - y_top) * (i / 4), 1)
        ticks.append({"y": y, "label": f"${v:,}"})
    return lo, hi, ticks


def _compute_date_axis(all_dates: list[str], x_left: float = 64.0, x_right: float = 720.0) -> tuple[dt.date, dt.date, int, list[dict[str, Any]]]:
    parsed = sorted(dt.date.fromisoformat(d[:10]) for d in all_dates if len(d) >= 10)
    min_d, max_d = parsed[0], parsed[-1]
    if min_d == max_d:
        min_d = min_d - dt.timedelta(days=10)
        max_d = max_d + dt.timedelta(days=10)
    else:
        pad = max(3, (max_d - min_d).days // 18)
        min_d = min_d - dt.timedelta(days=pad)
        max_d = max_d + dt.timedelta(days=pad)
    span_d = max(1, (max_d - min_d).days)
    # 5 evenly spaced readable date ticks (include 2-digit year whenever spanning calendar years!)
    cross_year = min_d.year != max_d.year
    fmt = "%y/%m/%d" if cross_year else "%m/%d"
    x_ticks = []
    for i in range(5):
        dd = min_d + dt.timedelta(days=round(span_d * i / 4))
        x = round(x_left + (x_right - x_left) * (i / 4), 1)
        x_ticks.append({"x": x, "label": dd.strftime(fmt)})
    return min_d, max_d, span_d, x_ticks


def _place_svg_labels(
    points: list[dict[str, Any]],
    *,
    label_key: str,
    x_min: float,
    x_max: float,
    y_min: float,
    y_max: float,
    font_size: float = 10.5,
) -> None:
    """Deterministically place SVG text labels with 2D AABB collision avoidance against dots and labels."""
    if not points:
        return

    def _est_width(text: str) -> float:
        return sum(font_size * (1.05 if ord(c) > 127 else 0.62) for c in text) + 6.0

    def _intersects(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
        return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])

    dot_boxes = [
        (float(p["x"]) - 8.5, float(p["y"]) - 8.5, float(p["x"]) + 8.5, float(p["y"]) + 8.5)
        for p in points
    ]
    placed_boxes: list[tuple[float, float, float, float]] = []

    order = sorted(
        range(len(points)),
        key=lambda i: (0 if points[i].get("_is_anchor") else 1, -float(points[i]["y"])),
    )

    for idx in order:
        pt = points[idx]
        text = str(pt.get(label_key) or "")
        if not text:
            pt["label_show"] = False
            continue
        px, py = float(pt["x"]), float(pt["y"])
        w = _est_width(text)
        candidates = (
            (px, py - 11.0, "middle"),
            (px, py + 18.0, "middle"),
            (px + 10.0, py + 4.0, "start"),
            (px - 10.0, py + 4.0, "end"),
            (px + 9.0, py - 9.0, "start"),
            (px - 9.0, py - 9.0, "end"),
            (px + 9.0, py + 16.0, "start"),
            (px - 9.0, py + 16.0, "end"),
        )
        chosen: tuple[float, float, str, tuple[float, float, float, float]] | None = None
        for lx, ly, anchor in candidates:
            if anchor == "middle":
                bx0, bx1 = lx - w / 2.0, lx + w / 2.0
            elif anchor == "start":
                bx0, bx1 = lx, lx + w
            else:
                bx0, bx1 = lx - w, lx
            by0, by1 = ly - font_size, ly + 3.0
            box = (bx0, by0, bx1, by1)
            if bx0 < x_min or bx1 > x_max or by0 < y_min or by1 > y_max:
                continue
            if any(_intersects(box, b) for b in placed_boxes):
                continue
            if any(_intersects(box, dot_boxes[j]) for j in range(len(points)) if j != idx):
                continue
            chosen = (lx, ly, anchor, box)
            break

        if chosen is not None:
            lx, ly, anchor, box = chosen
            pt["label_show"] = True
            pt["lx"] = round(lx, 1)
            pt["ly"] = round(ly, 1)
            pt["lanchor"] = anchor
            placed_boxes.append(box)
        else:
            pt["label_show"] = False
            pt["lx"] = round(px, 1)
            pt["ly"] = round(py - 11.0, 1)
            pt["lanchor"] = "middle"


def _build_product_chart_series(recs_all: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build Scheme 1A multi-grade time-axis SVG chart datasets for 6 main product tabs."""
    x_left, x_right, y_top, y_bot = 64.0, 720.0, 28.0, 218.0

    def _grade_sic(r: dict[str, Any]) -> tuple[str, str]:
        gs = str(r.get("grade_spec") or "").lower()
        if any(k in gs for k in ("97", "98", "fepa")):
            return ("磨料/工业级 97–98.5%", "#1b365d")
        if any(k in gs for k in ("88", "90")):
            return ("冶金级 88–90%", "#b45309")
        return ("浇注料细粉 ~81%", "#64748b")

    def _grade_mg(r: dict[str, Any]) -> tuple[str, str]:
        p = str(r.get("product") or "").lower()
        gs = str(r.get("grade_spec") or "").lower()
        if "fm" in p or "电熔" in p:
            return ("电熔镁 FM 97", "#1b365d")
        if "ccm" in p or "轻烧" in p:
            return ("轻烧镁 CCM 85", "#b45309")
        if "97" in gs:
            return ("重烧镁 DBM 97", "#0f766e")
        return ("重烧镁 DBM 89/90", "#64748b")

    def _grade_bax(r: dict[str, Any]) -> tuple[str, str]:
        p = str(r.get("product") or "").lower()
        gs = str(r.get("grade_spec") or "").lower()
        if "chamotte" in p or "焦宝石" in p:
            return ("焦宝石 42–45%", "#b45309")
        if "80" in gs:
            return ("铝矾土 80%", "#0f766e")
        return ("铝矾土 86%", "#1b365d")

    def _grade_si(r: dict[str, Any]) -> tuple[str, str]:
        p = str(r.get("product") or "").lower()
        if "microsilica" in p or "微硅" in p:
            return ("加密微硅粉 92/94", "#b45309")
        return ("熔融石英 B 级", "#1b365d")

    def _grade_al(r: dict[str, Any]) -> tuple[str, str]:
        p = str(r.get("product") or "").lower()
        if "spinel" in p or "尖晶石" in p:
            return ("电熔尖晶石", "#b45309")
        if "mullite" in p or "莫来石" in p:
            return ("电熔莫来石 M70", "#0f766e")
        return ("板状刚玉 TA", "#1b365d")

    def _grade_sp(r: dict[str, Any]) -> tuple[str, str]:
        p = str(r.get("product") or "").lower()
        if "graphite" in p or "石墨" in p:
            return ("石墨电极 UHP", "#1b365d")
        if "carbon additive" in p or "增碳剂" in p:
            return ("增碳剂 FC99%", "#0f766e")
        return ("镁砖 / 特种砖", "#b45309")

    def _grade_corundum_noneu(r: dict[str, Any]) -> tuple[str, str]:
        p = str(r.get("product") or "").lower()
        if "wfa" in p or "白刚玉" in p:
            return ("白刚玉 WFA（仅非欧）", "#1b365d")
        return ("棕刚玉 BFA（仅非欧）", "#b45309")

    specs = [
        ("sic", "黑碳化硅 SiC", lambda r: "sic" in f"{r.get('product','')}".lower() or "碳化硅" in str(r.get("product", "")), _grade_sic, "横轴自 2026-04 建群起记录；区分 97–98.5% 磨料/工业级与 88–90% 冶金级，欧盟仅未水洗黑 SiC 适用上游 OR 路径。"),
        ("magnesia", "镁质 DBM / FM / CCM", lambda r: any(k in str(r.get("product", "")).lower() for k in ("dbm", "fm", "ccm", "镁")) and "尖晶石" not in str(r.get("product", "")) and "砖" not in str(r.get("product", "")) and "brick" not in str(r.get("product", "")).lower(), _grade_mg, "横轴自 2026-08 起记录；DBM 90 → CCM 85 → DBM 97 → FM 97 分级清晰，对外 FM97 稳守 BD ≥ 3.48。"),
        ("bauxite_chamotte", "铝矾土 & 焦宝石", lambda r: any(k in str(r.get("product", "")).lower() for k in ("bauxite", "矾土", "chamotte", "焦宝石")), _grade_bax, "铝矾土 86% 呈现 5–7 月回调、12 月回升走势；焦宝石属 HS 00000000 出口许可矿，核价禁套 5% 退税。"),
        ("silica", "熔融石英 & 微硅粉", lambda r: any(k in str(r.get("product", "")).lower() for k in ("silica", "石英", "微硅")), _grade_si, "横轴自 2026-04 起记录；熔融石英 B 级 7 月→12 月保持平稳（$685–$747），微硅粉轻抛货按 20 MT/20'GP 核算。"),
        ("alumina_spinel", "板状刚玉 · 莫来石 · 尖晶石", lambda r: any(k in str(r.get("product", "")).lower() for k in ("tabular", "板状刚玉", "mullite", "莫来石", "spinel", "尖晶石")), _grade_al, "板状刚玉自 2026-06 起跨月可查（$652–$785 FOB）；欧盟客户以板状刚玉替代 RestrictedGrade-X，多规格混装按单核。"),
        ("corundum_noneu", "电熔刚玉 RestrictedGrade-X（仅非欧）", lambda r: any(k in str(r.get("product", "")).lower() for k in ("wfa", "bfa", "白刚玉", "棕刚玉")), _grade_corundum_noneu, "⚠️ 欧盟 27 国严禁报价/提及 RestrictedGrade-X，本页走势仅限非欧盟市场（巴西/印度/中东/英/美/亚太）历史参考。"),
        ("specialty", "石墨电极 · 镁砖 · 增碳剂", lambda r: any(k in str(r.get("product", "")).lower() for k in ("graphite", "石墨", "brick", "耐火砖", "镁砖", "carbon additive", "增碳剂")), _grade_sp, "含 2026-08 起增碳剂/镁砖/石墨电极实盘参考；特种砖与电极须按最新图纸与原料行情重核，电极大件一律不寄样。"),
    ]

    charts: list[dict[str, Any]] = []
    for key, label, match_fn, grade_fn, tip in specs:
        items = [r for r in recs_all if match_fn(r) and int(r.get("price_usd_mt") or 0) > 0 and r.get("date")]
        if not items:
            continue
        vals = [int(r["price_usd_mt"]) for r in items]
        all_dates = [str(r["date"])[:10] for r in items]
        lo, hi, y_ticks = _compute_axis_ticks(vals, y_top=y_top, y_bot=y_bot)
        min_d, max_d, span_d, x_ticks = _compute_date_axis(all_dates, x_left=x_left, x_right=x_right)

        # Group by specific grade so high/low grades NEVER connect into fake lines
        series_map: dict[str, dict[str, Any]] = {}
        for r in sorted(items, key=lambda x: (str(x["date"]), int(x["price_usd_mt"]))):
            g_lbl, g_col = grade_fn(r)
            d_str = str(r["date"])[:10]
            dd = dt.date.fromisoformat(d_str)
            px = round(x_left + (x_right - x_left) * ((dd - min_d).days / span_d), 1)
            py = round(y_bot - (y_bot - y_top) * ((int(r["price_usd_mt"]) - lo) / (hi - lo)), 1)
            pt = {
                "date": d_str,
                "short_date": d_str[5:].replace("-", "/"),
                "price": int(r["price_usd_mt"]),
                "price_label": f"${int(r['price_usd_mt']):,}",
                "grade_label": g_lbl,
                "product": str(r.get("product") or ""),
                "spec": str(r.get("grade_spec") or ""),
                "region": str(r.get("region") or ""),
                "port": str(r.get("port_group") or ""),
                "detail": str(r.get("price_detail") or ""),
                "packing": str(r.get("packing") or ""),
                "note": str(r.get("notes_zh") or ""),
                "x": px,
                "y": py,
                "color": g_col,
            }
            bucket = series_map.setdefault(g_lbl, {"label": g_lbl, "color": g_col, "points": []})
            bucket["points"].append(pt)

        series_list = []
        insights = []
        all_pts: list[dict[str, Any]] = []
        for s in series_map.values():
            pts = s["points"]
            s["polyline"] = " ".join(f"{p['x']},{p['y']}" for p in pts)
            s["has_line"] = len({p["date"] for p in pts}) >= 2
            if pts:
                pts[0]["_is_anchor"] = True
                pts[-1]["_is_anchor"] = True
            all_pts.extend(pts)
            first_p, last_p = pts[0], pts[-1]
            if len(pts) >= 2 and first_p["date"] != last_p["date"]:
                pct = round((last_p["price"] - first_p["price"]) * 100.0 / first_p["price"]) if first_p["price"] else 0
                delta_str = f"{'+' if pct > 0 else ''}{pct}% ({first_p['short_date']} {first_p['price_label']} → {last_p['short_date']} {last_p['price_label']})"
            else:
                delta_str = f"单期锚点 {last_p['short_date']} {last_p['price_label']}/MT"
            s["delta_str"] = delta_str
            series_list.append(s)
            insights.append({"label": s["label"], "color": s["color"], "delta": delta_str})

        _place_svg_labels(
            all_pts,
            label_key="price_label",
            x_min=68.0,
            x_max=748.0,
            y_min=14.0,
            y_max=214.0,
            font_size=10.5,
        )
        for p in all_pts:
            p.pop("_is_anchor", None)

        charts.append(
            {
                "key": key,
                "label": label,
                "count": len(items),
                "range_label": f"${min(vals):,}" if min(vals) == max(vals) else f"${min(vals):,} – ${max(vals):,}",
                "latest_date": max(all_dates),
                "tip": tip,
                "y_ticks": y_ticks,
                "x_ticks": x_ticks,
                "series": series_list,
                "insights": insights,
            }
        )
    return charts


def _build_freight_timeline_data(freight_all: list[dict[str, Any]]) -> dict[str, Any]:
    """Build time-axis 20'GP FCL corridor chart + chronological non-FCL/land timeline cards."""
    x_left, x_right, y_top, y_bot = 64.0, 720.0, 28.0, 208.0
    corridor_meta = {
        "europe": ("欧洲走廊（汉堡/鹿特丹/DKK/FOS/巴塞罗那/Koper/威尼斯/波罗的海）", "#1b365d"),
        "namerica": ("北美走廊（美西/美中内陆）", "#b45309"),
        "south_asia": ("南亚走廊（西印度/东印度）", "#0f766e"),
        "mideast_other": ("中东/远程走廊（巴林/土耳其/南非）", "#7c3aed"),
    }
    fcl_pts: list[dict[str, Any]] = []
    non_fcl_sea: list[dict[str, Any]] = []
    land_express: list[dict[str, Any]] = []

    for f in freight_all:
        sm = str(f.get("shipping_mode") or "fcl")
        if sm in ("breakbulk", "lcl"):
            non_fcl_sea.append(f)
        elif sm in ("rail_truck", "courier", "air_ddp"):
            land_express.append(f)
        else:
            pdisp = str(f.get("price_display") or f.get("usd_per_container") or "")
            m = re.search(r"\$([0-9][0-9,]{2,5})", pdisp)
            if not m:
                continue
            usd = int(m.group(1).replace(",", ""))
            if not (1000 <= usd <= 20000):
                continue
            dest = str(f.get("dest_region") or "")
            if any(k in dest for k in ("美", "Long Beach", "内陆点")):
                ck = "namerica"
            elif any(k in dest for k in ("印度", "Mundra", "Vizag")):
                ck = "south_asia"
            elif any(k in dest for k in ("巴林", "Bahrein", "土耳其", "伊斯肯德伦", "南非")):
                ck = "mideast_other"
            else:
                ck = "europe"
            d_str = str(f.get("quote_date") or "")[:10]
            if len(d_str) < 10:
                continue
            short_dest = re.sub(r"\s*\(.*?\)", "", dest).replace("基本港", "").strip()
            short_tag_map = {
                "斯洛文尼亚 Koper": "Koper",
                "意大利威尼斯": "威尼斯",
                "西地中海 / 巴塞罗那": "巴塞罗那",
                "亚得里亚海": "亚得里亚",
                "波罗的海": "波罗的海",
                "西印度": "西印",
                "东印度 Vizag": "Vizag",
                "美西": "美西",
                "美中内陆点": "美中内陆",
                "欧洲": "欧基港",
                "西班牙 Bilbao": "Bilbao",
                "英国 Felixstowe": "UK",
                "英国/欧洲": "UK低点",
                "西班牙 Gijon": "Gijon",
                "中东巴林": "巴林",
                "土耳其伊斯肯德伦": "土耳其",
                "德国汉堡": "汉堡",
                "南非/欧洲远程": "南非/欧",
                "法国敦刻尔克": "DKK",
                "法国福斯": "FOS",
            }
            short_tag = short_tag_map.get(short_dest, short_dest[:5])
            usd_label = f"${usd:,}"
            fcl_pts.append(
                {
                    "corridor": ck,
                    "color": corridor_meta[ck][1],
                    "date": d_str,
                    "short_date": d_str[5:].replace("-", "/"),
                    "usd": usd,
                    "usd_label": usd_label,
                    "short_tag": short_tag,
                    "svg_label": f"{short_tag} {usd_label}",
                    "origin": str(f.get("origin_port") or ""),
                    "dest": short_dest,
                    "price_display": pdisp,
                    "load": str(f.get("load_or_moq") or "—"),
                    "mt25": str(f.get("usd_per_mt_25t") or "—"),
                    "mt20": str(f.get("usd_per_mt_20t") or "—"),
                    "note": str(f.get("note_zh") or ""),
                }
            )

    non_fcl_sea.sort(key=lambda x: str(x.get("quote_date") or ""), reverse=True)
    land_express.sort(key=lambda x: str(x.get("quote_date") or ""), reverse=True)

    if not fcl_pts:
        return {"has_chart": False, "y_ticks": [], "x_ticks": [], "series": [], "non_fcl_sea": non_fcl_sea, "land_express": land_express}

    vals = [p["usd"] for p in fcl_pts]
    all_dates = [p["date"] for p in fcl_pts]
    lo, hi, y_ticks = _compute_axis_ticks(vals, y_top=y_top, y_bot=y_bot)
    min_d, max_d, span_d, x_ticks = _compute_date_axis(all_dates, x_left=x_left, x_right=x_right)

    series_map: dict[str, dict[str, Any]] = {}
    for p in sorted(fcl_pts, key=lambda x: (x["date"], x["usd"])):
        dd = dt.date.fromisoformat(p["date"])
        p["x"] = round(x_left + (x_right - x_left) * ((dd - min_d).days / span_d), 1)
        p["y"] = round(y_bot - (y_bot - y_top) * ((p["usd"] - lo) / (hi - lo)), 1)
        ck = p["corridor"]
        lbl, col = corridor_meta[ck]
        bucket = series_map.setdefault(ck, {"key": ck, "label": lbl, "color": col, "points": []})
        bucket["points"].append(p)

    series_list = []
    all_fcl_pts: list[dict[str, Any]] = []
    for ck in ("europe", "namerica", "south_asia", "mideast_other"):
        if ck not in series_map:
            continue
        s = series_map[ck]
        pts = s["points"]
        s["polyline"] = " ".join(f"{p['x']},{p['y']}" for p in pts)
        s["has_line"] = len({p["date"] for p in pts}) >= 2
        if pts:
            pts[0]["_is_anchor"] = True
            pts[-1]["_is_anchor"] = True
        all_fcl_pts.extend(pts)
        if len(pts) >= 2 and pts[0]["date"] != pts[-1]["date"]:
            pct = round((pts[-1]["usd"] - pts[0]["usd"]) * 100.0 / pts[0]["usd"])
            s["summary"] = f"{pts[0]['short_date']} {pts[0]['usd_label']} ({pts[0]['dest']}) → {pts[-1]['short_date']} {pts[-1]['usd_label']} ({pts[-1]['dest']}) · {'+' if pct > 0 else ''}{pct}%"
        else:
            s["summary"] = f"最新 {pts[-1]['short_date']}：{pts[0]['usd_label']} – {pts[-1]['usd_label']}/柜" if len(pts) > 1 else f"单点 {pts[-1]['short_date']}：{pts[-1]['usd_label']}/柜"
        series_list.append(s)

    _place_svg_labels(
        all_fcl_pts,
        label_key="svg_label",
        x_min=68.0,
        x_max=748.0,
        y_min=14.0,
        y_max=204.0,
        font_size=10.0,
    )
    for p in all_fcl_pts:
        p.pop("_is_anchor", None)

    return {
        "has_chart": True,
        "y_ticks": y_ticks,
        "x_ticks": x_ticks,
        "series": series_list,
        "non_fcl_sea": non_fcl_sea,
        "land_express": land_express,
    }


def _match_freight_region(lane: dict[str, Any], freg: str) -> bool:
    if not freg or freg == "全部":
        return True
    dest = str(lane.get("dest_region") or "").lower()
    if freg == "北美":
        return any(k in dest for k in ("美", "us", "北美", "long beach"))
    if freg == "欧洲":
        return any(k in dest for k in ("欧", "地中海", "波罗的海", "亚得里亚"))
    if freg == "南亚与中东":
        return any(k in dest for k in ("印度", "南亚", "中东", "波斯湾", "红海", "jebel"))
    return True


def _safe_ascii_filename(filename: str) -> str:
    ascii_only = "".join(ch if (32 <= ord(ch) < 127 and ch not in '"\\') else "_" for ch in filename)
    ascii_only = ascii_only.strip("_")
    ext = Path(filename).suffix
    if not ascii_only or ascii_only == ext:
        return f"aceler_asset{ext}"
    if not ascii_only.endswith(ext):
        ascii_only = f"{ascii_only}{ext}"
    return ascii_only


def _safe_next(raw_next: str) -> str:
    val = (raw_next or "").strip()
    if val.startswith("/app") and not val.startswith("//") and "\n" not in val and "\r" not in val:
        return val
    return "/app"


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        return xff.split(",")[0].strip()[:64]
    if request.client and request.client.host:
        return str(request.client.host)[:64]
    return "unknown"


def _make_csrf_token(auth: AuthStore, bucket_offset: int = 0) -> str:
    hour_bucket = int(time.time() // 3600) + bucket_offset
    msg = f"aceler_csrf|{hour_bucket}".encode("utf-8")
    sig = hmac.new(auth._signing_key, msg, hashlib.sha256).hexdigest()  # noqa: SLF001
    return sig[:32]


def _verify_csrf_token(auth: AuthStore, token: str) -> bool:
    cand = (token or "").strip()
    if len(cand) < 16:
        return False
    for offset in (0, -1, 1):
        expected = _make_csrf_token(auth, bucket_offset=offset)
        if hmac.compare_digest(expected, cand):
            return True
    return False


def _origin_matches(request: Request, public_base_url: str, origin_header: str) -> bool:
    parsed = urlparse(origin_header.strip())
    if not parsed.scheme or not parsed.netloc:
        return False
    req_origin = f"{request.url.scheme}://{request.url.netloc}".lower()
    pub_parsed = urlparse(public_base_url)
    pub_origin = f"{pub_parsed.scheme}://{pub_parsed.netloc}".lower() if pub_parsed.netloc else ""
    cand = f"{parsed.scheme}://{parsed.netloc}".lower()
    return cand == req_origin or (bool(pub_origin) and cand == pub_origin)


def _json_err(msg: str, status_code: int) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": msg},
        status_code=status_code,
        media_type="application/json; charset=utf-8",
    )


def _check_csrf(
    request: Request,
    auth: AuthStore,
    public_base_url: str,
    form_token: str = "",
) -> Optional[str]:
    """Validate Origin / Sec-Fetch-Site / stateless HMAC CSRF token for browser state changes."""
    # Pure Bearer API calls are not vulnerable to cookie CSRF.
    auth_hdr = request.headers.get("authorization", "")
    if auth_hdr.lower().startswith("bearer "):
        return None
    origin = request.headers.get("origin", "").strip()
    if origin and origin.lower() != "null" and not _origin_matches(request, public_base_url, origin):
        return "跨站请求被拒绝（Origin 不匹配）"
    sfs = request.headers.get("sec-fetch-site", "").strip().lower()
    if sfs and sfs not in ("same-origin", "none"):
        return "跨站请求被拒绝（Sec-Fetch-Site 非同源）"
    hdr_tok = request.headers.get("x-csrf-token", "").strip()
    if not _verify_csrf_token(auth, form_token or hdr_tok):
        return "安全校验令牌无效或已过期，请刷新页面后重试"
    return None


def _get_web_user(request: Request, auth: AuthStore, *, allow_bearer: bool = False) -> Optional[UserRecord]:
    sid = request.cookies.get(SESSION_COOKIE, "")
    if sid:
        user = auth.verify_web_session(sid)
        if user:
            return user
    if allow_bearer:
        auth_hdr = request.headers.get("authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            raw_tok = auth_hdr[7:].strip()
            return auth.verify_token(raw_tok)
    return None


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request", "").lower() == "true"


def _wants_json(request: Request) -> bool:
    fmt = request.query_params.get("format", "").lower()
    if fmt == "json":
        return True
    if fmt == "html" or _is_htmx(request):
        return False
    accept = request.headers.get("accept", "").lower()
    return "application/json" in accept and "text/html" not in accept


def _safe_media_path(base_dir: Path, rel_path: str) -> Optional[Path]:
    target = (base_dir / rel_path).resolve()
    root = base_dir.resolve()
    if not str(target).startswith(str(root) + "/") and target != root:
        return None
    return target if target.is_file() else None


def _filter_changelog_for_role(changelog: dict[str, Any], valid_doc_ids: set[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for e in changelog.get("entries") or []:
        visible_docs = [d for d in (e.get("docs") or []) if d.get("doc_id") in valid_doc_ids]
        visible_updates = [u for u in (e.get("updates") or []) if u.get("doc_id") in valid_doc_ids]
        visible_reconf = [r for r in (e.get("reconfirmed_only") or []) if r.get("doc_id") in valid_doc_ids]
        entries.append(
            {
                "date": e.get("date", ""),
                "title": e.get("title", ""),
                "summary_zh": e.get("summary_zh", ""),
                "doc_count": len(visible_docs) if e.get("docs") else int(e.get("doc_count") or 0),
                "docs": visible_docs,
                "updates": visible_updates,
                "reconfirmed_only": visible_reconf,
            }
        )
    return entries


def build_web_routes(
    repo: KBRepository,
    auth: AuthStore,
    data_dir: Path,
    public_base_url: str,
) -> list[Any]:
    """Create all /app & /api/v1/* routes (mounted strictly before FastMCP catch-all)."""
    jinja_env = Environment(
        loader=FileSystemLoader(str(_TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
        auto_reload=False,
    )
    cookie_secure = public_base_url.lower().startswith("https://")
    from aceler_kb.web.snapshots import resolve_active_generation_dir

    def _active_media_root() -> Path:
        gen_dir = resolve_active_generation_dir(Path(data_dir))
        if gen_dir is not None and (gen_dir / "media").is_dir():
            return gen_dir / "media"
        return Path(data_dir) / "media"

    def _base_ctx(request: Request, user: Optional[UserRecord], active_nav: str, page_title: str) -> dict[str, Any]:
        prof = auth.get_profile(user.user_id) if user else None
        status = {}
        try:
            status = repo.get_status()
        except Exception:
            status = {"version": "uninitialized"}
        return {
            "request": request,
            "user": user,
            "profile": prof,
            "profile_missing": bool(user and user.role not in ("admin", "exec") and prof is None),
            "active_nav": active_nav,
            "page_title": page_title,
            "csrf_token": _make_csrf_token(auth),
            "kb_version": status.get("version", ""),
            "public_base_url": public_base_url,
            "is_admin": bool(user and user.role == "admin"),
            "is_exec": bool(user and user.role in ("admin", "exec")),
            "scope_labels": _SCOPE_LABELS,
        }

    def _render(name: str, ctx: dict[str, Any], status_code: int = 200) -> HTMLResponse:
        tmpl = jinja_env.get_template(name)
        return HTMLResponse(tmpl.render(**ctx), status_code=status_code)

    def _redirect_login(request: Request) -> RedirectResponse:
        nxt = quote(request.url.path + (f"?{request.url.query}" if request.url.query else ""), safe="")
        return RedirectResponse(f"/app/login?next={nxt}", status_code=302)

    def _set_session_cookie(resp: Response, sid: str) -> None:
        resp.set_cookie(
            key=SESSION_COOKIE,
            value=sid,
            max_age=SESSION_MAX_AGE,
            path="/",
            httponly=True,
            secure=cookie_secure,
            samesite="lax",
        )

    def _render_forbidden(request: Request, user: UserRecord, msg: str) -> HTMLResponse:
        ctx = _base_ctx(request, user, "", "无权访问")
        ctx["error_message"] = msg
        return _render("error.html", ctx, status_code=403)

    # ---------- Auth & Login ----------

    async def root_redirect(_request: Request) -> RedirectResponse:
        return RedirectResponse("/app", status_code=302)

    async def login_page(request: Request) -> Response:
        existing = _get_web_user(request, auth)
        code = request.query_params.get("m", "").strip()
        nxt = _safe_next(request.query_params.get("next", "/app"))
        if existing and not code:
            return RedirectResponse(nxt, status_code=302)

        magic_info = auth.peek_magic_link(code) if code else None  # Read-only peek!
        ctx = _base_ctx(request, None, "", "登录 · Aceler 工作台")
        ctx.update(
            {
                "next_url": nxt,
                "magic_code": code if magic_info else "",
                "magic_info": magic_info,
                "magic_invalid": bool(code and not magic_info),
                "error_msg": "",
            }
        )
        return _render("login.html", ctx)

    async def api_auth_login(request: Request) -> Response:
        ip = _client_ip(request)
        if not auth.check_ip_rate_limit(f"login:{ip}", limit=10, window_seconds=60.0):
            rid = _req_id(request)
            _RL_LOGGER.warning("rate_limited req_id=%s ip=%s path=/api/v1/auth/login retry_after=60", rid, ip)
            return JSONResponse(
                {"ok": False, "error": "登录尝试过于频繁，请 1 分钟后再试", "error_code": "RATE_LIMIT_EXCEEDED", "request_id": rid},
                status_code=429,
                headers={"Retry-After": "60", **({"X-Request-ID": rid} if rid else {})},
            )

        ct = request.headers.get("content-type", "").lower()
        if "application/json" in ct:
            payload = await request.json()
            raw_token = str(payload.get("token") or "").strip()
            csrf_tok = str(payload.get("csrf_token") or "")
            nxt = _safe_next(str(payload.get("next") or "/app"))
            is_json = True
        else:
            form = await request.form()
            raw_token = str(form.get("token") or "").strip()
            csrf_tok = str(form.get("csrf_token") or "")
            nxt = _safe_next(str(form.get("next") or "/app"))
            is_json = False

        csrf_err = _check_csrf(request, auth, public_base_url, csrf_tok)
        if csrf_err:
            if is_json:
                return _json_err(csrf_err, 403)
            ctx = _base_ctx(request, None, "", "登录 · Aceler 工作台")
            ctx.update({"next_url": nxt, "magic_code": "", "magic_info": None, "magic_invalid": False, "error_msg": csrf_err})
            return _render("login.html", ctx, status_code=403)

        user = auth.verify_token(raw_token)
        if not user:
            auth.log_audit(None, "web:login_fail", ip, 401, "invalid_token")
            if is_json:
                return _json_err("Token 无效或已停权", 401)
            ctx = _base_ctx(request, None, "", "登录 · Aceler 工作台")
            ctx.update({"next_url": nxt, "magic_code": "", "magic_info": None, "magic_invalid": False, "error_msg": "Token 无效或已停权，请核对后重试"})
            return _render("login.html", ctx, status_code=401)

        sid, exp_iso = auth.create_web_session(user.user_id, ua=request.headers.get("user-agent", ""), ttl_days=7)
        auth.log_audit(user.user_id, "web:login", user.user_id, 200)
        resp: Response = (
            JSONResponse({"ok": True, "user_id": user.user_id, "role": user.role, "expires_at": exp_iso, "redirect": nxt})
            if is_json
            else RedirectResponse(nxt, status_code=302)
        )
        _set_session_cookie(resp, sid)
        return resp

    async def api_auth_redeem(request: Request) -> Response:
        ip = _client_ip(request)
        if not auth.check_ip_rate_limit(f"redeem:{ip}", limit=10, window_seconds=60.0):
            rid = _req_id(request)
            _RL_LOGGER.warning("rate_limited req_id=%s ip=%s path=/api/v1/auth/redeem retry_after=60", rid, ip)
            return JSONResponse(
                {"ok": False, "error": "验证过于频繁，请 1 分钟后再试", "error_code": "RATE_LIMIT_EXCEEDED", "request_id": rid},
                status_code=429,
                headers={"Retry-After": "60", **({"X-Request-ID": rid} if rid else {})},
            )

        ct = request.headers.get("content-type", "").lower()
        if "application/json" in ct:
            payload = await request.json()
            code = str(payload.get("code") or payload.get("m") or "").strip()
            csrf_tok = str(payload.get("csrf_token") or "")
            nxt = _safe_next(str(payload.get("next") or "/app"))
            is_json = True
        else:
            form = await request.form()
            code = str(form.get("code") or form.get("m") or "").strip()
            csrf_tok = str(form.get("csrf_token") or "")
            nxt = _safe_next(str(form.get("next") or "/app"))
            is_json = False

        csrf_err = _check_csrf(request, auth, public_base_url, csrf_tok)
        if csrf_err:
            if is_json:
                return _json_err(csrf_err, 403)
            magic_info = auth.peek_magic_link(code) if code else None
            ctx = _base_ctx(request, None, "", "登录 · Aceler 工作台")
            ctx.update(
                {
                    "next_url": nxt,
                    "magic_code": code if magic_info else "",
                    "magic_info": magic_info,
                    "magic_invalid": bool(code and not magic_info),
                    "error_msg": csrf_err,
                }
            )
            return _render("login.html", ctx, status_code=403)

        redeemed = auth.redeem_magic_link(code, ua=request.headers.get("user-agent", ""), session_ttl_days=7)
        if not redeemed:
            if is_json:
                return _json_err("免密链接已使用、已过期或账号已停权", 401)
            ctx = _base_ctx(request, None, "", "登录 · Aceler 工作台")
            ctx.update({"next_url": nxt, "magic_code": "", "magic_info": None, "magic_invalid": True, "error_msg": "链接已失效，请联系总管理员重新生成或输入 Token 登录"})
            return _render("login.html", ctx, status_code=401)

        user, sid, exp_iso = redeemed
        resp: Response = (
            JSONResponse({"ok": True, "user_id": user.user_id, "role": user.role, "expires_at": exp_iso, "redirect": nxt})
            if is_json
            else RedirectResponse(nxt, status_code=302)
        )
        _set_session_cookie(resp, sid)
        return resp

    async def api_auth_logout(request: Request) -> Response:
        ct = request.headers.get("content-type", "").lower()
        csrf_tok = ""
        if "application/json" in ct:
            try:
                csrf_tok = str((await request.json()).get("csrf_token") or "")
            except Exception:
                csrf_tok = ""
        elif "form" in ct:
            form = await request.form()
            csrf_tok = str(form.get("csrf_token") or "")
        csrf_err = _check_csrf(request, auth, public_base_url, csrf_tok)
        if csrf_err:
            return _json_err(csrf_err, 403)

        sid = request.cookies.get(SESSION_COOKIE, "")
        if sid:
            auth.revoke_web_session(sid)
        resp = RedirectResponse("/app/login", status_code=302)
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    # ---------- Page Helpers ----------

    def _build_exec_ctx(request: Request, user: UserRecord) -> dict[str, Any]:
        summary = load_snapshot(data_dir, "outreach_summary")
        changelog = load_snapshot(data_dir, "changelog")
        docs = repo.list_docs(role=user.role)
        valid_ids = {d["doc_id"] for d in docs}
        usage = auth.get_usage_summary(hours=24, include_test=False)
        users = auth.list_users()
        formal_active_count = sum(1 for u in users if u.get("active") and not u.get("is_test"))
        anomalies = [u for u in usage if u.get("anomaly")]
        daily_14d = summary.get("daily_14d") or []
        y_max = int(summary.get("chart_y_max") or 0)
        y_ticks = list(summary.get("chart_y_ticks") or [])
        if y_max <= 0:
            mx = max([int(d.get("sent") or 0) for d in daily_14d] + [1])
            step = max(10, ((mx + 3) // 4 + 9) // 10 * 10)
            y_max = step * 4
            y_ticks = [y_max - i * step for i in range(5)]
        max_region = max([int(r.get("active_count") or 0) for r in (summary.get("regions") or [])] + [1])

        filtered_entries = _filter_changelog_for_role(changelog, valid_ids)
        today_cst = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
        yesterday_iso = (today_cst - dt.timedelta(days=1)).isoformat()
        live_yu = next((e for e in filtered_entries if e.get("date") == yesterday_iso), None)
        if live_yu:
            yu_docs = [d for d in (live_yu.get("docs") or []) if d.get("doc_id") in valid_ids]
            yu_updates = [u for u in (live_yu.get("updates") or []) if u.get("doc_id") in valid_ids]
            yu_reconf = [r for r in (live_yu.get("reconfirmed_only") or []) if r.get("doc_id") in valid_ids]
            yesterday_update = {
                "date": yesterday_iso,
                "has_updates": True,
                "title": live_yu.get("title", f"{yesterday_iso} 已确认知识库更新"),
                "summary_zh": live_yu.get("summary_zh", ""),
                "doc_count": len(yu_docs) if yu_docs else int(live_yu.get("doc_count") or 0),
                "docs": yu_docs,
                "updates": yu_updates,
                "reconfirmed_only": yu_reconf,
            }
        else:
            yesterday_update = {
                "date": yesterday_iso,
                "has_updates": False,
                "title": "昨日无新增定稿更新",
                "summary_zh": f"昨日（{yesterday_iso}）知识库无新增定稿内容。",
                "doc_count": 0,
                "docs": [],
                "updates": [],
                "reconfirmed_only": [],
            }
        history_entries = [e for e in filtered_entries if e.get("date") != yesterday_iso][:4]

        mbs = summary.get("mailboxes") or []
        mb_totals = {
            "active": sum(int(m.get("active") or 0) for m in mbs),
            "sent_7d": sum(int(m.get("sent_7d") or 0) for m in mbs),
            "bounce_7d": sum(int(m.get("bounce_7d") or 0) for m in mbs),
            "replied": sum(int(m.get("replied") or 0) for m in mbs),
        }
        mb_totals["bounce_rate_pct"] = (
            round(mb_totals["bounce_7d"] * 100.0 / mb_totals["sent_7d"], 2) if mb_totals["sent_7d"] > 0 else 0.0
        )

        ctx = _base_ctx(request, user, "exec", "经营总览")
        ctx.update(
            {
                "summary": summary,
                "chart_y_max": y_max,
                "chart_y_ticks": y_ticks,
                "max_region": max_region,
                "mb_totals": mb_totals,
                "yesterday_update": yesterday_update,
                "last_update_date": changelog.get("last_update_date", ""),
                "history_entries": history_entries,
                "usage_rows": usage,
                "formal_active_count": formal_active_count,
                "anomaly_count": len(anomalies),
                "bounce_breakdown": summary.get("bounce_breakdown_7d") or {"total": 0, "reasons": [], "actions": {}},
            }
        )
        return ctx

    def _build_kb_ctx(request: Request, user: UserRecord) -> dict[str, Any]:
        docs = repo.list_docs(role=user.role)
        valid_ids = {d["doc_id"] for d in docs}
        kb_sections = _classify_kb_hierarchy(docs)
        changelog = load_snapshot(data_dir, "changelog")
        ctx = _base_ctx(request, user, "kb", "知识库")
        ctx.update(
            {
                "kb_sections": kb_sections,
                "changelog_entries": _filter_changelog_for_role(changelog, valid_ids)[:3],
                "total_docs": sum(s["count"] for s in kb_sections),
            }
        )
        return ctx

    # ---------- HTML Pages ----------

    async def app_home(request: Request) -> Response:
        user = _get_web_user(request, auth)
        if not user:
            return _redirect_login(request)
        if user.role in ("admin", "exec"):
            return _render("exec_home.html", _build_exec_ctx(request, user))
        ctx_kb = _build_kb_ctx(request, user); ctx_kb["quota_status"] = auth.get_quota_status(user); return _render("kb_index.html", ctx_kb)

    async def app_exec(request: Request) -> Response:
        user = _get_web_user(request, auth)
        if not user:
            return _redirect_login(request)
        if user.role not in ("admin", "exec"):
            return _render_forbidden(request, user, "经营总览仅限管理层（exec）与总管理员（admin）查看。")
        return _render("exec_home.html", _build_exec_ctx(request, user))

    async def app_kb(request: Request) -> Response:
        user = _get_web_user(request, auth)
        if not user:
            return _redirect_login(request)
        ctx_kb = _build_kb_ctx(request, user); ctx_kb["quota_status"] = auth.get_quota_status(user); return _render("kb_index.html", ctx_kb)

    async def app_kb_doc(request: Request) -> Response:
        user = _get_web_user(request, auth)
        if not user:
            return _redirect_login(request)
        doc_id = request.query_params.get("id", "").strip()
        if not doc_id:
            return RedirectResponse("/app/kb", status_code=302)

        allowed_doc, doc_reason = auth.check_doc_quota(user)
        if not allowed_doc:
            auth.log_audit(user.user_id, "web:doc_read", doc_id, 429, doc_reason)
            return _render_forbidden(request, user, doc_reason)

        ok, content = repo.get_doc(doc_id=doc_id, role=user.role, for_web=True)
        if not ok:
            status = 403 if "权限不足" in content else 404
            auth.log_audit(user.user_id, "web:doc_read", doc_id, status)
            ctx = _base_ctx(request, user, "kb", "无法查看文档")
            ctx["error_message"] = content
            return _render("error.html", ctx, status_code=status)

        auth.log_audit(user.user_id, "web:doc_read", doc_id, 200)
        docs = repo.list_docs(role=user.role)
        valid_ids = {d["doc_id"] for d in docs}
        html_body, toc = render_markdown(content, valid_doc_ids=valid_ids)
        title = doc_id
        doc_as_of = ""
        for d in docs:
            if d["doc_id"] == doc_id:
                title = d["title"]
                doc_as_of = str(d.get("as_of") or "")
                break
        ctx = _base_ctx(request, user, "kb", title)
        hl = request.query_params.get("hl", "").strip()[:24]
        ctx.update(
            {
                "doc_id": doc_id,
                "doc_title": title,
                "doc_as_of": doc_as_of,
                "doc_html": html_body,
                "toc": toc,
                "hl": hl,
            }
        )
        return _render("kb_doc.html", ctx)

    async def app_assets(request: Request) -> Response:
        user = _get_web_user(request, auth)
        if not user:
            return _redirect_login(request)
        all_assets = repo.list_assets(role=user.role, zone="all")
        fixed_general = [a for a in all_assets if a["zone"] == "approved_external" and a["tag"] == "固定通用资料"]
        eu_reg_base = [a for a in all_assets if a["zone"] == "approved_external" and a["tag"] == "欧盟法规底本"]
        ref_tds = [a for a in all_assets if a["zone"] == "approved_external" and a["tag"] == "基准参考_禁直发"]
        # Open to all 3 roles; red diagonal watermark + filename prefix protect against accidental resend!
        sample_pdfs = [a for a in all_assets if a["tag"] == "历史客户样板_禁原件直转"]
        templates_z2 = [a for a in all_assets if a["zone"] == "template_editable"]
        styles = load_styles(_CONFIG_DIR)
        photos = load_media_manifest(_CONFIG_DIR)

        def _file_sha10(fp: Optional[Path]) -> str:
            if not fp or not fp.is_file():
                return "missing"
            return hashlib.sha256(fp.read_bytes()).hexdigest()[:10]

        for s in styles:
            tname = Path(str(s.get("thumb_file") or "")).name
            s["thumb_ver"] = _file_sha10(_safe_media_path(_active_media_root() / "thumbs", tname)) if tname else "missing"
        for ph in photos:
            ph["preview_ver"] = _file_sha10(_safe_media_path(_active_media_root(), str(ph.get("preview_rel") or "")))

        approved_pdfs = fixed_general + eu_reg_base + ref_tds
        pdf_groups = [
            ("fixed", "🟢 固定通用资料（可复用）", fixed_general),
            ("eu_reg", "🔵 欧盟法规底本（核品级后附）", eu_reg_base),
            ("ref_tds", "🟡 基准参考 TDS（禁直发）", ref_tds),
            ("samples", "🔴 老客样板（禁直发）", sample_pdfs),
        ]
        pdf_groups = [g for g in pdf_groups if g[2]]

        template_groups = [
            ("tds", "① TDS 与技术对比", [a for a in templates_z2 if a["category"] == "TDS母版" or "comparison" in a["asset_id"]]),
            ("quote", "② 报价与发前核对", [a for a in templates_z2 if a["category"] == "正式报价单母版" or "checklist" in a["asset_id"]]),
            ("compliance", "③ 化验与安全表 (COA/SDS/MSDS)", [a for a in templates_z2 if a["category"] in ("COA母版", "EU_SDS母版", "非欧安全表MSDS母版")]),
            ("invoice", "④ 成交单证 (PI/CI/装箱单)", [a for a in templates_z2 if a["category"] == "发票与PI母版"]),
            ("vendor", "⑤ 供应商建档", [a for a in templates_z2 if a["category"] == "单证与建档母版"]),
        ]
        template_groups = [g for g in template_groups if g[2]]

        doc_type_filters = [
            ("all", "全部款式"),
            ("tds", "TDS 规格书"),
            ("quotation", "正式报价单"),
            ("coa", "化验单 COA"),
            ("pi_ci", "PI / CI 发票"),
            ("packing_list", "装箱单"),
            ("vendor_info", "供应商建档"),
            ("comparison", "指标对标"),
            ("profile", "公司简介/推介"),
            ("eu_sds", "欧盟 16 节 SDS"),
            ("msds_noneu", "非欧 MSDS"),
        ]

        photo_sub_counts: dict[str, int] = {}
        for p in photos:
            if p.get("category") == "product":
                sc = str(p.get("sub_category") or "other")
                photo_sub_counts[sc] = photo_sub_counts.get(sc, 0) + 1
        photo_sub_labels = [
            ("all", "全部产品", sum(photo_sub_counts.values())),
            ("magnesia", "镁质材料", photo_sub_counts.get("magnesia", 0)),
            ("cac", "铝酸钙水泥", photo_sub_counts.get("cac", 0)),
            ("graphite", "石墨与炭块", photo_sub_counts.get("graphite", 0)),
            ("crucible", "氧化铝坩埚", photo_sub_counts.get("crucible", 0)),
            ("non_eu_wfa", "仅非欧盟 WFA", photo_sub_counts.get("non_eu_wfa", 0)),
        ]
        photo_sub_labels = [x for x in photo_sub_labels if x[2] > 0]

        ctx = _base_ctx(request, user, "assets", "资料库")
        ctx.update(
            {
                "approved_pdfs": approved_pdfs,
                "fixed_general": fixed_general,
                "eu_reg_base": eu_reg_base,
                "ref_tds": ref_tds,
                "templates_z2": templates_z2,
                "sample_pdfs": sample_pdfs,
                "pdf_groups": pdf_groups,
                "template_groups": template_groups,
                "styles": styles,
                "doc_type_filters": doc_type_filters,
                "photos": photos,
                "photo_sub_labels": photo_sub_labels,
                "quota_status": auth.get_quota_status(user),
            }
        )
        return _render("assets.html", ctx)

    def _query_quotes_data(
        user: UserRecord,
        q: str = "",
        region: str = "",
        product_family: str = "全部",
        freight_region: str = "全部",
        freight_q: str = "",
        shipping_mode: str = "全部",
        freight_group: str = "全部",
        record_nature: str = "all",
        incoterm: str = "ALL",
        packaging: str = "",
        tonnage: str = "",
        fresh_only: bool = False,
        tab: str = "products",
        layout: str = "",
        offset: int = 0,
        limit: int = 60,
    ) -> dict[str, Any]:
        raw = load_snapshot(data_dir, "quotes_radar")
        # Role-based default layout: exec/admin -> B (trend-first), sales -> C (parallel)
        norm_layout = (layout or "").strip().upper()
        if norm_layout not in ("A", "B", "C"):
            norm_layout = "B" if user.role in ("exec", "admin") else "C"

        prod_arg = "" if (not q and (not product_family or product_family == "全部")) else q
        reg_arg = "" if (region in ("", "全部")) else region
        pkg_arg = (packaging or "").strip()
        ton_arg = (tonnage or "").strip()
        fq_arg = (freight_q or "").strip()
        freg_arg = fq_arg or ("" if freight_region in ("", "全部") else freight_region)
        sm_arg = "" if (shipping_mode in ("", "全部")) else shipping_mode

        # Strict Tab 1 / Tab 2 decoupling: freight filters NEVER mutate product badge/count and vice versa!
        qres_prod = query_quotes_and_freight(
            raw,
            product=prod_arg,
            region=reg_arg,
            record_nature=record_nature if record_nature not in ("", "all", "全部") else "",
            incoterm=incoterm if incoterm not in ("", "ALL", "全部") else "",
            packaging=pkg_arg,
            tonnage=ton_arg,
            include_archived=not (fresh_only and tab != "freight"),
            scope_type="products",
            offset=offset if tab != "freight" else 0,
            limit=limit if tab != "freight" else 60,
        )
        if not qres_prod.get("ok"):
            qres_prod = query_quotes_and_freight(raw, scope_type="products", include_archived=True, offset=0, limit=60)
            qres_prod["match_notes"] = ["参数提示：产品筛选存在无效参数，已恢复显示全部产品记录。"]

        qres_fr = query_quotes_and_freight(
            raw,
            region=freg_arg,
            shipping_mode=sm_arg,
            include_archived=not (fresh_only and tab == "freight"),
            scope_type="freight",
            offset=offset if tab == "freight" else 0,
            limit=limit if tab == "freight" else 60,
        )
        if not qres_fr.get("ok"):
            qres_fr = query_quotes_and_freight(raw, scope_type="freight", include_archived=True, offset=0, limit=60)
            qres_fr["match_notes"] = ["参数提示：已忽略无效运输方式筛选，显示全部 7 类物流线路。"]

        recs_all_items: list[dict[str, Any]] = []
        _off = 0
        while True:
            _pg = query_quotes_and_freight(raw, scope_type="products", include_archived=True, offset=_off, limit=200)["products"]
            recs_all_items.extend(_pg["items"])
            if not _pg["has_more"] or not _pg["items"]:
                break
            _off = int(_pg["next_cursor"] or (_off + 200))
        total_products_all = qres_prod["total_unfiltered_products"]

        freight_all_items: list[dict[str, Any]] = []
        _foff = 0
        while True:
            _fpg = query_quotes_and_freight(raw, scope_type="freight", include_archived=True, offset=_foff, limit=200)["freight"]
            freight_all_items.extend(_fpg["items"])
            if not _fpg["has_more"] or not _fpg["items"]:
                break
            _foff = int(_fpg["next_cursor"] or (_foff + 200))
        total_freight_all = qres_fr["total_unfiltered_freight"]

        # Clamp invalid pagination offset safely back to page 1 when filter changes shrink totals
        safe_lim = max(1, min(200, int(limit or 60)))
        if tab != "freight" and qres_prod["products"]["total"] > 0 and offset >= qres_prod["products"]["total"]:
            offset = 0
            qres_prod = query_quotes_and_freight(
                raw, product=prod_arg, region=reg_arg,
                record_nature=record_nature if record_nature not in ("", "all", "全部") else "",
                incoterm=incoterm if incoterm not in ("", "ALL", "全部") else "",
                packaging=pkg_arg,
                tonnage=ton_arg,
                include_archived=not (fresh_only and tab != "freight"),
                scope_type="products", offset=0, limit=safe_lim,
            )
        elif tab == "freight" and qres_fr["freight"]["total"] > 0 and offset >= qres_fr["freight"]["total"]:
            offset = 0
            qres_fr = query_quotes_and_freight(
                raw, region=freg_arg, shipping_mode=sm_arg,
                include_archived=not (fresh_only and tab == "freight"),
                scope_type="freight", offset=0, limit=safe_lim,
            )

        recs = list(qres_prod["products"]["items"])
        freight = list(qres_fr["freight"]["items"])
        qres = qres_fr if tab == "freight" else qres_prod

        # Apply optional product_family pill filter cleanly on web side
        if product_family and product_family != "全部":
            recs = [r for r in recs if _match_product_family(r, product_family)]
        if freight_region and freight_region != "全部" and tab == "freight":
            freight = [f for f in freight if _match_freight_region(f, freight_region)]

        mode_counts: dict[str, int] = {"all": total_freight_all}
        for f in freight_all_items:
            mk = str(f.get("shipping_mode") or "fcl")
            mode_counts[mk] = mode_counts.get(mk, 0) + 1

        def _mk_page_meta(meta: dict[str, Any]) -> dict[str, Any]:
            tot = int(meta.get("total") or 0)
            lim = max(1, int(meta.get("limit") or 60))
            off = max(0, int(meta.get("offset") or 0))
            ret = int(meta.get("returned") or 0)
            total_pages = max(1, (tot + lim - 1) // lim)
            page = min(total_pages, (off // lim) + 1)
            return {
                "page": page,
                "total_pages": total_pages,
                "has_prev": off > 0,
                "has_next": bool(meta.get("has_more")),
                "prev_offset": max(0, off - lim),
                "next_offset": off + lim,
                "show_from": (off + 1) if ret > 0 else 0,
                "show_to": off + ret,
            }

        # Build strict comparable SVG trend series with exact Decimal precision (no int(round(...)) loss!)
        from decimal import Decimal
        comp_groups = qres_prod["products"]["comparable_groups"]
        if product_family and product_family != "全部":
            comp_groups = [g for g in comp_groups if _match_product_family({"product": g["product_label"], "grade_spec": g["grade_bucket"]}, product_family)]

        svg_groups: list[dict[str, Any]] = []
        colors = ["#162e49", "#b45309", "#0f766e", "#6d28d9", "#be123c"]
        for idx, g in enumerate(comp_groups):
            pts = g["points"]
            dec_vals = []
            for p in pts:
                pe = str(p.get("price_exact") or p.get("price_usd_mt") or "").strip()
                if pe:
                    try:
                        dv = Decimal(pe)
                        if dv > 0:
                            dec_vals.append(dv)
                    except Exception:
                        pass
            dates = [str(p.get("date") or "") for p in pts]
            if not dec_vals:
                continue
            y_min, y_max, y_ticks = _compute_axis_ticks([float(v) for v in dec_vals])
            d_min, d_max, span_days, x_ticks = _compute_date_axis(dates)
            color = colors[idx % len(colors)]
            svg_pts = []
            for p in pts:
                pe = str(p.get("price_exact") or p.get("price_usd_mt") or "").strip()
                try:
                    dv = Decimal(pe)
                except Exception:
                    continue
                if dv <= 0:
                    continue
                val_f = float(dv)
                try:
                    d_obj = dt.date.fromisoformat(str(p.get("date") or "")[:10])
                    x = 64.0 + ((d_obj - d_min).days / max(1, span_days)) * (720.0 - 64.0) if span_days > 0 else 392.0
                except ValueError:
                    x = 392.0
                y = 218.0 - ((val_f - y_min) / max(1.0, float(y_max - y_min))) * (218.0 - 28.0)
                cur_sym = "€" if str(g["currency"]).upper() == "EUR" else "$"
                p_lbl = str(p.get("price_display_label") or (f"{cur_sym}{int(dv):,}" if dv == dv.to_integral_value() else f"{cur_sym}{format(dv.normalize(), 'f')}"))
                svg_pts.append({
                    "x": round(x, 1),
                    "y": round(y, 1),
                    "date": str(p.get("date") or ""),
                    "price": float(dv),
                    "price_exact": str(p.get("price_exact") or format(dv.normalize(), "f")),
                    "price_label": p_lbl,
                    "id": str(p.get("id") or ""),
                    "source_ref": str(p.get("source_ref") or ""),
                    "detail": str(p.get("display_options_summary_zh") or p.get("price_detail") or ""),
                    "nature": str(p.get("record_nature_label") or ""),
                    "outbound_stage": str(p.get("outbound_stage") or ""),
                    "outbound_stage_label": str(p.get("outbound_stage_label") or "群内历史记录（发送待查）"),
                    "customer_feedback_status": str(p.get("customer_feedback_status") or "none"),
                    "customer_feedback_label": str(p.get("customer_feedback_label") or "暂无客户反馈记录"),
                    "send_status": str(p.get("outbound_stage") or p.get("send_status") or "group_record_send_unverified"),
                    "send_status_label": str(p.get("outbound_stage_label") or "群内历史记录（发送待查）"),
                    "send_confirmed": bool(p.get("send_confirmed")),
                    "active_price_option_id": str(p.get("active_price_option_id") or p.get("selected_price_option_id") or ""),
                    "selected_price_option_id": str(p.get("active_price_option_id") or p.get("selected_price_option_id") or ""),
                    "parent_selected_price_option_id": str(p.get("parent_selected_price_option_id") or p.get("selected_price_option_id") or ""),
                    "active_option_source": str(p.get("active_option_source") or "parent_default"),
                    "primary_incoterm": str(p.get("primary_incoterm") or g["primary_incoterm"]),
                    "currency": str(p.get("currency") or g["currency"]),
                    "unit_basis": str(p.get("unit_basis") or g["unit_basis"]),
                    "price_usd_mt": p.get("price_usd_mt"),
                    "price_eur_mt": p.get("price_eur_mt"),
                    "price_options": list(p.get("price_options") or []),
                    "verification": str(p.get("verification_status_label") or ""),
                    "region": str(p.get("region") or ""),
                    "port": str(p.get("port_group") or ""),
                    "origin_port": str(p.get("origin_port_norm") or ""),
                    "origin_port_label_zh": str(p.get("origin_port_label_zh") or ""),
                    "dest_port": str(p.get("dest_port") if p.get("dest_port") is not None else (p.get("dest_market_or_port_norm") or "")),
                    "dest_port_label_zh": str(p.get("dest_port_label_zh") or ""),
                    "exact_spec_key": str(p.get("exact_spec_key") or ""),
                    "tonnage_class": str(p.get("tonnage_class") or ""),
                    "tonnage_label_zh": str(p.get("tonnage_label_zh") or ""),
                    "packaging": str(p.get("packaging_norm") or ""),
                    "packaging_label_zh": str(p.get("packaging_label_zh") or ""),
                    "tonnage": str(p.get("tonnage_basis") or p.get("tonnage_class") or ""),
                    "insurance_status": str(p.get("display_insurance_status") or p.get("insurance_status") or ""),
                    "insurance": str(p.get("display_insurance_label") or p.get("insurance_status_label") or ""),
                    "stale": str(p.get("stale_label") or ""),
                    "valid_until": str(p.get("valid_until") or ""),
                    "color": color,
                })
            svg_groups.append({
                "series_key": g["series_key"],
                "label": f"{g['product_label']} · {g['grade_bucket']}",
                "meta": f"{g['primary_incoterm']} · {g.get('exact_spec_key','')} · {g.get('tonnage_class','')} · {g.get('origin_port_norm','')}→{g.get('dest_market_or_port_norm','')} · {g.get('packaging_norm','')} · {g['currency']}/{g['unit_basis'].split('/')[-1]}",
                "point_count": len(svg_pts),
                "distinct_date_count": int(g.get("distinct_date_count") or len({pt["date"] for pt in svg_pts})),
                "series_kind": str(g.get("series_kind") or "historical_anchor"),
                "series_kind_label": str(g.get("series_kind_label") or "单期历史锚点（不连线）"),
                "has_line": bool(g.get("has_line")),
                "is_trend": bool(g.get("is_trend")),
                "line_note": str(g.get("line_note") or ("" if len(svg_pts) >= 2 else "同口径样本不足 2 条，仅显示离散点与明细")),
                "date_range": f"{dates[0]} → {dates[-1]}" if dates else "",
                "polyline": " ".join(f"{pt['x']},{pt['y']}" for pt in svg_pts),
                "color": color,
                "y_ticks": y_ticks,
                "x_ticks": x_ticks,
                "points": svg_pts,
            })

        # Build practical product-grouped historical reference anchor cards (no fake trend lines!)
        from aceler_kb.quotes_query import PRODUCT_LABELS_ZH
        _board_map: dict[str, list[dict[str, Any]]] = {}
        for r in recs:
            cp = str(r.get("canonical_product") or "unclassified")
            _board_map.setdefault(cp, []).append(r)
        reference_boards = [
            {
                "canonical_product": cp,
                "label": PRODUCT_LABELS_ZH.get(cp, cp),
                "count": len(items),
                "latest_date": max(str(x.get("date") or "") for x in items),
                "items": items[:6],
                "has_more": len(items) > 6,
            }
            for cp, items in sorted(_board_map.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        ]
        has_multi_date_series = any(g.get("has_line") for g in svg_groups)
        default_right_view = "chart" if has_multi_date_series else "anchors"

        mode_list_ui = [
            {"key": "全部", "label": "全部 7 类", "count": mode_counts.get("all", 0)},
            {"key": "fcl", "label": "整柜集装箱 FCL", "count": mode_counts.get("fcl", 0)},
            {"key": "lcl", "label": "海运拼箱 LCL", "count": mode_counts.get("lcl", 0)},
            {"key": "breakbulk", "label": "件杂货 / 散杂船", "count": mode_counts.get("breakbulk", 0)},
            {"key": "courier", "label": "国际快递 / 寄样", "count": mode_counts.get("courier", 0)},
            {"key": "rail_truck", "label": "铁路与陆运", "count": mode_counts.get("rail_truck", 0)},
            {"key": "air", "label": "空运 Air", "count": mode_counts.get("air", 0)},
            {"key": "destination_charges", "label": "目的港杂费与拖车", "count": mode_counts.get("destination_charges", 0)},
        ]
        regions = sorted({str(r.get("region") or "") for r in recs_all_items if r.get("region")})
        return {
            "view_mode": "anonymized_records",
            "active_tab": "freight" if tab == "freight" else "products",
            "layout": norm_layout,
            "default_layout_reason": "管理层默认「B 走势优先」快速看大势" if user.role in ("exec", "admin") else "业务员默认「C 并列查看」同步核条件与走势",
            "updated_at": qres["updated_at"],
            "generated_at": qres["generated_at"],
            "as_of_date": qres["as_of_date"],
            "as_of_timezone": qres["as_of_timezone"],
            "match_status": qres["match_status"],
            "match_notes": qres["match_notes"],
            "normalized_filters": qres["normalized_filters"],
            "regions": regions,
            "product_families": ["全部"] + [x[0] for x in _PRODUCT_FAMILY_KEYWORDS],
            "comparable_charts": svg_groups,
            "freight_timeline": _build_freight_timeline_data(freight),
            "fcl_route_bars": _build_fcl_route_bars(freight),
            "freight_regions": ["全部", "北美", "欧洲", "南亚与中东"],
            "shipping_modes": mode_list_ui,
            "selected_family": product_family or "全部",
            "selected_region": region or "全部",
            "selected_freight_region": freight_region or "全部",
            "freight_q": fq_arg,
            "selected_shipping_mode": sm_arg or "全部",
            "reference_boards": reference_boards,
            "default_right_view": default_right_view,
            "has_multi_date_series": has_multi_date_series,
            "selected_record_nature": record_nature or "all",
            "selected_incoterm": incoterm or "ALL",
            "selected_packaging": pkg_arg,
            "selected_tonnage": ton_arg,
            "fresh_only": fresh_only,
            "records": recs,
            "products_meta": qres_prod["products"],
            "freight_meta": qres_fr["freight"],
            "products_pagination": _mk_page_meta(qres_prod["products"]),
            "freight_pagination": _mk_page_meta(qres_fr["freight"]),
            "total_records": total_products_all,
            "total_freight": total_freight_all,
            "date_anomaly_products": qres_prod.get("date_anomaly_products", 0),
            "date_anomaly_freight": qres_fr.get("date_anomaly_freight", 0),
            "archived_count": sum(1 for r in recs_all_items if not r.get("is_within_30d", True)),
            "freight_lanes": freight,
            "q": q,
            "available_regions": qres["available_regions"],
            "chart_scope_disclaimer": qres_prod.get("chart_scope_disclaimer", ""),
            "excluded_from_chart": qres_prod["products"].get("excluded_from_chart", []),
            "freight_not_product_linked": False,
        }

    async def app_quotes(request: Request) -> Response:
        user = _get_web_user(request, auth)
        if not user:
            return _redirect_login(request)
        qp = request.query_params
        init_tab = "freight" if qp.get("tab") == "freight" else "products"
        data = _query_quotes_data(
            user,
            q=qp.get("q", "").strip(),
            region=qp.get("region", "").strip(),
            product_family=qp.get("product_family", "全部").strip(),
            freight_region=qp.get("freight_region", "全部").strip(),
            freight_q=qp.get("freight_q", "").strip(),
            shipping_mode=qp.get("shipping_mode", "全部").strip(),
            record_nature=qp.get("record_nature", "all").strip(),
            incoterm=qp.get("incoterm", "ALL").strip(),
            packaging=qp.get("packaging", "").strip(),
            tonnage=qp.get("tonnage", "").strip(),
            fresh_only=qp.get("fresh_only", "0") in ("1", "true", "yes"),
            tab=init_tab,
            layout=qp.get("layout", "").strip(),
            offset=int(qp.get("offset", "0") or 0),
            limit=int(qp.get("limit", "60") or 60),
        )
        ctx = _base_ctx(request, user, "quotes", "报价参考")
        ctx.update(data)
        return _render("quotes.html", ctx)

    async def app_codex(request: Request) -> Response:
        user = _get_web_user(request, auth)
        if not user:
            return _redirect_login(request)
        # Web prompt form retired; Codex is now configured directly via 1-minute Codex Kit!
        return RedirectResponse("/app/profile#codex-setup", status_code=302)

    async def app_profile(request: Request) -> Response:
        user = _get_web_user(request, auth)
        if not user:
            return _redirect_login(request)
        ctx = _base_ctx(request, user, "profile", "我的对外名片")
        ctx["saved_msg"] = ""
        ctx["error_msg"] = ""
        return _render("profile.html", ctx)

    # ---------- JSON / HTMX APIs (/api/v1/*) ----------

    async def api_me(request: Request) -> JSONResponse:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        prof = auth.get_profile(user.user_id)
        return JSONResponse(
            {
                "ok": True,
                "user_id": user.user_id,
                "display_name": user.display_name,
                "role": user.role,
                "profile_completed": bool(prof) or user.role in ("admin", "exec"),
                "profile": prof,
            }
        )

    async def api_profile_get(request: Request) -> JSONResponse:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        return JSONResponse({"ok": True, "profile": auth.get_profile(user.user_id)})

    async def api_profile_save(request: Request) -> Response:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        ct = request.headers.get("content-type", "").lower()
        if "application/json" in ct:
            data = await request.json()
            is_json = True
        else:
            form = await request.form()
            data = dict(form)
            is_json = False

        csrf_err = _check_csrf(request, auth, public_base_url, str(data.get("csrf_token") or ""))
        if csrf_err:
            if is_json:
                return _json_err(csrf_err, 403)
            ctx = _base_ctx(request, user, "profile", "我的对外名片")
            ctx["saved_msg"] = ""
            ctx["error_msg"] = csrf_err
            return _render("profile.html", ctx, status_code=403)

        try:
            saved = auth.upsert_profile(
                user_id=user.user_id,
                display_name_en=str(data.get("display_name_en") or ""),
                email=str(data.get("email") or ""),
                title_en=str(data.get("title_en") or ""),
                phone=str(data.get("phone") or ""),
                whatsapp=str(data.get("whatsapp") or ""),
                cc_email=str(data.get("cc_email") or "quotes@aceler-demo.example.com"),
                role=user.role,
            )
        except ValueError as exc:
            if is_json:
                return _json_err(str(exc), 400)
            ctx = _base_ctx(request, user, "profile", "我的对外名片")
            ctx["saved_msg"] = ""
            ctx["error_msg"] = str(exc)
            return _render("profile.html", ctx, status_code=400)

        if is_json:
            return JSONResponse({"ok": True, "profile": saved})
        ctx = _base_ctx(request, user, "profile", "我的对外名片")
        ctx["saved_msg"] = "名片已保存！现在可正常下载文件，二区母版下载时将自动写入你的本人信息。"
        ctx["error_msg"] = ""
        return _render("profile.html", ctx)

    async def api_kb_search(request: Request) -> Response:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        q = request.query_params.get("q", "").strip()
        scope = request.query_params.get("scope", "all").strip()
        hits = repo.search(query=q, role=user.role, scope=scope, limit=12) if q else []
        auth.log_audit(user.user_id, "web:kb_search", f"{scope}:{q[:60]}", 200, f"hits={len(hits)}")
        if _wants_json(request):
            return JSONResponse({"ok": True, "query": q, "hits": hits})
        tmpl = jinja_env.get_template("partials/search_results.html")
        return HTMLResponse(tmpl.render(query=q, hits=hits, scope_labels=_SCOPE_LABELS))

    async def api_kb_redlines(request: Request) -> Response:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        country = request.query_params.get("country", "").strip()
        product = request.query_params.get("product", "").strip()
        scenario = request.query_params.get("scenario", "").strip()
        res = repo.check_redlines(country=country, product=product, scenario=scenario)
        auth.log_audit(user.user_id, "web:redlines", f"{country}|{product}", 200)
        if _wants_json(request):
            return JSONResponse({"ok": True, **res})
        tmpl = jinja_env.get_template("partials/redline_results.html")
        return HTMLResponse(tmpl.render(res=res))

    async def api_assets_list(request: Request) -> JSONResponse:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        zone = request.query_params.get("zone", "all")
        product = request.query_params.get("product", "")
        market = request.query_params.get("market", "")
        items = repo.list_assets(role=user.role, zone=zone, product=product, market=market)
        return JSONResponse({"ok": True, "assets": items, "styles": load_styles(_CONFIG_DIR), "photos": load_media_manifest(_CONFIG_DIR)})

    async def _serve_asset(request: Request, *, inline: bool) -> Response:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        asset_id = request.path_params["asset_id"]
        if user.role not in ("admin", "exec") and auth.get_profile(user.user_id) is None:
            auth.log_audit(user.user_id, "web:asset_preview" if inline else "web:asset_download", asset_id, 403, "profile_required")
            return JSONResponse({"error": "PROFILE_REQUIRED: 请先登记本人对外名片后再预览或下载文件"}, status_code=403)

        found, info, err = repo.get_asset(asset_id=asset_id, role=user.role)
        if not found or info is None:
            status = 403 if "权限不足" in err else 404
            auth.log_audit(user.user_id, "web:asset_preview" if inline else "web:asset_download", asset_id, status, err)
            return JSONResponse({"error": err}, status_code=status)

        if inline:
            allowed, reason = auth.check_preview_quota(user)
            action = "web:asset_preview"
        else:
            allowed, reason = auth.check_download_quota(user, kind="download")
            action = "web:asset_download"
        if not allowed:
            qstat = auth.get_quota_status(user)
            rid = _req_id(request)
            auth.log_audit(user.user_id, action, asset_id, 429, f"req_id={rid}|{reason}")
            _RL_LOGGER.warning("rate_limited req_id=%s user=%s action=%s asset=%s retry_after=%s", rid, user.user_id, action, asset_id, qstat["retry_after_seconds"])
            return JSONResponse(
                {"error": reason, "error_code": "QUOTA_EXCEEDED", "request_id": rid, "quota": qstat},
                status_code=429,
                headers={"Retry-After": str(qstat["retry_after_seconds"]), **({"X-Request-ID": rid} if rid else {})},
            )

        ext_rel = str(info.get("external_release") or "")
        purpose_q = (request.query_params.get("purpose") or ("internal_reference" if inline else "customer_delivery")).strip().lower()
        target_market_q = (request.query_params.get("target_market") or request.query_params.get("market") or "").strip()
        ok_acc, acc_status, acc_code, acc_msg, canonical_mkt = repo.validate_asset_access(
            info, purpose=purpose_q, target_market=target_market_q, inline=inline
        )
        if not ok_acc:
            auth.log_audit(user.user_id, action, asset_id, acc_status, f"{acc_code}:{purpose_q}|{target_market_q}")
            return JSONResponse(
                {
                    "error": f"{acc_code}: {acc_msg}",
                    "error_code": acc_code,
                    "external_release": ext_rel,
                    "allowed_markets": list(info.get("allowed_markets") or ["all"]),
                },
                status_code=acc_status,
            )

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
        disp = "inline" if inline else "attachment"
        ascii_name = _safe_ascii_filename(download_filename)
        utf8_name = quote(download_filename)

        if not inline and info["zone"] == "template_editable":
            prof = auth.get_profile(user.user_id)
            if prof:
                out_bytes, personalized = personalize_template_bytes(file_path, prof)
                out_sha = hashlib.sha256(out_bytes).hexdigest()
                auth.log_audit(user.user_id, action, info["asset_id"], 200, f"web personalized={personalized}")
                return Response(
                    content=out_bytes,
                    media_type=mime or "application/octet-stream",
                    headers={
                        "Content-Disposition": f'{disp}; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}',
                        "X-Asset-SHA256": out_sha,
                        "X-Asset-Personalized": "true" if personalized else "false",
                        "X-Aceler-Release-Policy": release_policy_hdr,
                        "X-Aceler-Bound-Market": canonical_mkt,
                        "Cache-Control": "private, no-store",
                    },
                )

        auth.log_audit(user.user_id, action, info["asset_id"], 200, f"{info['filename']} purpose={purpose_q} market={canonical_mkt}")
        return FileResponse(
            path=str(file_path),
            media_type=mime or "application/octet-stream",
            headers={
                "Content-Disposition": f'{disp}; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}',
                "X-Asset-SHA256": str(info["sha256"]),
                "X-Aceler-Release-Policy": release_policy_hdr,
                "X-Aceler-Bound-Market": canonical_mkt,
                "Cache-Control": "private, no-store",
            },
        )

    async def api_asset_download_link(request: Request) -> Response:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        asset_id = request.path_params["asset_id"]
        if user.role not in ("admin", "exec") and auth.get_profile(user.user_id) is None:
            auth.log_audit(user.user_id, "web:asset_download_link", asset_id, 403, "profile_required")
            return JSONResponse({"error": "PROFILE_REQUIRED: 请先登记本人对外名片后再申请下载链接", "error_code": "PROFILE_REQUIRED"}, status_code=403)
        allowed_lnk, lnk_reason = auth.check_download_quota(user, kind="link")
        if not allowed_lnk:
            qstat = auth.get_quota_status(user)
            rid = _req_id(request)
            auth.log_audit(user.user_id, "web:asset_download_link", asset_id, 429, f"req_id={rid}|{lnk_reason}")
            _RL_LOGGER.warning("rate_limited req_id=%s user=%s action=web:asset_download_link asset=%s retry_after=%s", rid, user.user_id, asset_id, qstat["retry_after_seconds"])
            return JSONResponse(
                {"error": lnk_reason, "error_code": "LINK_DAILY_QUOTA_EXCEEDED", "request_id": rid, "quota": qstat},
                status_code=429,
                headers={"Retry-After": str(qstat["retry_after_seconds"]), **({"X-Request-ID": rid} if rid else {})},
            )
        found, info, err = repo.get_asset(asset_id=asset_id, role=user.role)
        if not found or info is None:
            status = 403 if "权限不足" in err else 404
            auth.log_audit(user.user_id, "web:asset_download_link", asset_id, status, err)
            return JSONResponse({"error": err, "error_code": "ASSET_NOT_FOUND" if status == 404 else "FORBIDDEN"}, status_code=status)

        purpose_q = (request.query_params.get("purpose") or "customer_delivery").strip().lower()
        target_market_q = (request.query_params.get("target_market") or request.query_params.get("market") or "").strip()
        ok_acc, acc_status, acc_code, acc_msg, canonical_mkt = repo.validate_asset_access(
            info, purpose=purpose_q, target_market=target_market_q, inline=False
        )
        if not ok_acc:
            auth.log_audit(user.user_id, "web:asset_download_link", asset_id, acc_status, f"{acc_code}:{purpose_q}|{target_market_q}")
            return JSONResponse(
                {
                    "error": f"{acc_code}: {acc_msg}",
                    "error_code": acc_code,
                    "external_release": str(info.get("external_release") or ""),
                    "allowed_markets": list(info.get("allowed_markets") or ["all"]),
                },
                status_code=acc_status,
            )
        base_url = f"{request.url.scheme}://{request.url.netloc}"
        signed_url, expires = auth.sign_asset_url(
            base_url=base_url,
            asset_id=info["asset_id"],
            user_id=user.user_id,
            ttl_seconds=900,
            purpose=purpose_q,
            target_market=canonical_mkt,
        )
        auth.log_audit(user.user_id, "web:asset_download_link", info["asset_id"], 200, f"purpose={purpose_q}|market={canonical_mkt}")
        return JSONResponse({
            "ok": True,
            "asset_id": info["asset_id"],
            "url": signed_url,
            "purpose": purpose_q,
            "canonical_market": canonical_mkt,
            "expires": expires,
        })

    async def api_asset_download(request: Request) -> Response:
        return await _serve_asset(request, inline=False)

    async def api_asset_inline(request: Request) -> Response:
        return await _serve_asset(request, inline=True)

    async def api_media_preview(request: Request) -> Response:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        mid = request.path_params["media_id"].strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]+", mid):
            return JSONResponse({"error": "Invalid media id"}, status_code=400)

        target: Optional[Path] = None
        if mid.startswith("photo-"):
            photos = {str(p["media_id"]): p for p in load_media_manifest(_CONFIG_DIR)}
            item = photos.get(mid)
            if not item or user.role not in (item.get("roles") or ["sales", "exec", "admin"]):
                return JSONResponse({"error": "Not found or forbidden"}, status_code=404)
            target = _safe_media_path(_active_media_root(), str(item["preview_rel"]))
        elif mid.startswith("style_"):
            fname = mid if mid.endswith(".webp") else f"{mid}.webp"
            target = _safe_media_path(_active_media_root() / "thumbs", fname)
        elif mid.startswith("pdf_"):
            aid = mid[4:]
            found, _info, err = repo.get_asset(asset_id=aid, role=user.role)
            if not found:
                return JSONResponse({"error": err or "Forbidden"}, status_code=403 if "权限" in (err or "") else 404)
            target = _safe_media_path(_active_media_root() / "pdf_previews", f"{aid}_p1.webp")
        else:
            return JSONResponse({"error": "Unknown media prefix"}, status_code=404)

        if not target:
            return JSONResponse({"error": "Preview image not synced yet"}, status_code=404)
        return FileResponse(
            path=str(target),
            media_type="image/webp",
            headers={"Cache-Control": "private, max-age=3600"},
        )

    async def api_media_download(request: Request) -> Response:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        mid = request.path_params["media_id"].strip()
        photos = {str(p["media_id"]): p for p in load_media_manifest(_CONFIG_DIR)}
        item = photos.get(mid)
        if not item:
            return JSONResponse({"error": "Media not found"}, status_code=404)
        if user.role not in (item.get("roles") or ["sales", "exec", "admin"]):
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        if user.role not in ("admin", "exec") and auth.get_profile(user.user_id) is None:
            auth.log_audit(user.user_id, "web:asset_download", mid, 403, "profile_required")
            return JSONResponse({"error": "PROFILE_REQUIRED: 请先登记本人对外名片后再下载实拍图"}, status_code=403)
        if bool(item.get("eu_blocked")) and request.query_params.get("confirm_non_eu", "") != "1":
            auth.log_audit(user.user_id, "web:asset_download", mid, 400, "eu_blocked_unconfirmed")
            return JSONResponse(
                {"error": "该图片涉及白刚玉（WFA），仅限非欧盟客户使用！请勾选「确认发往非欧盟市场」后再下载。"},
                status_code=400,
            )
        allowed, reason = auth.check_download_quota(user, kind="download")
        if not allowed:
            qstat = auth.get_quota_status(user)
            rid = _req_id(request)
            auth.log_audit(user.user_id, "web:asset_download", mid, 429, f"req_id={rid}|{reason}")
            _RL_LOGGER.warning("rate_limited req_id=%s user=%s action=web:asset_download media=%s retry_after=%s", rid, user.user_id, mid, qstat["retry_after_seconds"])
            return JSONResponse(
                {"error": reason, "error_code": "DOWNLOAD_DAILY_QUOTA_EXCEEDED", "request_id": rid, "quota": qstat},
                status_code=429,
                headers={"Retry-After": str(qstat["retry_after_seconds"]), **({"X-Request-ID": rid} if rid else {})},
            )

        target = _safe_media_path(_active_media_root(), str(item["download_rel"]))
        if not target:
            return JSONResponse({"error": "Image file not synced yet"}, status_code=404)
        dl_name = str(item.get("filename") or target.name)
        if bool(item.get("eu_blocked")) and not dl_name.startswith("[仅非欧盟_严禁发EU]_"):
            dl_name = f"[仅非欧盟_严禁发EU]_{dl_name}"
        ascii_name = _safe_ascii_filename(dl_name)
        utf8_name = quote(dl_name)
        auth.log_audit(user.user_id, "web:asset_download", mid, 200, dl_name)
        return FileResponse(
            path=str(target),
            media_type="image/jpeg",
            headers={
                "Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}',
                "Cache-Control": "private, no-store",
            },
        )

    async def api_quotes(request: Request) -> Response:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        q = request.query_params.get("q", "").strip()
        region = request.query_params.get("region", "").strip()
        product_family = request.query_params.get("product_family", "全部").strip()
        freight_region = request.query_params.get("freight_region", "全部").strip()
        freight_q = request.query_params.get("freight_q", "").strip()
        shipping_mode = request.query_params.get("shipping_mode", "全部").strip()
        freight_group = request.query_params.get("freight_group", "全部").strip()
        fresh_only = request.query_params.get("fresh_only", "0") in ("1", "true", "yes")
        tab = "freight" if request.query_params.get("tab") == "freight" else "products"
        data = _query_quotes_data(
            user,
            q=q,
            region=region,
            product_family=product_family,
            freight_region=freight_region,
            freight_q=freight_q,
            shipping_mode=shipping_mode,
            freight_group=freight_group,
            record_nature=request.query_params.get("record_nature", "all").strip(),
            incoterm=request.query_params.get("incoterm", "ALL").strip(),
            packaging=request.query_params.get("packaging", "").strip(),
            tonnage=request.query_params.get("tonnage", "").strip(),
            fresh_only=fresh_only,
            tab=tab,
            layout=request.query_params.get("layout", "").strip(),
            offset=int(request.query_params.get("offset", "0") or 0),
            limit=int(request.query_params.get("limit", "60") or 60),
        )
        if _wants_json(request):
            return JSONResponse({"ok": True, **data})
        tmpl = jinja_env.get_template("partials/quote_tables.html")
        return HTMLResponse(tmpl.render(**data))

    async def api_codex_kit_download(request: Request) -> Response:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        if not _CODEX_KIT_DIR.is_dir():
            return JSONResponse({"error": "Codex Kit 尚未部署"}, status_code=404)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for p in sorted(_CODEX_KIT_DIR.rglob("*")):
                if p.is_file() and not p.name.startswith(".") and "__pycache__" not in p.parts:
                    arc = f"Aceler_Codex_Kit/{p.relative_to(_CODEX_KIT_DIR).as_posix()}"
                    zinfo = zipfile.ZipInfo(arc)
                    zinfo.external_attr = (0o755 if p.suffix == ".sh" else 0o644) << 16
                    zf.writestr(zinfo, p.read_bytes())
        auth.log_audit(user.user_id, "web:codex_kit_download", "Aceler_Codex_Kit.zip", 200)
        return Response(
            content=buf.getvalue(),
            media_type="application/zip",
            headers={
                "Content-Disposition": 'attachment; filename="Aceler_Codex_Kit.zip"',
                "Cache-Control": "private, no-store",
            },
        )

    async def api_codex_prompt(request: Request) -> Response:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        ct = request.headers.get("content-type", "").lower()
        if "application/json" in ct:
            payload = await request.json()
            is_json = True
        else:
            form = await request.form()
            payload = dict(form)
            is_json = False

        csrf_err = _check_csrf(request, auth, public_base_url, str(payload.get("csrf_token") or ""))
        if csrf_err:
            return _json_err(csrf_err, 403)

        country = str(payload.get("country") or "").strip()
        custom_country = str(payload.get("custom_country") or "").strip()
        if custom_country:
            country = custom_country
        product_code = str(payload.get("product_code") or "P01").strip()
        doc_type = str(payload.get("doc_type") or "cold_email").strip()
        style_id = str(payload.get("style_id") or "").strip()
        custom_context = str(payload.get("custom_context") or "").strip()[:2000]

        res = build_codex_prompt(
            repo,
            load_styles(_CONFIG_DIR),
            role=user.role,
            country=country,
            product_code=product_code,
            doc_type=doc_type,
            style_id=style_id,
            custom_context=custom_context,
            user_profile=auth.get_profile(user.user_id),
        )
        auth.log_audit(user.user_id, "web:codex_prompt", f"{country}|{product_code}|{doc_type}", 200)
        if is_json and not _is_htmx(request):
            return JSONResponse({"ok": True, **res})
        tmpl = jinja_env.get_template("partials/codex_output.html")
        return HTMLResponse(tmpl.render(result=res))

    async def api_outreach_summary(request: Request) -> JSONResponse:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        if user.role not in ("admin", "exec"):
            auth.log_audit(user.user_id, "web:admin_denied", "/api/v1/outreach/summary", 403, f"role={user.role}")
            return JSONResponse({"error": "Forbidden: exec or admin role required"}, status_code=403)
        return JSONResponse({"ok": True, **load_snapshot(data_dir, "outreach_summary")})

    async def api_admin_audit_view(request: Request) -> JSONResponse:
        user = _get_web_user(request, auth, allow_bearer=True)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        if user.role not in ("admin", "exec"):
            auth.log_audit(user.user_id, "web:admin_denied", "/api/v1/admin/audit-view", 403, f"role={user.role}")
            return JSONResponse({"error": "Forbidden: exec or admin role required"}, status_code=403)
        hours = max(1, min(int(request.query_params.get("hours", "24")), 168))
        limit = max(1, min(int(request.query_params.get("limit", "60")), 200))
        return JSONResponse(
            {
                "ok": True,
                "summary": auth.get_usage_summary(hours=hours, include_test=False),
                "logs": auth.get_audit_logs(limit=limit),
                "users": auth.list_users(),
            }
        )

    return [
        Route("/", root_redirect, methods=["GET"]),
        Mount("/app/static", app=StaticFiles(directory=str(_STATIC_DIR)), name="app_static"),
        Route("/app/login", login_page, methods=["GET"]),
        Route("/app", app_home, methods=["GET"]),
        Route("/app/exec", app_exec, methods=["GET"]),
        Route("/app/kb", app_kb, methods=["GET"]),
        Route("/app/kb/doc", app_kb_doc, methods=["GET"]),
        Route("/app/assets", app_assets, methods=["GET"]),
        Route("/app/quotes", app_quotes, methods=["GET"]),
        Route("/app/codex", app_codex, methods=["GET"]),
        Route("/app/profile", app_profile, methods=["GET"]),
        Route("/api/v1/auth/login", api_auth_login, methods=["POST"]),
        Route("/api/v1/auth/redeem", api_auth_redeem, methods=["POST"]),
        Route("/api/v1/auth/logout", api_auth_logout, methods=["POST"]),
        Route("/api/v1/me", api_me, methods=["GET"]),
        Route("/api/v1/profile", api_profile_get, methods=["GET"]),
        Route("/api/v1/profile", api_profile_save, methods=["POST", "PUT"]),
        Route("/api/v1/kb/search", api_kb_search, methods=["GET"]),
        Route("/api/v1/kb/redlines", api_kb_redlines, methods=["GET"]),
        Route("/api/v1/assets", api_assets_list, methods=["GET"]),
        Route("/api/v1/assets/{asset_id}/download-link", api_asset_download_link, methods=["GET"]),
        Route("/api/v1/assets/{asset_id}/download", api_asset_download, methods=["GET"]),
        Route("/api/v1/assets/{asset_id}/inline", api_asset_inline, methods=["GET"]),
        Route("/api/v1/media/preview/{media_id}", api_media_preview, methods=["GET"]),
        Route("/api/v1/media/download/{media_id}", api_media_download, methods=["GET"]),
        Route("/api/v1/quotes", api_quotes, methods=["GET"]),
        Route("/api/v1/codex/prompt", api_codex_prompt, methods=["POST"]),
        Route("/api/v1/codex-kit/download", api_codex_kit_download, methods=["GET"]),
        Route("/api/v1/outreach/summary", api_outreach_summary, methods=["GET"]),
        Route("/api/v1/admin/audit-view", api_admin_audit_view, methods=["GET"]),
    ]
