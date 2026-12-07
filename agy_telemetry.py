"""Telemetry readers, CLI output parsers, and structured Telegram HTML card builders."""

from __future__ import annotations

import html
import json
import logging
import os
import re
import shlex
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from stream_parser import StreamState

logger = logging.getLogger("agy-telegram-bot")

AGY_BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
_TELEMETRY_CACHE_MAX = 64
_CONTEXT_STATS_CACHE: dict[str, tuple[int, int, "ContextStats | None"]] = {}
_SESSION_SUMMARY_CACHE: dict[str, tuple[int, int, "SessionSummary"]] = {}

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
MODEL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{1,63}$")
USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
SHELL_META_RE = re.compile(r"(?:&&|\|\||[;|><`\n]|\$\()")

MODEL_HEADER_WORDS = frozenset(
    {
        "slug",
        "id",
        "model",
        "models",
        "name",
        "display",
        "display name",
        "model id",
        "model slug",
        "available models",
        "alias",
        "aliases",
        "provider",
        "tier",
        "status",
    }
)
MODEL_STATUS_WORDS = frozenset(
    {
        "*",
        "default",
        "current",
        "active",
        "available",
        "recommended",
        "enabled",
        "yes",
        "no",
        "true",
        "false",
    }
)
TRUSTED_SYSTEM_BIN_DIRS = frozenset(
    {
        "/bin",
        "/usr/bin",
        "/sbin",
        "/usr/sbin",
        "/usr/local/bin",
        "/usr/local/sbin",
    }
)
TRUSTED_SYSTEM_TARGET_PREFIXES: tuple[str, ...] = (
    "/bin/",
    "/usr/bin/",
    "/sbin/",
    "/usr/sbin/",
    "/usr/local/bin/",
    "/usr/local/sbin/",
    "/lib/",
    "/usr/lib/",
    "/usr/libexec/",
)
SAFE_SESSION_BINARIES = frozenset(
    {
        "ls",
        "pwd",
        "whoami",
        "id",
        "groups",
        "uname",
        "uptime",
        "df",
        "du",
        "free",
        "ps",
        "pgrep",
        "lscpu",
        "lsmem",
        "lsblk",
        "lspci",
        "lsusb",
        "lsof",
        "ss",
        "netstat",
        "cat",
        "head",
        "tail",
        "wc",
        "nl",
        "file",
        "stat",
        "readlink",
        "realpath",
        "basename",
        "dirname",
        "which",
        "whereis",
        "grep",
        "egrep",
        "fgrep",
        "diff",
        "cmp",
        "md5sum",
        "sha1sum",
        "sha256sum",
        "b2sum",
        "cut",
        "tr",
    }
)
SAFE_SESSION_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "systemctl": frozenset(
        {
            "status",
            "is-active",
            "is-enabled",
            "list-units",
            "list-unit-files",
            "list-timers",
            "show",
        }
    ),
}


@dataclass
class ChatConfig:
    conversation_id: str | None = None
    workdir: str = ""
    model: str = ""
    effort: str = ""
    mode: str = "accept-edits"
    sandbox: bool = True
    skip_permissions: bool = False
    verbose: bool = False


@dataclass
class CreditsInfo:
    remaining_credits: int | float | None = None
    upgrade_uri: str = ""
    logged_in: bool = False
    error: str = ""


@dataclass
class ModelVariant:
    slug: str
    label: str
    tier: str
    tier_short: str
    tier_display: str


@dataclass
class ModelFamily:
    key: str
    name: str
    variants: list[ModelVariant]
    uses_effort_flag: bool = False


@dataclass
class ContextStats:
    conversation_id: str
    last_model: str = ""
    last_input_tokens: int = 0
    last_cache_read_tokens: int = 0
    last_output_tokens: int = 0
    total_input_tokens: int = 0
    total_cache_read_tokens: int = 0
    total_output_tokens: int = 0
    user_turns: int = 0
    model_calls: int = 0
    checkpoints: int = 0
    compacted_after_last_call: bool = False
    pre_compact_context_tokens: int = 0
    last_checkpoint_tokens: int = 0
    last_turn_error: str = ""

    @property
    def context_tokens(self) -> int:
        return self.last_input_tokens + self.last_cache_read_tokens

    @property
    def cache_hit_ratio(self) -> float:
        total = self.context_tokens
        return (self.last_cache_read_tokens / total) if total > 0 else 0.0


@dataclass
class SessionSummary:
    conversation_id: str
    updated_ts: float
    first_prompt: str = ""
    last_prompt: str = ""
    last_model: str = ""
    context_tokens: int = 0
    user_turns: int = 0


@dataclass
class MemoryRuleEntry:
    name: str
    path: str
    size_bytes: int
    headings: list[str]
    body: str


@dataclass
class SkillEntry:
    name: str
    description: str
    path: str


@dataclass
class MemorySnapshot:
    rules: list[MemoryRuleEntry]
    skills: list[SkillEntry]


def _h(text: Any) -> str:
    """Escape text for Telegram HTML parse mode."""
    return html.escape(str(text), quote=False)


def _clip_for_html_pre(raw_text: str, max_escaped_len: int) -> str:
    """Escape text for HTML <pre><code> while guaranteeing escaped length <= max_escaped_len."""
    escaped = _h(raw_text)
    if len(escaped) <= max_escaped_len:
        return escaped
    suffix = "\n…（内容较长已截断）"
    target = max(40, max_escaped_len - len(suffix))
    lo, hi = 0, min(len(raw_text), target)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(_h(raw_text[:mid])) <= target:
            lo = mid
        else:
            hi = mid - 1
    return _h(raw_text[:lo].rstrip()) + suffix


def _format_quota_bar(fraction: float, width: int = 10) -> str:
    clamped = max(0.0, min(1.0, float(fraction)))
    filled = round(clamped * width)
    pct = round(clamped * 100)
    return f"{'▰' * filled}{'▱' * (width - filled)} {pct}%"


def _context_usage_icon(ratio: float) -> str:
    if ratio >= 0.8:
        return "🔴"
    if ratio >= 0.5:
        return "🟡"
    return "🟢"


