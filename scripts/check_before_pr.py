#!/usr/bin/env python3
"""
Pre-PR Local Disinfectant & Structure Validator (scripts/check_before_pr.py).

Run this locally BEFORE `git push` or opening a Pull Request:
    python3 scripts/check_before_pr.py [contrib/<your-project>]

Uses generic secret/path/size patterns plus opaque salted SHA-256 token digests so
internal identifiers are caught locally without disclosing any sensitive word list.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
SALT = 'aceler-oss-guard-v1:'
MAX_BYTES = 10 * 1024 * 1024

BLOCKED_TOKEN_HASHES = frozenset({
    "08ce38bb697bce6f70bd48e73e7f793329db5fd70dab43a181313312deed6fa5",
    "145311e257700a6cca54b9d134aa03bb4ebe7c93502efff1b2b8d6b1b3886e03",
    "1bb88cb95b2e179ee653cb838db15d5f9057d14ad56f8b6482d8abb718de1192",
    "1e49db9ee55843ff322af513f6b8bad01f9636dd80f7f6703fe85c7abf92dfeb",
    "261e2a070a78b4e2d8788667ae3a12acff6460f6084a8c9357bbe3a6281e7c74",
    "2f0af8620d76cbdcb6db04aaed883bd2811f98fb4827370dab61da948b353abe",
    "3261bb39555f590f925c0fe56a8b80a2e0b00b7edf50df08d4f4e661d13ff5c1",
    "33ab1558a5cec3910ad35da04242f599cbed99a7085c0a4c7f26a94d6fed1a73",
    "33c2355968861a1a356f2c963c7231c852dd4c7ab8ce3d4616cde940b7983888",
    "36f3d44d49177a8ac65b47ff52fc945b05415eb194b71d45e36e4985760d8cf3",
    "38a77f9ed930ba2d59ab3bdcec2246aaf469a7fdb72c9b4a7e6413812aa1e5c0",
    "397e761f7044224c6e3d4811d82d6682192367e8cfb9001f654b6bc6f953ac2d",
    "39dae10fae8aead8423eae1151e07a40c2ccb7c45d2232f30cd7a536faa103f7",
    "3b24cf94baf6bdab67218ec501419a8af085f9d867c6dec46ac27f51bf9003ab",
    "3d490c38d58af5fdba07f00d8b41ab8f68ffae23654dbe392c1864e9a895342d",
    "3e2409215c0ce5215d6ec17585dcb012d3de8fef1183f31e6a78572becb3c69d",
    "43cbbe73ce8baa76d197e7294f8f022e947d4ce3236fc7e81f88dd84faf4852f",
    "46969bb16c5be8e65205926df9bbb05c3377591f5bbe0f77094ddaa9a28c7b2c",
    "4efd2632d7a291c32cbed6779efaf47f9eed07ec1a77d574977bdc1a5db0fad9",
    "52972029fbd25196bfda0cc3d0d82574f652ae6c9cd90f63c484ad2bdc03ee0a",
    "541817dad108f1957f29ec4139eaf13a659c353009a340a8ffe22485d58dfd6f",
    "5475f865f34256788763224fbc25d941d30f7968d48de451406479425f8772ac",
    "66fb17439ed5aa4fe6b183437074c635e86aba8e99e3374be63ac2184aacc7f7",
    "6dcbb8ce30a73e0daef15d9f7cf4c90a13c9efc07f68b51e8b31cec369927ae1",
    "7278da0a6330f2ca2aa389c51699d99517daa9d316728a6de3fd5f966d3c6e40",
    "746edfd83f956b7280ab53294b649d17422c3ed9d14430f652543fc474977062",
    "7c2bf6fc71bab04192437a599c4f9f8561fc732e51f98c50e55028c9390fb803",
    "8a2a1512fc64c18326200f9cfc41d1826f23cd03dbf29eb07bd5f1ab395d84db",
    "92a4c35d06302162f8e9827f192a826c9f1437c9652bca82b3d19ef0e00a0523",
    "97b74f99ece47ab078384a77d92c2cc538cdffeb90db58b72169870d1cb9ff59",
    "9c02891ece00914116c70320dd08acf965390cb6965216a6661ebebcfb3dd9b2",
    "b0189c1161b31ec45eb31f1687b8780a508bab0b8047f8eb828c0caf03e7e5af",
    "b73abc1e3b8cd114fb698b0436627b5905ae6ff12f52f8c1044b59e3a9e6c519",
    "c531681d7a26e00a646b2063a167407256c6de57f845c55bcae0760b335af5f9",
    "c8a22447e4c8263fb84196e5570383ceb3f5484c93d2c06ffdc92e78bf0fc1e3",
    "cf5117cd71c9c6a63805a2508adc9e9187b1f2cbef4c028806803d2deffcca65",
    "d6f824886331e995f2ee75682e954f149edd09a951a1c784496559ab2779782b",
    "d9b382f6ba185fbb4fa97986406b1aa3626ed9cbd17dfac186c884d4265c0e14",
    "d9c3a3c975e39f1d118e135b43b197afc2b05c2be0caf082a0bfac6a78675cb5",
    "e31076fd60e954f09585059bfdb7cd0830aa3cca2ee17acd01818df1884779de",
    "e897199605d1a2815b7edb237f9a2e7d5bec79ce010de95e0c39dfa12392208b",
    "ee2ace2b94b55d9752fda61d5b5e0ac5349a57b030bd47b95432c025e82cd543",
    "ef06a487b2ed1634164442b94977e9822c1118554ce0696f50ff944cef78e1a7",
    "ef902768f80c8e8e1e17991415fb451da73d938255ff9077101809e1a4b8c239",
    "f2527ae54c34be3f1c96ab13750c5c037e60218768079de723f5e901a533120e",
    "fc02409d0c24f4a78b5e360d513e1ee98d02862a3ee31542a0d0b57aec49fc26"
})

GENERIC_SECRET_PATTERNS = [
    ("private_key_header", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_pat", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{24,}\b")),
    ("openai_or_api_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{24,}\b")),
    ("feishu_webhook_url", re.compile(r"open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9-]+")),
    ("aceler_live_token", re.compile(r"\baceler_kb_[a-z0-9_-]+_[A-Za-z0-9_-]{22,}\b")),
]
SAFE_TEST_MARKERS = ("synthetic", "placeholder", "dummy", "example", "unittest")

FORBIDDEN_EXTS = (".sqlite", ".sqlite3", ".db", ".tgz", ".tar.gz", ".p12", ".pfx", ".key", ".pem")
ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,62}[A-Za-z0-9]")
CJK_SEQ_RE = re.compile(r"[\u4e00-\u9fff]{2,12}")


def _hash_tok(tok: str) -> str:
    return hashlib.sha256((SALT + tok.lower()).encode("utf-8")).hexdigest()


def scan_text_for_blocked_tokens(txt: str) -> str | None:
    for m in ASCII_TOKEN_RE.finditer(txt):
        tok = m.group(0)
        if _hash_tok(tok) in BLOCKED_TOKEN_HASHES:
            return tok
        # Also check sub-parts split by dot or slash
        for part in tok.split("."):
            if len(part) >= 3 and _hash_tok(part) in BLOCKED_TOKEN_HASHES:
                return part
    for m in CJK_SEQ_RE.finditer(txt):
        seq = m.group(0)
        L = len(seq)
        for n in range(2, min(7, L + 1)):
            for i in range(0, L - n + 1):
                sub = seq[i : i + n]
                if _hash_tok(sub) in BLOCKED_TOKEN_HASHES:
                    return sub
    return None


def validate_target(target: Path) -> list[str]:
    errors: list[str] = []
    if not target.exists():
        return [f"Target path does not exist: {target}"]

    # If checking a contrib/<project> folder, require README.md
    try:
        rel_target = target.resolve().relative_to(REPO_ROOT.resolve())
        parts = rel_target.parts
        if len(parts) >= 2 and parts[0] == "contrib" and parts[1] != "_TEMPLATE":
            if not (target / "README.md").is_file():
                errors.append(f"Missing required README.md in contrib subproject: {rel_target}/README.md")
    except ValueError:
        pass

    files_to_check: list[Path] = [target] if target.is_file() else []
    if target.is_dir():
        for dp, dn, fn in os.walk(target):
            dn[:] = [d for d in dn if d not in {".git", ".venv", "__pycache__", ".pytest_cache", "node_modules"}]
            for f in sorted(fn):
                files_to_check.append(Path(dp) / f)

    for fp in files_to_check:
        if fp.is_symlink() or not fp.is_file():
            continue
        rel = os.path.relpath(fp, REPO_ROOT) if str(fp).startswith(str(REPO_ROOT)) else str(fp)
        name = fp.name
        if name.startswith(".env") and name not in {".env.example", ".env.sample", ".env.template"}:
            errors.append(f"[Environment secret file forbidden] {rel}")
            continue
        if name.lower().endswith(FORBIDDEN_EXTS):
            errors.append(f"[Private key / database / archive extension forbidden] {rel}")
            continue
        sz = fp.stat().st_size
        if sz > MAX_BYTES:
            errors.append(f"[File exceeds 10MB limit ({sz} B)] {rel}")
            continue
        try:
            txt = fp.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue

        hit_tok = scan_text_for_blocked_tokens(txt)
        if hit_tok is not None:
            errors.append(f"[Protected internal entity/host/staff identifier matched: {hit_tok!r}] {rel}")

        for rule_name, pat in GENERIC_SECRET_PATTERNS:
            for m in pat.finditer(txt):
                ctx = txt[max(0, m.start() - 40) : min(len(txt), m.end() + 40)].lower()
                if any(w in m.group(0).lower() or w in ctx for w in SAFE_TEST_MARKERS):
                    continue
                errors.append(f"[Potential live secret or webhook URL ({rule_name})] {rel}")
                break
    return errors


def main() -> int:
    arg = sys.argv[1] if len(sys.argv) > 1 else str(REPO_ROOT)
    target = Path(arg).resolve()
    errs = validate_target(target)
    if errs:
        print("[PRE-PR CHECK FAILED] Resolve the following findings locally before pushing:", file=sys.stderr)
        for e in errs[:25]:
            print(f"  - {e}", file=sys.stderr)
        return 2
    print(f"ALL_CLEAN_READY_FOR_PR ({target})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
