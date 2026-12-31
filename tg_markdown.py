"""Convert standard Markdown (LLM output) into structured Telegram HTML with copyable code blocks."""

from __future__ import annotations

import html
import re

_FENCED_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_+#.-]*)[ \t]*\r?\n(.*?)```", re.DOTALL)
_UNCLOSED_FENCE_RE = re.compile(r"```([a-zA-Z0-9_+#.-]*)[ \t]*\r?\n(.*)$", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\[\]]+)\]\(([^()\s]+)\)")
_BOLD_STAR_RE = re.compile(r"\*\*(.+?)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__(.+?)__(?!\w)")
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_ITALIC_STAR_RE = re.compile(
    r"(?<![a-zA-Z0-9_*/\\])\*(?!\s|\*)([^*\n]+?)(?<!\s|\*)\*(?![a-zA-Z0-9_*/\\])"
)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_BULLET_RE = re.compile(r"^(\s*)[-*]\s+(.+)$")
_BLOCKQUOTE_RE = re.compile(r"^&gt;\s?(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")


def _render_code_block(lang: str, code: str) -> str:
    clean_code = code[:-1] if code.endswith("\n") else code
    escaped = html.escape(clean_code, quote=False)
    safe_lang = re.sub(r"[^a-zA-Z0-9_+#.-]", "", lang or "")
    if safe_lang:
        return f'<pre><code class="language-{safe_lang}">{escaped}</code></pre>'
    return f"<pre><code>{escaped}</code></pre>"


def _format_inline(line: str) -> str:
    def _replace_link(match: re.Match[str]) -> str:
        label = match.group(1)
        url = match.group(2)
        if url.startswith(("http://", "https://")):
            safe_url = html.escape(html.unescape(url), quote=True)
            return f'<a href="{safe_url}">{label}</a>'
        if url.startswith("file://"):
            if "\x00CODE" in label:
                return label
            return f"<code>{label}</code>"
        return label

    line = _LINK_RE.sub(_replace_link, line)
    line = _BOLD_STAR_RE.sub(r"<b>\1</b>", line)
    line = _BOLD_UNDER_RE.sub(r"<b>\1</b>", line)
    line = _STRIKE_RE.sub(r"<s>\1</s>", line)
    line = _ITALIC_STAR_RE.sub(r"<i>\1</i>", line)
    return line


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _wrap_bold(inner: str) -> str:
    if inner.startswith("<b>") and inner.endswith("</b>"):
        return inner
    return f"<b>{inner}</b>"


def _format_table_block(table_lines: list[str]) -> str:
    """Render a Markdown table as a mobile-friendly structured Telegram blockquote."""
    if len(table_lines) < 2:
        return "\n".join(_format_inline(ln) for ln in table_lines)

    headers = _split_table_row(table_lines[0])
    body_rows = [_split_table_row(ln) for ln in table_lines[2:] if ln.strip()]
    if not body_rows:
        return "\n".join(_format_inline(ln) for ln in table_lines)

    rendered_rows: list[str] = []
    for row in body_rows:
        cells = [_format_inline(c) for c in row]
        if len(headers) == 2 and len(cells) >= 2:
            rendered_rows.append(f"· {_wrap_bold(cells[0])} — {cells[1]}")
        else:
            title = cells[0] if cells else ""
            parts = [_wrap_bold(title)] if title else []
            for idx in range(1, len(cells)):
                if not cells[idx]:
                    continue
                h_name = _format_inline(headers[idx]) if idx < len(headers) else ""
                if h_name:
                    parts.append(f"  · {h_name}: {cells[idx]}")
                else:
                    parts.append(f"  · {cells[idx]}")
            rendered_rows.append("\n".join(parts))

    return "<blockquote>" + "\n".join(rendered_rows) + "</blockquote>"