def _format_reset_time(iso_str: str | None, now: datetime | None = None) -> str:
    if not iso_str or not isinstance(iso_str, str):
        return ""
    raw = iso_str.strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw
    local_dt = dt.astimezone()
    ref = now if now is not None else datetime.now(timezone.utc)
    delta_secs = int((dt - ref).total_seconds())
    if delta_secs <= 0:
        countdown = "即将/已重置"
    else:
        days, rem = divmod(delta_secs, 86400)
        hours, rem = divmod(rem, 3600)
        minutes = rem // 60
        parts: list[str] = []
        if days:
            parts.append(f"{days}天")
        if hours:
            parts.append(f"{hours}小时")
        if not days and minutes:
            parts.append(f"{minutes}分钟")
        countdown = ("".join(parts) or "<1分钟") + "后重置"
    return f"{local_dt.strftime('%m-%d %H:%M')}（{countdown}）"


def format_tokens(count: int) -> str:
    n = max(0, int(count))
    if n == 1_048_576:
        return "1M"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def estimate_context_window(model: str) -> int:
    m = (model or "").strip().lower()
    if "1m" in m or "gemini" in m:
        return 1_048_576
    if "claude" in m:
        return 200_000
    if "gpt-5" in m:
        return 400_000
    if "gpt-" in m or m.startswith(("o1", "o3", "o4")):
        return 200_000
    return 1_048_576


def _extract_prompt_preview(raw_content: str, max_len: int = 36) -> str:
    if not raw_content:
        return ""
    match = USER_REQUEST_RE.search(raw_content)
    text = match.group(1) if match else raw_content
    text = " ".join(text.split()).strip()
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


def format_credits_value(value: int | float | None) -> str:
    if value is None:
        return "未知"
    if isinstance(value, float) and not value.is_integer():
        return f"{value:.2f}"
    return f"{int(value):,}"


def parse_agy_credits_output(raw_text: str) -> CreditsInfo:
    """Parse `agy -p /credits --output-format json` (or plain text fallback)."""
    cleaned = ANSI_ESCAPE_RE.sub("", raw_text or "").strip()
    if not cleaned:
        return CreditsInfo(error="空输出")

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        data = None

    if isinstance(data, dict):
        status = str(data.get("status") or "").upper()
        cmd_data = (
            (data.get("command") or {}).get("data")
            if isinstance(data.get("command"), dict)
            else None
        )
        rem = cmd_data.get("remaining_credits") if isinstance(cmd_data, dict) else None
        uri = str(cmd_data.get("upgrade_uri") or "").strip() if isinstance(cmd_data, dict) else ""
        if isinstance(rem, (int, float)):
            return CreditsInfo(
                remaining_credits=rem,
                upgrade_uri=uri,
                logged_in=(status in ("", "SUCCESS")),
            )
        if status == "SUCCESS":
            return CreditsInfo(logged_in=True, upgrade_uri=uri)
        err = str(data.get("error") or data.get("message") or "").strip()
        return CreditsInfo(logged_in=False, error=err or f"status={status or 'UNKNOWN'}")

    # Plain text fallback (e.g. "Remaining credits\t0\nUpgrade\thttps://...")
    rem_match = re.search(r"remaining\s+credits\s*[:\t ]\s*([0-9]+(?:\.[0-9]+)?)", cleaned, re.I)
    uri_match = re.search(r"(https?://\S+)", cleaned)
    if rem_match:
        val_str = rem_match.group(1)
        val: int | float = float(val_str) if "." in val_str else int(val_str)
        return CreditsInfo(
            remaining_credits=val,
            upgrade_uri=uri_match.group(1) if uri_match else "",
            logged_in=True,
        )
    return CreditsInfo(logged_in=False, error=cleaned[:200])


def _build_usage_credits_block(credits_info: CreditsInfo | None) -> str:
    if credits_info is None or credits_info.remaining_credits is None:
        return ""
    credits_str = format_credits_value(credits_info.remaining_credits)
    line = f"<b>AI Credits</b>  <code>{credits_str}</code>"
    if credits_info.upgrade_uri:
        line += f'  ·  <a href="{_h(credits_info.upgrade_uri)}">升级套餐</a>'
    return f"<blockquote>{line}</blockquote>"


def format_agy_usage_output(
    raw_text: str,
    now: datetime | None = None,
    credits_info: CreditsInfo | None = None,
) -> str:
    """Format `agy usage --json` (or plain text fallback) as a structured Telegram HTML card."""
    cleaned = ANSI_ESCAPE_RE.sub("", raw_text or "").strip()
    if not cleaned:
        return "▎<b>账号剩余额度</b>\n\n❌ 未获取到额度信息。"

    ref_now = now if now is not None else datetime.now(timezone.utc)
    local_now = ref_now.astimezone().strftime("%H:%M:%S")
    credits_block = _build_usage_credits_block(credits_info)

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        parts = ["▎<b>账号剩余额度</b>"]
        if credits_block:
            parts.append(credits_block)
        parts.append(f"<pre><code>{_clip_for_html_pre(cleaned, 3400)}</code></pre>")
        parts.append(f"<i>更新于 {local_now}</i>")
        return "\n\n".join(parts)

    if not isinstance(data, dict):
        parts = ["▎<b>账号剩余额度</b>"]
        if credits_block:
            parts.append(credits_block)
        parts.append(f"<pre><code>{_clip_for_html_pre(cleaned, 3400)}</code></pre>")
        parts.append(f"<i>更新于 {local_now}</i>")
        return "\n\n".join(parts)

    cmd_data = (
        (data.get("command") or {}).get("data")
        if isinstance(data.get("command"), dict)
        else None
    )
    groups = cmd_data.get("groups") if isinstance(cmd_data, dict) else None

    if isinstance(groups, list) and groups:
        window_labels = {
            "weekly": "每周额度",
            "5h": "5小时额度",
            "daily": "每日额度",
        }
        sections: list[str] = ["▎<b>账号剩余额度</b>"]
        if credits_block:
            sections.append(credits_block)
        for group in groups:
            if not isinstance(group, dict):
                continue
            g_name = str(group.get("name") or "未命名分组").strip()
            block_lines = [f"<b>{_h(g_name)}</b>"]

            desc = str(group.get("description") or "").strip()
            if desc.lower().startswith("models within this group:"):
                models_part = desc.split(":", 1)[1].strip()
                if models_part:
                    block_lines.append(f"<i>{_h(models_part)}</i>")

            buckets = group.get("buckets")
            if isinstance(buckets, list) and buckets:
                block_lines.append("")
                for bucket in buckets:
                    if not isinstance(bucket, dict):
                        continue
                    win = str(bucket.get("window") or "").lower()
                    b_label = window_labels.get(win) or str(bucket.get("name") or win or "额度")
                    if bucket.get("disabled"):
                        block_lines.append(
                            f"· {_h(b_label)}  ⏸️ <i>暂不可用（主额度已用尽）</i>"
                        )
                        continue

                    frac = bucket.get("remaining_fraction")
                    if isinstance(frac, (int, float)):
                        bar = _format_quota_bar(frac)
                        icon = "🟢" if frac >= 0.5 else ("🟡" if frac > 0.15 else "🔴")
                        reset_str = _format_reset_time(bucket.get("reset_time"), now=ref_now)
                        line = f"· {_h(b_label)}  {icon} <code>{bar}</code>"
                        if reset_str:
                            line += f"\n  <i>重置 {_h(reset_str)}</i>"
                        block_lines.append(line)
                    else:
                        block_lines.append(f"· {_h(b_label)}  <i>未知</i>")
            block_html = "<blockquote>" + "\n".join(block_lines) + "</blockquote>"
            cur_len = sum(len(s) + 2 for s in sections)
            if cur_len + len(block_html) > 3850:
                sections.append("<i>…其余模型分组已省略</i>")
                break
            sections.append(block_html)

        sections.append(f"<i>更新于 {local_now}</i>")
        return "\n\n".join(sections)

    resp = data.get("response")
    if isinstance(resp, str) and resp.strip():
        parts = ["▎<b>账号剩余额度</b>"]
        if credits_block:
            parts.append(credits_block)
        parts.append(f"<pre><code>{_clip_for_html_pre(resp.strip(), 3400)}</code></pre>")
        parts.append(f"<i>更新于 {local_now}</i>")
        return "\n\n".join(parts)

    parts = ["▎<b>账号剩余额度</b>"]
    if credits_block:
        parts.append(credits_block)
    parts.append(f"<pre><code>{_clip_for_html_pre(cleaned, 3400)}</code></pre>")
    parts.append(f"<i>更新于 {local_now}</i>")
    return "\n\n".join(parts)


