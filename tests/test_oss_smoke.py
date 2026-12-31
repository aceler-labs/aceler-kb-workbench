import json
import os
from pathlib import Path
import py_compile
import re
import subprocess
import sys
import tempfile
import yaml

from aceler_kb.auth import AuthStore
from aceler_kb.sanitizer import scan_dlp

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_pre_pr_disinfectant_passes_entire_repo():
    res = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "check_before_pr.py"), str(REPO_ROOT)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "ALL_CLEAN_READY_FOR_PR" in res.stdout


def test_pre_pr_disinfectant_blocks_secrets_and_missing_readme():
    with tempfile.TemporaryDirectory() as td:
        bad_file = Path(td) / "leak.py"
        hook_url = "https://open.feishu.cn/open-apis/" + "bot/v2/hook/12345678-abcd"
        bad_file.write_text(f'WEBHOOK = "{hook_url}"', encoding="utf-8")
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "check_before_pr.py"), str(bad_file)],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 2


def test_github_workflows_valid_and_feishu_notifier_has_zero_checkout():
    ci = yaml.safe_load((REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    feishu = yaml.safe_load((REPO_ROOT / ".github/workflows/feishu_notify.yml").read_text(encoding="utf-8"))
    assert "jobs" in ci and "jobs" in feishu
    # Security invariant: pull_request_target notifier must NEVER run actions/checkout on untrusted PR code
    raw_feishu = (REPO_ROOT / ".github/workflows/feishu_notify.yml").read_text(encoding="utf-8")
    assert "actions/checkout" not in raw_feishu


def test_no_chinese_filenames_and_english_public_docs():
    cjk_re = re.compile(r"[\u4e00-\u9fff]")
    for dp, dn, fn in os.walk(REPO_ROOT):
        dn[:] = [d for d in dn if d not in {".git", ".venv", "__pycache__", ".pytest_cache"}]
        for name in dn + fn:
            assert cjk_re.search(name) is None, f"Non-English filename found: {name}"

    english_doc_globs = [
        "README.md",
        "AGENTS.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "CHANGELOG.md",
        "OSS_EXPORT_ALLOWLIST.yaml",
        "scripts/check_before_pr.py",
        "docs/**/*.md",
        "contrib/**/*.md",
        "demo_data/**/*",
        ".github/**/*",
        "src/aceler_kb/codex_kit/**/*.md",
    ]
    for pattern in english_doc_globs:
        for fp in REPO_ROOT.glob(pattern):
            if fp.is_file():
                txt = fp.read_text(encoding="utf-8")
                m = cjk_re.search(txt)
                assert m is None, f"Non-English text {m.group(0)!r} found in {fp.relative_to(REPO_ROOT)}"


def test_all_python_modules_compile_cleanly():
    py_files = list((REPO_ROOT / "src").rglob("*.py")) + [REPO_ROOT / "scripts/check_before_pr.py"]
    assert len(py_files) >= 11
    for fp in py_files:
        py_compile.compile(str(fp), doraise=True)


def test_auth_token_lifecycle_and_revocation():
    with tempfile.TemporaryDirectory() as td:
        store = AuthStore(Path(td))
        rec, tok = store.create_user("demo_rep", "Demo Rep", role="sales", rpm_limit=60)
        assert rec.user_id == "demo_rep"
        user = store.verify_token(tok)
        assert user is not None and user.user_id == "demo_rep" and user.role == "sales"
        assert store.revoke_user("demo_rep") is True
        assert store.verify_token(tok) is None


def test_dlp_scanner_catches_paths_and_secret_shapes():
    hits = scan_dlp(
        "Draft path /Users/alice/notes.md with token sk-SyntheticUnitTestTokenValue123456",
        label="unit_test",
    )
    assert len(hits) >= 2


def test_demo_data_valid_json():
    data = json.loads((REPO_ROOT / "demo_data" / "quotes_radar_demo.json").read_text(encoding="utf-8"))
    assert data["synthetic_demo"] is True
    assert len(data["quotes"]) >= 2
