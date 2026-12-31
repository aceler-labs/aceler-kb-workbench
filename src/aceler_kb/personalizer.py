"""Dynamic per-user personalization for Zone 2 editable DOCX/XLSX templates."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any


def _build_replacements(profile: dict[str, Any]) -> list[tuple[str, str]]:
    email = str(profile.get("email") or "").strip()
    name = str(profile.get("display_name_en") or "").strip()
    phone = str(profile.get("phone") or profile.get("whatsapp") or "").strip()
    title = str(profile.get("title_en") or "").strip()
    pairs: list[tuple[str, str]] = []
    if email:
        pairs.extend(
            [
                ("[COMPANY_FOOTER_EMAIL]", email),
                ("[Sales Email / quotes@aceler-demo.example.com]", email),
                ("[lead_admin@aceler-demo.example.com / sales_rep_a@aceler-demo.example.org / notitle_rep@aceler-demo.example.org]", email),
                ("[lead_admin@aceler-demo.example.com]", email),
                ("lead_admin@aceler-demo.example.com", email),
            ]
        )
        if email.lower() != "sales_rep_a@aceler-demo.example.org":
            pairs.append(("sales_rep_a@aceler-demo.example.org", email))
    if phone:
        pairs.extend(
            [
                ("+86 158 4118 4818", phone),
                ("[YOUR_PHONE_OR_WHATSAPP]", phone),
            ]
        )
    if name:
        pairs.extend(
            [
                ("[Lead Admin / Lead Supervisor]", name),
                ("Lead Admin / Lead Supervisor", name),
                ("[Your Name]", name),
                ("Authorized Signature: ______________________", f"Authorized Signature: {name}"),
            ]
        )
    if title:
        pairs.append(("[YOUR_TITLE]", title))
    else:
        pairs.append(("[YOUR_TITLE]", ""))
    return pairs


def _replace_in_paragraph(paragraph: Any, replacements: list[tuple[str, str]]) -> bool:
    changed = False
    # Fast path: replace inside individual runs to preserve 100% of run-level formatting.
    for run in paragraph.runs:
        if not run.text:
            continue
        new_text = run.text
        for old, new in replacements:
            if old in new_text:
                new_text = new_text.replace(old, new)
        if new_text != run.text:
            run.text = new_text
            changed = True

    # Fallback path: placeholder split across multiple XML runs.
    full_text = "".join(r.text for r in paragraph.runs)
    if not full_text:
        return changed
    replaced_full = full_text
    for old, new in replacements:
        if old in replaced_full:
            replaced_full = replaced_full.replace(old, new)
    if replaced_full != full_text and paragraph.runs:
        paragraph.runs[0].text = replaced_full
        for run in paragraph.runs[1:]:
            run.text = ""
        changed = True
    return changed


def _process_docx_container(container: Any, replacements: list[tuple[str, str]]) -> bool:
    changed = False
    for p in container.paragraphs:
        if _replace_in_paragraph(p, replacements):
            changed = True
    for tbl in container.tables:
        for row in tbl.rows:
            for cell in row.cells:
                if _process_docx_container(cell, replacements):
                    changed = True
    return changed


def _personalize_docx(file_path: Path, replacements: list[tuple[str, str]]) -> tuple[bytes, bool]:
    from docx import Document

    doc = Document(str(file_path))
    changed = _process_docx_container(doc, replacements)
    for sec in doc.sections:
        if _process_docx_container(sec.header, replacements):
            changed = True
        if _process_docx_container(sec.footer, replacements):
            changed = True
    if not changed:
        return file_path.read_bytes(), False
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue(), True


def _personalize_xlsx(file_path: Path, replacements: list[tuple[str, str]]) -> tuple[bytes, bool]:
    import openpyxl

    # data_only=False preserves all Excel formulas (e.g. COUNTIF in checklist template).
    wb = openpyxl.load_workbook(str(file_path), data_only=False)
    changed = False
    try:
        for ws in wb.worksheets:
            for row in ws.iter_rows():
                for cell in row:
                    val = cell.value
                    if not isinstance(val, str) or val.startswith("="):
                        continue
                    new_val = val
                    for old, new in replacements:
                        if old in new_val:
                            new_val = new_val.replace(old, new)
                    if new_val != val:
                        cell.value = new_val
                        changed = True
        if not changed:
            return file_path.read_bytes(), False
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue(), True
    finally:
        wb.close()


def personalize_template_bytes(
    file_path: Path,
    profile: dict[str, Any],
) -> tuple[bytes, bool]:
    """Return (bytes, was_personalized) with salesperson's own email/name applied."""
    replacements = _build_replacements(profile)
    if not replacements:
        return file_path.read_bytes(), False
    ext = file_path.suffix.lower()
    if ext == ".docx":
        return _personalize_docx(file_path, replacements)
    if ext in (".xlsx", ".xlsm"):
        return _personalize_xlsx(file_path, replacements)
    return file_path.read_bytes(), False