def _looks_like_model_slug(token: str) -> bool:
    tok = token.strip("`()[]'\",:")
    if not tok or tok.lower() in MODEL_HEADER_WORDS or tok.lower() in MODEL_STATUS_WORDS:
        return False
    if tok.startswith(("http://", "https://", "/")):
        return False
    if not MODEL_SLUG_RE.fullmatch(tok):
        return False
    if tok.isdigit() or tok.replace(".", "", 1).isdigit():
        return False
    if "-" in tok:
        return any(ch.isalpha() for ch in tok)
    return tok.startswith(
        ("gemini", "claude", "gpt", "o1", "o3", "o4", "deepseek", "qwen", "llama", "mistral")
    )


def parse_env_models(raw: str) -> list[tuple[str, str]]:
    """Parse optional AGY_MODELS env var (comma/newline separated `slug` or `slug=label`)."""
    results: list[tuple[str, str]] = []
    seen: set[str] = set()
    for part in re.split(r"[,\n]+", raw or ""):
        entry = part.strip()
        if not entry:
            continue
        if "=" in entry:
            slug, label = entry.split("=", 1)
            slug = slug.strip()
            label = label.strip() or slug
        else:
            slug = entry
            label = entry
        if slug and slug not in seen:
            seen.add(slug)
            results.append((slug, label))
    return results


def parse_agy_models_output(raw: str) -> list[tuple[str, str]]:
    """Parse model `(slug, label)` pairs from `agy models` (JSON or text/table output)."""
    cleaned = ANSI_ESCAPE_RE.sub("", raw or "").strip()
    if not cleaned:
        return []

    results: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(slug: str, label: str) -> None:
        s = slug.strip("`()[]'\",:")
        lbl = label.strip() or s
        if s and s not in seen:
            seen.add(s)
            results.append((s, lbl))

    if cleaned.startswith(("[", "{")):
        try:
            payload = json.loads(cleaned)
        except json.JSONDecodeError:
            payload = None
        if payload is not None:
            items: Any = payload
            if isinstance(payload, dict):
                for key in ("models", "items", "data", "available_models"):
                    if isinstance(payload.get(key), list):
                        items = payload[key]
                        break
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str) and item.strip():
                        _add(item.strip(), item.strip())
                    elif isinstance(item, dict):
                        slug = (
                            item.get("slug")
                            or item.get("id")
                            or item.get("model")
                            or item.get("name")
                        )
                        label = (
                            item.get("display_name")
                            or item.get("displayName")
                            or item.get("label")
                            or item.get("title")
                            or item.get("name")
                            or slug
                        )
                        if isinstance(slug, str) and slug.strip():
                            _add(slug, str(label) if label else slug)
                if results:
                    return results

    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line or all(ch in "-=_─━═+|:\t " for ch in line):
            continue
        line = re.sub(r"^(?:[*•✓✔→>]+|-\s+)\s*", "", line).strip()
        if not line:
            continue

        if "|" in line:
            cols = [c.strip() for c in line.strip("|").split("|") if c.strip()]
        else:
            cols = [c.strip() for c in re.split(r"\s{2,}|\t+", line) if c.strip()]
        if not cols:
            continue
        if cols[0].lower().rstrip(":") in MODEL_HEADER_WORDS:
            continue

        slug = ""
        label = ""

        if len(cols) >= 2:
            slug_idx = -1
            for idx, col in enumerate(cols):
                if _looks_like_model_slug(col):
                    slug = col.strip("`()[]'\",:")
                    slug_idx = idx
                    break
            if not slug:
                for idx, col in enumerate(cols):
                    for paren in reversed(re.findall(r"\(([^()]+)\)", col)):
                        if _looks_like_model_slug(paren):
                            slug = paren.strip("`()[]'\",:")
                            slug_idx = idx
                            break
                    if slug:
                        break
            if slug:
                for idx, col in enumerate(cols):
                    if idx == slug_idx:
                        continue
                    cleaned_col = col.replace(f"({slug})", "").strip()
                    if cleaned_col and cleaned_col.lower() not in MODEL_STATUS_WORDS:
                        label = cleaned_col
                        break
                if not label and slug_idx >= 0:
                    stripped_same = cols[slug_idx].replace(f"({slug})", "").strip()
                    label = stripped_same or slug
                _add(slug, label or slug)
                continue

        single = cols[0]
        match = re.match(r"^(\S+)\s*(?:[-—–:]|\s+)\s*(.+)$", single)
        if match and _looks_like_model_slug(match.group(1)):
            _add(match.group(1), match.group(2).strip(" -—–:"))
            continue

        for paren in reversed(re.findall(r"\(([^()]+)\)", single)):
            if _looks_like_model_slug(paren):
                slug = paren.strip("`()[]'\",:")
                label = single.replace(f"({paren})", "").strip() or slug
                _add(slug, label)
                break
        else:
            if _looks_like_model_slug(single):
                _add(single, single)

    return results


