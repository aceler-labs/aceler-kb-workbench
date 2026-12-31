#!/usr/bin/env bash
set -euo pipefail

# Aceler 业务员 Codex 一键配置脚本（macOS / Linux · 事务化加固、新编辑保护与零暂存残留版 v6）
# 修复 INSTALL-01~14：
#   1) 参数缺值返回 exit 2 并输出用法
#   2) 先校验包内 AGENTS.md 与全部 4 个 Skill 目录完整性，再动 ~/.codex
#   3) URL 规范化（去除末尾斜杠后再拼 /healthz），绝不出现 /mcp//healthz
#   4) 先完成 /healthz + POST /mcp initialize（解析 JSON-RPC 验证有 result 且无 error）+ tools/list，
#      任一步失败立即非零退出，且绝对不修改原有 config.toml / AGENTS.md / Skill
#   5) 唯一备份名（含时间 + PID + 随机后缀）
#   6) 保留已有 [mcp_servers.aceler-kb] 下自定义键（如 startup_timeout_sec），清理全部重复旧节，安全 TOML 转义
#   7) 技能先拷入临时目录再原子替换，异常自动回滚

MCP_URL="${ACELER_KB_MCP_URL:-https://kb.aceler-demo.example.com/mcp}"
TOKEN=""
SKIP_HEALTHZ=0

usage() {
  echo "用法: bash install_aceler_codex.sh [--token 你的个人Token] [--url MCP端点URL]" >&2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --token)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "❌ 参数 --token 缺少值。" >&2
        usage
        exit 2
      fi
      TOKEN="$2"
      shift 2
      ;;
    --url)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "❌ 参数 --url 缺少值。" >&2
        usage
        exit 2
      fi
      MCP_URL="$2"
      shift 2
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      echo "❌ 未知参数：$1" >&2
      usage
      exit 2
      ;;
  esac
done

