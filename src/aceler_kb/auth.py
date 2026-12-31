"""Token auth (SHA-256 hashed), revocation, rate limiting, audit logs, and HMAC signed URLs."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
from collections import deque
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

from aceler_kb.models import UserRecord

VALID_ROLES = ("sales", "exec", "admin")
_USER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")


def _normalize_role(role: str) -> str:
    r = str(role or "sales").strip().lower()
    if r == "intern":
        return "sales"
    return r if r in VALID_ROLES else "sales"


SHANGHAI_TZ = dt.timezone(dt.timedelta(hours=8))


def shanghai_today() -> dt.date:
    """Single canonical Asia/Shanghai date source for approval expiry checks & testing."""
    return dt.datetime.now(SHANGHAI_TZ).date()


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_token(user_id: str) -> str:
    return f"aceler_kb_{user_id}_{secrets.token_hex(16)}"


def load_or_create_signing_key(data_dir: Path) -> bytes:
    env_secret = os.environ.get("ACELER_KB_SIGNING_SECRET", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    data_dir.mkdir(parents=True, exist_ok=True)
    key_path = data_dir / ".signing_key"
    if key_path.exists():
        return key_path.read_text(encoding="utf-8").strip().encode("utf-8")
    new_key = secrets.token_hex(32)
    fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, new_key.encode("utf-8"))
    finally:
        os.close(fd)
    return new_key.encode("utf-8")


class AuthStore:
    """SQLite-backed auth, revocation, rate limiter, and audit trail."""

    def __init__(self, data_dir: Path, db_path: Optional[Path] = None) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(db_path) if db_path else self.data_dir / "auth.sqlite"
        self._lock = threading.Lock()
        self._rpm_windows: dict[str, deque[float]] = {}
        self._ip_windows: dict[str, deque[float]] = {}
        self._signing_key = load_or_create_signing_key(self.data_dir)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        exists = self.db_path.exists()
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    revoked_at TEXT,
                    rpm_limit INTEGER NOT NULL DEFAULT 60,
                    daily_limit INTEGER NOT NULL DEFAULT 300,
                    is_test INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    user_id TEXT,
                    action TEXT NOT NULL,
                    target TEXT,
                    status_code INTEGER NOT NULL,
                    detail TEXT
                );
                CREATE TABLE IF NOT EXISTS user_profiles (
                    user_id TEXT PRIMARY KEY,
                    display_name_en TEXT NOT NULL,
                    title_en TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL,
                    phone TEXT NOT NULL DEFAULT '',
                    whatsapp TEXT NOT NULL DEFAULT '',
                    cc_email TEXT NOT NULL DEFAULT 'quotes@aceler-demo.example.com',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS web_sessions (
                    session_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    revoked_at TEXT,
                    ua_hash TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS magic_links (
                    code_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used_at TEXT
                );
                CREATE TABLE IF NOT EXISTS approval_records (
                    approval_id TEXT PRIMARY KEY,
                    approver_user_id TEXT NOT NULL,
                    approver_name TEXT NOT NULL,
                    approver_role TEXT NOT NULL,
                    customer_name TEXT NOT NULL,
                    doc_type TEXT NOT NULL,
                    doc_version TEXT NOT NULL,
                    content_fingerprint TEXT NOT NULL,
                    spec_summary_json TEXT NOT NULL,
                    canonical_spec_json TEXT NOT NULL DEFAULT '{}',
                    issued_for_user_id TEXT NOT NULL DEFAULT '',
                    authorized_issuer_name TEXT NOT NULL DEFAULT '',
                    authorized_issuer_email TEXT NOT NULL DEFAULT '',
                    authorized_issuer_note TEXT NOT NULL DEFAULT '',
                    requested_by_user_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    approved_at_utc TEXT NOT NULL,
                    approved_date TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    revoked_at_utc TEXT,
                    revoke_reason TEXT
                );
                CREATE TABLE IF NOT EXISTS issued_documents (
                    issue_id TEXT PRIMARY KEY,
                    approval_id TEXT NOT NULL,
                    doc_token TEXT NOT NULL,
                    content_fingerprint TEXT NOT NULL,
                    canonical_spec_json TEXT NOT NULL DEFAULT '{}',
                    issued_at_utc TEXT NOT NULL,
                    original_issue_date TEXT NOT NULL,
                    pdf_sha256 TEXT NOT NULL,
                    release_mode TEXT NOT NULL,
                    issued_by_user_id TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_logs(ts);
                CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_logs(user_id);
                CREATE INDEX IF NOT EXISTS idx_web_sessions_user ON web_sessions(user_id);
                CREATE INDEX IF NOT EXISTS idx_magic_links_user ON magic_links(user_id);
                CREATE INDEX IF NOT EXISTS idx_issued_app_fp ON issued_documents(approval_id, content_fingerprint);
                """
            )
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(users)").fetchall()}
            if "is_test" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN is_test INTEGER NOT NULL DEFAULT 0")
            # Idempotent QA-09 migrations for existing approval_records / issued_documents DBs.
            ar_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(approval_records)").fetchall()}
            for col_name, col_def in (
                ("canonical_spec_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("issued_for_user_id", "TEXT NOT NULL DEFAULT ''"),
                ("authorized_issuer_name", "TEXT NOT NULL DEFAULT ''"),
                ("authorized_issuer_email", "TEXT NOT NULL DEFAULT ''"),
                ("authorized_issuer_note", "TEXT NOT NULL DEFAULT ''"),
                ("requested_by_user_id", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in ar_cols:
                    conn.execute(f"ALTER TABLE approval_records ADD COLUMN {col_name} {col_def}")
            id_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(issued_documents)").fetchall()}
            if "canonical_spec_json" not in id_cols:
                conn.execute("ALTER TABLE issued_documents ADD COLUMN canonical_spec_json TEXT NOT NULL DEFAULT '{}'")
            # Normalize legacy intern rows cleanly on schema init (preserves tokens & sessions).
            conn.execute("UPDATE users SET role = 'sales' WHERE role = 'intern'")
        if not exists:
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass

    def create_user(
        self,
        user_id: str,
        display_name: str,
        role: str = "sales",
        rpm_limit: int = 60,
        daily_limit: int = 300,
        raw_token: Optional[str] = None,
        replace: bool = False,
        is_test: bool = False,
    ) -> tuple[UserRecord, str]:
        uid = user_id.strip().lower()
        if not _USER_ID_RE.match(uid):
            raise ValueError("user_id 须为 2–32 位小写字母、数字、下划线或连字符")
        role_norm = role.strip().lower()
        if role_norm == "intern":
            role_norm = "sales"
        if role_norm not in VALID_ROLES:
            raise ValueError(f"role 必须为 {VALID_ROLES} 之一")
        if rpm_limit <= 0 or daily_limit <= 0:
            raise ValueError("限流阈值必须大于 0")

        token = raw_token.strip() if raw_token else generate_token(uid)
        t_hash = hash_token(token)
        now = _utc_now_iso()
        is_test_int = 1 if is_test else 0

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT user_id FROM users WHERE user_id = ?", (uid,)
            ).fetchone()
            if existing and not replace:
                raise ValueError(f"用户 '{uid}' 已存在（如需重置 Token 请显式传 replace=True）")
            if existing and replace:
                conn.execute(
                    """
                    UPDATE users
                    SET display_name=?, role=?, token_hash=?, created_at=?, revoked_at=NULL,
                        rpm_limit=?, daily_limit=?, is_test=?
                    WHERE user_id=?
                    """,
                    (display_name.strip(), role_norm, t_hash, now, rpm_limit, daily_limit, is_test_int, uid),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO users(user_id, display_name, role, token_hash, created_at, revoked_at, rpm_limit, daily_limit, is_test)
                    VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)
                    """,
                    (uid, display_name.strip(), role_norm, t_hash, now, rpm_limit, daily_limit, is_test_int),
                )
        user = UserRecord(
            user_id=uid,
            display_name=display_name.strip(),
            role=role_norm,
            created_at=now,
            revoked_at=None,
            rpm_limit=rpm_limit,
            daily_limit=daily_limit,
            is_test=bool(is_test),
        )
        return user, token

    def update_user(
        self,
        user_id: str,
        *,
        display_name: Optional[str] = None,
        role: Optional[str] = None,
        is_test: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Update role, display_name, or is_test flag WITHOUT rotating tokens or sessions."""
        uid = user_id.strip().lower()
        updates: list[str] = []
        params: list[Any] = []
        if display_name is not None:
            dn = display_name.strip()
            if not dn:
                raise ValueError("display_name 不能为空")
            updates.append("display_name = ?")
            params.append(dn)
        if role is not None:
            r_norm = role.strip().lower()
            if r_norm == "intern":
                r_norm = "sales"
            if r_norm not in VALID_ROLES:
                raise ValueError(f"role 必须为 {VALID_ROLES} 之一")
            updates.append("role = ?")
            params.append(r_norm)
        if is_test is not None:
            updates.append("is_test = ?")
            params.append(1 if is_test else 0)
        if not updates:
            raise ValueError("至少需要提供 display_name / role / is_test 之一")
        params.append(uid)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE users SET {', '.join(updates)} WHERE user_id = ?",
                tuple(params),
            )
            if cur.rowcount == 0:
                raise ValueError(f"用户 '{uid}' 不存在")
            row = conn.execute(
                "SELECT user_id, display_name, role, created_at, revoked_at, rpm_limit, daily_limit, COALESCE(is_test, 0) AS is_test "
                "FROM users WHERE user_id = ?",
                (uid,),
            ).fetchone()
        return {
            "user_id": row["user_id"],
            "display_name": row["display_name"],
            "role": _normalize_role(row["role"]),
            "active": row["revoked_at"] is None,
            "is_test": bool(row["is_test"]),
            "rpm_limit": int(row["rpm_limit"]),
            "daily_limit": int(row["daily_limit"]),
        }

    def verify_token(self, raw_token: str) -> Optional[UserRecord]:
        if not raw_token:
            return None
        t_hash = hash_token(raw_token.strip())
        with self._connect() as conn:
            row = conn.execute(
                "SELECT user_id, display_name, role, created_at, revoked_at, rpm_limit, daily_limit, COALESCE(is_test, 0) AS is_test "
                "FROM users WHERE token_hash = ?",
                (t_hash,),
            ).fetchone()
        if not row or row["revoked_at"] is not None:
            return None
        return UserRecord(
            user_id=row["user_id"],
            display_name=row["display_name"],
            role=_normalize_role(row["role"]),
            created_at=row["created_at"],
            revoked_at=row["revoked_at"],
            rpm_limit=int(row["rpm_limit"]),
            daily_limit=int(row["daily_limit"]),
            is_test=bool(row["is_test"]),
        )

    def is_user_active(self, user_id: str) -> Optional[UserRecord]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT user_id, display_name, role, created_at, revoked_at, rpm_limit, daily_limit, COALESCE(is_test, 0) AS is_test "
                "FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row or row["revoked_at"] is not None:
            return None
        return UserRecord(
            user_id=row["user_id"],
            display_name=row["display_name"],
            role=_normalize_role(row["role"]),
            created_at=row["created_at"],
            revoked_at=row["revoked_at"],
            rpm_limit=int(row["rpm_limit"]),
            daily_limit=int(row["daily_limit"]),
            is_test=bool(row["is_test"]),
        )

    def revoke_user(self, user_id: str) -> bool:
        uid = user_id.strip().lower()
        now = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE users SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                (now, uid),
            )
            changed = cur.rowcount > 0
            # Instantly kill all Web sessions and unredeemed one-time magic links.
            conn.execute(
                "UPDATE web_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                (now, uid),
            )
            conn.execute(
                "UPDATE magic_links SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
                (now, uid),
            )
        if changed:
            self.log_audit(uid, "token_revoke", uid, 200, "Token, web sessions and magic links revoked")
        return changed

    def list_users(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT u.user_id, u.display_name, u.role, u.created_at, u.revoked_at,
                       u.rpm_limit, u.daily_limit, COALESCE(u.is_test, 0) AS is_test,
                       p.display_name_en AS profile_name_en,
                       p.email AS profile_email,
                       p.updated_at AS profile_updated_at
                FROM users u
                LEFT JOIN user_profiles p ON u.user_id = p.user_id
                ORDER BY u.created_at DESC
                """
            ).fetchall()
        return [
            {
                "user_id": r["user_id"],
                "display_name": r["display_name"],
                "role": _normalize_role(r["role"]),
                "created_at": r["created_at"],
                "revoked_at": r["revoked_at"],
                "active": r["revoked_at"] is None,
                "is_test": bool(r["is_test"]),
                "rpm_limit": int(r["rpm_limit"]),
                "daily_limit": int(r["daily_limit"]),
                "profile_completed": r["profile_email"] is not None,
                "profile_name_en": r["profile_name_en"],
                "profile_email": r["profile_email"],
                "profile_updated_at": r["profile_updated_at"],
            }
            for r in rows
        ]

    def get_profile(self, user_id: str) -> Optional[dict[str, Any]]:
        uid = (user_id or "").strip().lower()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT user_id, display_name_en, title_en, email, phone, whatsapp, cc_email, updated_at
                FROM user_profiles WHERE user_id = ?
                """,
                (uid,),
            ).fetchone()
        return dict(row) if row else None

    def upsert_profile(
        self,
        user_id: str,
        display_name_en: str,
        email: str,
        title_en: str = "",
        phone: str = "",
        whatsapp: str = "",
        cc_email: str = "quotes@aceler-demo.example.com",
        role: str = "sales",
    ) -> dict[str, Any]:
        def _clean(val: str, max_len: int) -> str:
            s = re.sub(r"[\x00-\x1f\x7f]+", " ", (val or "")).strip()
            return s[:max_len]

        uid = user_id.strip().lower()
        name_clean = _clean(display_name_en, 80)
        email_clean = _clean(email, 120).lower()
        title_clean = _clean(title_en, 80)
        phone_clean = _clean(phone, 40)
        wa_clean = _clean(whatsapp, 40)
        cc_clean = _clean(cc_email, 120).lower() or "quotes@aceler-demo.example.com"

        if not name_clean:
            raise ValueError("英文显示名（display_name_en）不能为空")
        if "@" not in email_clean or "." not in email_clean.split("@")[-1] or " " in email_clean:
            raise ValueError("请填写有效的本人工作邮箱（email）")
        email_domain = email_clean.rsplit("@", 1)[-1]
        personal_domains = {
            "qq.com", "163.com", "126.com", "gmail.com", "hotmail.com",
            "outlook.com", "yahoo.com", "foxmail.com", "icloud.com",
        }
        admin_emails = {"lead_admin@aceler-demo.example.com", "lead@aceler-demo.example.org", "quotes@aceler-demo.example.com"}
        okg_typos = {
            "sales_rep_a@aceler-demo.example.com": "sales_rep_a@aceler-demo.example.org",
            "notitle_rep@aceler-demo.example.com": "notitle_rep@aceler-demo.example.org",
            "lead_admin@aceler-demo.example.org": "lead_admin@aceler-demo.example.com",
        }
        if email_domain in personal_domains:
            raise ValueError(f"严禁使用私人邮箱域名 @{email_domain}，请填入本人公司工作邮箱")
        if email_clean in okg_typos:
            raise ValueError(f"邮箱域名拼写疑似有误（注意单复数）：请核对是否为 {okg_typos[email_clean]}")
        if role != "admin" and email_clean in admin_emails:
            raise ValueError(f"请勿填写管理员或公共邮箱 {email_clean}，请填入你本人的工作邮箱")
        name_low = name_clean.lower()
        if role != "admin" and ("dean" in name_low or "supervisor" in name_low):
            raise ValueError("请勿使用管理员/他人署名（Lead / Supervisor），请填入你本人的英文名")
        is_notitle_rep_identity = (
            uid == "notitle_rep"
            or uid.startswith("notitle_rep")
            or name_low.startswith("notitle_rep")
            or email_clean.startswith("notitle_rep@")
        )
        if is_notitle_rep_identity and title_clean != "":
            raise ValueError("根据公司人设红线，NoTitleRep 严禁填写任何职位头衔，请将 title_en 留空！")
        if "@" not in cc_clean or "." not in cc_clean.split("@")[-1]:
            raise ValueError("抄送邮箱（cc_email）格式无效")

        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_profiles(user_id, display_name_en, title_en, email, phone, whatsapp, cc_email, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    display_name_en=excluded.display_name_en,
                    title_en=excluded.title_en,
                    email=excluded.email,
                    phone=excluded.phone,
                    whatsapp=excluded.whatsapp,
                    cc_email=excluded.cc_email,
                    updated_at=excluded.updated_at
                """,
                (uid, name_clean, title_clean, email_clean, phone_clean, wa_clean, cc_clean, now),
            )
        self.log_audit(uid, "mcp:kb_set_my_profile", uid, 200, f"email={email_clean}")
        return {
            "user_id": uid,
            "display_name_en": name_clean,
            "title_en": title_clean,
            "email": email_clean,
            "phone": phone_clean,
            "whatsapp": wa_clean,
            "cc_email": cc_clean,
            "updated_at": now,
        }

    def prune_old_audit_logs(self, keep_days: int = 180) -> int:
        cutoff = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max(7, keep_days))
        ).replace(microsecond=0).isoformat()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM audit_logs WHERE ts < ?", (cutoff,))
            return int(cur.rowcount or 0)

    def check_ip_rate_limit(
        self,
        ip: str,
        limit: int = 10,
        window_seconds: float = 60.0,
    ) -> bool:
        """In-memory per-IP token bucket for unauthenticated login/redeem routes (never floods audit_logs)."""
        key = (ip or "unknown").strip()[:64]
        now_ts = dt.datetime.now(dt.timezone.utc).timestamp()
        with self._lock:
            dq = self._ip_windows.setdefault(key, deque())
            cutoff = now_ts - window_seconds
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return False
            dq.append(now_ts)
            # Opportunistic bound on tracked IPs to prevent unbounded memory growth.
            if len(self._ip_windows) > 4096:
                stale_keys = [k for k, v in self._ip_windows.items() if not v or v[-1] < cutoff]
                for sk in stale_keys:
                    self._ip_windows.pop(sk, None)
            return True

    def create_magic_link(self, user_id: str, ttl_seconds: int = 900) -> tuple[str, str]:
        """Issue a one-time magic-link code (stored hashed; only POST redeem consumes it)."""
        uid = (user_id or "").strip().lower()
        if not self.is_user_active(uid):
            raise ValueError(f"账号 '{uid}' 不存在或已停权")
        raw_code = f"ml_{secrets.token_urlsafe(24)}"
        c_hash = hash_token(raw_code)
        now_dt = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        exp_iso = (now_dt + dt.timedelta(seconds=max(60, ttl_seconds))).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO magic_links(code_hash, user_id, created_at, expires_at, used_at) "
                "VALUES (?, ?, ?, ?, NULL)",
                (c_hash, uid, now_dt.isoformat(), exp_iso),
            )
        self.log_audit(uid, "admin:create_magic_link", uid, 200, f"exp={exp_iso}")
        return raw_code, exp_iso

    def peek_magic_link(self, raw_code: str) -> Optional[dict[str, Any]]:
        """Read-only check for GET landing page (never consumes code — safe against Feishu prefetch)."""
        if not raw_code:
            return None
        c_hash = hash_token(raw_code.strip())
        now_iso = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT m.user_id, m.expires_at, m.used_at, u.display_name, u.revoked_at "
                "FROM magic_links m JOIN users u ON m.user_id = u.user_id "
                "WHERE m.code_hash = ?",
                (c_hash,),
            ).fetchone()
        if not row or row["used_at"] is not None or row["revoked_at"] is not None:
            return None
        if str(row["expires_at"]) < now_iso:
            return None
        return {"user_id": row["user_id"], "display_name": row["display_name"], "expires_at": row["expires_at"]}

    def create_web_session(
        self,
        user_id: str,
        ua: str = "",
        ttl_days: int = 7,
    ) -> tuple[str, str]:
        raw_sid = f"ws_{secrets.token_urlsafe(32)}"
        s_hash = hash_token(raw_sid)
        ua_hash = hashlib.sha256((ua or "").encode("utf-8")).hexdigest()[:16] if ua else ""
        now_dt = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        exp_iso = (now_dt + dt.timedelta(days=max(1, ttl_days))).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO web_sessions(session_hash, user_id, created_at, expires_at, revoked_at, ua_hash) "
                "VALUES (?, ?, ?, ?, NULL, ?)",
                (s_hash, user_id.strip().lower(), now_dt.isoformat(), exp_iso, ua_hash),
            )
        return raw_sid, exp_iso

    def redeem_magic_link(
        self,
        raw_code: str,
        ua: str = "",
        session_ttl_days: int = 7,
    ) -> Optional[tuple[UserRecord, str, str]]:
        """Atomically consume a one-time magic code (POST only) and mint a revocable web session."""
        if not raw_code:
            return None
        c_hash = hash_token(raw_code.strip())
        now_iso = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT m.user_id, m.expires_at, m.used_at, u.display_name, u.role, u.created_at, "
                "       u.revoked_at, u.rpm_limit, u.daily_limit "
                "FROM magic_links m JOIN users u ON m.user_id = u.user_id "
                "WHERE m.code_hash = ?",
                (c_hash,),
            ).fetchone()
            if not row or row["used_at"] is not None or row["revoked_at"] is not None:
                return None
            if str(row["expires_at"]) < now_iso:
                return None
            cur = conn.execute(
                "UPDATE magic_links SET used_at = ? WHERE code_hash = ? AND used_at IS NULL",
                (now_iso, c_hash),
            )
            if cur.rowcount != 1:
                return None
            user = UserRecord(
                user_id=row["user_id"],
                display_name=row["display_name"],
                role=row["role"],
                created_at=row["created_at"],
                revoked_at=row["revoked_at"],
                rpm_limit=int(row["rpm_limit"]),
                daily_limit=int(row["daily_limit"]),
            )
            raw_sid = f"ws_{secrets.token_urlsafe(32)}"
            s_hash = hash_token(raw_sid)
            ua_hash = hashlib.sha256((ua or "").encode("utf-8")).hexdigest()[:16] if ua else ""
            exp_iso = (
                dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
                + dt.timedelta(days=max(1, session_ttl_days))
            ).isoformat()
            conn.execute(
                "INSERT INTO web_sessions(session_hash, user_id, created_at, expires_at, revoked_at, ua_hash) "
                "VALUES (?, ?, ?, ?, NULL, ?)",
                (s_hash, user.user_id, now_iso, exp_iso, ua_hash),
            )
        self.log_audit(user.user_id, "web:magic_redeem", user.user_id, 200)
        return user, raw_sid, exp_iso

    def verify_web_session(self, raw_session: str) -> Optional[UserRecord]:
        """Verify session cookie against both web_sessions.revoked_at and users.revoked_at."""
        if not raw_session:
            return None
        s_hash = hash_token(raw_session.strip())
        now_iso = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT s.expires_at, s.revoked_at AS sess_revoked, "
                "       u.user_id, u.display_name, u.role, u.created_at, u.revoked_at, u.rpm_limit, u.daily_limit, COALESCE(u.is_test, 0) AS is_test "
                "FROM web_sessions s JOIN users u ON s.user_id = u.user_id "
                "WHERE s.session_hash = ?",
                (s_hash,),
            ).fetchone()
        if not row or row["sess_revoked"] is not None or row["revoked_at"] is not None:
            return None
        if str(row["expires_at"]) < now_iso:
            return None
        return UserRecord(
            user_id=row["user_id"],
            display_name=row["display_name"],
            role=_normalize_role(row["role"]),
            created_at=row["created_at"],
            revoked_at=row["revoked_at"],
            rpm_limit=int(row["rpm_limit"]),
            daily_limit=int(row["daily_limit"]),
            is_test=bool(row["is_test"]),
        )

    def revoke_web_session(self, raw_session: str) -> bool:
        if not raw_session:
            return False
        s_hash = hash_token(raw_session.strip())
        now_iso = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE web_sessions SET revoked_at = ? WHERE session_hash = ? AND revoked_at IS NULL",
                (now_iso, s_hash),
            )
            return cur.rowcount > 0

    def _env_int(self, name: str, default: int) -> int:
        import os
        raw = os.environ.get(name, "").strip()
        if raw.isdigit() and int(raw) > 0:
            return int(raw)
        return default

    def _quota_reset_info(self) -> dict[str, Any]:
        now_utc = dt.datetime.now(dt.timezone.utc)
        next_utc = (now_utc + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        retry_after = max(1, int((next_utc - now_utc).total_seconds()))
        shanghai_tz = dt.timezone(dt.timedelta(hours=8))
        return {
            "reset_at_utc": next_utc.isoformat(),
            "reset_at_shanghai": next_utc.astimezone(shanghai_tz).strftime("%Y-%m-%d %H:%M Asia/Shanghai"),
            "retry_after_seconds": retry_after,
        }

    def get_quota_status(self, user: UserRecord) -> dict[str, Any]:
        """Return current daily usage, remaining counts, and reset window for Web/MCP diagnostics."""
        now_utc = dt.datetime.now(dt.timezone.utc)
        day_prefix = now_utc.strftime("%Y-%m-%d")
        reset = self._quota_reset_info()
        doc_lim = self._env_int("ACELER_MAX_DOCS_PER_DAY", 60)
        dl_lim = self._env_int("ACELER_MAX_DOWNLOADS_PER_DAY", 15)
        link_lim = self._env_int("ACELER_MAX_LINKS_PER_DAY", 25)
        prev_lim = self._env_int("ACELER_MAX_PREVIEWS_PER_DAY", 30)
        if user.role in ("admin", "exec"):
            return {
                "unlimited": True,
                "role": user.role,
                "rpm_limit": user.rpm_limit,
                "daily_limit": user.daily_limit,
                "docs": {"used": 0, "limit": None, "remaining": None},
                "downloads": {"used": 0, "limit": None, "remaining": None},
                "links": {"used": 0, "limit": None, "remaining": None},
                "previews": {"used": 0, "limit": None, "remaining": None},
                **reset,
            }
        with self._connect() as conn:
            docs_used = int(conn.execute(
                "SELECT COUNT(*) FROM audit_logs WHERE user_id = ? AND ts LIKE ? AND action IN ('mcp:kb_get_doc', 'web:doc_read') AND status_code = 200",
                (user.user_id, f"{day_prefix}%"),
            ).fetchone()[0])
            dl_used = int(conn.execute(
                "SELECT COUNT(*) FROM audit_logs WHERE user_id = ? AND ts LIKE ? AND action IN ('asset_download', 'web:asset_download') AND status_code = 200",
                (user.user_id, f"{day_prefix}%"),
            ).fetchone()[0])
            link_used = int(conn.execute(
                "SELECT COUNT(*) FROM audit_logs WHERE user_id = ? AND ts LIKE ? AND action IN ('mcp:kb_get_asset_url', 'web:asset_link') AND status_code = 200",
                (user.user_id, f"{day_prefix}%"),
            ).fetchone()[0])
            prev_used = int(conn.execute(
                "SELECT COUNT(*) FROM audit_logs WHERE user_id = ? AND ts LIKE ? AND action = 'web:asset_preview' AND status_code = 200",
                (user.user_id, f"{day_prefix}%"),
            ).fetchone()[0])
        return {
            "unlimited": False,
            "role": user.role,
            "rpm_limit": user.rpm_limit,
            "daily_limit": user.daily_limit,
            "docs": {"used": docs_used, "limit": doc_lim, "remaining": max(0, doc_lim - docs_used)},
            "downloads": {"used": dl_used, "limit": dl_lim, "remaining": max(0, dl_lim - dl_used)},
            "links": {"used": link_used, "limit": link_lim, "remaining": max(0, link_lim - link_used)},
            "previews": {"used": prev_used, "limit": prev_lim, "remaining": max(0, prev_lim - prev_used)},
            **reset,
        }

    def check_rate_limit(self, user: UserRecord) -> tuple[bool, str]:
        """Enforce sliding 60s RPM window and UTC daily quota across both MCP and Web."""
        now_ts = dt.datetime.now(dt.timezone.utc).timestamp()
        with self._lock:
            dq = self._rpm_windows.setdefault(user.user_id, deque())
            cutoff = now_ts - 60.0
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= user.rpm_limit:
                retry_s = max(1, int(60.0 - (now_ts - dq[0])))
                return False, f"超过每分钟请求上限（{user.rpm_limit}次/分钟），请约 {retry_s} 秒后再试"
            dq.append(now_ts)

        day_prefix = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        with self._connect() as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM audit_logs "
                "WHERE user_id = ? AND ts LIKE ? AND (action LIKE 'mcp:%' OR action LIKE 'web:%')",
                (user.user_id, f"{day_prefix}%"),
            ).fetchone()[0]
        if int(cnt) >= user.daily_limit:
            rst = self._quota_reset_info()
            return False, f"超过每日调用上限（{user.daily_limit}次/天），将于 {rst['reset_at_shanghai']} 重置，请联系管理员"
        return True, ""

    def check_doc_quota(self, user: UserRecord, max_docs_per_day: Optional[int] = None) -> tuple[bool, str]:
        """Fine-grained anti-exfiltration daily limit on doc reads across MCP + Web (non-exec/admin)."""
        if user.role in ("admin", "exec"):
            return True, ""
        lim = max_docs_per_day if max_docs_per_day is not None else self._env_int("ACELER_MAX_DOCS_PER_DAY", 60)
        day_prefix = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        with self._connect() as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM audit_logs "
                "WHERE user_id = ? AND ts LIKE ? AND action IN ('mcp:kb_get_doc', 'web:doc_read') AND status_code = 200",
                (user.user_id, f"{day_prefix}%"),
            ).fetchone()[0]
        if int(cnt) >= lim:
            rst = self._quota_reset_info()
            return False, f"已达今日文档全文读取上限（{int(cnt)}/{lim} 篇/天），将于 {rst['reset_at_shanghai']} 重置（剩余 {rst['retry_after_seconds']} 秒），如有急需请联系总管理员"
        return True, ""

    def check_download_quota(
        self,
        user: UserRecord,
        kind: str = "download",
        max_downloads_per_day: Optional[int] = None,
        max_links_per_day: Optional[int] = None,
    ) -> tuple[bool, str]:
        """Fine-grained anti-exfiltration daily limit on file links and downloads across MCP + Web (non-exec/admin)."""
        if user.role in ("admin", "exec"):
            return True, ""
        dl_lim = max_downloads_per_day if max_downloads_per_day is not None else self._env_int("ACELER_MAX_DOWNLOADS_PER_DAY", 15)
        lk_lim = max_links_per_day if max_links_per_day is not None else self._env_int("ACELER_MAX_LINKS_PER_DAY", 25)
        day_prefix = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        if kind == "link":
            actions, limit, label = ("mcp:kb_get_asset_url", "web:asset_link"), lk_lim, "下载链接申请"
        else:
            actions, limit, label = ("asset_download", "web:asset_download"), dl_lim, "文件下载"
        with self._connect() as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM audit_logs "
                "WHERE user_id = ? AND ts LIKE ? AND action IN (?, ?) AND status_code = 200",
                (user.user_id, f"{day_prefix}%", actions[0], actions[1]),
            ).fetchone()[0]
        if int(cnt) >= limit:
            rst = self._quota_reset_info()
            return False, f"已达今日{label}上限（{int(cnt)}/{limit} 次/天），将于 {rst['reset_at_shanghai']} 重置（剩余 {rst['retry_after_seconds']} 秒），如有急需请联系总管理员"
        return True, ""

    def check_preview_quota(
        self,
        user: UserRecord,
        max_previews_per_day: Optional[int] = None,
    ) -> tuple[bool, str]:
        """Anti-exfiltration daily limit on inline PDF previews (non-exec/admin)."""
        if user.role in ("admin", "exec"):
            return True, ""
        lim = max_previews_per_day if max_previews_per_day is not None else self._env_int("ACELER_MAX_PREVIEWS_PER_DAY", 30)
        day_prefix = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        with self._connect() as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM audit_logs "
                "WHERE user_id = ? AND ts LIKE ? AND action = 'web:asset_preview' AND status_code = 200",
                (user.user_id, f"{day_prefix}%"),
            ).fetchone()[0]
        if int(cnt) >= lim:
            rst = self._quota_reset_info()
            return False, f"已达今日文件在线预览上限（{int(cnt)}/{lim} 次/天），将于 {rst['reset_at_shanghai']} 重置（剩余 {rst['retry_after_seconds']} 秒），如有急需请联系总管理员"
        return True, ""

    def log_audit(
        self,
        user_id: Optional[str],
        action: str,
        target: str,
        status_code: int,
        detail: str = "",
    ) -> None:
        safe_detail = (detail or "")[:240]
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO audit_logs(ts, user_id, action, target, status_code, detail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (_utc_now_iso(), user_id, action, (target or "")[:200], status_code, safe_detail),
            )

    def get_audit_logs(
        self,
        limit: int = 100,
        user_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 500))
        with self._connect() as conn:
            if user_id:
                rows = conn.execute(
                    "SELECT id, ts, user_id, action, target, status_code, detail "
                    "FROM audit_logs WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                    (user_id.strip().lower(), safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, ts, user_id, action, target, status_code, detail "
                    "FROM audit_logs ORDER BY id DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_usage_summary(self, hours: int = 24, include_test: bool = False) -> list[dict[str, Any]]:
        cutoff = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=max(1, hours))
        ).replace(microsecond=0).isoformat()
        test_filter = "" if include_test else "AND COALESCE(u.is_test, 0) = 0"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT a.user_id,
                       COALESCE(u.is_test, 0) AS is_test,
                       COALESCE(u.role, 'sales') AS role,
                       COUNT(*) AS total_calls,
                       SUM(CASE WHEN a.action IN ('mcp:kb_get_doc', 'web:doc_read') AND a.status_code = 200 THEN 1 ELSE 0 END) AS doc_reads,
                       SUM(CASE WHEN a.action IN ('asset_download', 'web:asset_download') AND a.status_code = 200 THEN 1 ELSE 0 END) AS downloads,
                       SUM(CASE WHEN a.status_code >= 400 THEN 1 ELSE 0 END) AS errors
                FROM audit_logs a
                LEFT JOIN users u ON a.user_id = u.user_id
                WHERE a.ts >= ? AND a.user_id IS NOT NULL {test_filter}
                GROUP BY a.user_id
                ORDER BY total_calls DESC
                """,
                (cutoff,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            is_test = bool(r["is_test"])
            role_norm = _normalize_role(r["role"])
            anomaly = False if (is_test or role_norm == "admin") else bool(
                int(r["downloads"] or 0) >= 8
                or int(r["doc_reads"] or 0) >= 40
                or int(r["errors"] or 0) >= 10
                or int(r["total_calls"] or 0) >= 150
            )
            out.append(
                {
                    "user_id": r["user_id"],
                    "role": role_norm,
                    "is_test": is_test,
                    "total_calls": int(r["total_calls"] or 0),
                    "doc_reads": int(r["doc_reads"] or 0),
                    "downloads": int(r["downloads"] or 0),
                    "errors": int(r["errors"] or 0),
                    "anomaly": anomaly,
                }
            )
        return out

    def sign_asset_url(
        self,
        base_url: str,
        asset_id: str,
        user_id: str,
        ttl_seconds: int = 900,
        *,
        purpose: str = "customer_delivery",
        target_market: str = "all",
    ) -> tuple[str, int]:
        expires = int(dt.datetime.now(dt.timezone.utc).timestamp()) + ttl_seconds
        purp = (purpose or "customer_delivery").strip().lower()
        mkt = (target_market or "all").strip().lower()
        payload = f"{asset_id}|{user_id}|{expires}|{purp}|{mkt}".encode("utf-8")
        sig = hmac.new(self._signing_key, payload, hashlib.sha256).hexdigest()
        query = urlencode(
            {
                "asset_id": asset_id,
                "uid": user_id,
                "exp": str(expires),
                "purpose": purp,
                "market": mkt,
                "sig": sig,
            }
        )
        return f"{base_url.rstrip('/')}/assets/download?{query}", expires

    def verify_asset_signature(
        self,
        asset_id: str,
        user_id: str,
        exp_str: str,
        sig: str,
        *,
        purpose: str = "customer_delivery",
        target_market: str = "all",
    ) -> tuple[bool, str, Optional[UserRecord]]:
        try:
            expires = int(exp_str)
        except (TypeError, ValueError):
            return False, "无效过期时间参数", None

        now_ts = int(dt.datetime.now(dt.timezone.utc).timestamp())
        if expires < now_ts:
            return False, "下载链接已过期（超过 15 分钟有效期），请重新向 Agent 申请", None

        purp = (purpose or "").strip().lower()
        mkt = (target_market or "").strip().lower()
        if not purp or not mkt:
            return False, "下载签名缺少受绑定的 purpose 或 market 参数", None

        payload = f"{asset_id}|{user_id}|{expires}|{purp}|{mkt}".encode("utf-8")
        expected_sig = hmac.new(self._signing_key, payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, sig or ""):
            return False, "下载签名校验失败", None

        user = self.is_user_active(user_id)
        if not user:
            return False, "账号已停权或不存在，下载已被拒绝", None
        return True, "", user

    # ------------------------------------------------------------------
    # Trusted Server Approval & Issued-Document Registry (QA-07 · 1A)
    # ------------------------------------------------------------------
    def create_approval_record(
        self,
        *,
        approval_id: str,
        approver_user: UserRecord,
        customer_name: str,
        doc_type: str,
        doc_version: str,
        content_fingerprint: str,
        expires_at: str,
        spec_summary: Optional[dict[str, Any]] = None,
        canonical_spec: Optional[dict[str, Any]] = None,
        issued_for_user_id: str = "",
        authorized_issuer_name: str = "",
        authorized_issuer_email: str = "",
        authorized_issuer_note: str = "",
        requested_by_user_id: str = "",
        today_shanghai: Optional[dt.date] = None,
    ) -> dict[str, Any]:
        if approver_user.role not in ("exec", "admin"):
            raise PermissionError("仅主管或管理员角色（exec / admin）有权签批正式单据")
        aid = (approval_id or "").strip()
        if not aid or len(aid) < 4:
            raise ValueError("approval_id 必填且至少 4 位")
        cust = (customer_name or "").strip()
        dtype = (doc_type or "").strip().lower()
        dver = (doc_version or "").strip()
        fp = (content_fingerprint or "").strip()
        if not (cust and dtype and dver and fp):
            raise ValueError("customer_name / doc_type / doc_version / content_fingerprint 均为必填")
        exp_s = (expires_at or "").strip()
        if len(exp_s) != 10:
            raise ValueError("expires_at 必须为严格 YYYY-MM-DD 格式（禁止永久有效）")
        exp_d = dt.date.fromisoformat(exp_s)
        ref_day = today_shanghai or shanghai_today()
        if exp_d < ref_day:
            raise ValueError(f"expires_at ({exp_s}) 不能早于当前服务器日期 ({ref_day.isoformat()})")
        now_utc = _utc_now_iso()
        summary_s = json.dumps(spec_summary or {}, ensure_ascii=False, sort_keys=True)
        canon_s = json.dumps(canonical_spec or {}, ensure_ascii=False, sort_keys=True)
        for_uid = (issued_for_user_id or "").strip().lower()
        auth_name = (authorized_issuer_name or "").strip()
        auth_email = (authorized_issuer_email or "").strip().lower()
        auth_note = (authorized_issuer_note or "").strip()
        req_uid = (requested_by_user_id or for_uid or approver_user.user_id).strip().lower()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO approval_records (
                    approval_id, approver_user_id, approver_name, approver_role,
                    customer_name, doc_type, doc_version, content_fingerprint,
                    spec_summary_json, canonical_spec_json, issued_for_user_id,
                    authorized_issuer_name, authorized_issuer_email,
                    authorized_issuer_note, requested_by_user_id,
                    status, approved_at_utc, approved_date,
                    expires_at, revoked_at_utc, revoke_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'approved', ?, ?, ?, NULL, NULL)
                """,
                (
                    aid, approver_user.user_id, approver_user.display_name, approver_user.role,
                    cust, dtype, dver, fp, summary_s, canon_s, for_uid,
                    auth_name, auth_email, auth_note, req_uid,
                    now_utc, ref_day.isoformat(), exp_s,
                ),
            )
        self.log_audit(approver_user.user_id, "approval:create", aid, 200, f"type={dtype},ver={dver},exp={exp_s},fp={fp[:12]}")
        if auth_email:
            self.log_audit(
                approver_user.user_id,
                "approval:authorized_issuer_bind",
                aid,
                200,
                f"issuer={auth_name}<{auth_email}>,approver={approver_user.user_id},applicant={req_uid},purpose={auth_note[:100]}",
            )
        return self.get_approval_record(aid) or {}

    def revoke_approval_record(
        self,
        *,
        approval_id: str,
        revoker_user: UserRecord,
        reason: str = "",
    ) -> dict[str, Any]:
        if revoker_user.role not in ("exec", "admin"):
            raise PermissionError("仅主管或管理员角色（exec / admin）有权撤销批准")
        aid = (approval_id or "").strip()
        rec = self.get_approval_record(aid)
        if not rec:
            raise ValueError(f"批准记录 '{aid}' 不存在")
        now_utc = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE approval_records SET status='revoked', revoked_at_utc=?, revoke_reason=? WHERE approval_id=?",
                (now_utc, (reason or "").strip()[:240], aid),
            )
        self.log_audit(revoker_user.user_id, "approval:revoke", aid, 200, (reason or "")[:120])
        return self.get_approval_record(aid) or {}

    def get_approval_record(self, approval_id: str) -> Optional[dict[str, Any]]:
        aid = (approval_id or "").strip()
        if not aid:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM approval_records WHERE approval_id = ?",
                (aid,),
            ).fetchone()
        if not row:
            return None
        return dict(row)

    def record_issued_document(
        self,
        *,
        approval_id: str,
        doc_token: str,
        content_fingerprint: str,
        pdf_sha256: str,
        release_mode: str,
        issued_by_user_id: str,
        canonical_spec: Optional[dict[str, Any]] = None,
        original_issue_date: Optional[str] = None,
    ) -> dict[str, Any]:
        issue_id = f"iss_{secrets.token_hex(8)}"
        now_utc = _utc_now_iso()
        orig_d = (original_issue_date or "").strip() or shanghai_today().isoformat()
        canon_s = json.dumps(canonical_spec or {}, ensure_ascii=False, sort_keys=True)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO issued_documents (
                    issue_id, approval_id, doc_token, content_fingerprint, canonical_spec_json,
                    issued_at_utc, original_issue_date, pdf_sha256, release_mode, issued_by_user_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (issue_id, approval_id, doc_token, content_fingerprint, canon_s, now_utc, orig_d, pdf_sha256, release_mode, issued_by_user_id),
            )
        self.log_audit(issued_by_user_id, "docgen:issued_record", f"{approval_id}|{doc_token}", 200, f"mode={release_mode},fp={content_fingerprint[:12]}")
        return {"issue_id": issue_id, "approval_id": approval_id, "original_issue_date": orig_d, "pdf_sha256": pdf_sha256}

    def find_issued_document_for_reprint(
        self,
        *,
        approval_id: str,
        content_fingerprint: str = "",
    ) -> Optional[dict[str, Any]]:
        aid = (approval_id or "").strip()
        if not aid:
            return None
        with self._connect() as conn:
            if content_fingerprint:
                row = conn.execute(
                    "SELECT * FROM issued_documents WHERE approval_id = ? AND content_fingerprint = ? AND release_mode = 'formal' ORDER BY issued_at_utc ASC LIMIT 1",
                    (aid, content_fingerprint),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM issued_documents WHERE approval_id = ? AND release_mode = 'formal' ORDER BY issued_at_utc ASC LIMIT 1",
                    (aid,),
                ).fetchone()
        return dict(row) if row else None

    def list_issued_documents(self, *, approval_id: str) -> list[dict[str, Any]]:
        aid = (approval_id or "").strip()
        if not aid:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM issued_documents WHERE approval_id = ? ORDER BY issued_at_utc ASC",
                (aid,),
            ).fetchall()
        return [dict(r) for r in rows]
