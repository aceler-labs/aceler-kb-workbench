"""Pure-Python XSS-safe Markdown-to-HTML renderer for Aceler KB documents."""

from __future__ import annotations

import html
import re
from typing import Any, Optional
from urllib.parse import quote

_SAFE_LINK_SCHEMES = ("https://", "http://", "/app/")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_DOC_PREFIXES = ("sop/", "company/", "feishu/", "playbook/", "assets/", "asset:")


def _slugify(text: str, idx: int) -> str:
    clean = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", text.strip().lower()).strip("-")
    return f"sec-{idx}-{clean[:36]}" if clean else f"sec-{idx}"


def _render_inline(escaped_text: str, valid_doc_ids: Optional[set[str]] = None) -> str:
    placeholders: dict[str, str] = {}
    counter = 0

    def _stash(html_frag: str) -> str:
        nonlocal counter
        key = f"\x00PH{counter}\x00"
        counter += 1
        placeholders[key] = html_frag
        return key

    # 1) Inline code first (also auto-link known doc IDs).
    def _code_sub(m: re.Match[str]) -> str:
        inner = m.group(1)
        raw_unesc = html.unescape(inner)
        if valid_doc_ids and raw_unesc in valid_doc_ids:
            href = f"/app/kb/doc?id={quote(raw_unesc, safe='')}"
            return _stash(f'<a href="{href}"><code>{inner}</code></a>')
        if valid_doc_ids and raw_unesc.startswith(_DOC_PREFIXES) and raw_unesc.rstrip(")") in valid_doc_ids:
            did = raw_unesc.rstrip(")")
            href = f"/app/kb/doc?id={quote(did, safe='')}"
            return _stash(f'<a href="{href}"><code>{inner}</code></a>')
        return _stash(f"<code>{inner}</code>")

    out = _INLINE_CODE_RE.sub(_code_sub, escaped_text)

    # 2) Markdown links — allow only safe schemes or known doc_ids.
    def _link_sub(m: re.Match[str]) -> str:
        label = m.group(1)
        raw_url = html.unescape(m.group(2)).strip().strip("<>")
        if raw_url.startswith("kb://"):
            raw_url = raw_url[len("kb://") :]
        if valid_doc_ids and raw_url in valid_doc_ids:
            href = f"/app/kb/doc?id={quote(raw_url, safe='')}"
            return _stash(f'<a href="{href}">{label}</a>')
        low = raw_url.lower()
        if any(low.startswith(s) for s in _SAFE_LINK_SCHEMES):
            safe_href = html.escape(raw_url, quote=True)
            extra = ' target="_blank" rel="noopener noreferrer"' if low.startswith(("http://", "https://")) else ""
            return _stash(f'<a href="{safe_href}"{extra}>{label}</a>')
        return label

    out = _LINK_RE.sub(_link_sub, out)
    out = _BOLD_RE.sub(r"<strong>\1</strong>", out)
    out = _ITALIC_RE.sub(r"<em>\1</em>", out)

    for k, v in placeholders.items():
        out = out.replace(k, v)
    return out


def _is_table_sep(line: str) -> bool:
    s = line.strip()
    if "|" not in s:
        return False
    cells = [c.strip() for c in s.strip("|").split("|")]
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c) for c in cells)


def _split_table_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def render_markdown(
    text: str,
    valid_doc_ids: Optional[set[str]] = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Escape ALL raw HTML first, then render safe GFM subset. Returns (html, toc)."""
    lines = (text or "").replace("\r\n", "\n").splitlines()
    parts: list[str] = []
    toc: list[dict[str, object]] = []
    i = 0
    n = len(lines)
    sec_idx = 0

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Fenced code block
        if stripped.startswith("```"):
            lang = html.escape(stripped[3:].strip()[:24], quote=True)
            buf: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(html.escape(lines[i]))
                i += 1
            i += 1  # consume closing fence
            cls = f' class="lang-{lang}"' if lang else ""
            parts.append(f"<pre><code{cls}>" + "\n".join(buf) + "</code></pre>")
            continue

        if not stripped:
            i += 1
            continue

        # Horizontal rule
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            parts.append("<hr>")
            i += 1
            continue

        # Headings
        hm = re.match(r"^(#{1,4})\s+(.+?)\s*$", line)
        if hm:
            level = len(hm.group(1))
            raw_title = hm.group(2).strip()
            sec_idx += 1
            slug = _slugify(raw_title, sec_idx)
            rendered = _render_inline(html.escape(raw_title), valid_doc_ids)
            parts.append(f'<h{level} id="{slug}">{rendered}</h{level}>')
            if level <= 3:
                toc.append({"level": level, "title": raw_title, "slug": slug})
            i += 1
            continue

        # GFM Table
        if "|" in line and i + 1 < n and _is_table_sep(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and "|" in lines[i] and lines[i].strip():
                rows.append(_split_table_row(lines[i]))
                i += 1
            th_html = "".join(
                f"<th>{_render_inline(html.escape(c), valid_doc_ids)}</th>" for c in headers
            )
            body_rows = []
            for r in rows:
                padded = r + [""] * max(0, len(headers) - len(r))
                tds = "".join(
                    f"<td>{_render_inline(html.escape(c), valid_doc_ids)}</td>"
                    for c in padded[: len(headers)]
                )
                body_rows.append(f"<tr>{tds}</tr>")
            parts.append(
                '<div class="table-scroll"><table><thead><tr>'
                + th_html
                + "</tr></thead><tbody>"
                + "".join(body_rows)
                + "</tbody></table></div>"
            )
            continue

        # Blockquote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            inner = "<br>".join(
                _render_inline(html.escape(ql), valid_doc_ids) for ql in q_lines if ql.strip()
            )
            parts.append(f"<blockquote>{inner}</blockquote>")
            continue

        # Unordered list
        if re.match(r"^\s*[-*]\s+", line):
            items: list[str] = []
            while i < n and re.match(r"^\s*[-*]\s+", lines[i]):
                item_txt = re.sub(r"^\s*[-*]\s+", "", lines[i])
                items.append(f"<li>{_render_inline(html.escape(item_txt), valid_doc_ids)}</li>")
                i += 1
            parts.append("<ul>" + "".join(items) + "</ul>")
            continue

        # Ordered list
        if re.match(r"^\s*\d+[.)]\s+", line):
            items = []
            while i < n and re.match(r"^\s*\d+[.)]\s+", lines[i]):
                item_txt = re.sub(r"^\s*\d+[.)]\s+", "", lines[i])
                items.append(f"<li>{_render_inline(html.escape(item_txt), valid_doc_ids)}</li>")
                i += 1
            parts.append("<ol>" + "".join(items) + "</ol>")
            continue

        # Paragraph
        p_lines: list[str] = []
        while (
            i < n
            and lines[i].strip()
            and not lines[i].strip().startswith(("```", ">", "#"))
            and not re.match(r"^\s*([-*]|\d+[.)])\s+", lines[i])
            and not re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", lines[i].strip())
            and not ("|" in lines[i] and i + 1 < n and _is_table_sep(lines[i + 1]))
        ):
            p_lines.append(lines[i])
            i += 1
        rendered_p = "<br>".join(_render_inline(html.escape(pl), valid_doc_ids) for pl in p_lines)
        parts.append(f"<p>{rendered_p}</p>")

    return "\n".join(parts), toc
