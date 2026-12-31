"""Content extractors for Markdown, PDF (with table deduplication), DOCX, XLSX, and legacy DOC files."""

from __future__ import annotations

import datetime as dt
import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

# Silence noisy font descriptor warnings from pdfminer on third-party TDS PDFs.
logging.getLogger("pdfminer").setLevel(logging.ERROR)

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_HEADING_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)


@dataclass
class ExtractedDoc:
    title: str
    body: str
    frontmatter: dict[str, Any]
    as_of: str
    extracted_chars: int
    needs_ocr: bool = False


def _file_mtime_date(path: Path) -> str:
    return dt.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")


def extract_markdown_text(raw: str, title_fallback: str, as_of_fallback: str = "") -> ExtractedDoc:
    """Parse YAML frontmatter + markdown body from an in-memory string (used for git-pinned blobs)."""
    fm: dict[str, Any] = {}
    body = raw
    m = _FRONTMATTER_RE.match(raw)
    if m:
        try:
            loaded = yaml.safe_load(m.group(1))
            if isinstance(loaded, dict):
                fm = loaded
                body = raw[m.end() :]
        except yaml.YAMLError:
            fm = {}

    title = str(fm.get("title") or "").strip()
    if not title:
        hm = _HEADING_RE.search(body)
        if hm:
            title = hm.group(1).strip()
    if not title:
        title = title_fallback

    as_of = str(
        fm.get("content_as_of")
        or fm.get("updated")
        or fm.get("reviewed_on")
        or fm.get("created")
        or ""
    ).strip()
    if not as_of:
        dm = re.search(r"(?:最后核对|更新时间|更新日期|生效日期)[：:\s`]*(\d{4}-\d{2}-\d{2})", body[:600])
        as_of = dm.group(1) if dm else as_of_fallback

    body = body.strip()
    return ExtractedDoc(
        title=title,
        body=body,
        frontmatter=fm,
        as_of=as_of,
        extracted_chars=len(body),
        needs_ocr=False,
    )