_EFFORT_SLUG_SUFFIX_RE = re.compile(
    r"^(?P<base>.+)-(?P<tier>minimal|low|medium|med|high|xhigh|extra-high|max)$"
)
_LABEL_TIER_SUFFIX_RE = re.compile(
    r"\s*(?:"
    r"\((?:minimal|low|medium|med|high|xhigh|extra[\s-]?high|max|thinking)\)"
    r"|\[(?:minimal|low|medium|med|high|xhigh|extra[\s-]?high|max|thinking)\]"
    r"|[-–—]\s*(?:minimal|low|medium|med|high|xhigh|extra[\s-]?high|max|thinking)"
    r")\s*$",
    re.IGNORECASE,
)

EFFORT_TIER_META: dict[str, tuple[int, str, str]] = {
    "standard": (0, "标准", "标准"),
    "minimal": (1, "Minimal", "Minimal · 极简"),
    "low": (2, "Low", "Low · 轻量"),
    "med": (3, "Medium", "Medium · 均衡"),
    "medium": (3, "Medium", "Medium · 均衡"),
    "high": (4, "High", "High · 高推理"),
    "extra-high": (5, "XHigh", "XHigh · 极限"),
    "xhigh": (5, "XHigh", "XHigh · 极限"),
    "max": (6, "Max", "Max · 满血"),
    "thinking": (7, "Thinking", "Thinking · 深度思考"),
}

EFFORT_FLAG_OPTIONS: tuple[tuple[str, str, str], ...] = (
    ("", "默认", "默认强度"),
    ("low", "Low", "Low · 轻量"),
    ("medium", "Medium", "Medium · 均衡"),
    ("high", "High", "High · 高推理"),
    ("max", "Max", "Max · 满血"),
)


def has_explicit_effort_suffix(slug: str) -> bool:
    return bool(_EFFORT_SLUG_SUFFIX_RE.match((slug or "").strip().lower()))


def _humanize_family_slug(base_slug: str) -> str:
    parts = base_slug.replace("_", "-").split("-")
    words: list[str] = []
    for p in parts:
        if not p:
            continue
        low = p.lower()
        if low == "gpt":
            words.append("GPT")
        elif low.startswith(("o1", "o3", "o4")) and len(low) <= 3:
            words.append(low.upper())
        elif any(ch.isalpha() for ch in p):
            words.append(p.capitalize())
        else:
            words.append(p)
    return " ".join(words) or base_slug


def group_models_by_family(models: list[tuple[str, str]]) -> list[ModelFamily]:
    """Group `(slug, label)` pairs into base model families with ordered effort variants."""
    raw_slugs = {s.lower() for s, _ in models}
    families_by_key: dict[str, ModelFamily] = {}
    order: list[str] = []

    for slug, label in models:
        s_low = slug.lower()
        m = _EFFORT_SLUG_SUFFIX_RE.match(s_low)
        if m:
            base_key = slug[: len(m.group("base"))]
            tier = m.group("tier").lower()
        elif s_low.endswith("-thinking") and s_low[: -len("-thinking")] in raw_slugs:
            base_key = slug[: -len("-thinking")]
            tier = "thinking"
        else:
            base_key = slug
            tier = "standard"

        _, tier_short, tier_display = EFFORT_TIER_META.get(
            tier, (99, tier.capitalize(), tier.capitalize())
        )

        if label and label.lower() != s_low:
            fam_name = _LABEL_TIER_SUFFIX_RE.sub("", label).strip() or label
        else:
            fam_name = (
                _humanize_family_slug(base_key) if tier != "standard" else label or slug
            )

        key_norm = base_key.lower()
        if key_norm not in families_by_key:
            families_by_key[key_norm] = ModelFamily(
                key=base_key,
                name=fam_name,
                variants=[],
            )
            order.append(key_norm)

        families_by_key[key_norm].variants.append(
            ModelVariant(
                slug=slug,
                label=label or slug,
                tier=tier,
                tier_short=tier_short,
                tier_display=tier_display,
            )
        )

    result: list[ModelFamily] = []
    for key_norm in order:
        fam = families_by_key[key_norm]
        fam.variants.sort(key=lambda v: EFFORT_TIER_META.get(v.tier, (99, "", ""))[0])
        if len(fam.variants) == 1 and fam.variants[0].tier == "standard":
            fam.uses_effort_flag = True
        result.append(fam)
    return result


def _is_trusted_resolved_target(resolved: Path) -> bool:
    """Return True if a fully resolved executable path resides inside trusted system read-only trees."""
    resolved_str = str(resolved)
    return resolved_str.startswith(TRUSTED_SYSTEM_TARGET_PREFIXES)


def _is_trusted_executable_path(raw_cmd: str) -> bool:
    """Validate that an absolute command path points to an existing trusted root-owned system executable."""
    if not raw_cmd.startswith("/"):
        return False
    if ".." in raw_cmd.split("/"):
        return False
    norm_path = Path(os.path.normpath(raw_cmd))
    if str(norm_path.parent) not in TRUSTED_SYSTEM_BIN_DIRS:
        return False
    try:
        resolved = norm_path.resolve(strict=True)
    except OSError:
        return False
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        return False
    if not _is_trusted_resolved_target(resolved):
        return False
    try:
        st = resolved.stat()
        if st.st_uid != 0 or (st.st_mode & 0o022):
            return False
    except OSError:
        return False
    return True


def _resolve_trusted_command_path(
    raw_cmd: str, path_env: str | None = None
) -> Path | None:
    """Resolve the exact executable that POSIX PATH lookup would run and verify it is trusted."""
    if not raw_cmd or "=" in raw_cmd:
        return None
    if "/" in raw_cmd:
        return Path(os.path.normpath(raw_cmd)) if _is_trusted_executable_path(raw_cmd) else None

    effective_path = os.environ.get("PATH", "") if path_env is None else path_env
    if not effective_path:
        return None

    for entry in effective_path.split(os.pathsep):
        # Empty segment or relative PATH entry (e.g. "." or "") can resolve inside cwd -> unsafe
        if not entry or not entry.startswith("/"):
            return None
        candidate = Path(entry) / raw_cmd
        if candidate.is_file() and os.access(candidate, os.X_OK):
            # First executable hit in PATH is what the shell will run; reject if untrusted
            if _is_trusted_executable_path(str(candidate)):
                return candidate
            return None
    return None


