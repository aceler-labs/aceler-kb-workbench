"""Shared dataclasses for aceler_kb."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class DocRecord:
    doc_id: str
    scope: str
    title: str
    summary: str
    tags: str
    body: str
    knowledge_class: str
    as_of: str
    use_for: str
    do_not_use_for: str
    roles: list[str]
    asset_id: Optional[str] = None
    source_sha256: str = ""


@dataclass
class AssetRecord:
    asset_id: str
    zone: str
    tag: str
    title: str
    filename: str
    stored_rel_path: str
    category: str
    product: str
    market_scope: str
    compliance_note: str
    roles: list[str]
    size_bytes: int
    sha256: str
    extracted_chars: int
    needs_ocr: bool = False
    tags: list[str] = field(default_factory=list)
    external_release: str = "internal_ref_no_forward"
    allowed_markets: list[str] = field(default_factory=lambda: ["all"])
    approval_required: bool = True
    display_name_zh: str = ""
    approval_status: str = "approved_for_use"
    customer_delivery_hold: bool = False


@dataclass
class DlpViolation:
    label: str
    rule_name: str
    snippet: str


@dataclass
class BuildReport:
    version: str
    release_dir: str
    doc_count: int
    asset_count: int
    counts_by_scope: dict[str, int]
    counts_by_zone: dict[str, int]
    needs_ocr_assets: list[str]
    violations: list[DlpViolation]
    content_sha256: str
    dry_run: bool = False
    untracked_assets: list[str] = field(default_factory=list)
    pinned_fallback_docs: list[str] = field(default_factory=list)


@dataclass
class UserRecord:
    user_id: str
    display_name: str
    role: str
    created_at: str
    revoked_at: Optional[str]
    rpm_limit: int
    daily_limit: int
    is_test: bool = False
