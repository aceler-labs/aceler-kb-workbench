"""Read-only hot-reloading SQLite FTS5 + bilingual alias knowledge repository."""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Optional

import yaml

# Bilingual domain aliases so English codes and Chinese mineral terms hit seamlessly.
_ALIAS_GROUPS: list[tuple[str, ...]] = [
    ("sic", "碳化硅", "黑碳化硅", "绿碳化硅", "silicon carbide"),
    ("dbm", "重烧镁", "重烧镁砂", "dead burned magnesia"),
    ("ccm", "轻烧镁", "轻烧氧化镁", "caustic calcined magnesia"),
    ("fm", "电熔镁", "电熔镁砂", "fused magnesia"),
    ("wfa", "白刚玉", "white fused alumina"),
    ("bfa", "棕刚玉", "brown fused alumina"),
    ("ta", "板状刚玉", "tabular alumina"),
    ("bauxite", "矾土", "铝矾土", "煅烧矾土", "煅烧铝矾土"),
    ("mullite", "莫来石", "电熔莫来石", "烧结莫来石", "sm70", "m70"),
    ("chamotte", "焦宝石", "flint clay"),
    ("microsilica", "微硅粉", "加密微硅粉", "silica fume"),
    ("fused silica", "熔融石英"),
    ("eu", "eu27", "欧盟"),
    ("uk", "britain", "英国"),
    ("india", "印度"),
    ("brazil", "brasil", "巴西"),
    ("turkey", "türkiye", "turkiye", "土耳其"),
    ("korea", "韩国"),
    ("japan", "日本"),
    ("russia", "俄罗斯"),
    ("cif", "fob", "ddp", "dap"),
    ("coa", "化验单", "参考化验单"),
    ("tds", "规格书", "技术规格书"),
    ("sds", "msds", "安全数据表"),
    ("crm", "归属", "撞单", "线索"),
    ("reach", "eu reach", "2020/878"),
]

_STOPWORDS = {
    "的", "了", "吗", "呢", "是", "在", "和", "与", "或", "及", "对", "为",
    "有", "无", "这", "那", "我", "你", "他", "怎么", "如何", "什么", "哪些",
    "the", "and", "for", "with", "how", "what", "when", "can", "to", "of", "in", "a", "an",
}

_SCOPE_CLASS_LABEL = {
    "team_sop": "团队通用标准作业流程（SOP）",
    "company_policy": "当前公司口径（正式）",
    "kb_guidance": "知识库调用与分层规范",
    "reusable_method": "可复用业务方法（具体价格/交期/规格须回查现行原件）",
    "market_research_and_method": "市场研究与开发方法（带日期建议，非承诺）",
    "historical_case": "历史客户案例（严禁将旧价格/旧阶段/旧指标直接套给新客户）",
    "team_playbook": "团队实战打法与避雷经验（脱敏版）",
    "internal_tech_ref": "内部技术参数底稿（仅查数参考，严禁原件直发）",
    "asset_content": "业务文件正文索引（请核对适用市场与审批红线）",
    "asset_catalog": "过审成品与可用母版总索引",
}


VALID_SCOPES: tuple[str, ...] = (
    "all",
    "sop",
    "company",
    "feishu",
    "playbook",
    "assets",
    "tech_refs",
    "pricing_experience",
)

# Entity tokens for cross-product conflict damping during multi-keyword search.
_PRODUCT_ENTITY_GROUPS: list[tuple[str, tuple[str, ...]]] = [
    ("sic", ("碳化硅", "黑碳化硅", "绿碳化硅", "sic", "silicon carbide")),
    ("magnesia", ("镁砂", "重烧镁", "电熔镁", "轻烧镁", "镁质", "dbm", "ccm", "fm", "magnesia")),
    ("alumina", ("刚玉", "白刚玉", "棕刚玉", "板状刚玉", "wfa", "bfa", "tabular alumina")),
    ("bauxite", ("矾土", "铝矾土", "bauxite")),
    ("mullite", ("莫来石", "mullite", "m70")),
    ("silica", ("熔融石英", "微硅粉", "fused silica", "microsilica")),
    ("chamotte", ("焦宝石", "chamotte", "flint clay")),
    ("electrode", ("石墨电极", "graphite electrode")),
]


def _extract_terms(query: str) -> tuple[list[str], list[str]]:
    """Return (primary_terms, expanded_terms) handling English codes & CJK phrases."""
    q = (query or "").strip().lower()
    if not q:
        return [], []
    raw_tokens = re.findall(r"[a-z0-9][a-z0-9._/-]*|[\u4e00-\u9fff]+", q)
    primary: list[str] = []
    seen: set[str] = set()

    def add(tok: str, target: list[str]) -> None:
        t = tok.strip()
        if not t or t in _STOPWORDS or t in seen:
            return
        seen.add(t)
        target.append(t)

    for tok in raw_tokens:
        if re.match(r"^[\u4e00-\u9fff]+$", tok):
            if len(tok) <= 4:
                add(tok, primary)
            else:
                add(tok, primary)
                # Add overlapping 2-char bigrams for long Chinese clauses.
                for i in range(len(tok) - 1):
                    add(tok[i : i + 2], primary)
        else:
            add(tok, primary)

    expanded: list[str] = []
    for group in _ALIAS_GROUPS:
        if any(alias in q or alias in primary for alias in group):
            for alias in group:
                if alias not in seen:
                    seen.add(alias)
                    expanded.append(alias)

    return primary[:20], expanded[:24]


def _make_snippet(text: str, terms: list[str], width: int = 220) -> str:
    clean = re.sub(r"\s+", " ", text or "").strip()
    if not clean:
        return ""
    lower = clean.lower()
    best_pos = -1
    for t in terms:
        pos = lower.find(t)
        if pos != -1 and (best_pos == -1 or pos < best_pos):
            best_pos = pos
    if best_pos == -1:
        return clean[:width] + ("..." if len(clean) > width else "")
    start = max(0, best_pos - 60)
    end = min(len(clean), best_pos + width - 60)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(clean) else ""
    return f"{prefix}{clean[start:end]}{suffix}"


def _slice_markdown_section(body: str, section: str) -> Optional[str]:
    target = section.strip().lower()
    if not target:
        return body
    lines = body.splitlines()
    start_idx = None
    start_level = None
    for idx, line in enumerate(lines):
        hm = re.match(r"^(#{1,4})\s+(.+?)\s*$", line)
        if not hm:
            continue
        level = len(hm.group(1))
        heading = hm.group(2).lower()
        if start_idx is None and target in heading:
            start_idx = idx
            start_level = level
        elif start_idx is not None and start_level is not None and level <= start_level:
            return "\n".join(lines[start_idx:idx]).strip()
    if start_idx is not None:
        return "\n".join(lines[start_idx:]).strip()
    return None


