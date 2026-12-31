"""Strict allowlist publisher: sanitize -> extract -> DLP gate -> atomic SQLite release -> push."""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Iterator, Optional

import httpx
import yaml

from aceler_kb.extractors import extract_asset, extract_markdown, extract_markdown_text
from aceler_kb.models import AssetRecord, BuildReport, DlpViolation, DocRecord
from aceler_kb.sanitizer import resolve_kb_links, sanitize_markdown, scan_dlp

_PLAYBOOK_EXTRA_TAGS: dict[str, str] = {
    "sop/team_sop": "写信 SOP 开发信 回信 领英 破冰 5步法 代码块 自审 匹配度 止损 模板 复用 流程",
    "playbook/winning_patterns": "高转化 打法 话术 领英 破冰 两句气泡 报价 沉默 跟进 海运费 涨价 旺季 平季 节前 祝福 陶瓷 精铸 商社",
    "playbook/anti_patterns": "避雷 踩坑 禁区 领英 破冰 邮件 报价 涨价 欧盟 电车 失单 WA WhatsApp",
    "playbook/market_cards": "国家 市场 作战卡 欧盟 英国 土耳其 韩国 印度 巴西 南非 关税 贸易限制 假期 海运 涨价 电车 微硅粉 96U DDP REACH",
}
_ASSET_EXTS = {".pdf", ".docx", ".xlsx", ".xlsm", ".doc"}
_WORKSPACE_PARENT = Path(__file__).resolve().parents[3]
_DEFAULT_APPROVED_PINS = Path(os.environ.get("ACELER_APPROVED_PINS_PATH", str(_WORKSPACE_PARENT / "aceler-outreach/state/kb_approved_pins.json")))
_DEFAULT_WATERMARKED_DIR = Path(os.environ.get("ACELER_WATERMARKED_DIR", str(_WORKSPACE_PARENT / "aceler-cockpit/data/watermarked")))


@contextmanager
def _publish_lock(lock_root: Path) -> Iterator[None]:
    """Serialize local release builds and current_release.txt pointer swaps."""
    lock_root.mkdir(parents=True, exist_ok=True)
    lock_path = lock_root / ".publish.lock"
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def compute_kb_content_hash(text: str) -> str:
    """Align identically with sync_decision_queue.compute_kb_content_hash()."""
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?", text, flags=re.DOTALL)
    if m:
        fm, body = m.group(1), text[m.end() :]
        cleaned_fm_lines = [
            line
            for line in fm.splitlines()
            if not re.match(
                r"^\s*(?:confirmed_(?:by_user|at)|content_as_of|reviewed_on|updated)\s*:",
                line,
            )
        ]
        normalized = "---\n" + "\n".join(cleaned_fm_lines).strip() + "\n---\n" + body
    else:
        normalized = text
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _resolve_manifest_root(root_val: str, manifest_path: Path) -> Path:
    p = Path(root_val).expanduser()
    return p if p.is_absolute() else (manifest_path.parent.parent / p).resolve()


def _load_approved_pins(pins_path: Optional[Path]) -> dict[str, dict[str, Any]]:
    target = pins_path or _DEFAULT_APPROVED_PINS
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        pins = data.get("pins")
        return pins if isinstance(pins, dict) else {}
    except (OSError, ValueError):
        return {}