# 规范化 URL（剥离末尾斜杠）
MCP_URL="${MCP_URL%/}"
if [[ ! "$MCP_URL" =~ ^https?:// ]]; then
  echo "❌ [config_error] 非法 MCP URL：${MCP_URL}（须以 http:// 或 https:// 开头）" >&2
  exit 2
fi
BASE_URL="${MCP_URL%/mcp}"
HEALTH_URL="${BASE_URL}/healthz"

if [[ -z "$TOKEN" ]]; then
  read -r -s -p "请输入总管理员发给你的个人 Token（输入不回显，回车确认）: " TOKEN
  echo ""
fi
TOKEN="$(printf '%s' "$TOKEN" | tr -d '\r\n')"
if [[ -z "$TOKEN" ]]; then
  echo "❌ [auth_missing] 未输入 Token，已中止（未修改任何本地配置）。" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_AGENTS="${SCRIPT_DIR}/AGENTS.md"
SKILLS=("aceler-email" "aceler-doc-maker" "aceler-quote-check" "aceler-linkedin")

# 阶段 1：前置完整性校验（零写入）
if [[ ! -f "$KIT_AGENTS" ]]; then
  echo "❌ [package_corrupt] 缺少 ${KIT_AGENTS}，已中止（未修改任何本地配置）。" >&2
  exit 3
fi
for skill in "${SKILLS[@]}"; do
  if [[ ! -f "${SCRIPT_DIR}/skills/${skill}/SKILL.md" ]]; then
    echo "❌ [package_corrupt] 安装包缺失 Skill：${skill}/SKILL.md，已中止（未修改任何本地配置）。" >&2
    exit 3
  fi
done
if ! command -v python3 >/dev/null 2>&1; then
  echo "❌ [dependency_missing] 未找到 python3，请先安装 Python 3。" >&2
  exit 3
fi

# 阶段 2：先探活与真实 MCP 握手（healthz -> initialize JSON-RPC -> tools/list）
TMP_WORK="$(mktemp -d)"
KEEP_TMP_WORK=0
trap 'if [[ "${KEEP_TMP_WORK}" != "1" && ! -f "${TMP_WORK}/.keep_tmp_work" ]]; then rm -rf "$TMP_WORK"; fi' EXIT

HEALTH_CODE="$(curl -sS -o "${TMP_WORK}/health.out" -w '%{http_code}' --max-time 10 "$HEALTH_URL" || echo "000")"
if [[ "$HEALTH_CODE" != "200" ]]; then
  if [[ "$HEALTH_CODE" == "000" ]]; then
    echo "❌ [network] 无法连接到健康探活端点 ${HEALTH_URL}（HTTP 000，请检查网络或代理）。未修改任何本地配置。" >&2
  else
    echo "❌ [healthz] 健康探活失败：${HEALTH_URL} 返回 HTTP ${HEALTH_CODE}。未修改任何本地配置。" >&2
  fi
  exit 4
fi
echo "✅ [1/4] 服务器健康探活通过：${HEALTH_URL}"

INIT_BODY='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"aceler-kit-check","version":"2.0"}}}'
INIT_CODE="$(curl -sS -D "${TMP_WORK}/init.hdr" -o "${TMP_WORK}/init.out" -w '%{http_code}' --max-time 12 \
  -X POST "$MCP_URL" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d "$INIT_BODY" || echo "000")"

if [[ "$INIT_CODE" == "000" ]]; then
  echo "❌ [network] 无法连接到 MCP 端点 ${MCP_URL}（HTTP 000）。未修改任何本地配置。" >&2
  exit 5
fi
if [[ "$INIT_CODE" == "401" || "$INIT_CODE" == "403" ]]; then
  echo "❌ [auth_${INIT_CODE}] Token 无效、已过期或无权限（HTTP ${INIT_CODE}）。未修改任何本地配置。" >&2
  exit 6
fi
if [[ "$INIT_CODE" != "200" ]]; then
  echo "❌ [mcp_init] MCP initialize 异常（HTTP ${INIT_CODE}）。未修改任何本地配置。" >&2
  exit 7
fi

python3 - "${TMP_WORK}/init.out" <<'PY'
import json, sys
from pathlib import Path

raw = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").strip()
# Handle both plain JSON and SSE "data: {...}" payloads
payload = None
if raw.startswith("{"):
    payload = json.loads(raw)
else:
    for line in raw.splitlines():
        if line.startswith("data:"):
            cand = line[5:].strip()
            if cand.startswith("{"):
                payload = json.loads(cand)
                break
if not isinstance(payload, dict):
    print("❌ [jsonrpc_invalid] initialize 响应无法解析为 JSON-RPC 对象。未修改任何本地配置。", file=sys.stderr)
    sys.exit(8)
if payload.get("error"):
    print(f"❌ [jsonrpc_error] initialize 返回错误：{payload['error']}。未修改任何本地配置。", file=sys.stderr)
    sys.exit(8)
if not isinstance(payload.get("result"), dict):
    print("❌ [jsonrpc_missing_result] initialize 缺少 result 字段。未修改任何本地配置。", file=sys.stderr)
    sys.exit(8)
PY

# 提取可能存在的 Mcp-Session-Id 并校验 tools/list
SESSION_ID="$(grep -i '^mcp-session-id:' "${TMP_WORK}/init.hdr" | tail -n1 | cut -d':' -f2- | tr -d ' \r\n' || true)"
SESSION_HDR=()
if [[ -n "$SESSION_ID" ]]; then
  SESSION_HDR=(-H "Mcp-Session-Id: ${SESSION_ID}")
fi
TOOLS_BODY='{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
TOOLS_CODE="$(curl -sS -o "${TMP_WORK}/tools.out" -w '%{http_code}' --max-time 12 \
  -X POST "$MCP_URL" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  "${SESSION_HDR[@]+"${SESSION_HDR[@]}"}" \
  -d "$TOOLS_BODY" || echo "000")"

if [[ "$TOOLS_CODE" == "200" ]]; then
  TOOL_CNT="$(python3 - "${TMP_WORK}/tools.out" <<'PY'
import json, sys
from pathlib import Path
raw = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").strip()
payload = None
if raw.startswith("{"):
    payload = json.loads(raw)
else:
    for line in raw.splitlines():
        if line.startswith("data:") and line[5:].strip().startswith("{"):
            payload = json.loads(line[5:].strip())
            break
if not isinstance(payload, dict) or payload.get("error"):
    print(f"❌ [tools_list] tools/list 返回错误：{payload.get('error') if isinstance(payload, dict) else 'invalid'}。未修改任何本地配置。", file=sys.stderr)
    sys.exit(9)
tools = (payload.get("result") or {}).get("tools") or []
if not tools:
    print("❌ [tools_list] tools/list 工具清单为空。未修改任何本地配置。", file=sys.stderr)
    sys.exit(9)
print(len(tools))
PY
)"
  echo "✅ [2/4] 鉴权、MCP initialize 与 tools/list 校验通过（检测到 ${TOOL_CNT} 个工具）"
else
  echo "❌ [tools_list] tools/list 返回 HTTP ${TOOLS_CODE}。未修改任何本地配置。" >&2
  exit 9
fi

# 阶段 3 & 4：全事务化配置合并 + 文件级 Skill 叠加更新（保留全部个人自建文件，冲突留痕备份，任一步失败完整回滚）
CODEX_DIR="$HOME/.codex"
RAND_HEX="$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
BACKUP_TAG="$(date +%Y%m%d_%H%M%S)_$$_${RAND_HEX}"

PY_RC=0
ACELER_TOK="$TOKEN" \
ACELER_URL="$MCP_URL" \
ACELER_CODEX_DIR="$CODEX_DIR" \
ACELER_KIT_DIR="$SCRIPT_DIR" \
ACELER_KIT_AGENTS="$KIT_AGENTS" \
ACELER_BACKUP_TAG="$BACKUP_TAG" \
ACELER_ROLLBACK_ROOT="${TMP_WORK}/rollback_${BACKUP_TAG}" \
ACELER_KEEP_MARKER="${TMP_WORK}/.keep_tmp_work" \
ACELER_FAULT_INJECT="${ACELER_QA_FAULT_INJECT:-}" \
python3 - <<'PY' || PY_RC=$?
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Optional

SKILLS = ("aceler-email", "aceler-doc-maker", "aceler-quote-check", "aceler-linkedin")
SKIP_NAMES = {".DS_Store"}
SKIP_DIR_NAMES = {"__pycache__"}
SKIP_SUFFIXES = {".pyc", ".pyo"}

url = os.environ["ACELER_URL"]
tok = os.environ["ACELER_TOK"]
codex_dir = Path(os.environ["ACELER_CODEX_DIR"])
kit_dir = Path(os.environ["ACELER_KIT_DIR"])
kit_agents = Path(os.environ["ACELER_KIT_AGENTS"])
backup_tag = os.environ["ACELER_BACKUP_TAG"]
rollback_root = Path(os.environ["ACELER_ROLLBACK_ROOT"])
keep_marker = Path(os.environ["ACELER_KEEP_MARKER"])
fault_inject = os.environ.get("ACELER_FAULT_INJECT", "").strip().lower()
skills_dir = codex_dir / "skills"
config_file = codex_dir / "config.toml"
agents_file = codex_dir / "AGENTS.md"
conflict_root = codex_dir / f"skills_conflicts.{backup_tag}"

pid = os.getpid()
created_dirs: list[Path] = []
created_files: list[tuple[Path, str]] = []
overwritten_files: list[tuple[Path, Path, int, str, str, Optional[Path]]] = []
temp_files: list[Path] = []
conflict_saved: list[Path] = []
conflict_root_created = False
interleaved_skill_edited = False

cfg_existed = config_file.is_file()
agents_existed = agents_file.is_file()
cfg_bak: Optional[Path] = None
cfg_old_sha: Optional[str] = None
cfg_new_sha: str = ""
agents_bak: Optional[Path] = None
agents_old_sha: Optional[str] = None
agents_new_sha: str = ""
cfg_written = False
agents_written = False


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_safe(p: Path) -> str:
    try:
        if p.is_file() and not p.is_symlink():
            return sha256_file(p)
    except OSError:
        return ""
    return ""


def ensure_dir_tracked(d: Path) -> None:
    if d.exists():
        if not d.is_dir():
            raise NotADirectoryError(f"目标路径不是目录（被同名文件占用）：{d}")
        return
    missing: list[Path] = []
    cur = d
    while not cur.exists():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    if cur.exists() and not cur.is_dir():
        raise NotADirectoryError(f"父路径不是目录（被同名文件占用）：{cur}")
    d.mkdir(parents=True, exist_ok=True)
    for m in reversed(missing):
        created_dirs.append(m)


def atomic_write_bytes(
    target: Path,
    data: bytes,
    mode: Optional[int] = None,
    replace_fault_tag: Optional[str] = None,
) -> None:
    if target.is_dir():
        raise IsADirectoryError(f"目标文件路径被目录占用：{target}")
    tmp = target.parent / f".{target.name}.tmp.{pid}"
    temp_files.append(tmp)
    try:
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        if replace_fault_tag and fault_inject == replace_fault_tag:
            raise OSError(f"QA 故障注入：模拟原子替换失败 ({replace_fault_tag})")
        os.replace(tmp, target)
    except BaseException:
        try:
            if tmp.exists() or tmp.is_symlink():
                tmp.unlink()
        except OSError:
            pass
        raise
    finally:
        if tmp in temp_files:
            temp_files.remove(tmp)


def _dedupe_paths(paths: list[Optional[Path]]) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for p in paths:
        if p is None:
            continue
        ps = str(p)
        if not ps or ps in seen:
            continue
        seen.add(ps)
        out.append(p)
    return out


def verify_and_atomic_restore(
    target: Path,
    expected_sha: str,
    written_sha: str,
    candidates: list[Optional[Path]],
    mode: Optional[int] = None,
    fault_tag: Optional[str] = None,
    replace_fault_tag: Optional[str] = None,
) -> str:
    if fault_tag and fault_inject == fault_tag:
        raise OSError(f"QA 故障注入：模拟回滚复制失败 ({fault_tag})")
    if target.is_dir() and not target.is_symlink():
        raise IsADirectoryError(f"回滚目标被目录占用：{target}")
    if target.is_symlink():
        raise OSError(f"[CONFLICT] [target_is_symlink] 回滚目标已变为符号链接，拒绝覆盖：{target}")
    if not target.exists():
        raise OSError(f"[CONFLICT] [target_missing_after_install] 恢复目标已不存在（原为已存在文件），未静默写回：{target}")
    cur_sha = sha256_file(target)
    if expected_sha and cur_sha == expected_sha:
        return "already_original"
    if written_sha and cur_sha != written_sha:
        raise OSError(
            f"[CONFLICT] [target_modified_after_install] 目标文件在安装写入后已被修改"
            f"（current={cur_sha[:12]} != written={written_sha[:12]}），已保留新编辑、旧备份与恢复清单：{target}"
        )
    reasons: list[str] = []
    chosen_src: Optional[Path] = None
    chosen_bytes: Optional[bytes] = None
    for cand in _dedupe_paths(candidates):
        if not cand.is_file():
            reasons.append(f"{cand}: missing")
            continue
        try:
            raw = cand.read_bytes()
        except OSError as exc:
            reasons.append(f"{cand}: unreadable ({exc})")
            continue
        got = hashlib.sha256(raw).hexdigest()
        if expected_sha and got != expected_sha:
            reasons.append(f"{cand}: corrupt ({got[:12]} != {expected_sha[:12]})")
            continue
        chosen_src = cand
        chosen_bytes = raw
        break
    if chosen_src is None or chosen_bytes is None:
        detail = "; ".join(reasons) if reasons else "no candidates"
        raise OSError(f"无通过 SHA-256 校验的可用备份源（未覆盖当前目标）：{detail}")
    atomic_write_bytes(target, chosen_bytes, mode=mode, replace_fault_tag=replace_fault_tag)
    after_sha = sha256_file(target)
    if expected_sha and after_sha != expected_sha:
        raise OSError(f"回滚写入后 SHA-256 不一致：{after_sha} != {expected_sha}")
    return str(chosen_src)


def safe_delete_created_file(
    target: Path,
    written_sha: str,
    fault_tag: Optional[str] = None,
) -> None:
    if fault_tag and fault_inject == fault_tag:
        raise OSError(f"QA 故障注入：模拟新建文件清理失败 ({fault_tag})")
    if not (target.exists() or target.is_symlink()):
        return
    if target.is_dir() and not target.is_symlink():
        raise IsADirectoryError(f"清理目标为目录，拒绝删除：{target}")
    if target.is_symlink():
        raise OSError(f"[CONFLICT] [target_is_symlink] 新建文件已变为符号链接，拒绝删除：{target}")
    if written_sha:
        cur_sha = sha256_file(target)
        if cur_sha != written_sha:
            raise OSError(
                f"[CONFLICT] [target_modified_after_creation] 新建文件在写入后已被修改"
                f"（current={cur_sha[:12]} != written={written_sha[:12]}），拒绝删除并已保留新内容与恢复清单：{target}"
            )
    target.unlink()
    if target.exists() or target.is_symlink():
        raise OSError(f"新建文件删除后仍存在：{target}")


def _persist_recovery_bundle(
    failures: list[dict],
    primary_err: str,
) -> tuple[Path, Path, Path]:
    rec_root = codex_dir / f"recovery.{backup_tag}"
    try:
        (rec_root / "files").mkdir(parents=True, exist_ok=True)
    except OSError:
        rec_root = Path(tempfile.gettempdir()) / f"aceler_codex_recovery.{backup_tag}"
        (rec_root / "files").mkdir(parents=True, exist_ok=True)

    manifest_items: list[dict] = []
    for idx, f_item in enumerate(failures):
        is_cleanup = (f_item.get("kind") == "created_file_cleanup" or f_item.get("action") == "delete_created_file")
        saved_copy_s = ""
        saved_sha = ""
        safe_copy_err = ""
        if not is_cleanup:
            exp_sha = f_item.get("expected_sha256") or ""
            cands = _dedupe_paths([
                Path(f_item["original_backup_path"]) if f_item.get("original_backup_path") else None,
                Path(f_item["rollback_temp_path"]) if f_item.get("rollback_temp_path") else None,
            ])
            reasons: list[str] = []
            for cand in cands:
                if not cand.is_file():
                    reasons.append(f"{cand}: missing")
                    continue
                try:
                    raw = cand.read_bytes()
                    cand_sha = hashlib.sha256(raw).hexdigest()
                    if exp_sha and cand_sha != exp_sha:
                        reasons.append(f"{cand}: corrupt ({cand_sha[:12]} != {exp_sha[:12]})")
                        continue
                    dst_safe = rec_root / "files" / f"{idx:02d}_{Path(f_item['target_path']).name}"
                    dst_safe.write_bytes(raw)
                    verify_sha = sha256_file(dst_safe)
                    if exp_sha and verify_sha != exp_sha:
                        dst_safe.unlink(missing_ok=True)
                        reasons.append(f"{dst_safe}: copy_mismatch")
                        continue
                    saved_copy_s = str(dst_safe)
                    saved_sha = verify_sha
                    break
                except OSError as copy_exc:
                    reasons.append(f"{cand}: {copy_exc}")
            if not saved_copy_s:
                safe_copy_err = "无通过 SHA-256 校验的完好备份源" + (f" ({'; '.join(reasons)})" if reasons else "")
        manifest_items.append({
            **f_item,
            "safe_copy_path": saved_copy_s,
            "safe_copy_sha256": saved_sha,
            "safe_copy_error": safe_copy_err,
        })

    keep_backups = []
    if cfg_bak and cfg_bak.exists():
        keep_backups.append(str(cfg_bak))
    if agents_bak and agents_bak.exists():
        keep_backups.append(str(agents_bak))
    if conflict_root_created and conflict_root.exists():
        keep_backups.append(str(conflict_root))
    if rollback_root.exists():
        keep_backups.append(str(rollback_root))

    manifest_path = rec_root / "RECOVERY_MANIFEST.json"
    manifest = {
        "schema": "aceler_codex_recovery_v3",
        "backup_tag": backup_tag,
        "primary_error": primary_err,
        "recovery_root": str(rec_root),
        "keep_marker_path": str(keep_marker),
        "preserved_backups": keep_backups,
        "created_files": [{"path": str(p), "sha256": s, "written_sha256": s} for p, s in created_files],
        "created_dirs": [str(p) for p in created_dirs],
        "failures": manifest_items,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    restore_sh = rec_root / "restore.sh"
    restore_body = """#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
MANIFEST="${SCRIPT_DIR}/RECOVERY_MANIFEST.json"
python3 - "$MANIFEST" <<'RPY'
from __future__ import annotations
import hashlib, json, os, shutil, sys
from pathlib import Path

manifest_p = Path(sys.argv[1])
data = json.loads(manifest_p.read_text(encoding="utf-8"))
restore_fault = os.environ.get("ACELER_QA_RESTORE_FAULT_INJECT", "").strip().lower()

def sha256_f(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for ch in iter(lambda: f.read(65536), b""):
            h.update(ch)
    return h.hexdigest()

def atomic_write(dst: Path, raw: bytes, mode) -> None:
    if dst.is_dir() and not dst.is_symlink():
        raise IsADirectoryError(f"恢复目标路径被目录占用: {dst}")
    tmp = dst.parent / f".{dst.name}.restore_tmp.{os.getpid()}"
    try:
        with tmp.open("wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, int(mode))
        if restore_fault == "restore_replace_fail":
            raise OSError("QA 故障注入：模拟 restore 原子替换失败 (restore_replace_fail)")
        os.replace(tmp, dst)
    except BaseException:
        try:
            if tmp.exists() or tmp.is_symlink():
                tmp.unlink()
        except OSError:
            pass
        raise

errs = []
for item in data.get("failures", []):
    target = Path(item["target_path"])
    exp_sha = item.get("expected_sha256") or ""
    written_sha = item.get("written_sha256") or ""
    kind = item.get("kind") or ""
    action = item.get("action") or ("delete_created_file" if kind == "created_file_cleanup" else "restore_file")

    if action == "delete_created_file" or kind == "created_file_cleanup":
        check_sha = written_sha or exp_sha
        if not (target.exists() or target.is_symlink()):
            continue
        if target.is_dir() and not target.is_symlink():
            errs.append(f"清理目标为目录，拒绝删除: {target}")
            continue
        if target.is_symlink():
            errs.append(f"[CONFLICT] [target_is_symlink] 新建文件已变为符号链接，拒绝删除: {target}")
            continue
        try:
            if check_sha:
                got_sha = sha256_f(target)
                if got_sha != check_sha:
                    errs.append(
                        f"[CONFLICT] [target_modified_after_creation] 新建文件在写入后已被修改"
                        f"（current={got_sha[:12]} != written={check_sha[:12]}），拒绝删除并已保留新内容与恢复清单: {target}"
                    )
                    continue
            target.unlink()
            if target.exists() or target.is_symlink():
                errs.append(f"新建文件删除后仍存在: {target}")
        except OSError as exc:
            errs.append(f"新建文件清理失败: {target}: {exc}")
        continue

    if target.is_dir() and not target.is_symlink():
        errs.append(f"恢复目标路径被目录占用（未覆盖）: {target}")
        continue
    if target.is_symlink():
        errs.append(f"[CONFLICT] [target_is_symlink] 恢复目标已变为符号链接，拒绝覆盖: {target}")
        continue
    if not target.exists():
        errs.append(f"[CONFLICT] [target_missing_after_install] 恢复目标已不存在（原为已存在文件），未静默写回: {target}")
        continue
    try:
        cur_sha = sha256_f(target)
    except OSError as exc:
        errs.append(f"无法读取当前目标摘要（未覆盖）: {target}: {exc}")
        continue
    if exp_sha and cur_sha == exp_sha:
        continue
    if written_sha and cur_sha != written_sha:
        errs.append(
            f"[CONFLICT] [target_modified_after_install] 目标文件在安装写入后已被修改"
            f"（current={cur_sha[:12]} != written={written_sha[:12]}），已保留新编辑、旧备份与恢复清单: {target}"
        )
        continue

    seen = set()
    cands = []
    for c in (item.get("safe_copy_path"), item.get("original_backup_path"), item.get("rollback_temp_path")):
        if c and c not in seen:
            seen.add(c)
            cands.append(Path(c))

    reasons = []
    chosen_raw = None
    for cand in cands:
        if not cand.is_file():
            reasons.append(f"{cand}: missing")
            continue
        try:
            raw = cand.read_bytes()
        except OSError as exc:
            reasons.append(f"{cand}: unreadable ({exc})")
            continue
        cand_sha = hashlib.sha256(raw).hexdigest()
        if exp_sha and cand_sha != exp_sha:
            reasons.append(f"{cand}: corrupt ({cand_sha[:12]} != {exp_sha[:12]})")
            continue
        chosen_raw = raw
        break

    if chosen_raw is None:
        errs.append(f"无通过 SHA-256 校验的可用备份源（未覆盖当前目标）: {target} [{'; '.join(reasons) or 'none'}]")
        continue

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, chosen_raw, item.get("mode"))
        got_sha = sha256_f(target)
        if exp_sha and got_sha != exp_sha:
            errs.append(f"恢复后摘要不一致: {target} ({got_sha} != {exp_sha})")
    except Exception as exc:
        errs.append(f"恢复失败: {target}: {exc}")

if errs:
    print("❌ [restore_failed] 部分文件仍未恢复（或检测到人工新编辑冲突），所有备份与恢复清单已继续保留：", file=sys.stderr)
    for e in errs:
        print(f"   - {e}", file=sys.stderr)
    sys.exit(12)

cf_to_delete = []
for cf_entry in reversed(data.get("created_files", [])):
    if isinstance(cf_entry, dict):
        cf = Path(cf_entry["path"])
        cf_sha = cf_entry.get("written_sha256") or cf_entry.get("sha256") or ""
    else:
        cf = Path(cf_entry)
        cf_sha = ""
    if not (cf.exists() or cf.is_symlink()):
        continue
    if cf.is_symlink():
        errs.append(f"[CONFLICT] [target_is_symlink] 新建文件已变为符号链接，拒绝删除: {cf}")
        continue
    if cf.is_file():
        try:
            got_cf = sha256_f(cf)
            if cf_sha and got_cf != cf_sha:
                errs.append(
                    f"[CONFLICT] [target_modified_after_creation] 新建文件在写入后已被修改"
                    f"（current={got_cf[:12]} != written={cf_sha[:12]}），拒绝删除并已保留新内容与恢复清单: {cf}"
                )
                continue
        except OSError as exc:
            errs.append(f"无法核验新建文件摘要（拒绝删除）: {cf}: {exc}")
            continue
        cf_to_delete.append(cf)

if errs:
    print("❌ [restore_failed] 清理新建文件前检测到人工新编辑冲突，所有备份与恢复清单已继续保留：", file=sys.stderr)
    for e in errs:
        print(f"   - {e}", file=sys.stderr)
    sys.exit(12)

for cf in cf_to_delete:
    try:
        cf.unlink()
    except OSError as exc:
        errs.append(f"新建文件清理失败: {cf}: {exc}")

if errs:
    print("❌ [restore_failed] 清理新建文件时发生错误，所有备份与恢复清单已继续保留：", file=sys.stderr)
    for e in errs:
        print(f"   - {e}", file=sys.stderr)
    sys.exit(12)

for bp_s in data.get("preserved_backups", []):
    bp = Path(bp_s)
    if bp.is_dir():
        shutil.rmtree(bp, ignore_errors=True)
    elif bp.exists():
        try:
            bp.unlink()
        except OSError:
            pass

km_s = data.get("keep_marker_path") or ""
if km_s:
    km = Path(km_s)
    try:
        if km.exists():
            km.unlink()
        if km.parent.is_dir() and not any(km.parent.iterdir()):
            km.parent.rmdir()
    except OSError:
        pass

for cd_s in reversed(data.get("created_dirs", [])):
    cd = Path(cd_s)
    if cd.is_dir():
        try:
            if not any(cd.iterdir()):
                cd.rmdir()
        except OSError:
            pass
print("✅ [restore_ok] 所有失败文件已恢复/清理并通过 SHA-256 校验。")
RPY
rm -rf "$SCRIPT_DIR"
"""
    restore_sh.write_text(restore_body, encoding="utf-8")
    os.chmod(restore_sh, 0o755)
    return rec_root, manifest_path, restore_sh


def rollback(primary_err: str) -> int:
    restore_failures: list[dict] = []

    for tmp in list(temp_files):
        try:
            if tmp.exists() or tmp.is_symlink():
                tmp.unlink()
        except OSError:
            pass

    for target, bak_copy, orig_mode, old_sha, written_sha, conf_copy in reversed(overwritten_files):
        best_backup = str(conf_copy) if (conf_copy and conf_copy.is_file()) else str(bak_copy)
        try:
            verify_and_atomic_restore(
                target,
                old_sha,
                written_sha,
                [bak_copy, conf_copy],
                mode=orig_mode,
                fault_tag="rollback_skill",
                replace_fault_tag="rollback_skill_replace_fail",
            )
        except OSError as r_exc:
            restore_failures.append({
                "kind": "managed_skill_file",
                "action": "restore_file",
                "target_path": str(target),
                "expected_sha256": old_sha,
                "written_sha256": written_sha,
                "current_sha256_at_failure": sha256_safe(target),
                "mode": orig_mode,
                "original_backup_path": best_backup,
                "rollback_temp_path": str(bak_copy),
                "error": str(r_exc),
            })

    failed_targets = {f["target_path"] for f in restore_failures}
    for created_f, created_sha in reversed(created_files):
        if str(created_f) in failed_targets:
            continue
        try:
            safe_delete_created_file(created_f, created_sha, fault_tag="rollback_cleanup")
        except OSError as r_exc:
            restore_failures.append({
                "kind": "created_file_cleanup",
                "action": "delete_created_file",
                "target_path": str(created_f),
                "expected_sha256": created_sha,
                "written_sha256": created_sha,
                "current_sha256_at_failure": sha256_safe(created_f),
                "mode": None,
                "original_backup_path": "",
                "rollback_temp_path": "",
                "error": str(r_exc),
            })

    if agents_written:
        if agents_existed:
            if fault_inject == "rollback_agents_missing" and agents_bak and agents_bak.exists():
                agents_bak.unlink()
            elif fault_inject == "rollback_agents_corrupt" and agents_bak and agents_bak.exists():
                agents_bak.write_bytes(b"# CORRUPT_QA16_AGENTS\n")
            try:
                verify_and_atomic_restore(
                    agents_file,
                    agents_old_sha or "",
                    agents_new_sha,
                    [agents_bak],
                    mode=None,
                    fault_tag="rollback_agents",
                    replace_fault_tag="rollback_agents_replace_fail",
                )
            except OSError as r_exc:
                restore_failures.append({
                    "kind": "agents_md",
                    "action": "restore_file",
                    "target_path": str(agents_file),
                    "expected_sha256": agents_old_sha or "",
                    "written_sha256": agents_new_sha,
                    "current_sha256_at_failure": sha256_safe(agents_file),
                    "mode": None,
                    "original_backup_path": str(agents_bak) if agents_bak else "",
                    "rollback_temp_path": "",
                    "error": str(r_exc),
                })
        else:
            try:
                safe_delete_created_file(agents_file, agents_new_sha)
            except OSError as r_exc:
                restore_failures.append({
                    "kind": "created_file_cleanup",
                    "action": "delete_created_file",
                    "target_path": str(agents_file),
                    "expected_sha256": agents_new_sha,
                    "written_sha256": agents_new_sha,
                    "current_sha256_at_failure": sha256_safe(agents_file),
                    "mode": None,
                    "original_backup_path": "",
                    "rollback_temp_path": "",
                    "error": str(r_exc),
                })

    if cfg_written:
        if cfg_existed:
            if fault_inject == "rollback_config_missing" and cfg_bak and cfg_bak.exists():
                cfg_bak.unlink()
            elif fault_inject == "rollback_config_corrupt" and cfg_bak and cfg_bak.exists():
                cfg_bak.write_bytes(b"# CORRUPT_QA16_CONFIG\n")
            try:
                verify_and_atomic_restore(
                    config_file,
                    cfg_old_sha or "",
                    cfg_new_sha,
                    [cfg_bak],
                    mode=0o600,
                    fault_tag="rollback_config",
                    replace_fault_tag="rollback_config_replace_fail",
                )
            except OSError as r_exc:
                restore_failures.append({
                    "kind": "config_toml",
                    "action": "restore_file",
                    "target_path": str(config_file),
                    "expected_sha256": cfg_old_sha or "",
                    "written_sha256": cfg_new_sha,
                    "current_sha256_at_failure": sha256_safe(config_file),
                    "mode": 0o600,
                    "original_backup_path": str(cfg_bak) if cfg_bak else "",
                    "rollback_temp_path": "",
                    "error": str(r_exc),
                })
        else:
            try:
                safe_delete_created_file(config_file, cfg_new_sha)
            except OSError as r_exc:
                restore_failures.append({
                    "kind": "created_file_cleanup",
                    "action": "delete_created_file",
                    "target_path": str(config_file),
                    "expected_sha256": cfg_new_sha,
                    "written_sha256": cfg_new_sha,
                    "current_sha256_at_failure": sha256_safe(config_file),
                    "mode": None,
                    "original_backup_path": "",
                    "rollback_temp_path": "",
                    "error": str(r_exc),
                })

    if restore_failures:
        try:
            keep_marker.write_text("keep\n", encoding="utf-8")
        except OSError:
            pass
        rec_root, manifest_path, restore_sh = _persist_recovery_bundle(restore_failures, primary_err)
        print("❌ [CRITICAL] [rollback_incomplete] 升级失败且回滚阶段发生二次错误（已保留全部可用备份与恢复清单，严禁静默误报或覆盖目标）！", file=sys.stderr)
        print(f"   失败项数量：{len(restore_failures)}", file=sys.stderr)
        for fi in restore_failures:
            print(f"   - {fi['kind']}: {fi['target_path']} | 错误：{fi['error']} | 备份：{fi.get('original_backup_path') or '无'}", file=sys.stderr)
        print(f"   恢复清单：{manifest_path}", file=sys.stderr)
        print(f"   排障后请执行一键重试恢复：bash \"{restore_sh}\"", file=sys.stderr)
        return 12

    if conflict_root_created and conflict_root.exists():
        shutil.rmtree(conflict_root, ignore_errors=True)
    if agents_bak and agents_bak.exists():
        try:
            agents_bak.unlink()
        except OSError:
            pass
    if cfg_bak and cfg_bak.exists():
        try:
            cfg_bak.unlink()
        except OSError:
            pass
    for d in reversed(created_dirs):
        try:
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass
    return 11


def iter_managed_files(skill_src: Path) -> list[tuple[Path, Path]]:
    out: list[tuple[Path, Path]] = []
    for p in sorted(skill_src.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(skill_src)
        if p.name in SKIP_NAMES or p.suffix in SKIP_SUFFIXES:
            continue
        if any(part in SKIP_DIR_NAMES for part in rel.parts):
            continue
        out.append((rel, p))
    return out


try:
    rollback_root.mkdir(parents=True, exist_ok=True)
    ensure_dir_tracked(codex_dir)
    ensure_dir_tracked(skills_dir)

    if cfg_existed:
        cfg_old_sha = sha256_file(config_file)
        cfg_bak = codex_dir / f"config.toml.bak.{backup_tag}"
        shutil.copy2(config_file, cfg_bak)
    if agents_existed:
        agents_old_sha = sha256_file(agents_file)
        agents_bak = codex_dir / f"AGENTS.md.bak.{backup_tag}"
        shutil.copy2(agents_file, agents_bak)

    url_toml = json.dumps(url)
    tok_toml = json.dumps(f"Bearer {tok}")
    cfg_text = config_file.read_text(encoding="utf-8") if cfg_existed else ""
    pat = re.compile(r"(?ms)^\[mcp_servers\.aceler[-_]kb\]\s*\n(.*?)(?=^\[|\Z)")
    custom_lines: list[str] = []
    for m in pat.finditer(cfg_text):
        for line in m.group(1).splitlines():
            st = line.strip()
            if not st or st.startswith("#"):
                continue
            key = st.split("=", 1)[0].strip()
            if key not in ("url", "http_headers") and st not in custom_lines:
                custom_lines.append(line)
    cleaned = pat.sub("", cfg_text).rstrip()
    new_block = "\n".join([
        "[mcp_servers.aceler-kb]",
        f"url = {url_toml}",
        f'http_headers = {{ "Authorization" = {tok_toml} }}',
        *custom_lines,
    ]) + "\n"
    cfg_out = (cleaned + "\n\n" + new_block) if cleaned else new_block
    try:
        import tomllib
        tomllib.loads(cfg_out)
    except ImportError:
        pass
    except Exception as exc:
        raise ValueError(f"[toml_invalid] 合并后的 config.toml 语法校验失败：{exc}") from exc

    cfg_bytes = cfg_out.encode("utf-8")
    cfg_new_sha = hashlib.sha256(cfg_bytes).hexdigest()
    atomic_write_bytes(config_file, cfg_bytes, mode=0o600)
    cfg_written = True
    if (not cfg_existed) and fault_inject == "interleaved_edit_created_config":
        with config_file.open("ab") as ef:
            ef.write(b"\n# USER_INTERLEAVED_EDIT_CONFIG\n")
    print(f"✅ [3/4] 已写入 MCP 配置：{config_file}（已保留自定义参数与唯一备份 {backup_tag}）")

    kit_txt = kit_agents.read_text(encoding="utf-8").strip()
    wrapped = f"<!-- ACELER-KIT-START -->\n{kit_txt}\n<!-- ACELER-KIT-END -->\n"
    existing_agents = agents_file.read_text(encoding="utf-8") if agents_existed else ""
    agents_pat = re.compile(r"(?s)<!-- ACELER-KIT-START -->.*?<!-- ACELER-KIT-END -->\n?")
    if agents_pat.search(existing_agents):
        agents_out = agents_pat.sub(wrapped, existing_agents, count=1)
    else:
        agents_out = (existing_agents.rstrip() + "\n\n" + wrapped) if existing_agents.strip() else wrapped
    agents_bytes = agents_out.encode("utf-8")
    agents_new_sha = hashlib.sha256(agents_bytes).hexdigest()
    atomic_write_bytes(agents_file, agents_bytes)
    agents_written = True
    if (not agents_existed) and fault_inject == "interleaved_edit_created_agents":
        with agents_file.open("ab") as ef:
            ef.write(b"\n# USER_INTERLEAVED_EDIT_AGENTS\n")

    for skill in SKILLS:
        src_skill_dir = kit_dir / "skills" / skill
        dst_skill_dir = skills_dir / skill
        ensure_dir_tracked(dst_skill_dir)
        for rel, src_file in iter_managed_files(src_skill_dir):
            dst_file = dst_skill_dir / rel
            ensure_dir_tracked(dst_file.parent)
            if dst_file.is_dir():
                raise IsADirectoryError(f"受管文件路径被目录占用：{dst_file}")
            new_bytes = src_file.read_bytes()
            new_sha = hashlib.sha256(new_bytes).hexdigest()
            is_new_skill_file = False
            if dst_file.exists() or dst_file.is_symlink():
                if dst_file.is_symlink():
                    raise ValueError(f"受管文件路径为符号链接，已拒绝覆盖并回滚：{dst_file}")
                old_sha = sha256_file(dst_file)
                if old_sha == new_sha:
                    continue
                orig_mode = stat.S_IMODE(dst_file.stat().st_mode)
                rb_copy = rollback_root / "skills" / skill / rel
                rb_copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst_file, rb_copy)
                if not conflict_root_created:
                    conflict_root.mkdir(parents=True, exist_ok=True)
                    conflict_root_created = True
                conf_copy = conflict_root / skill / rel
                conf_copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst_file, conf_copy)
                conflict_saved.append(conf_copy)
                overwritten_files.append((dst_file, rb_copy, orig_mode, old_sha, new_sha, conf_copy))
            else:
                created_files.append((dst_file, new_sha))
                is_new_skill_file = True
            atomic_write_bytes(dst_file, new_bytes)
            if is_new_skill_file and (not interleaved_skill_edited) and fault_inject == "interleaved_edit_created_skill":
                with dst_file.open("ab") as ef:
                    ef.write(b"\n# USER_INTERLEAVED_EDIT_SKILL\n")
                interleaved_skill_edited = True

    print(f"✅ [4/4] 已安全叠加更新 {len(SKILLS)} 个业务 Skill（保留全部个人自建文件）：{' '.join(SKILLS)}")
    if conflict_saved:
        print(f"ℹ️ 检测到 {len(conflict_saved)} 份已修改的受管文件，原件已备份至：{conflict_root}")
    print("🎉 安装与自检全部通过！请重启 Codex，如首次调用遇工具审批提示请点击允许。")
    print("   首次打开请先对 Codex 说：「连一下 aceler-kb，帮我登记我的对外名片」")
except BaseException as exc:
    print(f"⚠️ 安装/升级过程中发生异常，正在回滚至更新前状态：{exc}", file=sys.stderr)
    rc = rollback(str(exc))
    sys.exit(rc)
PY
if [[ -f "${TMP_WORK}/.keep_tmp_work" ]]; then
  KEEP_TMP_WORK=1
fi
exit "${PY_RC}"
