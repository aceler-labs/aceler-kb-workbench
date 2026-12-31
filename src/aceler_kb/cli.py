"""CLI entrypoints for aceler-kb-publish and aceler-kb-admin."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

import httpx

from aceler_kb.auth import AuthStore
from aceler_kb.publisher import DlpBlockedError, build_release, fetch_remote_status, push_release

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_MANIFEST = _PROJECT_ROOT / "config" / "publish_manifest.yaml"
_DEFAULT_LOCAL_DATA = _PROJECT_ROOT / "local_data"


def _read_admin_token(arg_token: Optional[str] = None) -> str:
    """Resolve admin token via explicit arg, env var, or shared ~/.config/aceler/lib/secrets_store."""
    if arg_token:
        return arg_token.strip()
    env_tok = os.environ.get("ACELER_KB_ADMIN_TOKEN", "").strip()
    if env_tok:
        return env_tok
    lib_dir = Path.home() / ".config" / "aceler" / "lib"
    if sys.platform == "darwin" and (lib_dir / "secrets_store.py").exists():
        sys.path.insert(0, str(lib_dir))
        try:
            import secrets_store  # type: ignore[import-not-found]

            return secrets_store.get_secret("kb_publish", account="default")
        except Exception:
            pass
        finally:
            if str(lib_dir) in sys.path:
                sys.path.remove(str(lib_dir))
    if sys.stdin.isatty():
        return getpass.getpass("请输入管理员 Token（输入不回显）: ").strip()
    raise SystemExit("ERROR: 未找到管理员 Token。请设置 ACELER_KB_ADMIN_TOKEN 或通过 aceler-secret set kb_publish 录入钥匙串。")


def _cmd_publish(args: argparse.Namespace) -> int:
    try:
        report = build_release(
            manifest_path=Path(args.manifest),
            output_root=Path(args.local_dir),
            version=args.version,
            dry_run=args.dry_run,
            approved_only=args.approved_only,
            approved_pins_path=Path(args.approved_pins) if args.approved_pins else None,
        )
    except DlpBlockedError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    mode = "DRY-RUN" if report.dry_run else "LOCAL-BUILD"
    print(f"=== Aceler KB Publish [{mode}] ===")
    print(f"Version       : {report.version}")
    print(f"Release Dir   : {report.release_dir}")
    print(f"DLP Gate      : PASS (0 violations)")
    print(f"Total Docs    : {report.doc_count}  {json.dumps(report.counts_by_scope, ensure_ascii=False)}")
    print(f"Total Assets  : {report.asset_count}  {json.dumps(report.counts_by_zone, ensure_ascii=False)}")
    print(f"Content SHA256: {report.content_sha256[:16]}...")
    if report.needs_ocr_assets:
        print(f"OCR Warning   : 以下 PDF 文本层不足 40 字（建议确认是否为扫描件）: {', '.join(report.needs_ocr_assets)}")
    if report.untracked_assets:
        print(f"Untracked Note: 一区/二区发现尚未登记入 publish_manifest.yaml 的文件: {', '.join(report.untracked_assets)}")
    if report.pinned_fallback_docs:
        print(f"Pinned Fallback ({len(report.pinned_fallback_docs)}): 未审核正式页已安全回退至已确认定稿 -> {', '.join(report.pinned_fallback_docs)}")

    if args.push and not args.dry_run:
        remote_url = (args.remote_url or os.environ.get("ACELER_KB_REMOTE_URL", "")).strip()
        if not remote_url:
            print("ERROR: 推送模式必须指定 --remote-url 或环境变量 ACELER_KB_REMOTE_URL", file=sys.stderr)
            return 2
        if not args.force_push:
            remote_stat = fetch_remote_status(remote_url)
            if remote_stat and remote_stat.get("content_sha256") == report.content_sha256:
                print(f"Remote Push   : SKIPPED (远端已是最新内容 {remote_stat.get('version')}，0 变更)")
                return 0
        token = _read_admin_token()
        res = push_release(Path(report.release_dir), remote_url, token)
        print(f"Remote Push   : OK -> {remote_url} (active={res.get('version')})")
    return 0


def _remote_call(remote_url: str, method: str, path: str, token: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    url = f"{remote_url.rstrip('/')}{path}"
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(timeout=30.0) as client:
        if method == "GET":
            resp = client.get(url, headers=headers)
        else:
            resp = client.post(url, headers=headers, json=payload or {})
        resp.raise_for_status()
        return resp.json()


def _cmd_admin(args: argparse.Namespace) -> int:
    remote_url = (args.remote_url or os.environ.get("ACELER_KB_REMOTE_URL", "")).strip()
    local_dir = Path(args.local_dir).resolve()

    if args.subcommand == "serve":
        import uvicorn
        from aceler_kb.server import create_app

        app = create_app(data_dir=local_dir, public_base_url=args.public_url)
        uvicorn.run(app, host=args.host, port=args.port)
        return 0

    if args.subcommand == "init-admin":
        auth = AuthStore(local_dir)
        user, token = auth.create_user(
            user_id=args.user_id,
            display_name=args.name,
            role="admin",
            rpm_limit=120,
            daily_limit=5000,
            replace=args.replace,
        )
        print("=== 管理员 Token 已创建（明文仅显示本次，请妥善保管） ===")
        print(f"user_id: {user.user_id} | role: {user.role}")
        print(f"token  : {token}")
        return 0

    if remote_url:
        token = _read_admin_token()
        if args.subcommand == "create-token":
            data = _remote_call(
                remote_url,
                "POST",
                "/admin/tokens",
                token,
                {
                    "user_id": args.user_id,
                    "display_name": args.name,
                    "role": args.role,
                    "rpm_limit": args.rpm_limit,
                    "daily_limit": args.daily_limit,
                    "replace": args.replace,
                },
            )
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.subcommand == "list-tokens":
            data = _remote_call(remote_url, "GET", "/admin/tokens", token)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.subcommand == "revoke-token":
            data = _remote_call(remote_url, "POST", f"/admin/tokens/{args.user_id}/revoke", token)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.subcommand == "create-login-link":
            data = _remote_call(
                remote_url,
                "POST",
                "/admin/magic-links",
                token,
                {"user_id": args.user_id, "ttl_seconds": args.ttl},
            )
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.subcommand == "audit":
            qs = f"?limit={args.limit}&hours={args.hours}" + (f"&user_id={args.user_id}" if args.user_id else "")
            data = _remote_call(remote_url, "GET", f"/admin/audit{qs}", token)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.subcommand == "rollback":
            data = _remote_call(remote_url, "POST", "/admin/rollback", token, {"version": args.version})
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.subcommand == "status":
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(f"{remote_url.rstrip('/')}/healthz")
                print(json.dumps(resp.json(), ensure_ascii=False, indent=2))
            return 0

    # Local direct SQLite administration mode
    auth = AuthStore(local_dir)
    if args.subcommand == "create-token":
        user, token = auth.create_user(
            user_id=args.user_id,
            display_name=args.name,
            role=args.role,
            rpm_limit=args.rpm_limit,
            daily_limit=args.daily_limit,
            replace=args.replace,
        )
        print(json.dumps({"ok": True, "user_id": user.user_id, "role": user.role, "token": token}, ensure_ascii=False, indent=2))
        return 0
    if args.subcommand == "list-tokens":
        print(json.dumps({"ok": True, "users": auth.list_users()}, ensure_ascii=False, indent=2))
        return 0
    if args.subcommand == "revoke-token":
        changed = auth.revoke_user(args.user_id)
        print(json.dumps({"ok": changed, "user_id": args.user_id, "revoked": changed}, ensure_ascii=False, indent=2))
        return 0 if changed else 1
    if args.subcommand == "create-login-link":
        code, exp_iso = auth.create_magic_link(args.user_id, ttl_seconds=max(60, min(args.ttl, 86400)))
        pub = os.environ.get("ACELER_KB_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")
        print(
            json.dumps(
                {"ok": True, "user_id": args.user_id, "url": f"{pub}/app/login?m={code}", "expires_at": exp_iso},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.subcommand == "audit":
        print(
            json.dumps(
                {
                    "ok": True,
                    "summary": auth.get_usage_summary(hours=args.hours),
                    "logs": auth.get_audit_logs(limit=args.limit, user_id=args.user_id),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.subcommand == "rollback":
        target_dir = local_dir / "releases" / args.version
        if not (target_dir / "kb.sqlite").exists():
            print(f"ERROR: 目标版本不存在：{args.version}", file=sys.stderr)
            return 1
        tmp_ptr = local_dir / "current_release.txt.tmp"
        tmp_ptr.write_text(args.version, encoding="utf-8")
        os.replace(tmp_ptr, local_dir / "current_release.txt")
        print(json.dumps({"ok": True, "active": args.version}, ensure_ascii=False))
        return 0
    if args.subcommand == "status":
        from aceler_kb.search import KBRepository
        repo = KBRepository(local_dir)
        print(json.dumps({"ok": True, **repo.get_status()}, ensure_ascii=False, indent=2))
        return 0
    return 1


def _build_publish_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aceler-kb-publish", description="Aceler 知识库白名单编译、DLP 闸门校验与远程发布工具")
    p.add_argument("--manifest", default=str(_DEFAULT_MANIFEST), help="publish_manifest.yaml 路径")
    p.add_argument("--local-dir", default=str(_DEFAULT_LOCAL_DATA), help="本地发布目录（存放 releases/ 与 current_release.txt）")
    p.add_argument("--version", default=None, help="自定义版本号（默认按 UTC 时间戳生成）")
    p.add_argument("--dry-run", action="store_true", help="仅执行抽取、脱敏和 DLP 检查，不写入发布目录")
    p.add_argument("--local-only", action="store_true", help="仅在本地构建发布包，不推送远端")
    p.add_argument("--push", action="store_true", help="构建完成后推送至远程 MCP 服务 /admin/publish")
    p.add_argument("--force-push", action="store_true", help="忽略远端 content_sha256 校验强制推送")
    p.add_argument("--approved-only", action="store_true", help="仅发布已确认 Git 指针版本（未审飞书正式页自动回退至上一版已审定稿）")
    p.add_argument("--approved-pins", default=None, help="自定义 kb_approved_pins.json 路径")
    p.add_argument("--remote-url", default=None, help="远程服务根 URL（或设 ACELER_KB_REMOTE_URL）")
    return p


def _build_admin_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aceler-kb-admin", description="Aceler 知识库 Token、权限、审计、回滚与本地服务管理工具")
    p.add_argument("--local-dir", default=str(_DEFAULT_LOCAL_DATA), help="本地 data 目录（未传 --remote-url 时直连 SQLite）")
    p.add_argument("--remote-url", default=None, help="远程 MCP 服务根 URL（调用 /admin/* 接口）")
    sub = p.add_subparsers(dest="subcommand", required=True)

    sp_init = sub.add_parser("init-admin", help="初始化管理员 Token（仅本地/容器首次启动使用）")
    sp_init.add_argument("--user-id", default="owner")
    sp_init.add_argument("--name", default="Owner Admin")
    sp_init.add_argument("--replace", action="store_true")

    sp_create = sub.add_parser("create-token", help="为业务员签发独立 Bearer Token（明文仅展示一次）")
    sp_create.add_argument("user_id", help="英文小写 ID，如 alice / bob")
    sp_create.add_argument("--name", required=True, help="同事显示名")
    sp_create.add_argument("--role", choices=("sales", "exec", "admin"), default="sales")
    sp_create.add_argument("--rpm-limit", type=int, default=60)
    sp_create.add_argument("--daily-limit", type=int, default=300)
    sp_create.add_argument("--replace", action="store_true")

    sub.add_parser("list-tokens", help="列出所有账号与启停状态（不显示哈希或明文）")

    sp_revoke = sub.add_parser("revoke-token", help="1 秒停权指定账号（同步失效下载短链）")
    sp_revoke.add_argument("user_id")

    sp_ml = sub.add_parser("create-login-link", help="为指定同事生成一次性免密登录链接（防飞书预取）")
    sp_ml.add_argument("user_id")
    sp_ml.add_argument("--ttl", type=int, default=3600)

    sp_audit = sub.add_parser("audit", help="查看近 24 小时用量统计与审计日志")
    sp_audit.add_argument("--limit", type=int, default=50)
    sp_audit.add_argument("--hours", type=int, default=24)
    sp_audit.add_argument("--user-id", default=None)

    sp_rb = sub.add_parser("rollback", help="秒级回滚至历史版本")
    sp_rb.add_argument("version")

    sub.add_parser("status", help="查看当前活跃版本与文档统计")

    sp_serve = sub.add_parser("serve", help="启动本地 Remote MCP HTTP 服务")
    sp_serve.add_argument("--host", default="127.0.0.1")
    sp_serve.add_argument("--port", type=int, default=8000)
    sp_serve.add_argument("--public-url", default="http://127.0.0.1:8000")
    return p


def publish_main(argv: Optional[list[str]] = None) -> None:
    args = _build_publish_parser().parse_args(argv)
    raise SystemExit(_cmd_publish(args))


def admin_main(argv: Optional[list[str]] = None) -> None:
    args = _build_admin_parser().parse_args(argv)
    raise SystemExit(_cmd_admin(args))


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in ("publish", "admin"):
        print("Usage: python -m aceler_kb.cli <publish|admin> [args...]", file=sys.stderr)
        raise SystemExit(2)
    cmd = sys.argv[1]
    rest = sys.argv[2:]
    if cmd == "publish":
        publish_main(rest)
    else:
        admin_main(rest)


if __name__ == "__main__":
    main()