def _git_show_file(repo_root: Path, git_sha: str, rel_posix: str) -> Optional[str]:
    if not git_sha or not (repo_root / ".git").exists():
        return None
    res = subprocess.run(
        ["/usr/bin/git", "-C", str(repo_root), "show", f"{git_sha}:{rel_posix}"],
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        return res.stdout
    return None


class DlpBlockedError(RuntimeError):
    """Raised when one or more DLP violations block publishing."""

    def __init__(self, violations: list[DlpViolation]) -> None:
        self.violations = violations
        summary = "\n".join(
            f"  - [{v.rule_name}] {v.label}: {v.snippet}" for v in violations[:20]
        )
        super().__init__(f"DLP 安全闸门拦截（共 {len(violations)} 项违规），已中止发布：\n{summary}")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _matches_any(rel_posix: str, patterns: list[str]) -> bool:
    for pat in patterns:
        if fnmatch.fnmatch(rel_posix, pat):
            return True
    return False


def _collect_allowlisted_files(
    root: Path,
    allow_globs: list[str],
    deny_globs: list[str],
) -> list[Path]:
    if not root.exists():
        raise FileNotFoundError(f"知识源目录不存在：{root}")
    found: dict[str, Path] = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if deny_globs and _matches_any(rel, deny_globs):
            continue
        if _matches_any(rel, allow_globs):
            found[rel] = p
    return [found[k] for k in sorted(found)]


def _generate_version(prefix: str = "v") -> str:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{prefix}{ts}"


def _build_asset_catalog_md(assets: list[AssetRecord]) -> str:
    """Asset catalog organized by V10 3-tier policy + Zone 2 editable skeletons."""
    fixed_items = [a for a in assets if a.zone == "approved_external" and a.tag == "固定通用资料"]
    eu_reg_items = [a for a in assets if a.zone == "approved_external" and a.tag == "欧盟法规底本"]
    ref_items = [a for a in assets if a.zone == "approved_external" and a.tag == "基准参考_禁直发"]
    tpl_items = [a for a in assets if a.zone == "template_editable"]
    lines = [
        "# 固定通用资料、基准参考与可用外贸骨架总索引（V10 按批现制版）",
        "",
        f"> **核心铁律**：业务单据每批指标不同，**除已核定固定通用资料（含暂停待复核标记项除外）外，所有批次文件（TDS / COA / 报价单 / PI / CI / 装箱单 / 建档表 / 对标）一律须由 AI 按当批参数调 `aceler-docgen`（20 套自由选款）现制**。",
        "",
        "## 一区 A：🟢 固定通用资料（核市场后复用；标记待复核项暂禁直发）",
        "",
        "| asset_id | 分类 | 标题 | 适用市场 | 放行状态 | 红线提醒 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for a in fixed_items:
        hold_lbl = f"⏸️ 待复核({a.approval_status})" if a.customer_delivery_hold else "🟢 可复用"
        lines.append(f"| `{a.asset_id}` | {a.category} | {a.display_name_zh or a.title} | {a.market_scope} | {hold_lbl} | {a.compliance_note} |")
    lines.extend([
        "",
        "## 一区 B：🔵 欧盟通用法规底本（仅限 EU27 / EEA / 北爱尔兰 GB-NIR/XI；待核联系人前暂禁直发）",
        "",
        "| asset_id | 分类 | 标题 | 适用市场 | 放行状态 | 红线提醒 |",
        "| --- | --- | --- | --- | --- | --- |",
    ])
    for a in eu_reg_items:
        hold_lbl = f"⏸️ 待复核({a.approval_status})" if a.customer_delivery_hold else "🔵 核品级后附"
        lines.append(f"| `{a.asset_id}` | {a.category} | {a.display_name_zh or a.title} | {a.market_scope} | {hold_lbl} | {a.compliance_note} |")
    lines.extend([
        "",
        "## 一区 C：🟡 历史与基准参考 PDF（禁直发，仅查参数基线与版式参照）",
        "",
        "| asset_id | 分类 | 标题 | 适用市场 | 红线提醒 |",
        "| --- | --- | --- | --- | --- |",
    ])
    for a in ref_items:
        lines.append(f"| `{a.asset_id}` | {a.category} | {a.title} | {a.market_scope} | {a.compliance_note} |")
    lines.extend([
        "",
        f"## 二区：Word / Excel 可编辑骨架（{len(tpl_items)} 份，手工精修或客户索要可编辑版时用）",
        "",
        "> **铁律**：所有二区骨架均含 `[...]` 占位符；下载时系统已自动将旧邮箱与署名替换为本人已登记名片，须改名核填并经飞书报价群核价主管审批、转 PDF 逐页目检后再发客户。",
        "",
        "| asset_id | 分类 | 标题 | 适用说明 | 红线提醒 |",
        "| --- | --- | --- | --- | --- |",
    ])
    for a in tpl_items:
        lines.append(f"| `{a.asset_id}` | {a.category} | {a.title} | {a.market_scope} | {a.compliance_note} |")
    return "\n".join(lines).strip()


def _build_sample_catalog_md(assets: list[AssetRecord]) -> str:
    """Catalog listing historical client sample PDFs (red-watermarked, strictly no direct resend)."""
    sample_items = [a for a in assets if a.zone == "approved_external" and a.tag == "历史客户样板_禁原件直转"]
    lines = [
        "# 历史客户样板参考清册（已加红水印 · 严禁原件直转）",
        "",
        f"> 本目录含 **{len(sample_items)} 份**印有历史老客户抬头/旧邮箱的参考 PDF；**下载件已强制添加防误发斜纹红水印与前缀**，严禁转发新客户！",
        "",
        "| asset_id | 分类 | 标题 | 适用市场 | 红线提醒 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for a in sample_items:
        lines.append(
            f"| `{a.asset_id}` | {a.category} | {a.title} | {a.market_scope} | {a.compliance_note} |"
        )
    return "\n".join(lines).strip()


def _write_sqlite(
    db_path: Path,
    version: str,
    built_at: str,
    docs: list[DocRecord],
    assets: list[AssetRecord],
    content_sha256: str,
) -> None:
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE docs (
                doc_id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                tags TEXT NOT NULL,
                body TEXT NOT NULL,
                knowledge_class TEXT NOT NULL,
                as_of TEXT NOT NULL,
                use_for TEXT NOT NULL,
                do_not_use_for TEXT NOT NULL,
                roles_json TEXT NOT NULL,
                asset_id TEXT,
                source_sha256 TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE docs_fts USING fts5(
                doc_id UNINDEXED,
                title,
                summary,
                tags,
                body,
                tokenize='trigram'
            );
            CREATE TABLE assets (
                asset_id TEXT PRIMARY KEY,
                zone TEXT NOT NULL,
                tag TEXT NOT NULL,
                title TEXT NOT NULL,
                filename TEXT NOT NULL,
                stored_rel_path TEXT NOT NULL,
                category TEXT NOT NULL,
                product TEXT NOT NULL,
                market_scope TEXT NOT NULL,
                compliance_note TEXT NOT NULL,
                roles_json TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                extracted_chars INTEGER NOT NULL,
                needs_ocr INTEGER NOT NULL,
                external_release TEXT NOT NULL DEFAULT 'internal_ref_no_forward',
                allowed_markets_json TEXT NOT NULL DEFAULT '["all"]',
                approval_required INTEGER NOT NULL DEFAULT 1,
                display_name_zh TEXT NOT NULL DEFAULT '',
                approval_status TEXT NOT NULL DEFAULT 'approved_for_use',
                customer_delivery_hold INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [
                ("version", version),
                ("built_at", built_at),
                ("doc_count", str(len(docs))),
                ("asset_count", str(len(assets))),
                ("content_sha256", content_sha256),
            ],
        )
        for d in docs:
            conn.execute(
                """
                INSERT INTO docs(
                    doc_id, scope, title, summary, tags, body, knowledge_class,
                    as_of, use_for, do_not_use_for, roles_json, asset_id, source_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    d.doc_id,
                    d.scope,
                    d.title,
                    d.summary,
                    d.tags,
                    d.body,
                    d.knowledge_class,
                    d.as_of,
                    d.use_for,
                    d.do_not_use_for,
                    json.dumps(d.roles, ensure_ascii=False),
                    d.asset_id,
                    d.source_sha256,
                ),
            )
            conn.execute(
                "INSERT INTO docs_fts(doc_id, title, summary, tags, body) VALUES (?, ?, ?, ?, ?)",
                (d.doc_id, d.title, d.summary, d.tags, d.body),
            )
        for a in assets:
            conn.execute(
                """
                INSERT INTO assets(
                    asset_id, zone, tag, title, filename, stored_rel_path, category,
                    product, market_scope, compliance_note, roles_json, size_bytes,
                    sha256, extracted_chars, needs_ocr,
                    external_release, allowed_markets_json, approval_required, display_name_zh,
                    approval_status, customer_delivery_hold
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    a.asset_id,
                    a.zone,
                    a.tag,
                    a.title,
                    a.filename,
                    a.stored_rel_path,
                    a.category,
                    a.product,
                    a.market_scope,
                    a.compliance_note,
                    json.dumps(a.roles, ensure_ascii=False),
                    a.size_bytes,
                    a.sha256,
                    a.extracted_chars,
                    1 if a.needs_ocr else 0,
                    a.external_release,
                    json.dumps(a.allowed_markets, ensure_ascii=False),
                    1 if a.approval_required else 0,
                    a.display_name_zh or a.title,
                    a.approval_status or "approved_for_use",
                    1 if a.customer_delivery_hold else 0,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _prune_old_releases(releases_dir: Path, keep: int = 10, active_version: str = "") -> None:
    if not releases_dir.exists():
        return
    dirs = [d for d in releases_dir.iterdir() if d.is_dir()]
    dirs.sort(key=lambda d: d.name, reverse=True)
    kept = 0
    for d in dirs:
        if d.name == active_version:
            kept += 1
            continue
        if kept < keep:
            kept += 1
            continue
        shutil.rmtree(d, ignore_errors=True)


def build_release(
    manifest_path: Path,
    output_root: Path,
    redlines_path: Optional[Path] = None,
    version: Optional[str] = None,
    dry_run: bool = False,
    approved_only: bool = False,
    approved_pins_path: Optional[Path] = None,
    watermarked_dir: Optional[Path] = None,
) -> BuildReport:
    manifest_path = Path(manifest_path).resolve()
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    redlines_file = (
        Path(redlines_path).resolve()
        if redlines_path
        else manifest_path.parent / "redlines.yaml"
    )
    if not redlines_file.exists():
        raise FileNotFoundError(f"缺少红线配置文件：{redlines_file}")

    rel_version = version or _generate_version(manifest.get("version_prefix", "v"))
    built_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()

    docs: list[DocRecord] = []
    assets: list[AssetRecord] = []
    violations: list[DlpViolation] = []
    counts_by_scope: dict[str, int] = {}
    counts_by_zone: dict[str, int] = {}
    needs_ocr_assets: list[str] = []
    untracked_assets: list[str] = []
    pinned_fallback_docs: list[str] = []
    asset_copies: list[tuple[Path, str]] = []

    approved_pins = _load_approved_pins(approved_pins_path) if approved_only else {}
    wm_root = Path(watermarked_dir) if watermarked_dir else _DEFAULT_WATERMARKED_DIR

    sources_cfg = manifest.get("sources") or {}

    # 1) Markdown sources: company, feishu, playbook
    for scope_name, scfg in sources_cfg.items():
        root = _resolve_manifest_root(str(scfg["root"]), manifest_path)
        source_deny_globs = list(scfg.get("deny_globs") or [])
        if "groups" in scfg:
            groups = scfg["groups"]
        else:
            groups = [
                {
                    "name": scope_name,
                    "knowledge_class": scfg.get("knowledge_class", "company_policy"),
                    "roles": scfg.get("default_roles", ["sales", "exec", "admin"]),
                    "allow_globs": scfg.get("allow_globs", []),
                    "deny_globs": [],
                }
            ]

        seen_rel: set[str] = set()
        for grp in groups:
            eff_deny = source_deny_globs + list(grp.get("deny_globs") or [])
            files = _collect_allowlisted_files(root, grp["allow_globs"], eff_deny)
            for fpath in files:
                rel = fpath.relative_to(root).as_posix()
                if rel in seen_rel:
                    continue
                seen_rel.add(rel)

                doc_id = f"{scope_name}/{rel[:-3] if rel.endswith('.md') else rel}"
                raw_disk = fpath.read_text(encoding="utf-8", errors="replace")
                source_sha = _sha256_file(fpath)

                if approved_only and scope_name == "feishu" and rel.startswith("知识库/"):
                    pin = approved_pins.get(rel)
                    disk_hash = compute_kb_content_hash(raw_disk)
                    if pin and str(pin.get("confirmed_hash") or "") == disk_hash:
                        ext = extract_markdown_text(
                            raw_disk,
                            title_fallback=fpath.stem,
                            as_of_fallback=str(pin.get("confirmed_at") or ""),
                        )
                    else:
                        pin_sha = str((pin or {}).get("approved_git_sha") or "").strip()
                        fallback_text = _git_show_file(root, pin_sha, rel) if pin_sha else None
                        if fallback_text is None:
                            pinned_fallback_docs.append(f"{rel} (skipped:no_approved_pin)")
                            continue
                        pinned_fallback_docs.append(f"{rel} (fallback:{pin_sha[:12]})")
                        source_sha = _sha256_text(fallback_text)
                        ext = extract_markdown_text(
                            fallback_text,
                            title_fallback=fpath.stem,
                            as_of_fallback=str((pin or {}).get("confirmed_at") or ""),
                        )
                else:
                    ext = extract_markdown(fpath)

                clean_body = sanitize_markdown(ext.body, doc_id, scope_name)
                clean_title = sanitize_markdown(ext.title, doc_id, scope_name, is_title=True).strip()
                violations.extend(scan_dlp(clean_body, doc_id, filename=fpath.name))
                violations.extend(scan_dlp(clean_title, f"{doc_id}#title"))

                summary = clean_body.splitlines()[0][:180] if clean_body else clean_title
                tags = " ".join(
                    str(x)
                    for x in [
                        scope_name,
                        grp["name"],
                        Path(rel).stem,
                        ext.frontmatter.get("type", ""),
                        _PLAYBOOK_EXTRA_TAGS.get(doc_id, ""),
                    ]
                    if x
                )
                docs.append(
                    DocRecord(
                        doc_id=doc_id,
                        scope=scope_name,
                        title=clean_title,
                        summary=summary,
                        tags=tags,
                        body=clean_body,
                        knowledge_class=grp.get("knowledge_class", "reusable_method"),
                        as_of=ext.as_of,
                        use_for=str(ext.frontmatter.get("use_for") or ""),
                        do_not_use_for=str(ext.frontmatter.get("do_not_use_for") or ""),
                        roles=list(grp["roles"]),
                        source_sha256=source_sha,
                    )
                )
                counts_by_scope[scope_name] = counts_by_scope.get(scope_name, 0) + 1

    # 2) Assets: zone1 approved external PDFs & zone2 editable templates
    assets_cfg = manifest.get("assets") or {}
    for _, acfg in assets_cfg.items():
        root = _resolve_manifest_root(str(acfg["root"]), manifest_path)
        zone = str(acfg["zone"])
        tag = str(acfg["tag"])
        roles = list(acfg.get("roles") or ["sales", "exec", "admin"])
        deny_globs = list(acfg.get("deny_globs") or [])
        declared_rel_paths = {str(it["rel_path"]) for it in (acfg.get("items") or [])}
        # Detect newly dropped files in Zone 1 / Zone 2 that are not yet declared in manifest.
        if root.exists():
            for disk_file in sorted(root.rglob("*")):
                if not disk_file.is_file():
                    continue
                if disk_file.suffix.lower() not in _ASSET_EXTS:
                    continue
                rel_posix = disk_file.relative_to(root).as_posix()
                if rel_posix in declared_rel_paths:
                    continue
                if deny_globs and _matches_any(rel_posix, deny_globs):
                    continue
                untracked_assets.append(f"{zone}:{rel_posix}")

        for item in acfg.get("items") or []:
            rel_path = str(item["rel_path"])
            if deny_globs and _matches_any(rel_path, deny_globs):
                violations.append(
                    DlpViolation(
                        label=item["asset_id"],
                        rule_name="asset_denied_by_manifest",
                        snippet=rel_path,
                    )
                )
                continue

            fpath = (root / rel_path).resolve()
            if not fpath.exists():
                raise FileNotFoundError(f"白名单资产文件不存在：{fpath}")
            if not str(fpath).startswith(str(root.resolve())):
                raise ValueError(f"资产路径越界：{rel_path}")

            ext = extract_asset(fpath)
            clean_text = ext.body
            violations.extend(scan_dlp(clean_text, f"asset:{item['asset_id']}", filename=fpath.name))
            violations.extend(scan_dlp(str(item.get("title", "")), f"asset:{item['asset_id']}#title"))
            violations.extend(
                scan_dlp(str(item.get("compliance_note", "")), f"asset:{item['asset_id']}#note")
            )

            item_roles = list(item.get("roles") or roles)
            copy_src = fpath
            if item.get("watermark_required"):
                wm_candidate = wm_root / f"{item['asset_id']}{fpath.suffix.lower()}"
                if wm_candidate.is_file():
                    copy_src = wm_candidate
            sha = _sha256_file(copy_src)
            stored_rel = f"assets/{item['asset_id']}{fpath.suffix.lower()}"
            asset_copies.append((copy_src, stored_rel))

            if ext.needs_ocr:
                needs_ocr_assets.append(f"{item['asset_id']} ({fpath.name})")

            rec = AssetRecord(
                asset_id=item["asset_id"],
                zone=zone,
                tag=str(item.get("tag") or tag),
                title=item["title"],
                filename=fpath.name,
                stored_rel_path=stored_rel,
                category=item["category"],
                product=item["product"],
                market_scope=item["market_scope"],
                compliance_note=item["compliance_note"],
                roles=item_roles,
                size_bytes=copy_src.stat().st_size,
                sha256=sha,
                extracted_chars=ext.extracted_chars,
                needs_ocr=ext.needs_ocr,
                tags=list(item.get("tags") or []),
                external_release=str(item.get("external_release") or ("editable_skeleton" if zone == "template_editable" else "internal_ref_no_forward")),
                allowed_markets=list(item.get("allowed_markets") or ["all"]),
                approval_required=bool(item.get("approval_required", True)),
                display_name_zh=str(item.get("display_name_zh") or item["title"]),
                approval_status=str(item.get("approval_status") or "approved_for_use"),
                customer_delivery_hold=bool(item.get("customer_delivery_hold", False)),
            )
            assets.append(rec)
            counts_by_zone[zone] = counts_by_zone.get(zone, 0) + 1

            # Index extracted document text so Agents can search inside PDF/Word/Excel directly.
            tags_str = " ".join(rec.tags + [rec.product, rec.category, rec.tag, rec.filename])
            docs.append(
                DocRecord(
                    doc_id=f"asset:{rec.asset_id}",
                    scope="assets",
                    title=f"[{rec.tag}] {rec.title}",
                    summary=f"{rec.product} | 适用：{rec.market_scope} | {rec.compliance_note}",
                    tags=tags_str,
                    body=clean_text if clean_text else "(扫描件或无可读文本层，请下载原文件目检)",
                    knowledge_class="asset_content",
                    as_of=ext.as_of,
                    use_for=f"查询 {rec.product} 文档正文与参数参考（原件下载用 kb_get_asset_url('{rec.asset_id}')）",
                    do_not_use_for=rec.compliance_note,
                    roles=item_roles,
                    asset_id=rec.asset_id,
                    source_sha256=sha,
                )
            )
            counts_by_scope["assets"] = counts_by_scope.get("assets", 0) + 1

    # 3) Auto-generate sanitized asset catalog markdown (open to all roles; red-watermarked samples separated).
    catalog_body = _build_asset_catalog_md(assets)
    violations.extend(scan_dlp(catalog_body, "assets/catalog"))
    docs.append(
        DocRecord(
            doc_id="assets/catalog",
            scope="assets",
            title="固定通用资料、基准参考与可用外贸骨架总索引（V10 按批现制版）",
            summary="三层定性：固定通用资料(3) / 欧盟法规底本(3) / 基准参考禁直发(15) + 14 份可编辑骨架",
            tags="TDS COA EU SDS MSDS 装箱单 建档 模板 骨架 报价单 发票 PI 目录 assets catalog",
            body=catalog_body,
            knowledge_class="asset_catalog",
            as_of=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"),
            use_for="区分可复用通用资料、欧盟法规底本、基准参考 PDF 与二区 Word/Excel 骨架",
            do_not_use_for="严禁直接转发基准参考/老客样板 PDF 或未填占位符骨架给客户",
            roles=["sales", "exec", "admin"],
            source_sha256=_sha256_text(catalog_body),
        )
    )
    counts_by_scope["assets"] = counts_by_scope.get("assets", 0) + 1

    sample_catalog_body = _build_sample_catalog_md(assets)
    violations.extend(scan_dlp(sample_catalog_body, "assets/catalog_samples"))
    docs.append(
        DocRecord(
            doc_id="assets/catalog_samples",
            scope="assets",
            title="历史客户样板参考清册（已加红水印 · 严禁原件直转）",
            summary="汇总一区印有历史客户抬头的参考样板（已强制水印防直发）",
            tags="样板 历史客户 参考 TDS COA assets catalog_samples",
            body=sample_catalog_body,
            knowledge_class="asset_catalog",
            as_of=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"),
            use_for="查阅历史参考指标（下载件已强制加水印，严禁发给新客户）",
            do_not_use_for="严禁原件直转任何新客户；须改用二区空白母版重出",
            roles=["sales", "exec", "admin"],
            source_sha256=_sha256_text(sample_catalog_body),
        )
    )
    counts_by_scope["assets"] = counts_by_scope.get("assets", 0) + 1

    # 3.5) Second-pass wikilink resolution against the exact compiled doc_id set (0 broken kb:// links).
    valid_doc_ids = {d.doc_id for d in docs}
    for d in docs:
        if d.scope in ("sop", "company", "feishu", "playbook", "assets") and not d.asset_id:
            d.body = resolve_kb_links(d.body, valid_doc_ids, scope=d.scope)
            d.summary = d.body.splitlines()[0][:180] if d.body else d.title

    # Compute deterministic semantic content fingerprint across redlines, sanitized docs, roles, and assets.
    fp_items = (
        [f"r:redlines.yaml:{_sha256_file(redlines_file)}"]
        + sorted(
            f"d:{d.doc_id}:{d.source_sha256}:{_sha256_text(d.body)}:{','.join(sorted(d.roles))}"
            for d in docs
        )
        + sorted(
            f"a:{a.asset_id}:{a.sha256}:{','.join(sorted(a.roles))}:{_sha256_text(a.compliance_note)}"
            for a in assets
        )
    )
    content_sha256 = _sha256_text("\n".join(fp_items))

    # 4) Enforce DLP gate BEFORE committing any release.
    if violations:
        raise DlpBlockedError(violations)

    if dry_run:
        return BuildReport(
            version=rel_version,
            release_dir="(dry-run)",
            doc_count=len(docs),
            asset_count=len(assets),
            counts_by_scope=counts_by_scope,
            counts_by_zone=counts_by_zone,
            needs_ocr_assets=needs_ocr_assets,
            violations=[],
            content_sha256=content_sha256,
            dry_run=True,
            untracked_assets=untracked_assets,
            pinned_fallback_docs=pinned_fallback_docs,
        )

    output_root = Path(output_root).resolve()
    with _publish_lock(output_root):
        staging_dir = output_root / "staging" / f"{rel_version}-{os.getpid()}"
        releases_dir = output_root / "releases"
        final_dir = releases_dir / rel_version
        if staging_dir.exists():
            shutil.rmtree(staging_dir)
        (staging_dir / "assets").mkdir(parents=True, exist_ok=True)
        releases_dir.mkdir(parents=True, exist_ok=True)

        try:
            for src_path, rel_dst in asset_copies:
                shutil.copy2(src_path, staging_dir / rel_dst)
            shutil.copy2(redlines_file, staging_dir / "redlines.yaml")
            _write_sqlite(staging_dir / "kb.sqlite", rel_version, built_at, docs, assets, content_sha256)

            file_hashes = {
                "kb.sqlite": _sha256_file(staging_dir / "kb.sqlite"),
                "redlines.yaml": _sha256_file(staging_dir / "redlines.yaml"),
            }
            for a in assets:
                file_hashes[a.stored_rel_path] = a.sha256

            rel_manifest = {
                "version": rel_version,
                "built_at": built_at,
                "doc_count": len(docs),
                "asset_count": len(assets),
                "content_sha256": content_sha256,
                "approved_only": approved_only,
                "pinned_fallback_docs": pinned_fallback_docs,
                "files": file_hashes,
            }
            (staging_dir / "manifest.json").write_text(
                json.dumps(rel_manifest, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            if final_dir.exists():
                shutil.rmtree(final_dir)
            shutil.move(str(staging_dir), str(final_dir))

            # Atomically switch current_release.txt via PID-unique temp file + os.replace.
            tmp_ptr = output_root / f"current_release.txt.{os.getpid()}.tmp"
            tmp_ptr.write_text(rel_version, encoding="utf-8")
            os.replace(tmp_ptr, output_root / "current_release.txt")

            _prune_old_releases(releases_dir, keep=10, active_version=rel_version)
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

    return BuildReport(
        version=rel_version,
        release_dir=str(final_dir),
        doc_count=len(docs),
        asset_count=len(assets),
        counts_by_scope=counts_by_scope,
        counts_by_zone=counts_by_zone,
        needs_ocr_assets=needs_ocr_assets,
        violations=[],
        content_sha256=content_sha256,
        dry_run=False,
        untracked_assets=untracked_assets,
        pinned_fallback_docs=pinned_fallback_docs,
    )


def pack_release_tarball(release_dir: Path) -> tuple[bytes, str]:
    """Pack a release directory into an in-memory .tar.gz and return (bytes, sha256)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for p in sorted(release_dir.rglob("*")):
            if p.is_file():
                arcname = p.relative_to(release_dir).as_posix()
                tf.add(str(p), arcname=arcname)
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest()


def install_release_tarball_file(
    tar_path: Path,
    expected_sha256: str,
    data_dir: Path,
    keep: int = 10,
) -> dict[str, Any]:
    """Verify tarball integrity from disk (zero double-RAM buffering), unpack safely, and activate atomically."""
    tar_path = Path(tar_path).resolve()
    actual_sha = _sha256_file(tar_path)
    if expected_sha256 and actual_sha != expected_sha256.strip().lower():
        raise ValueError("压缩包 SHA-256 校验不匹配")

    data_dir = Path(data_dir).resolve()
    with _publish_lock(data_dir):
        tmp_stage = data_dir / "staging" / f"incoming-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d%H%M%S%f')}"
        tmp_stage.mkdir(parents=True, exist_ok=True)

        try:
            with tarfile.open(str(tar_path), mode="r:gz") as tf:
                for member in tf.getmembers():
                    member_path = (tmp_stage / member.name).resolve()
                    if not str(member_path).startswith(str(tmp_stage.resolve())):
                        raise ValueError(f"检测到非法压缩包路径：{member.name}")
                    if member.issym() or member.islnk():
                        raise ValueError(f"压缩包不允许符号链接：{member.name}")
                tf.extractall(path=str(tmp_stage), filter="data")

            manifest_file = tmp_stage / "manifest.json"
            if not manifest_file.exists():
                raise ValueError("发布包缺少 manifest.json")
            rel_manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            version = str(rel_manifest.get("version") or "").strip()
            if not version or "/" in version or ".." in version:
                raise ValueError("manifest.json 中的 version 非法")

            for rel_file, exp_hash in (rel_manifest.get("files") or {}).items():
                fp = (tmp_stage / rel_file).resolve()
                if not fp.exists() or not str(fp).startswith(str(tmp_stage.resolve())):
                    raise ValueError(f"发布包缺失文件：{rel_file}")
                if _sha256_file(fp) != exp_hash:
                    raise ValueError(f"文件校验失败：{rel_file}")

            releases_dir = data_dir / "releases"
            releases_dir.mkdir(parents=True, exist_ok=True)
            final_dir = releases_dir / version
            if final_dir.exists():
                shutil.rmtree(final_dir)
            shutil.move(str(tmp_stage), str(final_dir))

            tmp_ptr = data_dir / f"current_release.txt.{os.getpid()}.tmp"
            tmp_ptr.write_text(version, encoding="utf-8")
            os.replace(tmp_ptr, data_dir / "current_release.txt")

            _prune_old_releases(releases_dir, keep=keep, active_version=version)
            return {
                "version": version,
                "doc_count": rel_manifest.get("doc_count", 0),
                "asset_count": rel_manifest.get("asset_count", 0),
                "content_sha256": rel_manifest.get("content_sha256", ""),
            }
        except Exception:
            shutil.rmtree(tmp_stage, ignore_errors=True)
            raise


def install_release_tarball(
    tarball_bytes: bytes,
    expected_sha256: str,
    data_dir: Path,
    keep: int = 10,
) -> dict[str, Any]:
    """Compatibility wrapper writing bytes to a temp file and streaming through install_release_tarball_file."""
    data_dir = Path(data_dir).resolve()
    (data_dir / "staging").mkdir(parents=True, exist_ok=True)
    fd, tmp_tar = tempfile.mkstemp(dir=str(data_dir / "staging"), prefix="upload-", suffix=".tgz")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(tarball_bytes)
        return install_release_tarball_file(Path(tmp_tar), expected_sha256, data_dir, keep=keep)
    finally:
        try:
            os.unlink(tmp_tar)
        except OSError:
            pass


def fetch_remote_status(remote_url: str) -> Optional[dict[str, Any]]:
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.get(f"{remote_url.rstrip('/')}/healthz")
            if resp.status_code == 200:
                return resp.json()
    except Exception:
        return None
    return None


def push_release(release_dir: Path, remote_url: str, admin_token: str, retries: int = 2) -> dict[str, Any]:
    import time

    tar_bytes, tar_sha = pack_release_tarball(Path(release_dir))
    url = f"{remote_url.rstrip('/')}/admin/publish"
    headers = {
        "Authorization": f"Bearer {admin_token.strip()}",
        "Content-Type": "application/gzip",
        "X-Release-SHA256": tar_sha,
    }
    last_exc: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            with httpx.Client(timeout=120.0) as client:
                resp = client.post(url, content=tar_bytes, headers=headers)
                resp.raise_for_status()
                return resp.json()
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    assert last_exc is not None
    raise last_exc
