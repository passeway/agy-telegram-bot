"""Built-in cron scheduler and atomic schedule store (`ScheduleStore`, `SchedulerMixin`)."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import math
import os
import re
import secrets
import tempfile
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from telegram.error import TelegramError

logger = logging.getLogger("agy-telegram-bot")

MAX_JOBS_PER_CHAT = 20
MAX_SCHEDULE_PROMPT_CHARS = 2000

_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_CRON_ALIASES: dict[str, str] = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}


@dataclass(frozen=True)
class CronSpec:
    """Parsed 5-field POSIX cron schedule (`minute hour dom month dow`)."""

    expr: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    dom_wildcard: bool
    dow_wildcard: bool


def _parse_cron_field(
    token: str,
    low: int,
    high: int,
    *,
    is_dow: bool = False,
) -> tuple[frozenset[int], bool]:
    raw = token.strip()
    if not raw:
        raise ValueError("Cron 字段不能为空")
    parts = [p.strip() for p in raw.split(",")]
    # Vixie/POSIX cron treats bare `*` and stepped wildcard `*/n` as wildcard fields
    # (so `*/2` combined with an explicit weekday uses AND rather than OR).
    is_wild = all(p == "*" or p.startswith("*/") for p in parts)
    values: set[int] = set()
    max_val = 7 if is_dow else high
    for part in parts:
        if not part:
            raise ValueError(f"无效的 Cron 片段: {token}")
        step = 1
        has_step = "/" in part
        if has_step:
            base, step_str = part.split("/", 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f"无效的步长: {part}")
            step = int(step_str)
        else:
            base = part
        if base == "*":
            start, end = low, high
        elif "-" in base:
            s_str, e_str = base.split("-", 1)
            if not (s_str.isdigit() and e_str.isdigit()):
                raise ValueError(f"无效的范围: {part}")
            start, end = int(s_str), int(e_str)
            if start < low or end > max_val or start > end:
                raise ValueError(f"范围越界: {part}")
        else:
            if not base.isdigit():
                raise ValueError(f"无效的数字: {part}")
            val = int(base)
            if val < low or val > max_val:
                raise ValueError(f"数值越界: {part}")
            start = val
            # Standard cron `5/15` means `5-59/15` (from value through field max)
            end = max_val if has_step else val
        for v in range(start, end + 1, step):
            values.add(0 if (is_dow and v == 7) else v)
    if not values:
        raise ValueError(f"Cron 字段未匹配任何值: {token}")
    return frozenset(values), is_wild


def normalize_cron_expr(raw: str) -> str:
    """Normalize shorthand (`07:30`, `@daily`) or 5-field cron into canonical 5-field string."""
    text = " ".join((raw or "").strip().split())
    if not text:
        raise ValueError("定时表达式不能为空")
    low = text.lower()
    if low in _CRON_ALIASES:
        return _CRON_ALIASES[low]
    hm = _HHMM_RE.fullmatch(text)
    if hm:
        hour = int(hm.group(1))
        minute = int(hm.group(2))
        return f"{minute} {hour} * * *"
    parts = text.split()
    if len(parts) != 5:
        raise ValueError("定时格式需为 HH:MM（如 07:30）或 5 段 Cron（分 时 日 月 周）")
    return " ".join(parts)


def parse_cron_expr(raw: str) -> CronSpec:
    """Parse and validate a cron expression (or HH:MM shorthand)."""
    canonical = normalize_cron_expr(raw)
    f_min, f_hour, f_dom, f_mon, f_dow = canonical.split()
    minutes, _ = _parse_cron_field(f_min, 0, 59)
    hours, _ = _parse_cron_field(f_hour, 0, 23)
    days, dom_wild = _parse_cron_field(f_dom, 1, 31)
    months, _ = _parse_cron_field(f_mon, 1, 12)
    weekdays, dow_wild = _parse_cron_field(f_dow, 0, 6, is_dow=True)
    return CronSpec(
        expr=canonical,
        minutes=minutes,
        hours=hours,
        days=days,
        months=months,
        weekdays=weekdays,
        dom_wildcard=dom_wild,
        dow_wildcard=dow_wild,
    )


def parse_cron_add_args(args: list[str]) -> tuple[CronSpec, str]:
    """Parse `/cron add` arguments accepting either `HH:MM <prompt>`, `@alias <prompt>`, or 5-field cron."""
    if len(args) < 2:
        raise ValueError("用法: /cron add 07:30 <任务内容> 或 /cron add 30 7 * * * <任务内容>")
    first = args[0].strip()
    if _HHMM_RE.fullmatch(first) or first.lower() in _CRON_ALIASES:
        spec = parse_cron_expr(first)
        prompt = " ".join(args[1:]).strip()
        if not prompt:
            raise ValueError("请提供定时任务内容")
        return spec, prompt
    if len(args) >= 6:
        try:
            spec = parse_cron_expr(" ".join(args[:5]))
            prompt = " ".join(args[5:]).strip()
            if prompt:
                return spec, prompt
        except ValueError:
            pass
    # Also allow quoted 5-field cron as args[0]
    spec = parse_cron_expr(first)
    prompt = " ".join(args[1:]).strip()
    if not prompt:
        raise ValueError("请提供定时任务内容")
    return spec, prompt


def _day_matches(spec: CronSpec, dt: datetime) -> bool:
    """Apply standard Vixie/POSIX dom/dow matching (AND if either is wildcard, OR if both restricted)."""
    posix_dow = (dt.weekday() + 1) % 7
    dom_ok = dt.day in spec.days
    dow_ok = posix_dow in spec.weekdays
    if spec.dom_wildcard or spec.dow_wildcard:
        return dom_ok and dow_ok
    return dom_ok or dow_ok


def cron_matches(spec: CronSpec, dt: datetime) -> bool:
    """Return True if local datetime `dt` matches the cron expression (POSIX dom/dow semantics)."""
    if dt.minute not in spec.minutes:
        return False
    if dt.hour not in spec.hours:
        return False
    if dt.month not in spec.months:
        return False
    return _day_matches(spec, dt)


def next_run_time(spec: CronSpec, after: datetime | None = None) -> datetime | None:
    """Compute the next matching local datetime strictly after `after` (within 4 years for leap days)."""
    base = (after or datetime.now()).replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = base + timedelta(days=366 * 4)
    cur = base
    while cur <= limit:
        if cur.month not in spec.months:
            # Jump to 1st of next month
            if cur.month == 12:
                cur = cur.replace(year=cur.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                cur = cur.replace(month=cur.month + 1, day=1, hour=0, minute=0)
            continue
        if not _day_matches(spec, cur):
            cur = (cur + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cur.hour not in spec.hours:
            cur = (cur + timedelta(hours=1)).replace(minute=0)
            continue
        if cur.minute in spec.minutes:
            return cur
        cur += timedelta(minutes=1)
    return None


def describe_cron_human(expr: str) -> str:
    """Format a concise Chinese schedule label for common cron expressions."""
    parts = expr.split()
    if len(parts) != 5:
        return expr
    f_min, f_hour, f_dom, f_mon, f_dow = parts
    if f_dom == "*" and f_mon == "*" and f_min.isdigit() and f_hour.isdigit():
        hhmm = f"{int(f_hour):02d}:{int(f_min):02d}"
        if f_dow == "*":
            return f"每天 {hhmm}"
        if f_dow in ("1-5", "1,2,3,4,5"):
            return f"工作日 {hhmm}"
        if f_dow in ("0,6", "6,0", "6-7"):
            return f"周末 {hhmm}"
    return expr


@dataclass
class ScheduledJob:
    job_id: str
    chat_id: int
    cron: str
    prompt: str
    enabled: bool = True
    created_at: float = 0.0
    last_run_at: float | None = None
    last_run_minute: str = ""
    last_status: str = ""


class ScheduleStore:
    """Atomic 0600-protected JSON store for scheduled Telegram cron jobs."""

    def __init__(self, path: Path, allowed_users: set[int] | None = None) -> None:
        self.path = path
        self.allowed_users = allowed_users
        self.jobs: dict[str, ScheduledJob] = {}
        self._unparsed_records: list[Any] = []
        self._load_error: str | None = None
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise ValueError("schedule file must contain a JSON array")
        except (OSError, ValueError) as exc:
            self._load_error = str(exc)
            logger.warning("Failed to load schedules file %s: %s", self.path, exc)
            return

        for item in raw:
            try:
                if not isinstance(item, dict):
                    raise ValueError("record is not an object")
                job_id = str(item.get("job_id") or "").strip()
                if not job_id or len(job_id) > 32 or job_id in self.jobs:
                    raise ValueError("invalid or duplicate job ID")
                chat_id = int(item.get("chat_id", 0))
                if self.allowed_users is not None and chat_id not in self.allowed_users:
                    # Do not execute unauthorized jobs, but preserve them on save.
                    self._unparsed_records.append(item)
                    continue
                spec = parse_cron_expr(str(item.get("cron") or "").strip())
                prompt = str(item.get("prompt") or "").strip()
                if not prompt:
                    raise ValueError("empty prompt")
                created_at = float(item.get("created_at") or 0.0)
                last_run_raw = item.get("last_run_at")
                last_run_at = float(last_run_raw) if isinstance(last_run_raw, (int, float)) else None
                if not math.isfinite(created_at) or (last_run_at is not None and not math.isfinite(last_run_at)):
                    raise ValueError("invalid timestamp")
                self.jobs[job_id] = ScheduledJob(
                    job_id=job_id, chat_id=chat_id, cron=spec.expr,
                    prompt=prompt[:MAX_SCHEDULE_PROMPT_CHARS],
                    enabled=bool(item.get("enabled", True)), created_at=created_at,
                    last_run_at=last_run_at,
                    last_run_minute=str(item.get("last_run_minute") or ""),
                    last_status=str(item.get("last_status") or ""),
                )
            except (TypeError, ValueError, OverflowError) as exc:
                # Preserve malformed rows verbatim for recovery rather than silently
                # deleting them during the next successful save.
                self._unparsed_records.append(item)
                logger.warning("Skipping invalid schedule record in %s: %s", self.path, exc)

    def _ensure_can_save(self) -> None:
        if self._load_error is not None:
            raise RuntimeError(f"Cannot overwrite unreadable schedule file {self.path}: {self._load_error}")

    def save(self) -> None:
        self._ensure_can_save()
        payload = [
            asdict(job)
            for job in sorted(self.jobs.values(), key=lambda j: (j.created_at, j.job_id))
        ] + self._unparsed_records
        lock_path = self.path.with_name(self.path.name + ".lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lock_f:
            with suppress(OSError):
                os.chmod(lock_path, 0o600)
            fcntl.flock(lock_f, fcntl.LOCK_EX)
            try:
                fd, tmp_name = tempfile.mkstemp(
                    prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
                )
                tmp_path = Path(tmp_name)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(payload, f, ensure_ascii=False, indent=2)
                        f.flush()
                        os.fsync(f.fileno())
                    tmp_path.replace(self.path)
                finally:
                    with suppress(FileNotFoundError):
                        tmp_path.unlink()
            finally:
                fcntl.flock(lock_f, fcntl.LOCK_UN)

    def list_for_chat(self, chat_id: int) -> list[ScheduledJob]:
        return sorted(
            (j for j in self.jobs.values() if j.chat_id == chat_id),
            key=lambda j: (j.created_at, j.job_id),
        )

    def add(self, chat_id: int, cron_expr: str, prompt: str) -> ScheduledJob:
        self._ensure_can_save()
        if len(self.list_for_chat(chat_id)) >= MAX_JOBS_PER_CHAT:
            raise ValueError(f"定时任务数量已达上限（最多 {MAX_JOBS_PER_CHAT} 条）")
        spec = parse_cron_expr(cron_expr)
        if next_run_time(spec) is None:
            raise ValueError("该定时表达式不会匹配任何有效日期（例如 2 月 31 日），请检查后重试")
        clean_prompt = prompt.strip()
        if not clean_prompt:
            raise ValueError("定时任务内容不能为空")
        if len(clean_prompt) > MAX_SCHEDULE_PROMPT_CHARS:
            raise ValueError(f"定时任务内容过长（最多 {MAX_SCHEDULE_PROMPT_CHARS} 字符）")
        job_id = secrets.token_hex(4)
        job = ScheduledJob(
            job_id=job_id,
            chat_id=chat_id,
            cron=spec.expr,
            prompt=clean_prompt,
            enabled=True,
            created_at=time.time(),
        )
        self.jobs[job_id] = job
        self.save()
        return job

    def get_for_chat(self, chat_id: int, job_id: str) -> ScheduledJob | None:
        job = self.jobs.get(job_id)
        if job is not None and job.chat_id == chat_id:
            return job
        return None

    def remove(self, chat_id: int, job_id: str) -> bool:
        job = self.get_for_chat(chat_id, job_id)
        if job is None:
            return False
        self._ensure_can_save()
        self.jobs.pop(job_id, None)
        self.save()
        return True

    def toggle(self, chat_id: int, job_id: str, enabled: bool | None = None) -> ScheduledJob | None:
        job = self.get_for_chat(chat_id, job_id)
        if job is None:
            return None
        self._ensure_can_save()
        job.enabled = (not job.enabled) if enabled is None else bool(enabled)
        self.save()
        return job


class _ScheduledMessageAdapter:
    """Minimal Telegram Message adapter routing reply_text() to bot.send_message()."""

    def __init__(self, bot: Any, chat_id: int) -> None:
        self._bot = bot
        self._chat_id = chat_id

    async def reply_text(self, text: str, **kwargs: Any) -> Any:
        return await self._bot.send_message(
            chat_id=self._chat_id,
            text=text,
            **kwargs,
        )


class SchedulerMixin:
    """Background cron loop and proactive scheduled-prompt execution for AgyTelegramBot."""

    def _build_scheduled_update_context(
        self: Any, chat_id: int, bot: Any, job_id: str = ""
    ) -> tuple[Any, Any]:
        msg_adapter = _ScheduledMessageAdapter(bot, chat_id)
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=chat_id, type="private"),
            effective_user=SimpleNamespace(id=chat_id, username="scheduler"),
            effective_message=msg_adapter,
            scheduled_job_id=job_id,
            _schedule_managed=False,
            _schedule_finished=False,
        )
        context = SimpleNamespace(bot=bot, args=[])
        return update, context

    def _is_scheduled_job_inflight(self: Any, job: ScheduledJob) -> bool:
        """Return True if this scheduled job is currently running or already waiting in pending_queues."""
        active_ids: set[str] = getattr(self, "_active_scheduled_job_ids", set())
        if job.job_id in active_ids:
            return True
        return any(
            not getattr(item, "retired", False)
            and getattr(item, "scheduled_job_id", None) == job.job_id
            for item in (self.pending_queues.get(job.chat_id) or ())
        )

    def _scheduled_transition(self: Any, job_id: str, status: str) -> None:
        """Track the whole queued/running lifecycle by job ID, not prompt text."""
        active_ids = getattr(self, "_active_scheduled_job_ids", set())
        getattr(self, "_pending_schedule_receipts", {}).pop(job_id, None)
        if status in ("ok", "error", "cancelled", "skipped_busy", "delivery_pending"):
            active_ids.discard(job_id)
        job = self.schedule_store.jobs.get(job_id)
        if job is not None:
            job.last_status = status
            if status in ("running", "ok", "error", "cancelled", "delivery_pending"):
                job.last_run_at = time.time()
            self.schedule_store.save()

    def _scheduled_delivery_sent(self: Any, job: ScheduledJob, receipt: Any) -> None:
        """Complete only the same run; never alter a newer run or its active ID."""
        pending = getattr(self, "_pending_schedule_receipts", {})
        if pending.get(job.job_id) is not receipt:
            return
        pending.pop(job.job_id, None)
        if (self.schedule_store.jobs.get(job.job_id) is job
                and job.last_status == "delivery_pending"):
            job.last_status = "ok"
            try:
                self.schedule_store.save()
            except Exception:
                job.last_status = "delivery_pending"
                raise

    async def _run_scheduled_job(
        self: Any, job: ScheduledJob, *, manual: bool = False
    ) -> None:
        active_ids: set[str] = getattr(self, "_active_scheduled_job_ids", set())
        self._active_scheduled_job_ids = active_ids
        active_ids.add(job.job_id)
        update = None
        try:
            if self._shutting_down:
                self._scheduled_transition(job.job_id, "cancelled")
                return
            # A pause/delete may occur after create_task but before this task runs.
            if (
                self.schedule_store.jobs.get(job.job_id) is not job
                or (not manual and not job.enabled)
            ):
                self._scheduled_transition(job.job_id, "cancelled")
                return
            app = getattr(self, "_bot_app", None)
            tg_bot = app.bot if app is not None else None
            if tg_bot is None:
                logger.warning("Skipping scheduled job %s: bot is not ready.", job.job_id)
                self._scheduled_transition(job.job_id, "error")
                return

            chat_busy = job.chat_id in getattr(self, "running_chats", set())
            pending_q = self.pending_queues.get(job.chat_id)
            max_q = int(getattr(self, "_max_queued_prompts", 3))
            if chat_busy and pending_q is not None and len(pending_q) >= max_q:
                logger.warning(
                    "Skipping scheduled job id=%s chat=%s: pending queue is full (%d/%d).",
                    job.job_id,
                    job.chat_id,
                    len(pending_q),
                    max_q,
                )
                self._scheduled_transition(job.job_id, "skipped_busy")
                return

            label = describe_cron_human(job.cron)
            prefix = (
                f"[定时任务手动触发 · {label}]"
                if manual
                else f"[定时任务自动触发 · {label}]"
            )
            prompt = f"{prefix}\n{job.prompt}"
            update, context = self._build_scheduled_update_context(job.chat_id, tg_bot, job.job_id)
            try:
                logger.info(
                    "Triggering scheduled job id=%s chat=%s cron=%r manual=%s",
                    job.job_id,
                    job.chat_id,
                    job.cron,
                    manual,
                )
                await self.execute_prompt(update, context, prompt)
                # Never infer success when an alternate runner did not report
                # the scheduled-turn lifecycle.
                if not update._schedule_managed:
                    raise RuntimeError("Scheduled turn lifecycle was not reported")
            except Exception as exc:
                logger.warning("Scheduled job %s failed: %s", job.job_id, exc)
                if not update._schedule_finished:
                    self._scheduled_transition(job.job_id, "error")
                    with suppress(TelegramError):
                        await tg_bot.send_message(
                            chat_id=job.chat_id,
                            text=f"⚠️ 定时任务 ({job.job_id}) 执行异常: {exc}",
                        )
        except BaseException:
            if update is None or not update._schedule_finished:
                self._scheduled_transition(job.job_id, "cancelled")
            raise

    def _spawn_scheduled_job(
        self: Any, job: ScheduledJob, *, manual: bool = False
    ) -> asyncio.Task[None] | None:
        if self._is_scheduled_job_inflight(job):
            logger.info(
                "Skipping overlapping scheduled job id=%s chat=%s (still running/queued).",
                job.job_id,
                job.chat_id,
            )
            job.last_status = "skipped_running"
            self.schedule_store.save()
            return None
        active_ids: set[str] = getattr(self, "_active_scheduled_job_ids", set())
        self._active_scheduled_job_ids = active_ids
        active_ids.add(job.job_id)
        task = asyncio.create_task(self._run_scheduled_job(job, manual=manual))
        tasks: set[asyncio.Task[None]] = getattr(self, "_scheduled_job_tasks", set())
        tasks.add(task)
        self._scheduled_job_tasks = tasks
        task.add_done_callback(tasks.discard)
        return task

    async def _tick_scheduler(self: Any, now: datetime | None = None) -> int:
        """Check all enabled jobs against `now` and spawn any newly due ones."""
        current = now or datetime.now()
        minute_key = current.strftime("%Y-%m-%d %H:%M")
        triggered = 0
        for job in list(self.schedule_store.jobs.values()):
            if not job.enabled:
                continue
            if job.chat_id not in self.allowed_users:
                continue
            if job.last_run_minute == minute_key:
                continue
            try:
                spec = parse_cron_expr(job.cron)
            except ValueError:
                continue
            if not cron_matches(spec, current):
                continue
            job.last_run_minute = minute_key
            if self._is_scheduled_job_inflight(job):
                job.last_status = "skipped_running"
                self.schedule_store.save()
                continue
            self.schedule_store.save()
            if self._spawn_scheduled_job(job, manual=False) is not None:
                triggered += 1
        return triggered

    async def _scheduler_loop(self: Any) -> None:
        """Lightweight minute-aligned background loop waking scheduled tasks."""
        while not self._shutting_down:
            try:
                await self._tick_scheduler()
                now = datetime.now()
                # Wake shortly after next minute boundary (or at most every 20s)
                secs_to_next_min = 60.5 - (now.second + now.microsecond / 1_000_000.0)
                await asyncio.sleep(max(1.0, min(secs_to_next_min, 20.0)))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Scheduler loop error: %s", exc)
                await asyncio.sleep(10.0)