def extract_markdown(path: Path) -> ExtractedDoc:
    """Parse YAML frontmatter + markdown body."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    return extract_markdown_text(raw, title_fallback=path.stem, as_of_fallback=_file_mtime_date(path))


def _format_table_md(rows: list[list[Any]]) -> str:
    cleaned_rows: list[list[str]] = []
    for row in rows:
        cells = [
            re.sub(r"\s+", " ", str(c)).strip().replace("|", "\\|") if c is not None else ""
            for c in row
        ]
        if any(cells):
            cleaned_rows.append(cells)
    if not cleaned_rows:
        return ""
    col_count = max(len(r) for r in cleaned_rows)
    padded = [r + [""] * (col_count - len(r)) for r in cleaned_rows]
    lines = ["| " + " | ".join(padded[0]) + " |"]
    lines.append("| " + " | ".join(["---"] * col_count) + " |")
    for r in padded[1:]:
        lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines)


def _obj_in_any_bbox(obj: dict[str, Any], bboxes: list[tuple[float, float, float, float]], tol: float = 1.0) -> bool:
    """Return True if a pdfplumber char/object midpoint lies inside any detected table bbox."""
    x0 = obj.get("x0")
    x1 = obj.get("x1")
    top = obj.get("top")
    bottom = obj.get("bottom")
    if x0 is None or x1 is None or top is None or bottom is None:
        return False
    cx = (float(x0) + float(x1)) * 0.5
    cy = (float(top) + float(bottom)) * 0.5
    for bx0, btop, bx1, bbottom in bboxes:
        if (bx0 - tol) <= cx <= (bx1 + tol) and (btop - tol) <= cy <= (bbottom + tol):
            return True
    return False


def extract_pdf(path: Path) -> ExtractedDoc:
    """Extract narrative text and tables from every page of a PDF without duplicating table text."""
    import pdfplumber

    parts: list[str] = []
    total_chars = 0
    with pdfplumber.open(str(path)) as pdf:
        for idx, page in enumerate(pdf.pages, start=1):
            page_chunks: list[str] = []
            try:
                found_tables = page.find_tables() or []
            except Exception:
                found_tables = []

            if found_tables:
                bboxes = [t.bbox for t in found_tables]
                try:
                    outside_page = page.filter(lambda obj, _bb=bboxes: not _obj_in_any_bbox(obj, _bb))
                    narrative = (outside_page.extract_text() or "").strip()
                except Exception:
                    narrative = ""
                if narrative:
                    page_chunks.append(narrative)
                table_rendered = 0
                for tbl in found_tables:
                    try:
                        md_table = _format_table_md(tbl.extract() or [])
                    except Exception:
                        md_table = ""
                    if md_table:
                        page_chunks.append(md_table)
                        table_rendered += 1
                # Safety fallback if bbox filtering produced virtually nothing.
                joined_try = "\n\n".join(page_chunks).strip()
                if len(joined_try) < 20 and table_rendered == 0:
                    fallback = (page.extract_text() or "").strip()
                    if fallback:
                        page_chunks = [fallback]
            else:
                text = (page.extract_text() or "").strip()
                if text:
                    page_chunks.append(text)

            joined = "\n\n".join(page_chunks).strip()
            if joined:
                total_chars += len(joined)
                parts.append(f"## Page {idx}\n\n{joined}")

    body = "\n\n".join(parts).strip()
    return ExtractedDoc(
        title=path.stem,
        body=body,
        frontmatter={},
        as_of=_file_mtime_date(path),
        extracted_chars=total_chars,
        needs_ocr=total_chars < 40,
    )


def extract_docx(path: Path) -> ExtractedDoc:
    """Extract paragraphs and tables in document order from DOCX using python-docx."""
    from docx import Document
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(str(path))
    parts: list[str] = []

    for child in doc.element.body.iterchildren():
        if isinstance(child, CT_P):
            p = Paragraph(child, doc)
            text = p.text.strip()
            if not text:
                continue
            style_name = (p.style.name or "").lower() if p.style else ""
            if "heading 1" in style_name or style_name == "title":
                parts.append(f"# {text}")
            elif "heading 2" in style_name:
                parts.append(f"## {text}")
            elif "heading 3" in style_name:
                parts.append(f"### {text}")
            else:
                parts.append(text)
        elif isinstance(child, CT_Tbl):
            tbl = Table(child, doc)
            rows = [[cell.text for cell in row.cells] for row in tbl.rows]
            md_table = _format_table_md(rows)
            if md_table:
                parts.append(md_table)

    header_texts: list[str] = []
    for section in doc.sections[:1]:
        ht = "\n".join(p.text.strip() for p in section.header.paragraphs if p.text.strip())
        if ht:
            header_texts.append(f"[Header] {ht}")
        ft = "\n".join(p.text.strip() for p in section.footer.paragraphs if p.text.strip())
        if ft:
            header_texts.append(f"[Footer] {ft}")
    if header_texts:
        parts.insert(0, "\n".join(header_texts))

    body = "\n\n".join(parts).strip()
    return ExtractedDoc(
        title=path.stem,
        body=body,
        frontmatter={},
        as_of=_file_mtime_date(path),
        extracted_chars=len(body),
        needs_ocr=False,
    )


def extract_xlsx(path: Path, max_rows_per_sheet: int = 250) -> ExtractedDoc:
    """Extract sheet names and non-empty rows from XLSX using openpyxl (data_only=True)."""
    import openpyxl

    wb = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
    parts: list[str] = []
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows_out: list[str] = []
            for row_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if row_idx > max_rows_per_sheet:
                    rows_out.append(f"... (后续行已截断，最多索引前 {max_rows_per_sheet} 行)")
                    break
                cells = [
                    re.sub(r"\s+", " ", str(v)).strip() if v is not None else ""
                    for v in row
                ]
                while cells and cells[-1] == "":
                    cells.pop()
                if any(cells):
                    rows_out.append(" | ".join(cells))
            if rows_out:
                parts.append(f"## Sheet: {sheet_name}\n\n" + "\n".join(rows_out))
    finally:
        wb.close()

    body = "\n\n".join(parts).strip()
    return ExtractedDoc(
        title=path.stem,
        body=body,
        frontmatter={},
        as_of=_file_mtime_date(path),
        extracted_chars=len(body),
        needs_ocr=False,
    )


def extract_doc_legacy(path: Path) -> ExtractedDoc:
    """Optional macOS textutil fallback for legacy .doc files."""
    res = subprocess.run(
        ["/usr/bin/textutil", "-convert", "txt", "-stdout", str(path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    body = res.stdout.strip()
    return ExtractedDoc(
        title=path.stem,
        body=body,
        frontmatter={},
        as_of=_file_mtime_date(path),
        extracted_chars=len(body),
        needs_ocr=False,
    )


def extract_asset(path: Path) -> ExtractedDoc:
    ext = path.suffix.lower()
    if ext == ".pdf":
        return extract_pdf(path)
    if ext == ".docx":
        return extract_docx(path)
    if ext in (".xlsx", ".xlsm"):
        return extract_xlsx(path)
    if ext == ".doc":
        return extract_doc_legacy(path)
    raise ValueError(f"Unsupported asset extension: {ext} ({path.name})")
