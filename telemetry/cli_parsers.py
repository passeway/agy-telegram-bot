"""Antigravity CLI output parsers (models, usage, credits) and formatting primitives."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
MODEL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{1,63}$")

MODEL_HEADER_WORDS = frozenset(
    {
        "model",
        "models",
        "id",
        "slug",
        "name",
        "label",
        "display",
        "available",
        "default",
        "provider",
        "status",
        "description",
        "context",
        "alias",
        "aliases",
        "tier",
    }
)
MODEL_STATUS_WORDS = frozenset(
    {
        "default",
        "current",
        "active",
        "available",
        "enabled",
        "recommended",
        "yes",
        "no",
        "true",
        "false",
    }
)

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
    "none": (0, "None", "None · 关闭思考"),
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
    ("xhigh", "XHigh", "XHigh · 极限"),
    ("max", "Max", "Max · 满血"),
    ("none", "None", "None · 关闭思考"),
)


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
    agent: str = ""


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


_AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$")
_AGENT_HEADER_WORDS = frozenset(
    {"agent", "agents", "name", "id", "description", "source", "scope", "status", "available"}
)


def parse_agy_agents_output(raw: str) -> list[tuple[str, str]]:
    """Parse `(name, description)` pairs from `agy agents` (JSON or text/table output)."""
    cleaned = ANSI_ESCAPE_RE.sub("", raw or "").strip()
    if not cleaned:
        return []

    results: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(name: str, desc: str) -> None:
        n = name.strip("`()[]'\",:")
        if not n or n.lower() in _AGENT_HEADER_WORDS or not _AGENT_NAME_RE.fullmatch(n):
            return
        if n not in seen:
            seen.add(n)
            results.append((n, desc.strip()))

    if cleaned.startswith(("[", "{")):
        try:
            payload = json.loads(cleaned)
        except json.JSONDecodeError:
            payload = None
        if payload is not None:
            items: Any = payload
            if isinstance(payload, dict):
                for key in ("agents", "items", "data"):
                    if isinstance(payload.get(key), list):
                        items = payload[key]
                        break
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str):
                        _add(item, "")
                    elif isinstance(item, dict):
                        name = item.get("name") or item.get("id") or item.get("slug")
                        desc = (
                            item.get("description")
                            or item.get("summary")
                            or item.get("role")
                            or ""
                        )
                        if isinstance(name, str):
                            _add(name, str(desc))
                if results:
                    return results

    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line or all(ch in "-=_─━═+|:\t " for ch in line):
            continue
        low = line.lower()
        if low.startswith(("no agents", "available agents", "total ")):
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
        first = cols[0].rstrip(":")
        if first.lower() in _AGENT_HEADER_WORDS:
            continue
        if len(cols) >= 2 and _AGENT_NAME_RE.fullmatch(first):
            _add(first, " · ".join(cols[1:])[:120])
            continue
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._:/-]{0,63})(?:\s*[-—–:]\s*(.+))?$", line)
        if m:
            _add(m.group(1), (m.group(2) or "")[:120])

    return results