class KBRepository:
    """Thread-safe hot-reloading reader over the active release."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self._lock = threading.Lock()
        self._loaded_version: Optional[str] = None
        self._loaded_rel_dir: Optional[Path] = None
        self._meta: dict[str, str] = {}
        self._redlines: dict[str, Any] = {}
        self._db_path: Optional[Path] = None

    def _active_release_dir(self) -> tuple[str, Path]:
        # Prefer single-pointer atomic generation directory (QA-07) when present.
        from aceler_kb.web.snapshots import resolve_active_generation_dir

        gen_ptr = self.data_dir / "current_generation.json"
        if gen_ptr.is_file():
            gen_dir = resolve_active_generation_dir(self.data_dir)
            if gen_dir is not None and (gen_dir / "release" / "kb.sqlite").is_file():
                try:
                    meta = json.loads(gen_ptr.read_text(encoding="utf-8"))
                    ver = str(meta.get("release_version") or meta.get("generation_id") or gen_dir.name).strip()
                except (OSError, ValueError, TypeError):
                    ver = gen_dir.name
                return ver, gen_dir / "release"

        pointer = self.data_dir / "current_release.txt"
        if not pointer.exists():
            raise RuntimeError("知识库尚未发布：缺少 current_generation.json / current_release.txt")
        version = pointer.read_text(encoding="utf-8").strip()
        if not version or "/" in version or ".." in version:
            raise RuntimeError("非法的 current_release.txt 版本号")
        rel_dir = self.data_dir / "releases" / version
        if not (rel_dir / "kb.sqlite").exists():
            raise RuntimeError(f"发布目录缺失 kb.sqlite：{rel_dir}")
        display_ver = version.split("__", 1)[0] if "__" in version else version
        return display_ver, rel_dir

    def ensure_loaded(self) -> tuple[str, Path]:
        version, rel_dir = self._active_release_dir()
        rel_resolved = rel_dir.resolve()
        with self._lock:
            if self._loaded_version != version or self._loaded_rel_dir != rel_resolved:
                db_path = rel_resolved / "kb.sqlite"
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                try:
                    meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
                    meta = {str(k): str(v) for k, v in meta_rows}
                finally:
                    conn.close()
                redlines_path = rel_resolved / "redlines.yaml"
                redlines = (
                    yaml.safe_load(redlines_path.read_text(encoding="utf-8"))
                    if redlines_path.exists()
                    else {}
                )
                self._meta = meta
                self._redlines = redlines or {}
                self._db_path = db_path
                self._loaded_version = version
                self._loaded_rel_dir = rel_resolved
            assert self._loaded_version is not None and self._loaded_rel_dir is not None
            return self._loaded_version, self._loaded_rel_dir

    def _connect_ro(self) -> sqlite3.Connection:
        self.ensure_loaded()
        assert self._db_path is not None
        conn = sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def get_status(self) -> dict[str, Any]:
        version, _ = self.ensure_loaded()
        return {
            "version": version,
            "built_at": self._meta.get("built_at", ""),
            "doc_count": int(self._meta.get("doc_count", "0")),
            "asset_count": int(self._meta.get("asset_count", "0")),
            "content_sha256": self._meta.get("content_sha256", ""),
        }

    def list_docs(self, role: str, scope: str = "all") -> list[dict[str, Any]]:
        """List role-visible documents with metadata (used by web nav & inline doc linking)."""
        scope_filter = (scope or "all").strip().lower()
        with self._connect_ro() as conn:
            rows = conn.execute(
                "SELECT doc_id, scope, title, summary, knowledge_class, as_of, roles_json, asset_id "
                "FROM docs ORDER BY scope, doc_id"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            if role not in json.loads(r["roles_json"]):
                continue
            if scope_filter != "all" and r["scope"] != scope_filter:
                continue
            out.append(
                {
                    "doc_id": str(r["doc_id"]),
                    "scope": str(r["scope"]),
                    "title": str(r["title"]),
                    "summary": str(r["summary"] or ""),
                    "knowledge_class": str(r["knowledge_class"]),
                    "as_of": str(r["as_of"]),
                    "asset_id": r["asset_id"],
                }
            )
        return out

    def get_index(self, role: str, scope: str = "all") -> str:
        status = self.get_status()
        with self._connect_ro() as conn:
            docs = conn.execute(
                "SELECT doc_id, scope, title, knowledge_class, as_of, roles_json, asset_id "
                "FROM docs ORDER BY scope, doc_id"
            ).fetchall()
            assets = conn.execute(
                "SELECT asset_id, zone, tag, title, category, market_scope, roles_json "
                "FROM assets ORDER BY zone, category, asset_id"
            ).fetchall()

        lines: list[str] = [
            "# Aceler 团队知识库总导航（远程只读 MCP）",
            "",
            f"- **当前版本**：`{status['version']}`（构建于 `{status['built_at']}`）",
            f"- **当前身份权限**：`{role}` | **文档总数**：{status['doc_count']} | **受控文件总数**：{status['asset_count']}",
            "- **调用铁律**：查公司规则与产品卡优先读 `company/*`；查核价/方法/培训优先读 `feishu/*`；查相似打法读 `playbook/*`；查 35 份历史技术底数读 `tech_refs/*`；涉及当前价格、交期、批次保证值或客户阶段，**必须核查最新原件/飞书报价群/Twenty CRM**。",
            "",
        ]

        scope_filter = (scope or "all").strip().lower()
        if scope_filter not in VALID_SCOPES:
            raise ValueError(f"INVALID_SCOPE: 非法栏目 `{scope}`。可选：{', '.join(VALID_SCOPES)}")
        grouped: dict[str, list[sqlite3.Row]] = {}
        for d in docs:
            roles = json.loads(d["roles_json"])
            if role not in roles:
                continue
            if scope_filter != "all" and d["scope"] != scope_filter:
                continue
            grouped.setdefault(d["scope"], []).append(d)

        scope_titles = {
            "sop": "〇、团队写信与文件复用 SOP（sop，必读）",
            "company": "一、公司全信息（company）",
            "feishu": "二、飞书知识库正式页（feishu）",
            "playbook": "三、外贸进化大脑 · 团队脱敏版（playbook）",
            "tech_refs": "四、历史技术底稿汇总（tech_refs · 内部查数参考）",
            "pricing_experience": "五、报价谈判与物流核算实战经验（pricing_experience）",
            "assets": "六、过审通用资料、法规底本与参考/骨架总览（assets）",
        }
        visible_kb_count = 0
        for key in ("sop", "company", "feishu", "playbook", "tech_refs", "pricing_experience", "assets"):
            rows = grouped.get(key)
            if not rows:
                continue
            lines.append(f"## {scope_titles.get(key, key)}")
            for r in rows:
                if key == "assets" and r["asset_id"]:
                    continue  # Detailed asset table listed below.
                visible_kb_count += 1
                lines.append(f"- `{r['doc_id']}` — {r['title']}（`as_of: {r['as_of']}`）")
            lines.append("")

        visible_asset_count = 0
        if scope_filter in ("all", "assets"):
            visible_assets = [a for a in assets if role in json.loads(a["roles_json"])]
            visible_asset_count = len(visible_assets)
            if visible_assets:
                lines.append("## 七、可调取文件资产（PDF / Word / Excel）")
                lines.append("使用 `kb_list_assets` 筛选、`kb_get_doc(doc_id='asset:<id>')` 读正文，或 `kb_get_asset_url(asset_id='<id>', purpose=..., target_market=...)` 获取 15 分钟签名下载短链。")
                for a in visible_assets:
                    lines.append(
                        f"- `{a['asset_id']}` [{a['tag']}] — {a['title']} | 适用：{a['market_scope']}"
                    )
                lines.append("")

        if scope_filter == "all":
            lines.insert(
                4,
                f"- **明细核对**：本目录完整列出 **{visible_kb_count}** 篇知识正文 + **{visible_asset_count}** 份受控文件资产 = **{visible_kb_count + visible_asset_count}** 条（无隐藏项）。",
            )
        elif visible_kb_count == 0 and visible_asset_count == 0:
            lines.append(f"（栏目 `{scope_filter}` 下暂无当前角色可读条目。）")

        return "\n".join(lines).strip()

    def search(
        self,
        query: str,
        role: str,
        scope: str = "all",
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        if limit is None or int(limit) < 1:
            raise ValueError(f"INVALID_LIMIT: limit 必须 >= 1（当前传入 {limit}）。")
        scope_filter = (scope or "all").strip().lower()
        if scope_filter not in VALID_SCOPES:
            raise ValueError(f"INVALID_SCOPE: 非法栏目 `{scope}`。可选：{', '.join(VALID_SCOPES)}")
        primary, expanded = _extract_terms(query)
        if not primary and not expanded:
            return []
        q_lower = (query or "").strip().lower()
        safe_limit = min(int(limit), 20)
        q_entities = {
            ent for ent, kws in _PRODUCT_ENTITY_GROUPS if any(kw in q_lower for kw in kws)
        }

        template_intent = any(
            kw in q_lower
            for kw in ("模板", "母版", "报价单", "template", "quotation", "下载", "原件", "pdf", "docx", "xlsx")
        )
        tactics_intent = any(
            kw in q_lower
            for kw in ("破冰", "领英", "话术", "怎么回", "怎么解释", "涨价", "避雷", "踩坑", "打法", "祝福")
        )
        sop_intent = any(
            kw in q_lower
            for kw in ("写信", "开发信", "5步", "五步", "sop", "流程", "自审", "匹配度", "止损")
        )
        policy_intent = any(
            kw in q_lower for kw in ("红线", "禁写", "reach", "ddp", "wfa", "bfa")
        )

        with self._connect_ro() as conn:
            # 1) FTS5 trigram bonus hits for terms >= 3 chars (capped to avoid long-doc flooding).
            fts_bonus: dict[str, float] = {}
            trigram_terms = [t for t in primary if len(t) >= 3][:6]
            for term in trigram_terms:
                safe_q = '"' + term.replace('"', '""') + '"'
                try:
                    hits = conn.execute(
                        "SELECT doc_id, bm25(docs_fts) AS rank FROM docs_fts WHERE docs_fts MATCH ? LIMIT 40",
                        (safe_q,),
                    ).fetchall()
                    for h in hits:
                        bonus = max(0.5, min(3.5, -float(h["rank"])))
                        fts_bonus[h["doc_id"]] = fts_bonus.get(h["doc_id"], 0.0) + bonus
                except sqlite3.OperationalError:
                    continue

            rows = conn.execute(
                "SELECT doc_id, scope, title, summary, tags, body, knowledge_class, as_of, do_not_use_for, roles_json, asset_id "
                "FROM docs"
            ).fetchall()

        results: list[tuple[float, dict[str, Any]]] = []
        all_terms = primary + expanded
        for r in rows:
            roles = json.loads(r["roles_json"])
            if role not in roles:
                continue
            if scope_filter != "all" and r["scope"] != scope_filter:
                continue

            doc_id = str(r["doc_id"])
            title_l = str(r["title"]).lower()
            tags_l = str(r["tags"]).lower()
            summary_l = str(r["summary"]).lower()
            body_text = str(r["body"])
            body_l = body_text.lower()
            did_l = doc_id.lower()
            len_damp = 1.0 + len(body_text) / 15000.0

            score = fts_bonus.get(doc_id, 0.0) / (1.0 + len(body_text) / 30000.0)
            matched_terms: list[str] = []
            title_tag_hits = 0

            for t in primary:
                hit = False
                tt_hit = False
                if t in title_l:
                    score += 15.0
                    hit = True
                    tt_hit = True
                if t in tags_l:
                    score += 12.0
                    hit = True
                    tt_hit = True
                if t in did_l:
                    score += 8.0
                    hit = True
                if t in summary_l:
                    score += 5.0
                    hit = True
                occ = body_l.count(t)
                if occ > 0:
                    score += (min(occ, 4) * 1.1) / len_damp
                    hit = True
                if tt_hit:
                    title_tag_hits += 1
                if hit:
                    matched_terms.append(t)

            if title_tag_hits >= 2:
                score += 10.0

            for t in expanded:
                if t in title_l:
                    score += 5.0
                    matched_terms.append(t)
                elif t in tags_l:
                    score += 4.0
                    matched_terms.append(t)
                elif t in body_l:
                    score += 1.0 / len_damp
                    matched_terms.append(t)

            if score <= 0:
                continue

            # Intent-aware boosts so templates/playbooks/policy docs surface over giant historical cases.
            if template_intent and r["scope"] == "assets" and (r["asset_id"] or doc_id == "assets/catalog"):
                score += 16.0
                if "母版" in q_lower or "模板" in q_lower or "template" in q_lower:
                    if doc_id.startswith("asset:tpl-"):
                        score += 10.0
            if tactics_intent and r["scope"] == "playbook":
                score += 14.0
            if sop_intent and r["scope"] == "sop":
                score += 18.0
            if policy_intent and doc_id in ("company/01_口径_可写与禁写", "company/07_客户常问FAQ"):
                score += 24.0 if not template_intent else 8.0

            # Entity-consistency damping: e.g. when querying "碳化硅 批次 COA", demote magnesia-only docs and boost SiC docs over generic templates.
            if q_entities:
                head_text = f"{title_l} {did_l}"
                doc_entities = {
                    ent for ent, kws in _PRODUCT_ENTITY_GROUPS if any(kw in head_text for kw in kws)
                }
                if doc_entities and not (doc_entities & q_entities):
                    score *= 0.45
                elif doc_entities & q_entities:
                    score += 18.0 if not template_intent else 8.0
                elif not template_intent and doc_id.startswith("asset:tpl-"):
                    score *= 0.65

            if r["scope"] == "company":
                score += 1.2
            elif r["knowledge_class"] == "reusable_method":
                score += 0.9
            elif r["knowledge_class"] == "kb_guidance":
                score += 0.6

            snippet = _make_snippet(body_text, matched_terms or all_terms)
            k_cls = str(r["knowledge_class"] or "")
            k_label = _SCOPE_CLASS_LABEL.get(k_cls, k_cls)
            dnu = str(r["do_not_use_for"] or "").strip()
            warning_tag = ""
            if k_cls == "historical_case":
                warning_tag = "历史案例·严禁直套现价"
            elif k_cls == "internal_tech_ref":
                warning_tag = "内部技术参考·禁原件直发"
            elif dnu:
                warning_tag = f"禁用范围：{dnu[:42]}"
            else:
                head_sample = body_text[:600]
                if any(w in head_sample for w in ("严禁直发", "禁原件直发", "暂停外发", "暂禁", "禁止直接外发")):
                    warning_tag = "含限制警示·发前必核原文"
            if warning_tag and f"[{warning_tag}]" not in snippet and warning_tag not in snippet:
                snippet = f"[{warning_tag}] {snippet}"
            results.append(
                (
                    round(score, 2),
                    {
                        "doc_id": doc_id,
                        "scope": r["scope"],
                        "title": r["title"],
                        "knowledge_class": k_cls,
                        "knowledge_class_label": k_label,
                        "as_of": r["as_of"],
                        "warning_tag": warning_tag,
                        "score": round(score, 2),
                        "asset_id": r["asset_id"],
                        "matched_terms": matched_terms[:8],
                        "snippet": snippet,
                    },
                )
            )

        results.sort(key=lambda pair: (-pair[0], pair[1]["doc_id"]))
        return [item for _, item in results[:safe_limit]]

    def get_doc(
        self,
        doc_id: str,
        role: str,
        section: str = "",
        offset: int = 0,
        max_chars: int = 8000,
        for_web: bool = False,
    ) -> tuple[bool, str]:
        target_id = (doc_id or "").strip()
        if target_id.startswith("kb://"):
            target_id = target_id[len("kb://") :]
        safe_max = max(1000, min(int(max_chars or 8000), 20000))
        safe_offset = max(0, int(offset or 0))
        with self._connect_ro() as conn:
            row = conn.execute(
                "SELECT doc_id, scope, title, body, knowledge_class, as_of, use_for, "
                "do_not_use_for, roles_json, asset_id FROM docs WHERE doc_id = ?",
                (target_id,),
            ).fetchone()
            asset_row = None
            if row and row["asset_id"]:
                asset_row = conn.execute(
                    "SELECT zone, tag, market_scope, compliance_note, filename "
                    "FROM assets WHERE asset_id = ?",
                    (row["asset_id"],),
                ).fetchone()

        if not row:
            if for_web:
                return False, "未找到该文档，请返回知识库目录重新选择。"
            return False, f"未找到文档 `{target_id}`。请先调用 `kb_index` 或 `kb_search` 确认准确 `doc_id`。"

        roles = json.loads(row["roles_json"])
        if role not in roles:
            return False, f"权限不足：当前角色 `{role}` 无权查看 `{target_id}`。"

        body = str(row["body"])
        total_len = len(body)
        section_note = ""
        toc_block = ""
        tail_hint = ""

        if section and section.strip():
            sliced = _slice_markdown_section(body, section)
            if sliced is None:
                section_note = f"\n> ⚠️ 未匹配到章节「{section.strip()}」，以下按长度上限返回前段。\n"
            else:
                body = sliced
                total_len = len(body)
                section_note = f"\n> 📑 已按章节筛选：`{section.strip()}`\n"

        if not for_web and total_len > safe_max:
            headings = re.findall(r"^#{1,3}\s+(.+?)\s*$", body, flags=re.MULTILINE)[:25]
            if headings and not section:
                toc_lines = [f"  - {h.strip()}" for h in headings]
                toc_block = (
                    "\n> 📚 **文档较长（共 "
                    f"{total_len} 字），章节目录（可传 `section=\"章节名\"` 精准读取）**：\n"
                    + "\n".join(toc_lines)
                    + "\n"
                )
            end = min(total_len, safe_offset + safe_max)
            body = body[safe_offset:end]
            if end < total_len:
                tail_hint = (
                    f"\n\n---\n> ⏭️ **分段保护已启用**：当前展示第 `{safe_offset}`–`{end}` 字 / 共 `{total_len}` 字。"
                    f"如需继续读取，请调用 `kb_get_doc(doc_id='{row['doc_id']}', offset={end}, max_chars={safe_max})` 或指定 `section`。"
                )

        k_label = _SCOPE_CLASS_LABEL.get(str(row["knowledge_class"]), str(row["knowledge_class"]))
        banner_lines = [
            "---",
            f"**[Aceler KB 合规警示头]** `doc_id`: `{row['doc_id']}` | 性质：{k_label} | `as_of`: `{row['as_of']}`",
        ]
        if row["do_not_use_for"]:
            banner_lines.append(f"- **禁用范围**：{row['do_not_use_for']}")
        if row["knowledge_class"] == "historical_case":
            banner_lines.append("- **强制提醒**：历史案例中的价格、规格、交期和客户阶段不可直接套用给新客户，正式报价/承诺前必回查最新原件与 Twenty CRM。")
        if asset_row:
            banner_lines.append(
                f"- **文件标签**：`[{asset_row['tag']}]` | 原文件名：`{asset_row['filename']}` | 适用市场：{asset_row['market_scope']}"
            )
            banner_lines.append(f"- **文件红线**：{asset_row['compliance_note']}")
        # 60-day staleness reminder based on as_of date.
        as_of_str = str(row["as_of"] or "").strip()
        try:
            as_of_date = dt.date.fromisoformat(as_of_str[:10])
            age_days = (dt.date.today() - as_of_date).days
            if age_days > 60:
                banner_lines.append(
                    f"- ⏰ **陈旧度提醒**：本页最后复核于 `{as_of_str}`（已超过 **{age_days}** 天），正式引用前请核实最新口径。"
                )
        except ValueError:
            pass
        banner_lines.append("---")

        header = "\n".join(banner_lines)
        body_stripped = body.lstrip()
        if re.match(r"^#\s+", body_stripped):
            return True, f"{header}{section_note}{toc_block}\n\n{body}{tail_hint}"
        return True, f"{header}{section_note}{toc_block}\n\n# {row['title']}\n\n{body}{tail_hint}"

    def _classify_market_token(self, market: str) -> tuple[str, str]:
        """Classify a market string using the canonical redlines dictionary."""
        m_raw = (market or "").strip().lower()
        if not m_raw:
            return "empty", ""
        if re.search(r"(?<![a-z])non[\s-]?eu(?![a-z])", m_raw) or "非欧盟" in m_raw:
            return "non_eu", "non-EU (explicit)"
        self.ensure_loaded()
        cfg = self._redlines

        def _hit_aliases(aliases: list[str]) -> bool:
            for alias in aliases:
                al = str(alias).strip().lower()
                if not al:
                    continue
                if re.fullmatch(r"[a-z0-9\s.'-]+", al):
                    if re.search(rf"(?<![a-z0-9]){re.escape(al)}(?![a-z0-9])", m_raw):
                        return True
                elif al in m_raw:
                    return True
            return False

        # 1) UK split (Northern Ireland GB-NIR/XI vs Great Britain vs ambiguous UK/GB; bare ISO NI = Nicaragua!)
        uk_cfg = cfg.get("uk_split") or {}
        ni_aliases = uk_cfg.get("ni_aliases") or ["gb-nir", "xi", "uk-ni", "northern ireland", "uk (northern ireland)", "北爱", "北爱尔兰", "英国北爱", "英国北爱尔兰"]
        gb_aliases = uk_cfg.get("gb_aliases") or ["great britain", "gb (great britain)", "gb-eng", "gb-sct", "gb-wls", "england", "scotland", "wales", "大不列颠", "英格兰", "苏格兰", "威尔士", "英国英格兰", "英国苏格兰", "英国威尔士"]
        uk_amb_aliases = uk_cfg.get("ambiguous_uk_aliases") or ["uk", "gb", "united kingdom", "britain", "英国"]
        if _hit_aliases(ni_aliases):
            return "uk_ni", "Northern Ireland (GB-NIR / XI · UK territory / EU REACH)"
        if _hit_aliases(gb_aliases):
            return "uk_gb", "Great Britain (England/Scotland/Wales · UK REACH)"
        if _hit_aliases(uk_amb_aliases):
            return "uk_ambiguous", "UK / ISO GB (须先确认大不列颠 Great Britain 或北爱尔兰 GB-NIR/XI)"

        # 2) EEA non-EU (NO/IS/LI)
        for key, info in (cfg.get("eea_non_eu") or {}).items():
            if _hit_aliases(info.get("aliases") or []):
                return "eea_non_eu", f"{info.get('iso2', key.upper())} ({key})"

        # 3) Explicit EU27 countries (en/zh/iso2/native) — with ISO-2 fallback for legacy releases
        eu_cfg = cfg.get("eu27_countries") or {}
        eu_iso_fallback = ["at","be","bg","hr","cy","cz","dk","ee","fi","fr","de","gr","hu","ie","it","lv","lt","lu","mt","nl","pl","pt","ro","sk","si","es","se"]
        eu_all = (
            [str(x) for x in eu_cfg.get("en", [])]
            + [str(x) for x in eu_cfg.get("zh", [])]
            + [str(x) for x in (eu_cfg.get("iso2") or eu_iso_fallback)]
            + [str(x) for x in eu_cfg.get("native", [])]
        )
        if _hit_aliases(eu_all):
            return "eu27", market.strip()

        # 4) Known non-EU notable countries
        for key, info in (cfg.get("non_eu_notable") or {}).items():
            if _hit_aliases(info.get("aliases") or []):
                return "non_eu", f"{info.get('iso2', key.upper())} ({key})"

        # 5) Ambiguous broad Europe words
        amb_zh = ("欧洲", "西欧", "南欧", "东欧", "中东欧", "北欧", "欧陆")
        amb_en = (
            "europe", "european", "western europe", "southern europe", "eastern europe",
            "central europe", "northern europe", "continental europe", "eu/eea", "eea",
        )
        if any(t in m_raw for t in amb_zh) or _hit_aliases(list(amb_en)):
            return "ambiguous_europe", market.strip()

        return "unrecognized", market.strip()

    def list_assets(
        self,
        role: str,
        zone: str = "all",
        product: str = "",
        market: str = "",
    ) -> list[dict[str, Any]]:
        zone_filter = (zone or "all").strip().lower()
        if zone_filter in ("all", ""):
            zone_filter = "all"
        elif zone_filter in ("zone1", "1", "approved"):
            zone_filter = "approved_external"
        elif zone_filter in ("zone2", "2", "template", "templates"):
            zone_filter = "template_editable"
        elif zone_filter not in ("approved_external", "template_editable"):
            raise ValueError(f"INVALID_ZONE: 非法分区 `{zone}`。可选：all / zone1 / zone2。")

        prod_q = (product or "").strip().lower()
        mkt_q = (market or "").strip()
        _, prod_exp = _extract_terms(prod_q) if prod_q else ([], [])

        mkt_status = "empty"
        if mkt_q:
            mkt_status, _ = self._classify_market_token(mkt_q)
            if mkt_status == "unrecognized":
                raise ValueError(
                    f"INVALID_MARKET: 未识别市场 `{market}`。请使用 EU27 国家名/ISO 代码（如 DE/FR/Germany）、EEA（NO/IS/LI）、大不列颠（Great Britain/England）、北爱（GB-NIR/XI/Northern Ireland）或非欧盟国家（如 US/JP/BR/NI=尼加拉瓜/non-eu）。"
                )

        with self._connect_ro() as conn:
            cols = {str(c[1]) for c in conn.execute("PRAGMA table_info(assets)").fetchall()}
            extra_sel = (
                ", external_release, allowed_markets_json, approval_required, display_name_zh"
                if "external_release" in cols
                else ""
            )
            hold_sel = (
                ", approval_status, customer_delivery_hold"
                if "customer_delivery_hold" in cols
                else ""
            )
            rows = conn.execute(
                "SELECT asset_id, zone, tag, title, filename, category, product, "
                f"market_scope, compliance_note, roles_json, size_bytes, sha256, extracted_chars, needs_ocr{extra_sel}{hold_sel} "
                "FROM assets ORDER BY zone, category, asset_id"
            ).fetchall()

        out: list[dict[str, Any]] = []
        is_mkt_eu = mkt_status in ("eu27", "uk_ni", "ambiguous_europe")
        is_mkt_non_eu = mkt_status in ("non_eu", "uk_gb")

        for r in rows:
            if role not in json.loads(r["roles_json"]):
                continue
            if zone_filter != "all" and r["zone"] != zone_filter:
                continue
            hay = f"{r['title']} {r['product']} {r['category']} {r['filename']}".lower()
            if prod_q and prod_q not in hay and not any(t in hay for t in prod_exp):
                continue
            mkt_scope_raw = str(r["market_scope"])
            mkt_hay = mkt_scope_raw.lower()
            tag_raw = str(r["tag"])
            cat_raw = str(r["category"])

            if mkt_q:
                if is_mkt_eu and ("仅限非欧盟" in mkt_scope_raw or "non-eu only" in mkt_hay):
                    continue
                if is_mkt_non_eu and (
                    cat_raw == "EU_SDS_安全数据表"
                    or "仅限欧盟" in mkt_scope_raw
                    or ("eu27" in mkt_hay and "非欧" not in mkt_scope_raw and "non-eu" not in mkt_hay)
                ):
                    continue
                if mkt_status == "eea_non_eu" and ("仅限非欧盟" in mkt_scope_raw or "non-eu only" in mkt_hay):
                    continue
                if mkt_status == "uk_ambiguous" and (cat_raw == "EU_SDS_安全数据表" or "仅限非欧盟" in mkt_scope_raw):
                    continue

            ext_rel = (
                str(r["external_release"])
                if "external_release" in cols and r["external_release"]
                else (
                    "fixed_general" if tag_raw == "固定通用资料"
                    else "eu_regulatory_base" if tag_raw == "欧盟法规底本"
                    else "historical_sample_no_forward" if tag_raw == "历史客户样板_禁原件直转"
                    else "internal_ref_no_forward" if tag_raw == "基准参考_禁直发"
                    else "editable_skeleton"
                )
            )
            allowed_mkts = (
                json.loads(r["allowed_markets_json"])
                if "allowed_markets_json" in cols and r["allowed_markets_json"]
                else (["eu27", "uk_ni", "eea_non_eu"] if cat_raw == "EU_SDS_安全数据表" else ["non_eu", "uk_gb"] if "仅限非欧盟" in mkt_scope_raw else ["all"])
            )
            approval_req = (
                bool(r["approval_required"])
                if "approval_required" in cols and r["approval_required"] is not None
                else (ext_rel != "fixed_general")
            )
            disp_zh = str(r["display_name_zh"]) if "display_name_zh" in cols and r["display_name_zh"] else str(r["title"])
            appr_status = (
                str(r["approval_status"])
                if "approval_status" in cols and r["approval_status"]
                else "approved_for_use"
            )
            deliv_hold = (
                bool(r["customer_delivery_hold"])
                if "customer_delivery_hold" in cols and r["customer_delivery_hold"] is not None
                else False
            )

            out.append(
                {
                    "asset_id": r["asset_id"],
                    "zone": r["zone"],
                    "tag": r["tag"],
                    "title": r["title"],
                    "display_name_zh": disp_zh,
                    "filename": r["filename"],
                    "category": r["category"],
                    "product": r["product"],
                    "market_scope": r["market_scope"],
                    "compliance_note": r["compliance_note"],
                    "size_bytes": int(r["size_bytes"]),
                    "sha256": str(r["sha256"]),
                    "needs_ocr": bool(r["needs_ocr"]),
                    "external_release": ext_rel,
                    "allowed_markets": allowed_mkts,
                    "approval_required": approval_req,
                    "approval_status": appr_status,
                    "customer_delivery_hold": deliv_hold,
                    "doc_id": f"asset:{r['asset_id']}",
                }
            )
        return out

    def get_asset(self, asset_id: str, role: str) -> tuple[bool, Optional[dict[str, Any]], str]:
        target_id = (asset_id or "").strip()
        if target_id.startswith("asset:"):
            target_id = target_id[len("asset:") :]
        _, rel_dir = self.ensure_loaded()
        with self._connect_ro() as conn:
            cols = {str(c[1]) for c in conn.execute("PRAGMA table_info(assets)").fetchall()}
            extra_sel = (
                ", external_release, allowed_markets_json, approval_required, display_name_zh"
                if "external_release" in cols
                else ""
            )
            hold_sel = (
                ", approval_status, customer_delivery_hold"
                if "customer_delivery_hold" in cols
                else ""
            )
            r = conn.execute(
                "SELECT asset_id, zone, tag, title, filename, stored_rel_path, category, "
                f"product, market_scope, compliance_note, roles_json, size_bytes, sha256{extra_sel}{hold_sel} "
                "FROM assets WHERE asset_id = ?",
                (target_id,),
            ).fetchone()
        if not r:
            return False, None, f"未找到资产 `{target_id}`。请先调用 `kb_list_assets` 查询准确 ID。"
        if role not in json.loads(r["roles_json"]):
            return False, None, f"权限不足：当前角色 `{role}` 无权下载 `{target_id}`。"
        file_path = (rel_dir / r["stored_rel_path"]).resolve()
        if not file_path.exists() or not str(file_path).startswith(str(rel_dir.resolve())):
            return False, None, "资产文件不存在或路径异常"
        info = dict(r)
        info["abs_path"] = file_path
        tag_raw = str(info.get("tag") or "")
        cat_raw = str(info.get("category") or "")
        mkt_scope_raw = str(info.get("market_scope") or "")
        if "external_release" not in info or not info["external_release"]:
            info["external_release"] = (
                "fixed_general" if tag_raw == "固定通用资料"
                else "eu_regulatory_base" if tag_raw == "欧盟法规底本"
                else "historical_sample_no_forward" if tag_raw == "历史客户样板_禁原件直转"
                else "internal_ref_no_forward" if tag_raw == "基准参考_禁直发"
                else "editable_skeleton"
            )
        if "allowed_markets_json" in info and info["allowed_markets_json"]:
            info["allowed_markets"] = json.loads(info["allowed_markets_json"])
        else:
            info["allowed_markets"] = (
                ["eu27", "uk_ni", "eea_non_eu"] if cat_raw == "EU_SDS_安全数据表"
                else ["non_eu", "uk_gb"] if "仅限非欧盟" in mkt_scope_raw
                else ["all"]
            )
        if "approval_required" not in info or info["approval_required"] is None:
            info["approval_required"] = info["external_release"] != "fixed_general"
        if "approval_status" not in info or not info["approval_status"]:
            info["approval_status"] = "approved_for_use"
        info["customer_delivery_hold"] = bool(info.get("customer_delivery_hold", False))
        return True, info, ""

    def resolve_source_reference(self, source_id: str) -> Optional[dict[str, Any]]:
        """Resolve a doc_id or asset_id to authoritative release metadata & SHA-256 (QA-10 · 2A)."""
        raw = (source_id or "").strip()
        if not raw:
            return None
        if raw.startswith("kb://"):
            raw = raw[len("kb://") :]
        self.ensure_loaded()
        rel_ver = str(self._meta.get("version") or "")
        with self._connect_ro() as conn:
            drow = conn.execute(
                "SELECT doc_id, title, as_of, source_sha256, asset_id FROM docs WHERE doc_id = ?",
                (raw,),
            ).fetchone()
            if drow and not drow["asset_id"]:
                return {
                    "kind": "doc",
                    "canonical_id": str(drow["doc_id"]),
                    "title": str(drow["title"]),
                    "sha256": str(drow["source_sha256"] or ""),
                    "as_of": str(drow["as_of"] or ""),
                    "release_version": rel_ver,
                }
            aid_cand = ""
            if drow and drow["asset_id"]:
                aid_cand = str(drow["asset_id"])
            elif raw.startswith("asset:"):
                aid_cand = raw[len("asset:") :]
            elif raw.startswith("assets/"):
                aid_cand = raw[len("assets/") :]
            else:
                aid_cand = raw
            arow = conn.execute(
                "SELECT asset_id, title, sha256 FROM assets WHERE asset_id = ?",
                (aid_cand,),
            ).fetchone()
            if arow:
                linked = drow or conn.execute(
                    "SELECT as_of FROM docs WHERE asset_id = ? LIMIT 1",
                    (arow["asset_id"],),
                ).fetchone()
                return {
                    "kind": "asset",
                    "canonical_id": f"asset:{arow['asset_id']}",
                    "title": str(arow["title"]),
                    "sha256": str(arow["sha256"] or ""),
                    "as_of": str(linked["as_of"] or "") if linked else "",
                    "release_version": rel_ver,
                }
        return None

    def validate_asset_access(
        self,
        info: dict[str, Any],
        *,
        purpose: str = "customer_delivery",
        target_market: str = "",
        inline: bool = False,
    ) -> tuple[bool, int, str, str, str]:
        """Authoritative server-side policy gate shared by MCP link/download and Web link/download.

        Returns: (ok, http_status, error_code, error_message, canonical_market)
        """
        default_purp = "internal_reference" if inline else "customer_delivery"
        purp = (purpose if purpose is not None and str(purpose).strip() else default_purp).strip().lower()
        if purp not in ("customer_delivery", "internal_reference"):
            return (
                False,
                400,
                "INVALID_PURPOSE",
                f"非法 purpose `{purpose}`，可选：customer_delivery / internal_reference。",
                "",
            )
        if inline:
            return True, 200, "", "", "inline_preview"

        ext_rel = str(info.get("external_release") or "")
        allowed_mkts = [str(m).strip().lower() for m in (info.get("allowed_markets") or ["all"]) if str(m).strip()]
        if not allowed_mkts:
            allowed_mkts = ["all"]
        asset_id = str(info.get("asset_id") or "")

        if purp == "customer_delivery" and (
            ext_rel in ("internal_ref_no_forward", "historical_sample_no_forward")
            or "internal_only" in allowed_mkts
        ):
            code_label = ext_rel or "internal_only"
            return (
                False,
                403,
                "EXTERNAL_RELEASE_FORBIDDEN",
                f"`{asset_id}` 属于 `{code_label}`（严禁原件直接发客户）。请改用 `kb_render_batch_doc` 按当批参数现制 PDF；若仅需内部查阅下载，请显式传 `purpose='internal_reference'`。",
                "",
            )

        is_market_restricted = ("all" not in allowed_mkts and "internal_only" not in allowed_mkts)
        raw_mkt = (target_market or "").strip()
        raw_mkt_low = raw_mkt.lower()

        if is_market_restricted:
            if not raw_mkt:
                return (
                    False,
                    400,
                    "MARKET_REQUIRED",
                    f"`{asset_id}` 为限市场受控资产（允许市场：`{allowed_mkts}`），必须显式提供目标国家或辖区 `target_market`。",
                    "",
                )
            if raw_mkt_low in ("all", "internal_only", "inline_preview"):
                return (
                    False,
                    403,
                    "MARKET_MISMATCH",
                    f"`{asset_id}` 为限市场受控资产（允许市场：`{allowed_mkts}`），不得使用 `{raw_mkt}` 绕过市场校验。",
                    "",
                )
            # Accept already-canonicalized allowed market keys (e.g. from signed download query)
            if raw_mkt_low in ("eu27", "eea_non_eu", "uk_ni", "uk_gb", "non_eu"):
                m_status = raw_mkt_low
            else:
                m_status, _ = self._classify_market_token(raw_mkt)
            if m_status == "uk_ambiguous":
                return (
                    False,
                    400,
                    "CLARIFY_REQUIRED",
                    f"目标市场 `{raw_mkt}` 无法区分大不列颠 (GB / UK REACH) 与北爱尔兰 (GB-NIR / XI / EU REACH)，请先核清具体辖区。",
                    "",
                )
            if m_status in ("unrecognized", "empty", "ambiguous_europe"):
                return (
                    False,
                    400,
                    "INVALID_MARKET",
                    f"无法唯一识别目标市场 `{raw_mkt}`，请传入具体国家/辖区（如 DE / NO / GB-NIR / XI / England / US；注意 ISO NI = 尼加拉瓜）。",
                    "",
                )
            if m_status not in allowed_mkts:
                return (
                    False,
                    403,
                    "MARKET_MISMATCH",
                    f"`{asset_id}` 允许市场为 `{allowed_mkts}`，不可用于 `{raw_mkt}` ({m_status})。",
                    "",
                )
            if purp == "customer_delivery" and bool(info.get("customer_delivery_hold")):
                appr_st = str(info.get("approval_status") or "pending_review")
                return (
                    False,
                    403,
                    "APPROVAL_HOLD_PENDING_REVIEW",
                    f"`{asset_id}` 当前处于待业务复核暂停对客放行状态（approval_status=`{appr_st}`），暂禁 `customer_delivery` 外发；内部核查请显式传 `purpose='internal_reference'`。",
                    m_status,
                )
            return True, 200, "", "", m_status

        if raw_mkt:
            if raw_mkt_low in ("all", "internal_only"):
                final_mkt = "internal_only" if "internal_only" in allowed_mkts else "all"
            elif raw_mkt_low in ("eu27", "eea_non_eu", "uk_ni", "uk_gb", "non_eu"):
                final_mkt = "internal_only" if "internal_only" in allowed_mkts else raw_mkt_low
            else:
                m_status, _ = self._classify_market_token(raw_mkt)
                if m_status == "uk_ambiguous":
                    return (
                        False,
                        400,
                        "CLARIFY_REQUIRED",
                        f"目标市场 `{raw_mkt}` 无法区分大不列颠 (England/Great Britain / UK REACH) 与北爱尔兰 (GB-NIR / XI / EU REACH)，请先核清具体辖区。",
                        "",
                    )
                if m_status in ("unrecognized", "empty"):
                    return (
                        False,
                        400,
                        "INVALID_MARKET",
                        f"无法识别目标市场 `{raw_mkt}`。",
                        "",
                    )
                final_mkt = "internal_only" if "internal_only" in allowed_mkts else m_status
        else:
            final_mkt = "internal_only" if "internal_only" in allowed_mkts else "all"

        if purp == "customer_delivery" and bool(info.get("customer_delivery_hold")):
            appr_st = str(info.get("approval_status") or "pending_review")
            return (
                False,
                403,
                "APPROVAL_HOLD_PENDING_REVIEW",
                f"`{asset_id}` 当前处于待业务复核暂停对客放行状态（approval_status=`{appr_st}`），暂禁 `customer_delivery` 外发；内部核查请显式传 `purpose='internal_reference'`。",
                final_mkt,
            )
        return True, 200, "", "", final_mkt

    def check_redlines(
        self,
        country: str = "",
        product: str = "",
        scenario: str = "",
    ) -> dict[str, Any]:
        self.ensure_loaded()
        cfg = self._redlines
        c_raw = (country or "").strip()
        c_low = c_raw.lower()
        p_raw = f"{product or ''} {scenario or ''}".strip().lower()
        s_low = (scenario or "").strip().lower()

        country_status, matched_label = self._classify_market_token(c_raw)
        is_eu: Optional[bool] = None
        if country_status == "eu27":
            is_eu = True
        elif country_status in ("non_eu", "uk_gb", "eea_non_eu"):
            is_eu = False
        else:
            is_eu = None

        matched_rules: list[dict[str, str]] = []
        market_notes: list[str] = []
        marketing_policy: list[str] = []
        regulatory_jurisdiction = "待确认具体收货国家/地区"
        scenario_decision = {"status": "STANDARD_REVIEW", "code": "NORMAL", "action": "按核查规则准备草稿并在外发前完成人工自审与主管审批。"}

        def _hit_aliases(aliases: list[str]) -> bool:
            for alias in aliases:
                al = str(alias).strip().lower()
                if not al:
                    continue
                if re.fullmatch(r"[a-z0-9\s.'-]+", al):
                    if re.search(rf"(?<![a-z0-9]){re.escape(al)}(?![a-z0-9])", c_low):
                        return True
                elif al in c_low:
                    return True
            return False

        if country_status == "eu27":
            regulatory_jurisdiction = "EU27 / EU REACH (EC 1907/2006) & CLP (EC 1272/2008)"
            marketing_policy.append("EU27 营销红线：禁推 RestrictedGrade-X，不提 Demo-Reg-001，冷开发禁提 DDP/DAP。")
            matched_rules.extend(cfg.get("eu_rules", []))
        elif country_status == "uk_ni":
            regulatory_jurisdiction = "Northern Ireland (GB-NIR / XI) — 仍适用 EU REACH & EU CLP（北爱尔兰议定书框架）"
            marketing_policy.append("北爱尔兰营销红线：因与 EU REACH 接轨，默认按高风控核查并提醒主管确认 RestrictedGrade-X 关税适用边界（与大不列颠不同）。")
            matched_rules.extend(cfg.get("eu_rules", []))
            market_notes.append("北爱尔兰（GB-NIR / XI）在化学品监管上继续适用 EU REACH，不可与大不列颠（England / Great Britain / UK REACH）或尼加拉瓜（ISO NI）混淆！")
        elif country_status == "uk_gb":
            regulatory_jurisdiction = "Great Britain (England/Scotland/Wales) — 适用 UK REACH（HSE 监管，非 EU REACH）"
            marketing_policy.append("非 EU27 营销口径：冷开发不主动提 EU REACH；无特定辖区贸易限制，可推 RestrictedGrade-X。")
            matched_rules.extend(cfg.get("non_eu_general_rules", []))
            market_notes.append("大不列颠（England/Scotland/Wales）适用 UK REACH；若客户实际收货地在北爱尔兰，请切换 country=GB-NIR（或 XI）核查 EU REACH（注意 ISO 码 NI 为尼加拉瓜，非北爱尔兰）。")
        elif country_status == "uk_ambiguous":
            regulatory_jurisdiction = "待细分：英国需区分大不列颠（England/Great Britain → UK REACH）与北爱尔兰（GB-NIR/XI → EU REACH）"
            marketing_policy.append("未明确大不列颠或北爱尔兰（GB-NIR/XI），暂不自动放行非欧盟模板或 EU SDS，先确认实际卸货/进口主体所在地。")
            scenario_decision = {
                "status": "CLARIFY_REQUIRED",
                "code": "UK_SPLIT_REQUIRED",
                "action": "请向客户确认收货地在大不列颠（传 England / Great Britain）还是北爱尔兰（传 GB-NIR / XI），再决定适用 UK REACH 或 EU REACH（注意 ISO NI = 尼加拉瓜）。",
            }
            market_notes.append("英国脱欧后监管辖区一分为二：大不列颠适用 UK REACH，北爱尔兰（GB-NIR/XI）继续适用 EU REACH。仅输入 UK/GB 无法直接判定。")
        elif country_status == "eea_non_eu":
            for key, info in (cfg.get("eea_non_eu") or {}).items():
                if _hit_aliases(info.get("aliases") or []):
                    regulatory_jurisdiction = str(info.get("regulatory_jurisdiction") or "EEA / EU REACH")
                    break
            marketing_policy.append("非 EU27 营销口径：冷开发不主动提 REACH 凑字数；但若涉及 SDS/注册/合规问答，须按 EEA 纳入 EU REACH 核实！")
            market_notes.append("重要区分：挪威/冰岛/列支敦士登虽非 EU27 成员国，但属 EEA 经济区并纳入 EU REACH 监管。")
        elif country_status == "ambiguous_europe":
            regulatory_jurisdiction = "待确认具体国家（欧洲涵盖 EU27、EEA/NO-IS-LI、Great Britain vs GB-NIR/XI、CH、TR 等多套独立法规）"
            marketing_policy.append("泛欧洲区域按最高风控暂启欧盟营销限制（禁 RestrictedGrade-X、冷开发禁提 DDP），外发前必须确认具体国家。")
            matched_rules.extend(cfg.get("eu_rules", []))
            scenario_decision = {
                "status": "CLARIFY_REQUIRED",
                "code": "AMBIGUOUS_EUROPE",
                "action": "请先确认客户具体国家或辖区（如 DE / FR / NO / England / GB-NIR / XI / CH / TR；注意 ISO NI = 尼加拉瓜）。",
            }
            market_notes.append("输入为泛欧洲区域：已按最高风控启用欧盟产品限制，外发前请确认客户具体国家以确定准确化学品辖区。")
        elif country_status == "non_eu":
            matched_rules.extend(cfg.get("non_eu_general_rules", []))
            marketing_policy.append("非 EU27 营销口径：冷开发不主动提及 EU REACH；合规问答须依据目的国法定辖区。")
            for _, info in (cfg.get("non_eu_notable") or {}).items():
                if _hit_aliases(info.get("aliases") or []):
                    if info.get("regulatory_jurisdiction"):
                        regulatory_jurisdiction = str(info["regulatory_jurisdiction"])
                    market_notes.extend(info.get("notes", []))
        elif country_status == "empty":
            marketing_policy.append("未提供目标国家：暂不默认按 EU27 或非欧放行。")
            scenario_decision = {
                "status": "CLARIFY_REQUIRED",
                "code": "COUNTRY_MISSING",
                "action": "请先补齐目标收货国家（支持 ISO-2 如 DE/US、中英文及本地语名称）后重新核查。",
            }
            market_notes.append("未指定明确国家：请先确认收货地后再应用对应市场红线与法规辖区。")
        else:
            marketing_policy.append(f"无法识别国家/地区 `{country}`：严禁静默降级为非欧盟放行！")
            scenario_decision = {
                "status": "CLARIFY_REQUIRED",
                "code": "UNRECOGNIZED_COUNTRY",
                "action": f"请核对 `{country}` 是否拼写错误，改用标准国家/辖区（如 DE/FR/US/England/GB-NIR/XI/NO；注意 ISO NI=尼加拉瓜）或中英文国家名重试。",
            }
            market_notes.append(f"未识别国家/地区 `{country}`：系统已阻断自动按非欧盟放行，须人工澄清目标市场与法规辖区。")

        if "ddp" in s_low or "dap" in s_low:
            is_cold = any(k in s_low for k in ("cold", "冷开发", "outreach", "首次开发"))
            is_active = any(k in s_low for k in ("主动", "客户要求", "客户询", "明确", "rfq", "active"))
            has_addr = any(k in s_low for k in ("门牌", "邮编", "街道", "street", "postal", "zip", "address provided"))
            if is_eu is True or country_status in ("ambiguous_europe", "uk_ni"):
                if is_cold:
                    scenario_decision = {
                        "status": "BLOCK",
                        "code": "EU_DDP_COLD_OUTREACH_BLOCKED",
                        "action": "冷开发严禁主动提 DDP/DAP；请改为锚定 CIF 欧盟主要港口或 FOB 中国港。",
                    }
                elif is_active and has_addr:
                    scenario_decision = {
                        "status": "ESCALATE_APPROVAL",
                        "code": "EU_DDP_ESCALATE_FORWARDER_SUPERVISOR",
                        "action": "客户主动询 EU DDP 且已提供门牌与邮编：请将品级、柜量与完整地址转交货代现核清关/税费/尾程，经核价主管/主管批准后方可报价，勿提前口头承诺。",
                    }
                elif is_active:
                    scenario_decision = {
                        "status": "NEED_INFO",
                        "code": "EU_DDP_NEED_ADDRESS_DETAILS",
                        "action": "客户主动要求 EU DDP，但资料不足：请先收齐具体收货国家/城市/邮编/详细街道门牌、品级与柜量，勿提前口头承诺价格或交期。",
                    }
                else:
                    scenario_decision = {
                        "status": "NEED_INFO",
                        "code": "EU_DDP_CLARIFY_INITIATOR",
                        "action": "请确认是否系客户主动要求 EU DDP 及收货柜量；主动冷开发一律禁提 DDP/DAP。",
                    }

        if ("sic" in p_raw or "碳化硅" in p_raw) and (is_eu is True or country_status in ("eea_non_eu", "uk_ni")):
            if any(k in p_raw for k in ("绿", "green", "水洗", "washed", "冶金", "metallurgical", "88%", "90%")) and "未水洗" not in p_raw and "不水洗" not in p_raw and "unwashed" not in p_raw:
                market_notes.append("SiC 品级判定：绿/水洗/冶金 SiC 属 Tier C（非未水洗黑 SiC 上游 OR 默认覆盖范围），下单前须按具体品级确认 OR 或配合买方注册提供 SDS+COA，严禁套用 Tier A 承诺。")
            elif (any(k in p_raw for k in ("未水洗", "不水洗", "unwashed")) and "黑" in p_raw) or "unwashed black" in p_raw:
                market_notes.append("SiC 品级判定：标准未水洗黑 SiC 属 Tier A，可说明上游 OR 路径，但严禁泄露国内上游厂名，出货前须核当期有效 OR 覆盖凭证。")
            else:
                market_notes.append("SiC 品级判定：未锁定是否「标准未水洗黑 SiC」vs「水洗/绿/冶金 SiC」。请先向客户或供应链锁定品级与工艺，再决定适用 Tier A 或 Tier C 路径。")

        for pr in cfg.get("product_rules", []):
            if pr.get("eu_only") and is_eu is False and country_status != "uk_ni":
                continue
            keywords = pr.get("keywords", [])
            if p_raw and any(kw.lower() in p_raw for kw in keywords):
                matched_rules.append(
                    {
                        "id": pr["id"],
                        "severity": pr["severity"],
                        "rule": pr["rule"],
                    }
                )
                if pr["id"] == "PROD-CCM-FEED" and ("feed" in p_raw or "饲料" in p_raw or "food" in p_raw or "食品" in p_raw):
                    scenario_decision = {
                        "status": "BLOCK",
                        "code": "CCM_INDUSTRIAL_NOT_FEED_GRADE",
                        "action": "工业级 CCM 全球所有市场（含欧盟/美国等）默认严禁作为饲料或食品级承诺；必须停单核认证与专门品级并报主管审批。",
                    }

        matched_rules.extend(cfg.get("global_rules", []))

        return {
            "country_input": country,
            "country_status": country_status,
            "matched_country_label": matched_label,
            "is_eu27": is_eu,
            "product_input": product,
            "scenario_input": scenario,
            "marketing_policy": marketing_policy,
            "regulatory_jurisdiction": regulatory_jurisdiction,
            "scenario_decision": scenario_decision,
            "market_notes": market_notes,
            "redlines": matched_rules,
            "presend_self_audit": cfg.get("presend_self_audit", []),
        }