def _has_unsafe_read_only_args(exe_low: str, args: list[str]) -> bool:
    """Reject flags/arguments that write files, mutate state, or spawn external commands."""
    if exe_low == "journalctl":
        return any(
            t.startswith(
                (
                    "--vacuum",
                    "--rotate",
                    "--flush",
                    "--relinquish",
                    "--sync",
                    "--setup-keys",
                    "--update-catalog",
                )
            )
            for t in args
        )
    if exe_low == "ss":
        for t in args:
            if t == "--kill" or t.startswith("--kill="):
                return True
            if t.startswith("-") and not t.startswith("--") and "K" in t[1:]:
                return True
        return False
    if exe_low == "systemctl":
        return any(
            t in ("-H", "--host", "-M", "--machine")
            or t.startswith(("--host=", "--machine="))
            for t in args
        )
    return False


def approval_command_key(
    command: str,
    bypass_sandbox: bool = False,
    *,
    path_env: str | None = None,
) -> str | None:
    """Return a session-allowlist key ONLY for strictly read-only system commands; None forces per-call approval."""
    text = (command or "").strip()
    if not text or bypass_sandbox or SHELL_META_RE.search(text):
        return None
    try:
        tokens = shlex.split(text)
    except ValueError:
        return None
    if not tokens:
        return None
    raw_cmd = tokens[0]
    resolved_exec = _resolve_trusted_command_path(raw_cmd, path_env=path_env)
    if resolved_exec is None:
        return None
    exe_low = resolved_exec.name.lower()
    if not exe_low:
        return None
    args = tokens[1:]
    if _has_unsafe_read_only_args(exe_low, args):
        return None
    if exe_low == "journalctl":
        return "journalctl"
    if exe_low in SAFE_SESSION_SUBCOMMANDS:
        if len(tokens) >= 2 and not tokens[1].startswith("-"):
            sub = tokens[1].lower()
            if sub in SAFE_SESSION_SUBCOMMANDS[exe_low]:
                return f"{exe_low} {sub}"
        return None
    if exe_low in SAFE_SESSION_BINARIES:
        return exe_low
    return None