def markdown_to_telegram_html(text: str) -> str:
    """Convert Markdown text into structured Telegram HTML (`ParseMode.HTML`)."""
    if not text:
        return ""

    working = text.replace("\x00", "")
    block_placeholders: list[str] = []
    inline_placeholders: list[str] = []

    def _store_block(match: re.Match[str]) -> str:
        idx = len(block_placeholders)
        block_placeholders.append(_render_code_block(match.group(1), match.group(2)))
        return f"\x00BLOCK{idx}\x00"

    working = _FENCED_BLOCK_RE.sub(_store_block, working)
    working = _UNCLOSED_FENCE_RE.sub(_store_block, working)

    def _store_inline(match: re.Match[str]) -> str:
        idx = len(inline_placeholders)
        inline_placeholders.append(f"<code>{html.escape(match.group(1), quote=False)}</code>")
        return f"\x00CODE{idx}\x00"

    working = _INLINE_CODE_RE.sub(_store_inline, working)

    escaped = html.escape(working, quote=False)
    lines = escaped.splitlines()

    out_lines: list[str] = []
    quote_buf: list[str] = []

    def _flush_quote() -> None:
        if quote_buf:
            out_lines.append("<blockquote>" + "\n".join(quote_buf) + "</blockquote>")
            quote_buf.clear()

    def _ensure_leading_gap() -> None:
        if out_lines and out_lines[-1] != "":
            out_lines.append("")

    i = 0
    n = len(lines)
    while i < n:
        raw_line = lines[i]

        # Detect Markdown table: header row + separator row.
        if (
            "|" in raw_line
            and (i + 1) < n
            and _TABLE_SEP_RE.match(lines[i + 1])
        ):
            _flush_quote()
            table_buf = [raw_line, lines[i + 1]]
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                table_buf.append(lines[i])
                i += 1
            _ensure_leading_gap()
            out_lines.append(_format_table_block(table_buf))
            continue

        bq_match = _BLOCKQUOTE_RE.match(raw_line)
        if bq_match:
            quote_buf.append(_format_inline(bq_match.group(1)))
            i += 1
            continue
        _flush_quote()

        if _HR_RE.match(raw_line):
            out_lines.append("────────────")
            i += 1
            continue

        h_match = _HEADING_RE.match(raw_line)
        if h_match:
            level = len(h_match.group(1))
            inner = _format_inline(h_match.group(2).strip())
            bold_inner = _wrap_bold(inner)
            _ensure_leading_gap()
            if level == 1:
                out_lines.append(f"▎{bold_inner}")
                out_lines.append("────────────")
            elif level == 2:
                out_lines.append(f"▎{bold_inner}")
            else:
                out_lines.append(f"▸ {bold_inner}")
            i += 1
            continue

        b_match = _BULLET_RE.match(raw_line)
        if b_match:
            indent, item = b_match.group(1), b_match.group(2)
            out_lines.append(f"{indent}· {_format_inline(item)}")
            i += 1
            continue

        out_lines.append(_format_inline(raw_line))
        i += 1

    _flush_quote()

    # Collapse excessive consecutive blank lines to keep vertical rhythm crisp.
    compact_lines: list[str] = []
    blank_run = 0
    for ln in out_lines:
        if ln == "":
            blank_run += 1
            if blank_run <= 1:
                compact_lines.append(ln)
        else:
            blank_run = 0
            compact_lines.append(ln)

    result = "\n".join(compact_lines).strip()

    for idx, snippet in enumerate(inline_placeholders):
        result = result.replace(f"\x00CODE{idx}\x00", snippet)
    for idx, block in enumerate(block_placeholders):
        result = result.replace(f"\x00BLOCK{idx}\x00", block)

    return result


def split_markdown_chunks(text: str, max_len: int = 3400) -> list[str]:
    """Split Markdown text into chunks while keeping fenced code blocks balanced."""
    if not text:
        return ["(无输出)"]
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    open_fence_lang: str | None = None

    def _flush() -> None:
        nonlocal buf_len
        if not buf:
            return
        chunk_text = "\n".join(buf)
        if open_fence_lang is not None:
            chunk_text += "\n```"
        chunks.append(chunk_text)
        buf.clear()
        buf_len = 0
        if open_fence_lang is not None:
            reopen = f"```{open_fence_lang}"
            buf.append(reopen)
            buf_len = len(reopen) + 1

    lines = text.splitlines()
    total_lines = len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        is_fence = stripped.startswith("```")

        # Keep short fenced code blocks intact on the next chunk instead of splitting mid-block.
        if is_fence and open_fence_lang is None and buf:
            block_len = len(line) + 1
            closed = False
            for lookahead in range(idx + 1, total_lines):
                block_len += len(lines[lookahead]) + 1
                if lines[lookahead].strip().startswith("```"):
                    closed = True
                    break
                if block_len > max_len:
                    break
            if closed and block_len <= max_len and (buf_len + block_len) > max_len:
                _flush()

        if buf and (buf_len + len(line) + 1) > max_len:
            _flush()

        if len(line) > max_len:
            if buf:
                _flush()
            for pos in range(0, len(line), max_len):
                part = line[pos : pos + max_len]
                buf.append(part)
                buf_len += len(part) + 1
                if pos + max_len < len(line):
                    _flush()
        else:
            buf.append(line)
            buf_len += len(line) + 1

        if is_fence:
            if open_fence_lang is None:
                open_fence_lang = stripped[3:].strip()
            else:
                open_fence_lang = None

    if buf:
        chunk_text = "\n".join(buf)
        if open_fence_lang is not None:
            chunk_text += "\n```"
        chunks.append(chunk_text)

    return chunks or ["(无输出)"]
