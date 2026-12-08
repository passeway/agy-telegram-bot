"""Local read-only transcript, session history, and memory/skills snapshot readers & report builders."""

from __future__ import annotations

import json
import logging
import re
import sys
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from stream_parser import StreamState

from .cli_parsers import (
    ChatConfig,
    _clip_for_html_pre,
    _context_usage_icon,
    _format_quota_bar,
    _h,
    estimate_context_window,
    format_tokens,
)

logger = logging.getLogger("agy-telegram-bot")

AGY_BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
_TELEMETRY_CACHE_MAX = 64
_CONTEXT_STATS_CACHE: dict[str, tuple[int, int, "ContextStats | None"]] = {}
_SESSION_SUMMARY_CACHE: dict[str, tuple[int, int, "SessionSummary"]] = {}
USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


def _default_brain_dir() -> Path:
    """Honor monkeypatches on `agy_telemetry.AGY_BRAIN_DIR` as well as this module."""
    facade = sys.modules.get("agy_telemetry")
    if facade is not None:
        override = getattr(facade, "AGY_BRAIN_DIR", None)
        if isinstance(override, Path):
            return override
    return AGY_BRAIN_DIR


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


def _extract_prompt_preview(raw_content: str, max_len: int = 36) -> str:
    if not raw_content:
        return ""
    match = USER_REQUEST_RE.search(raw_content)
    text = match.group(1) if match else raw_content
    text = " ".join(text.split()).strip()
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


def read_context_stats(
    conversation_id: str | None, brain_dir: Path | None = None
) -> ContextStats | None:
    """Read token/context telemetry from Antigravity's local transcript.jsonl."""
    cid = (conversation_id or "").strip()
    if not cid or "/" in cid or "\\" in cid or ".." in cid:
        return None
    root = brain_dir if brain_dir is not None else _default_brain_dir()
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
                    if step_status and step_status not in ("DONE", "COMPLETED", "SUCCESS"):
                        continue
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
    root = brain_dir if brain_dir is not None else _default_brain_dir()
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