def read_context_stats(
    conversation_id: str | None, brain_dir: Path | None = None
) -> ContextStats | None:
    """Read token/context telemetry from Antigravity's local transcript.jsonl."""
    cid = (conversation_id or "").strip()
    if not cid or "/" in cid or "\\" in cid or ".." in cid:
        return None
    root = brain_dir if brain_dir is not None else AGY_BRAIN_DIR
    transcript_path = root / cid / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        st = transcript_path.stat()
    except OSError:
        return None

    cache_key = str(transcript_path)
    cached = _CONTEXT_STATS_CACHE.get(cache_key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return replace(cached[2]) if cached[2] is not None else None

    stats = ContextStats(conversation_id=cid)
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue

                step_type = str(entry.get("type") or "").upper()
                step_status = str(entry.get("status") or "").upper()
                if step_type == "USER_INPUT":
                    stats.user_turns += 1
                    stats.last_turn_error = ""
                    continue

                if step_status in ("ERROR", "CANCELLED", "CANCELED"):
                    err_val = entry.get("error") or entry.get("message")
                    if isinstance(err_val, str) and err_val.strip():
                        stats.last_turn_error = err_val.strip()
                elif (
                    step_status == "DONE"
                    and step_type in ("PLANNER_RESPONSE", "AGENT_RESPONSE", "CHECKPOINT")
                ):
                    stats.last_turn_error = ""

                inp = entry.get("input_tokens")
                cache = entry.get("cache_read_tokens")
                out = entry.get("output_tokens")
                has_tokens = any(isinstance(v, (int, float)) for v in (inp, cache, out))

                if step_type == "CHECKPOINT":
                    inp_i = int(inp) if isinstance(inp, (int, float)) else 0
                    cache_i = int(cache) if isinstance(cache, (int, float)) else 0
                    out_i = int(out) if isinstance(out, (int, float)) else 0
                    stats.checkpoints += 1
                    stats.total_input_tokens += inp_i
                    stats.total_cache_read_tokens += cache_i
                    stats.total_output_tokens += out_i
                    prev_ctx = stats.context_tokens or (inp_i + cache_i)
                    if prev_ctx > 0:
                        stats.pre_compact_context_tokens = prev_ctx
                    summary_tokens = out_i
                    if summary_tokens <= 0:
                        content_str = str(entry.get("content") or "")
                        if content_str:
                            summary_tokens = max(1, len(content_str) // 4)
                    stats.last_checkpoint_tokens = summary_tokens
                    if summary_tokens > 0:
                        stats.last_input_tokens = summary_tokens
                        stats.last_cache_read_tokens = 0
                        stats.last_output_tokens = out_i
                    stats.compacted_after_last_call = True
                    continue

                if has_tokens:
                    inp_i = int(inp) if isinstance(inp, (int, float)) else 0
                    cache_i = int(cache) if isinstance(cache, (int, float)) else 0
                    out_i = int(out) if isinstance(out, (int, float)) else 0
                    stats.model_calls += 1
                    stats.last_input_tokens = inp_i
                    stats.last_cache_read_tokens = cache_i
                    stats.last_output_tokens = out_i
                    stats.total_input_tokens += inp_i
                    stats.total_cache_read_tokens += cache_i
                    stats.total_output_tokens += out_i
                    stats.compacted_after_last_call = False
                    model_val = entry.get("model")
                    if isinstance(model_val, str) and model_val.strip():
                        stats.last_model = model_val.strip()
    except OSError as exc:
        logger.debug("Failed to read transcript %s: %s", transcript_path, exc)
        return None

    result = (
        stats
        if (stats.model_calls > 0 or stats.user_turns > 0 or stats.checkpoints > 0)
        else None
    )
    if len(_CONTEXT_STATS_CACHE) >= _TELEMETRY_CACHE_MAX and cache_key not in _CONTEXT_STATS_CACHE:
        _CONTEXT_STATS_CACHE.pop(next(iter(_CONTEXT_STATS_CACHE)), None)
    _CONTEXT_STATS_CACHE[cache_key] = (
        st.st_mtime_ns,
        st.st_size,
        replace(result) if result is not None else None,
    )
    return result


def list_recent_sessions(
    limit: int = 8, brain_dir: Path | None = None
) -> list[SessionSummary]:
    """Scan local Antigravity brain directory and return recent sessions sorted by mtime desc."""
    root = brain_dir if brain_dir is not None else AGY_BRAIN_DIR
    if not root.is_dir():
        return []

    candidates: list[tuple[float, int, int, str, Path]] = []
    try:
        for child in root.iterdir():
            if not child.is_dir():
                continue
            transcript = child / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                st = transcript.stat()
            except OSError:
                continue
            candidates.append((st.st_mtime, st.st_mtime_ns, st.st_size, child.name, transcript))
    except OSError as exc:
        logger.debug("Failed to scan brain dir %s: %s", root, exc)
        return []

    candidates.sort(key=lambda item: item[0], reverse=True)
    summaries: list[SessionSummary] = []

    for mtime, mtime_ns, fsize, cid, transcript_path in candidates[: max(1, limit)]:
        cache_key = str(transcript_path)
        cached = _SESSION_SUMMARY_CACHE.get(cache_key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == fsize:
            summaries.append(replace(cached[2], updated_ts=mtime))
            continue

        summary = SessionSummary(conversation_id=cid, updated_ts=mtime)
        try:
            with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(entry, dict):
                        continue

                    step_type = str(entry.get("type") or "").upper()
                    if step_type == "USER_INPUT":
                        summary.user_turns += 1
                        preview = _extract_prompt_preview(str(entry.get("content") or ""))
                        if preview and not preview.startswith("/compact"):
                            if not summary.first_prompt:
                                summary.first_prompt = preview
                            summary.last_prompt = preview
                        continue

                    if step_type == "CHECKPOINT":
                        out = entry.get("output_tokens")
                        if isinstance(out, (int, float)) and int(out) > 0:
                            summary.context_tokens = int(out)
                        continue

                    inp = entry.get("input_tokens")
                    cache = entry.get("cache_read_tokens")
                    if isinstance(inp, (int, float)) or isinstance(cache, (int, float)):
                        inp_i = int(inp) if isinstance(inp, (int, float)) else 0
                        cache_i = int(cache) if isinstance(cache, (int, float)) else 0
                        summary.context_tokens = inp_i + cache_i
                        model_val = entry.get("model")
                        if isinstance(model_val, str) and model_val.strip():
                            summary.last_model = model_val.strip()
        except OSError:
            continue
        if len(_SESSION_SUMMARY_CACHE) >= _TELEMETRY_CACHE_MAX and cache_key not in _SESSION_SUMMARY_CACHE:
            _SESSION_SUMMARY_CACHE.pop(next(iter(_SESSION_SUMMARY_CACHE)), None)
        _SESSION_SUMMARY_CACHE[cache_key] = (mtime_ns, fsize, replace(summary))
        summaries.append(summary)

    return summaries


def format_context_report(cfg: ChatConfig, stats: ContextStats | None) -> str:
    """Format detailed `/context` dashboard as a structured Telegram HTML card."""
    if not cfg.conversation_id:
        return (
            "▎<b>会话上下文详情</b>\n\n"
            "<blockquote>🟢 <code>▱▱▱▱▱▱▱▱▱▱ 0%</code>\n"
            "新会话（尚未开始对话）</blockquote>\n\n"
            f"· 模型  <code>{_h(cfg.model or '(默认)')}</code>"
        )

    if stats is None or (stats.model_calls == 0 and stats.checkpoints == 0):
        return (
            "▎<b>会话上下文详情</b>\n\n"
            "<blockquote><i>暂无 token 统计记录（发送一条消息后自动更新）</i></blockquote>\n\n"
            f"· 模型  <code>{_h(cfg.model or '(默认)')}</code>\n"
            f"· 会话  <code>{_h(cfg.conversation_id)}</code>"
        )

    active_model = stats.last_model or cfg.model or "(默认)"
    max_tokens = estimate_context_window(active_model)
    used = stats.context_tokens
    ratio = (used / max_tokens) if max_tokens > 0 else 0.0
    bar = _format_quota_bar(ratio)
    icon = _context_usage_icon(ratio)
    cache_pct = round(stats.cache_hit_ratio * 100)
    used_prefix = "~" if stats.compacted_after_last_call else ""

    if stats.compacted_after_last_call:
        pre_str = (
            f"<code>{format_tokens(stats.pre_compact_context_tokens)}</code> → "
            if stats.pre_compact_context_tokens > 0
            else ""
        )
        recent_block = (
            "▸ <b>最近状态（已压缩检查点）</b>\n"
            f"· 📦 {pre_str}摘要 <code>~{format_tokens(used)}</code>\n"
            "· <i>下一条消息发送后将自动校准精确占用</i>\n\n"
        )
    else:
        recent_block = (
            "▸ <b>最近一轮</b>\n"
            f"· 新输入 <code>{format_tokens(stats.last_input_tokens)}</code>  ·  "
            f"缓存 <code>{format_tokens(stats.last_cache_read_tokens)}</code> "
            f"<i>(缓存命中 {cache_pct}%)</i>\n"
            f"· 输出 <code>{format_tokens(stats.last_output_tokens)}</code> tokens\n\n"
        )

    compact_tag = f"  ·  <b>{stats.checkpoints}</b> 次压缩" if stats.checkpoints > 0 else ""
    tip = (
        "⚠️ <i>上下文占用较高，建议点击下方按钮或发送 /compact 保留记忆压缩，或发送 /new 开启新会话</i>"
        if ratio >= 0.7
        else "<i>可点击下方按钮或发送 /compact 保留记忆压缩上下文，或 /new 清空重开</i>"
    )
    return (
        "▎<b>会话上下文详情</b>\n\n"
        f"<blockquote>{icon} <code>{bar}</code>\n"
        f"<b>{used_prefix}{format_tokens(used)} / {format_tokens(max_tokens)}</b> "
        f"<i>({used_prefix}{used:,} / {max_tokens:,} tokens)</i></blockquote>\n\n"
        f"{recent_block}"
        "▸ <b>会话累计</b>\n"
        f"· 模型 <code>{_h(active_model)}</code>\n"
        f"· 交互 <b>{stats.user_turns}</b> 轮提问  ·  <b>{stats.model_calls}</b> 次调用{compact_tag}\n"
        f"· 总量 输入 <code>{format_tokens(stats.total_input_tokens)}</code> · "
        f"缓存 <code>{format_tokens(stats.total_cache_read_tokens)}</code> · "
        f"输出 <code>{format_tokens(stats.total_output_tokens)}</code>\n"
        f"· 会话 <code>{_h(cfg.conversation_id)}</code>\n\n"
        f"{tip}"
    )


def format_resume_report(cfg: ChatConfig, sessions: list[SessionSummary]) -> str:
    """Format `/resume` recent sessions card as structured Telegram HTML."""
    cur_id = cfg.conversation_id or ""
    if not sessions:
        return (
            "▎<b>历史会话列表</b>\n\n"
            "<blockquote><i>未在本机找到历史会话记录</i></blockquote>\n\n"
            "<i>可手动发送 <code>/resume &lt;会话ID&gt;</code> 绑定指定会话</i>"
        )

    lines = ["▎<b>历史会话列表</b>", ""]
    if cur_id:
        lines.append(f"<blockquote>当前会话  <code>{_h(cur_id)}</code></blockquote>")
    else:
        lines.append("<blockquote>当前会话  <i>(新会话)</i></blockquote>")

    lines.append("\n▸ <b>最近会话（点击下方按钮一键切换）</b>")
    for idx, item in enumerate(sessions, start=1):
        dt_str = datetime.fromtimestamp(item.updated_ts).astimezone().strftime("%m-%d %H:%M")
        mark = "✅ " if item.conversation_id == cur_id else ""
        topic = item.last_prompt or item.first_prompt or "(无文本内容)"
        ctx_str = format_tokens(item.context_tokens) if item.context_tokens > 0 else "0"
        short_id = item.conversation_id[:8]
        lines.append(
            f"{idx}. {mark}<b>{_h(topic)}</b>\n"
            f"   <i>{dt_str} · {item.user_turns} 轮 · 上下文 {ctx_str} · </i>"
            f"<code>{_h(short_id)}</code>"
        )

    return "\n".join(lines)


def format_turn_footer(
    stats: ContextStats | None, state: StreamState, fallback_model: str = ""
) -> str:
    """Build a compact 1-line context & latency footer for verbose replies."""
    parts: list[str] = []
    if stats is not None and stats.compacted_after_last_call and stats.context_tokens > 0:
        if stats.pre_compact_context_tokens > 0:
            parts.append(
                f"已压缩 {format_tokens(stats.pre_compact_context_tokens)} → ~{format_tokens(stats.context_tokens)}"
            )
        else:
            parts.append(f"已压缩至摘要 ~{format_tokens(stats.context_tokens)}")
    elif stats is not None and stats.context_tokens > 0:
        active_model = stats.last_model or fallback_model
        max_tokens = estimate_context_window(active_model)
        used = stats.context_tokens
        pct = (used / max_tokens * 100.0) if max_tokens > 0 else 0.0
        cache_pct = round(stats.cache_hit_ratio * 100)
        parts.append(f"上下文 {format_tokens(used)}/{format_tokens(max_tokens)} ({pct:.1f}%)")
        if stats.last_cache_read_tokens > 0:
            parts.append(f"缓存 {cache_pct}%")
    elif state.usage:
        inp = state.usage.get("input_tokens", 0)
        cache = state.usage.get("cache_read_tokens", 0)
        used = inp + cache
        if used > 0:
            max_tokens = estimate_context_window(fallback_model)
            pct = (used / max_tokens * 100.0) if max_tokens > 0 else 0.0
            parts.append(f"上下文 {format_tokens(used)}/{format_tokens(max_tokens)} ({pct:.1f}%)")

    if state.duration_seconds is not None and state.duration_seconds > 0:
        parts.append(f"耗时 {state.duration_seconds:.1f}s")

    if not parts:
        return ""
    return f"\n\n---\n*📊 {' · '.join(parts)}*"


def format_empty_turn_fallback(
    stats: ContextStats | None, state: StreamState
) -> str | None:
    """Build a user-friendly explanation when agy aborts a turn without final response text."""
    raw_err = ((stats.last_turn_error if stats else "") or (state.error_message or "")).strip()
    if raw_err:
        kept_lines = [
            ln
            for ln in raw_err.splitlines()
            if not ln.strip().lower().startswith("do not attempt to circumvent")
        ]
        cleaned_err = "\n".join(kept_lines).strip() or raw_err
        low_err = cleaned_err.lower()
        if "permission check failed" in low_err or "denied permission to run command" in low_err:
            cmd_match = re.search(
                r"denied permission to run command:\s*\n([^\n]+)",
                cleaned_err,
                re.IGNORECASE,
            )
            blocked_cmd = cmd_match.group(1).strip() if cmd_match else ""
            if not blocked_cmd:
                q_match = re.search(r'unsandboxed\s+"([^"]+)"', cleaned_err, re.IGNORECASE)
                if q_match:
                    blocked_cmd = q_match.group(1).strip()
            if blocked_cmd:
                return (
                    "⚠️ **本轮因命令权限策略拦截提前结束**\n\n"
                    "> 官方 `agy` 在后台流模式下拦截了以下非沙箱命令并直接结束了本轮（此前已完成的步骤不受影响），如需执行请在服务器 SSH 终端运行：\n\n"
                    f"```bash\n{blocked_cmd}\n```"
                )
            return (
                "⚠️ **本轮因权限策略拦截提前结束**\n\n"
                f"```text\n{cleaned_err[:800]}\n```"
            )
        return (
            "⚠️ **本轮因步骤异常提前结束**\n\n"
            f"```text\n{cleaned_err[:800]}\n```"
        )

    if stats is None and state.saw_step_error and not state.final_result:
        return "⚠️ **本轮因步骤中断提前结束（未返回文本内容）**"
    return None


def _split_yaml_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Extract simple YAML frontmatter key/value fields and return (meta, body)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text.strip()
    end_idx = -1
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx < 0:
        return {}, text.strip()

    meta: dict[str, str] = {}
    fm_lines = lines[1:end_idx]
    i = 0
    while i < len(fm_lines):
        raw = fm_lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            i += 1
            continue
        key, val = stripped.split(":", 1)
        key = key.strip().lower()
        val = val.strip()
        if val in (">", ">-", "|", "|-"):
            folded: list[str] = []
            i += 1
            while i < len(fm_lines) and (fm_lines[i].startswith((" ", "\t")) or not fm_lines[i].strip()):
                part = fm_lines[i].strip()
                if part:
                    folded.append(part)
                i += 1
            meta[key] = " ".join(folded)
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        meta[key] = val
        i += 1

    body = "\n".join(lines[end_idx + 1 :]).strip()
    return meta, body


def _format_bytes(size: int) -> str:
    n = max(0, int(size))
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


def read_memory_snapshot(
    workdir: str | Path | None = None,
    home_dir: Path | None = None,
) -> MemorySnapshot:
    """Read local rules (`~/.agents/rules/*.md`, `GEMINI.md`) and skills (`SKILL.md`) read-only."""
    home = home_dir if home_dir is not None else Path.home()
    roots: list[Path] = []
    seen_roots: set[str] = set()

    for candidate in (home, Path(workdir) if workdir else None):
        if candidate is None:
            continue
        try:
            resolved = str(candidate.resolve())
        except OSError:
            continue
        if resolved not in seen_roots and candidate.is_dir():
            seen_roots.add(resolved)
            roots.append(candidate)

    rules: list[MemoryRuleEntry] = []
    seen_rule_paths: set[str] = set()
    for root in roots:
        rule_candidates: list[Path] = []
        rules_dir = root / ".agents" / "rules"
        if rules_dir.is_dir():
            try:
                rule_candidates.extend(sorted(rules_dir.glob("*.md")))
            except OSError:
                pass
        for standalone in ("GEMINI.md", "AGENTS.md"):
            p = root / standalone
            if p.is_file():
                rule_candidates.append(p)

        for rpath in rule_candidates:
            try:
                real = str(rpath.resolve())
            except OSError:
                continue
            if real in seen_rule_paths or not rpath.is_file():
                continue
            seen_rule_paths.add(real)
            try:
                raw_text = rpath.read_text(encoding="utf-8", errors="replace")
                size_b = rpath.stat().st_size
            except OSError:
                continue
            _, body = _split_yaml_frontmatter(raw_text)
            headings = [
                re.sub(r"^#{1,3}\s+", "", ln.strip())
                for ln in body.splitlines()
                if ln.strip().startswith("## ")
            ]
            rules.append(
                MemoryRuleEntry(
                    name=rpath.name,
                    path=real,
                    size_bytes=size_b,
                    headings=headings,
                    body=body,
                )
            )

    skills: list[SkillEntry] = []
    seen_skill_names: set[str] = set()
    for root in roots:
        skills_dir = root / ".agents" / "skills"
        if not skills_dir.is_dir():
            continue
        try:
            children = sorted(skills_dir.iterdir())
        except OSError:
            continue
        for child in children:
            skill_file = child / "SKILL.md"
            if not child.is_dir() or not skill_file.is_file():
                continue
            try:
                raw_text = skill_file.read_text(encoding="utf-8", errors="replace")
                real = str(skill_file.resolve())
            except OSError:
                continue
            meta, _ = _split_yaml_frontmatter(raw_text)
            s_name = meta.get("name") or child.name
            if s_name in seen_skill_names:
                continue
            seen_skill_names.add(s_name)
            desc = meta.get("description") or "(无说明)"
            if len(desc) > 96:
                desc = desc[:95] + "…"
            skills.append(SkillEntry(name=s_name, description=desc, path=real))

    return MemorySnapshot(rules=rules, skills=skills)


def format_memory_report(snapshot: MemorySnapshot, view: str = "summary") -> str:
    """Format local long-term memory & skills card as structured Telegram HTML (zero quota)."""
    total_bytes = sum(r.size_bytes for r in snapshot.rules)

    if not snapshot.rules and not snapshot.skills:
        return (
            "▎<b>长期记忆与技能库</b>\n\n"
            "<blockquote><i>暂未检测到本地记忆规则或按需技能</i></blockquote>\n\n"
            "<i>可发送 <code>/learn</code> 沉淀经验，或运行 install-service.sh 初始化模板</i>"
        )

    if view == "full":
        lines = ["▎<b>长期记忆全文</b>", ""]
        if not snapshot.rules:
            lines.append("<blockquote><i>暂无常驻记忆规则文件</i></blockquote>")
        else:
            html_budget = 3800
            used_html_chars = sum(len(ln) + 1 for ln in lines)
            for idx, rule in enumerate(snapshot.rules):
                header_line = (
                    f"▸ <b>{_h(rule.name)}</b> <i>({_format_bytes(rule.size_bytes)})</i>"
                )
                rem = html_budget - used_html_chars - len(header_line) - 32
                if rem < 120:
                    rem_count = len(snapshot.rules) - idx
                    lines.append(f"<i>…其余 {rem_count} 份规则已省略</i>")
                    break
                body = rule.body.strip() or "(空)"
                escaped_body = _clip_for_html_pre(body, rem)
                code_block = f"<pre><code>{escaped_body}</code></pre>"
                lines.append(header_line)
                lines.append(code_block)
                used_html_chars += len(header_line) + len(code_block) + 2
        lines.append("\n<i>纯本地只读查看</i>")
        return "\n".join(lines)

    lines = [
        "▎<b>长期记忆与技能库</b>",
        "",
        (
            f"<blockquote>📚 常驻规则  <b>{len(snapshot.rules)}</b> 份"
            f"（{_format_bytes(total_bytes)}）\n"
            f"🧩 按需技能  <b>{len(snapshot.skills)}</b> 个</blockquote>"
        ),
    ]

    if snapshot.rules:
        lines.append("\n▸ <b>常驻记忆规则</b>")
        for rule in snapshot.rules:
            lines.append(
                f"· <code>{_h(rule.name)}</code> <i>({_format_bytes(rule.size_bytes)})</i>"
            )
            for h in rule.headings[:8]:
                lines.append(f"  - {_h(h)}")

    if snapshot.skills:
        lines.append("\n▸ <b>按需技能库（Progressive Skills）</b>")
        for skill in snapshot.skills[:12]:
            lines.append(f"· <code>{_h(skill.name)}</code>\n  <i>{_h(skill.description)}</i>")

    lines.append("\n<i>发送 /learn 可沉淀新经验 · 点击下方按钮可展开规则全文</i>")
    return "\n".join(lines)
