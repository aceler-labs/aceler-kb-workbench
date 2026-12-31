"""Mtime-cached read-only loaders for styles, media manifest, and sanitized snapshots."""

from __future__ import annotations

import datetime as dt
import json
import threading
from pathlib import Path
from typing import Any, Optional

import yaml

_CACHE_LOCK = threading.Lock()
_FILE_CACHE: dict[str, tuple[float, Any]] = {}


def _load_cached(path: Path, parser: str) -> Any:
    key = str(path.resolve())
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    with _CACHE_LOCK:
        cached = _FILE_CACHE.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
    raw = path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw) if parser == "yaml" else json.loads(raw)
    with _CACHE_LOCK:
        _FILE_CACHE[key] = (mtime, data)
    return data


def load_styles(config_dir: Path) -> list[dict[str, Any]]:
    data = _load_cached(Path(config_dir) / "styles.yaml", "yaml")
    if not isinstance(data, dict):
        return []
    return list(data.get("styles") or [])


def load_media_manifest(config_dir: Path) -> list[dict[str, Any]]:
    data = _load_cached(Path(config_dir) / "media_manifest.yaml", "yaml")
    if not isinstance(data, dict):
        return []
    return list(data.get("items") or [])


def resolve_active_generation_dir(data_dir: Path) -> Optional[Path]:
    """Return active generation directory if current_generation.json exists and is valid."""
    ptr = Path(data_dir) / "current_generation.json"
    if not ptr.is_file():
        return None
    try:
        meta = json.loads(ptr.read_text(encoding="utf-8"))
        gen_rel = str(meta.get("generation_path") or "").strip()
        if not gen_rel or ".." in gen_rel or gen_rel.startswith("/"):
            return None
        cand = (Path(data_dir) / gen_rel).resolve()
        if cand.is_dir() and str(cand).startswith(str(Path(data_dir).resolve())):
            return cand
    except (OSError, ValueError, TypeError):
        return None
    return None


def load_snapshot(data_dir: Path, name: str) -> dict[str, Any]:
    safe_name = name.replace("/", "").replace("..", "")
    gen_dir = resolve_active_generation_dir(Path(data_dir))
    if gen_dir is not None:
        gen_snap = gen_dir / "snapshots" / f"{safe_name}.json"
        if gen_snap.is_file():
            data = _load_cached(gen_snap, "json")
            return data if isinstance(data, dict) else {}
    path = Path(data_dir) / "snapshots" / f"{safe_name}.json"
    data = _load_cached(path, "json")
    return data if isinstance(data, dict) else {}


SHANGHAI_TZ = dt.timezone(dt.timedelta(hours=8))


def annotate_quote_staleness(
    items: list[dict[str, Any]],
    date_field: str = "date",
    today: Optional[dt.date] = None,
) -> list[dict[str, Any]]:
    ref_day = today or dt.datetime.now(SHANGHAI_TZ).date()
    out: list[dict[str, Any]] = []
    for row in items:
        item = dict(row)
        raw_d_full = str(item.get(date_field) or "").strip()
        raw_vu_full = str(item.get("valid_until") or "").strip()
        raw_d = raw_d_full[:10]
        raw_vu = raw_vu_full[:10]

        date_anomaly = ""
        date_anomaly_reason = ""
        d_obj: Optional[dt.date] = None
        vu_obj: Optional[dt.date] = None
        raw_age: Optional[int] = None
        age = 999
        valid_expired = False
        valid_days_left: Optional[int] = None

        if not raw_d_full:
            date_anomaly = "missing_date"
            date_anomaly_reason = "缺少记录日期，请人工核实"
        else:
            try:
                if len(raw_d_full) >= 10:
                    d_obj = dt.date.fromisoformat(raw_d)
                else:
                    raise ValueError("short date")
                raw_age = (ref_day - d_obj).days
                if raw_age < 0:
                    date_anomaly = "future_date"
                    date_anomaly_reason = f"记录日期晚于基准日（{raw_d} > {ref_day.isoformat()}），待人工复核"
                    age = raw_age
                else:
                    age = raw_age
            except ValueError:
                date_anomaly = "invalid_date"
                date_anomaly_reason = f"记录日期格式或日历无效（{raw_d_full}），待人工复核"

        if raw_vu_full:
            try:
                if len(raw_vu_full) >= 10:
                    vu_obj = dt.date.fromisoformat(raw_vu)
                else:
                    raise ValueError("short valid_until")
                valid_days_left = (vu_obj - ref_day).days
                if valid_days_left < 0:
                    valid_expired = True
            except ValueError:
                if not date_anomaly:
                    date_anomaly = "invalid_valid_until"
                    date_anomaly_reason = f"截止日期格式或日历无效（{raw_vu_full}），待人工复核"

        if d_obj is not None and vu_obj is not None and vu_obj < d_obj and not date_anomaly:
            date_anomaly = "valid_until_before_date"
            date_anomaly_reason = f"截止日期早于记录日期（{raw_vu} < {raw_d}），待人工复核"

        if date_anomaly:
            level = "date_anomaly_review"
            label = f"日期异常待复核：{date_anomaly_reason}"
            is_within_30d = False
            age_bucket = "anomaly"
        elif valid_expired:
            level = "expired_by_validity"
            label = f"已过核价有效期（截止 {raw_vu}）· 必须重核"
            is_within_30d = age <= 30
            age_bucket = "0_14d" if age <= 14 else ("15_30d" if age <= 30 else "gt_30d")
        elif age <= 14:
            level = "fresh"
            if valid_days_left == 0:
                label = f"当日截止（{raw_vu}）· 14天内参考"
            else:
                label = f"14天内参考（截止 {raw_vu}·非现价）" if raw_vu else "14天内参考（非现价）"
            is_within_30d = True
            age_bucket = "0_14d"
        elif age <= 30:
            level = "warn_yellow"
            label = f"已超14天（{age}天）·需现核" if valid_days_left != 0 else f"当日截止（{raw_vu}）·已超14天"
            is_within_30d = True
            age_bucket = "15_30d"
        else:
            level = "archived"
            label = f"已超30天（{age}天）·归档"
            is_within_30d = False
            age_bucket = "gt_30d"

        item["raw_age_days"] = raw_age
        item["age_days"] = age
        item["date_anomaly"] = date_anomaly
        item["date_anomaly_reason"] = date_anomaly_reason
        item["is_within_30d"] = is_within_30d
        item["age_bucket"] = age_bucket
        item["valid_expired"] = valid_expired
        item["valid_days_left"] = valid_days_left
        item["stale_level"] = level
        item["stale_label"] = label
        item["as_of_date"] = ref_day.isoformat()
        item["as_of_timezone"] = "Asia/Shanghai"
        out.append(item)
    return out
