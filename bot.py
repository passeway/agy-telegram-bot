"""Telegram two-way conversational controller for Antigravity CLI (`agy`)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import py_compile
import signal
import sys
import time
from collections import defaultdict, deque
from contextlib import suppress
from pathlib import Path
from typing import Any

from telegram import (
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from agy_telemetry import (
    AGY_BRAIN_DIR,
    EFFORT_FLAG_OPTIONS,
    ChatConfig,
    ContextStats,
    CreditsInfo,
    ModelFamily,
    SessionSummary,
    _context_usage_icon,
    _format_quota_bar,
    _h,
    approval_command_key,
    estimate_context_window,
    format_agy_usage_output,
    format_context_report,
    format_empty_turn_fallback,
    format_memory_report,
    format_resume_report,
    format_tokens,
    format_turn_footer,
    group_models_by_family,
    has_explicit_effort_suffix,
    list_recent_sessions,
    parse_agy_credits_output,
    parse_agy_models_output,
    parse_env_models,
    read_context_stats,
    read_memory_snapshot,
)
from approval_bridge import ApprovalBridge
from approval_hook import inspect_hook_health
from audit_log import resolve_audit_log_path
from diagnostics import (
    CheckResult,
    run_startup_diagnostics,
    summarize_diagnostics,
)
from handlers import (
    MAX_QUEUED_PROMPTS,
    CommandHandlersMixin,
    MessagingMixin,
    _MediaGroupBatch,
    _QueuedTurn,
)
from services import (
    SessionServiceMixin,
    WorkdirNotAllowedError,
    WorkdirNotFoundError,
    _BOT_PRIVATE_ENV_KEYS,
    parse_allowed_workdirs,
)
from session_runtime import (
    MAX_UPLOAD_BYTES,
    BotStateStore,
    PendingApproval,
    PersistentSession,
    StreamLineTooLongError,
    _readline_safe,
    is_valid_conversation_id,
    is_valid_model_spec,
    load_dotenv,
    normalize_passthrough_command,
    parse_bool,
    resolve_agy_bin,
    sanitize_upload_filename,
)
from stream_parser import StreamState
from tg_markdown import markdown_to_telegram_html, split_markdown_chunks
from ui import CardsMixin, _UNSET

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"
AUDIT_LOG_FILE = BASE_DIR / "approval_audit.jsonl"
RESTART_MARKER = BASE_DIR / ".restart_notify.json"
UPLOAD_DIR = BASE_DIR / "uploads"
MODEL_CACHE_TTL = 300.0
APPROVAL_TIMEOUT = 120.0
MEDIA_GROUP_DEBOUNCE_SECS = 0.5

BOT_COMMANDS: tuple[BotCommand, ...] = (
    BotCommand("new", "开启新会话（清空当前上下文）"),
    BotCommand("stop", "立即中断正在执行的任务"),
    BotCommand("status", "查看当前会话、目录、模型与权限模式"),
    BotCommand("context", "查看当前会话上下文使用情况"),
    BotCommand("compact", "压缩当前会话上下文（保留核心记忆）"),
    BotCommand("memory", "查看长期记忆规则与按需技能库"),
    BotCommand("learn", "沉淀本次经验到长期记忆或技能库"),
    BotCommand("usage", "查看账号剩余额度与 AI Credits"),
    BotCommand("cd", "切换当前对话的工作目录"),
    BotCommand("model", "先选模型再选推理强度"),
    BotCommand("effort", "切换当前模型的推理强度"),
    BotCommand("mode", "切换执行权限模式"),
    BotCommand("sandbox", "开启或关闭终端沙箱"),
    BotCommand("verbose", "开启或关闭工具调用进度显示"),
    BotCommand("resume", "切换到指定历史会话"),
    BotCommand("restart", "安全重启机器人并加载最新代码"),
    BotCommand("help", "显示可用命令与帮助"),
)

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("agy-telegram-bot")


def _resolve_audit_log_path() -> Path | None:
    return resolve_audit_log_path(
        BASE_DIR,
        default_path=AUDIT_LOG_FILE,
        env_file=BASE_DIR / ".env",
    )


class AgyTelegramBot(
    SessionServiceMixin,
    CardsMixin,
    CommandHandlersMixin,
    MessagingMixin,
):
    def __init__(self) -> None:
        hot_restart = os.environ.pop("AGY_TG_HOT_RESTART", "") == "1"
        prev_allow_unsafe = os.environ.pop("AGY_TG_PREV_ALLOW_UNSAFE", None)
        prev_allow_sandbox_off = os.environ.pop("AGY_TG_PREV_ALLOW_SANDBOX_OFF", None)
        prev_allowed_users = os.environ.pop("AGY_TG_PREV_ALLOWED_USERS", None)
        prev_agy_bin = os.environ.pop("AGY_TG_PREV_AGY_BIN", None)
        prev_path = os.environ.pop("AGY_TG_PREV_PATH", None)
        prev_require_hook = os.environ.pop("AGY_TG_PREV_REQUIRE_HOOK", None)
        prev_require_file_approval = os.environ.pop(
            "AGY_TG_PREV_REQUIRE_FILE_APPROVAL", None
        )
        prev_deny_unknown_tools = os.environ.pop("AGY_TG_PREV_DENY_UNKNOWN_TOOLS", None)
        prev_strict_env = os.environ.pop("AGY_TG_PREV_STRICT_ENV", None)
        prev_allowed_workdirs = os.environ.pop("AGY_TG_PREV_ALLOWED_WORKDIRS", None)
        load_dotenv(BASE_DIR / ".env", override=hot_restart)

        if hot_restart and prev_path is not None:
            if os.environ.get("PATH", "") != prev_path:
                logger.warning(
                    "Blocked PATH modification across hot /restart; requires SSH systemctl restart."
                )
            os.environ["PATH"] = prev_path
        self._startup_path: str = os.environ.get("PATH", "")

        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not self.token:
            raise RuntimeError("Missing required environment variable: TELEGRAM_BOT_TOKEN")

        raw_allowed = os.environ.get("ALLOWED_USER_IDS", "").strip()
        parsed_allowed: set[int] = set()
        for part in raw_allowed.split(","):
            part = part.strip()
            if part:
                parsed_allowed.add(int(part))
        if hot_restart and prev_allowed_users is not None:
            frozen_allowed = {
                int(part.strip())
                for part in prev_allowed_users.split(",")
                if part.strip()
            }
            if frozen_allowed:
                if parsed_allowed != frozen_allowed:
                    logger.warning(
                        "Blocked ALLOWED_USER_IDS change across hot /restart; requires SSH systemctl restart."
                    )
                parsed_allowed = frozen_allowed
        self.allowed_users: set[int] = parsed_allowed
        if not self.allowed_users:
            raise RuntimeError(
                "ALLOWED_USER_IDS must be set with at least one numeric Telegram user ID."
            )

        resolved_bin = resolve_agy_bin()
        if hot_restart and prev_agy_bin:
            if resolved_bin != prev_agy_bin:
                logger.warning(
                    "Blocked AGY_BIN change across hot /restart; requires SSH systemctl restart."
                )
            resolved_bin = prev_agy_bin
        self.agy_bin = resolved_bin
        self.effort = os.environ.get("AGY_EFFORT", "").strip()
        self.print_timeout = os.environ.get("AGY_TIMEOUT", "0").strip()
        self.proxy_url = (
            os.environ.get("TELEGRAM_PROXY", "").strip()
            or os.environ.get("HTTPS_PROXY", "").strip()
            or os.environ.get("https_proxy", "").strip()
            or None
        )

        try:
            self.upload_retention_days = max(
                0, int(os.environ.get("UPLOAD_RETENTION_DAYS", "14").strip() or "14")
            )
        except ValueError:
            self.upload_retention_days = 14
        try:
            idle_mins = max(
                0, int(os.environ.get("SESSION_IDLE_MINUTES", "60").strip() or "60")
            )
        except ValueError:
            idle_mins = 60
        self.session_idle_timeout: float = idle_mins * 60.0
        try:
            turn_idle_mins = max(
                0.0,
                float(os.environ.get("TURN_IDLE_TIMEOUT_MINUTES", "0").strip() or "0"),
            )
        except ValueError:
            turn_idle_mins = 0.0
        self.turn_idle_timeout: float = turn_idle_mins * 60.0
        raw_require_hook = parse_bool(
            os.environ.get("REQUIRE_APPROVAL_HOOK"), default=False
        )
        if hot_restart and prev_require_hook == "1" and not raw_require_hook:
            logger.warning(
                "Blocked REQUIRE_APPROVAL_HOOK downgrade across hot /restart; requires SSH systemctl restart."
            )
            raw_require_hook = True
        self.require_approval_hook: bool = raw_require_hook

        raw_require_file_approval = parse_bool(
            os.environ.get("AGY_REQUIRE_FILE_APPROVAL"), default=False
        )
        if hot_restart and prev_require_file_approval == "1" and not raw_require_file_approval:
            logger.warning(
                "Blocked AGY_REQUIRE_FILE_APPROVAL downgrade across hot /restart; requires SSH systemctl restart."
            )
            raw_require_file_approval = True
        self.require_file_approval: bool = raw_require_file_approval

        raw_deny_unknown = parse_bool(
            os.environ.get("AGY_DENY_UNKNOWN_TOOLS"), default=False
        )
        if hot_restart and prev_deny_unknown_tools == "1" and not raw_deny_unknown:
            logger.warning(
                "Blocked AGY_DENY_UNKNOWN_TOOLS downgrade across hot /restart; requires SSH systemctl restart."
            )
            raw_deny_unknown = True
        self.deny_unknown_tools: bool = raw_deny_unknown

        raw_strict_env = parse_bool(os.environ.get("AGY_STRICT_ENV"), default=False)
        if hot_restart and prev_strict_env == "1" and not raw_strict_env:
            logger.warning(
                "Blocked AGY_STRICT_ENV downgrade across hot /restart; requires SSH systemctl restart."
            )
            raw_strict_env = True
        self.strict_env: bool = raw_strict_env

        raw_allowed_workdirs = parse_allowed_workdirs(os.environ.get("ALLOWED_WORKDIRS"))
        if hot_restart and prev_allowed_workdirs:
            frozen_workdirs = parse_allowed_workdirs(prev_allowed_workdirs)
            if frozen_workdirs and raw_allowed_workdirs != frozen_workdirs:
                logger.warning(
                    "Blocked ALLOWED_WORKDIRS modification across hot /restart; requires SSH systemctl restart."
                )
                raw_allowed_workdirs = frozen_workdirs
        self.allowed_workdirs: tuple[Path, ...] = raw_allowed_workdirs

        UPLOAD_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        with suppress(OSError):
            os.chmod(UPLOAD_DIR, 0o700)
        home_dir = str(Path.home())
        default_workdir = os.environ.get("AGY_WORKDIR", home_dir).strip() or home_dir
        env_sandbox = parse_bool(os.environ.get("AGY_SANDBOX"), default=True)
        raw_allow_sandbox_off = parse_bool(
            os.environ.get("ALLOW_SANDBOX_OFF"), default=False
        ) or (not env_sandbox)
        if hot_restart and prev_allow_sandbox_off == "0" and raw_allow_sandbox_off:
            logger.warning(
                "Blocked ALLOW_SANDBOX_OFF escalation across hot /restart; requires SSH systemctl restart."
            )
            raw_allow_sandbox_off = False
        self.allow_sandbox_off: bool = raw_allow_sandbox_off

        env_skip_perms = parse_bool(
            os.environ.get("AGY_SKIP_PERMISSIONS"), default=False
        )
        raw_allow_unsafe = (
            parse_bool(os.environ.get("ALLOW_UNSAFE_MODE"), default=False)
            or env_skip_perms
        )
        if hot_restart and prev_allow_unsafe == "0" and raw_allow_unsafe:
            logger.warning(
                "Blocked ALLOW_UNSAFE_MODE escalation across hot /restart; requires SSH systemctl restart."
            )
            raw_allow_unsafe = False
        self.allow_unsafe_mode: bool = raw_allow_unsafe
        defaults = ChatConfig(
            conversation_id=None,
            workdir=default_workdir,
            model=os.environ.get("AGY_MODEL", "").strip(),
            effort=self.effort,
            mode=os.environ.get("AGY_MODE", "accept-edits").strip() or "accept-edits",
            sandbox=(True if not self.allow_sandbox_off else env_sandbox),
            skip_permissions=(env_skip_perms and self.allow_unsafe_mode),
            verbose=parse_bool(os.environ.get("AGY_VERBOSE"), default=False),
        )
        self.store = BotStateStore(STATE_FILE, defaults)
        state_hardened = False
        if not self.allow_unsafe_mode:
            for chat_cfg in self.store.chats.values():
                if chat_cfg.skip_permissions:
                    chat_cfg.skip_permissions = False
                    state_hardened = True
        if not self.allow_sandbox_off:
            for chat_cfg in self.store.chats.values():
                if not chat_cfg.sandbox:
                    chat_cfg.sandbox = True
                    state_hardened = True
        if state_hardened:
            self.store.save()
        self.env_models = parse_env_models(os.environ.get("AGY_MODELS", ""))
        self._cached_models: list[tuple[str, str]] = []
        self._models_cached_at: float = 0.0
        self._recent_sessions_cache: dict[int, list[SessionSummary]] = {}
        self._startup_checks: list[CheckResult] = []
        self._bot_app: Application | None = None
        self.audit_log_path: Path | None = _resolve_audit_log_path()
        self.approval_bridge = ApprovalBridge(
            allowed_users=self.allowed_users,
            approval_timeout=APPROVAL_TIMEOUT,
            audit_log_path=self.audit_log_path,
        )
        self._prewarm_tasks: dict[int, asyncio.Task[None]] = {}
        self._prewarm_sem: asyncio.Semaphore = asyncio.Semaphore(3)
        self._subcmd_sem: asyncio.Semaphore = asyncio.Semaphore(3)
        self._media_groups: dict[tuple[int, str], _MediaGroupBatch] = {}
        self._cancelled_media_groups: dict[tuple[int, str], float] = {}
        self._undelivered_replies: dict[int, deque[str]] = defaultdict(
            lambda: deque(maxlen=5)
        )
        self._redelivery_tasks: dict[int, asyncio.Task[None]] = {}
        self._redelivery_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.pending_queues: dict[int, deque[_QueuedTurn]] = defaultdict(deque)
        self._pending_cleanup_task: asyncio.Task[None] | None = None
        self._shutting_down: bool = False
        self._restart_requested: bool = False
        self.chat_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.sessions: dict[int, PersistentSession] = {}
        self.running_chats: set[int] = set()
        self.cancelled_chats: set[int] = set()

    @staticmethod
    def _get_upload_dir() -> Path:
        return UPLOAD_DIR

    @staticmethod
    def _get_media_group_debounce() -> float:
        return MEDIA_GROUP_DEBOUNCE_SECS

    @staticmethod
    def _get_model_cache_ttl() -> float:
        return MODEL_CACHE_TTL

    def is_allowed(self, update: Update) -> bool:
        user = update.effective_user
        chat = getattr(update, "effective_chat", None)
        if not user or user.id not in self.allowed_users:
            if user:
                logger.warning(
                    "Blocked unauthorized Telegram user id=%s username=%s",
                    user.id,
                    user.username,
                )
            return False
        if chat is None:
            logger.warning(
                "Blocked Telegram update without effective_chat for user id=%s",
                user.id,
            )
            return False
        raw_type = getattr(chat, "type", None)
        if raw_type is not None:
            chat_type = str(
                raw_type.value if hasattr(raw_type, "value") else raw_type
            ).lower()
            if chat_type != "private":
                logger.warning(
                    "Blocked non-private Telegram chat type=%s chat_id=%s user_id=%s",
                    chat_type,
                    getattr(chat, "id", None),
                    user.id,
                )
                return False
        chat_id = getattr(chat, "id", None)
        if not isinstance(chat_id, int) or chat_id != user.id:
            logger.warning(
                "Blocked mismatched Telegram chat_id=%s for private user_id=%s",
                chat_id,
                user.id,
            )
            return False
        return True

    async def on_approval_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await self.approval_bridge.handle_callback(update, self.is_allowed)

    def _is_chat_busy(self, chat_id: int) -> bool:
        return chat_id in self.running_chats

    async def _reject_if_running(self, update: Update, chat_id: int) -> bool:
        if self._is_chat_busy(chat_id):
            await update.effective_message.reply_text(
                "⏳ 当前有任务正在运行，请等待完成或先发送 /stop 中断。"
            )
            return True
        return False

    # ---------------- Core Turn Execution Loop ----------------

    async def _run_turn(
        self,
        update: Update,
        chat_id: int,
        cfg: ChatConfig,
        prompt: str,
        session: PersistentSession,
        status_msg_box: list[Any],
    ) -> tuple[StreamState, bool]:
        """Run one turn on a persistent session. Returns (state, ended_with_eof)."""
        state = StreamState(conversation_id=cfg.conversation_id)
        last_edit_ts = 0.0
        last_preview = ""
        turn_start = time.monotonic()

        await session.send_turn(prompt)
        assert session.proc.stdout is not None
        last_activity_ts = time.monotonic()

        async def _next_stream_line() -> bytes:
            nonlocal last_activity_ts
            if self.turn_idle_timeout <= 0:
                return await _readline_safe(
                    session.proc.stdout, raise_on_overflow=True
                )
            read_task = asyncio.create_task(
                _readline_safe(session.proc.stdout, raise_on_overflow=True)
            )
            try:
                while True:
                    if self.approval_bridge.has_pending_for_chat(chat_id):
                        last_activity_ts = time.monotonic()
                    elapsed = time.monotonic() - last_activity_ts
                    remaining = self.turn_idle_timeout - elapsed
                    if remaining <= 0:
                        raise asyncio.TimeoutError(
                            f"No output from agy session for {self.turn_idle_timeout:.0f}s"
                        )
                    step = min(remaining, 30.0)
                    done, _ = await asyncio.wait({read_task}, timeout=step)
                    if read_task in done:
                        return read_task.result()
            finally:
                if not read_task.done():
                    read_task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await read_task

        while True:
            try:
                raw_line = await _next_stream_line()
            except StreamLineTooLongError as exc:
                last_activity_ts = time.monotonic()
                state.oversized_events += 1
                if exc.is_terminal_event:
                    logger.warning(
                        "Oversized terminal stream event (%s, %d bytes > %d limit) for chat=%s; ending turn.",
                        exc.event_kind,
                        exc.bytes_read,
                        exc.limit_bytes,
                        chat_id,
                    )
                    state.oversized_terminal = True
                    if exc.has_error_hint:
                        state.is_error = True
                    state.active_tool = None
                    state.checkpoint_active = False
                    state.done = True
                    session.touch()
                    state.duration_seconds = time.monotonic() - turn_start
                    return state, False
                if not exc.is_known_non_terminal_event:
                    logger.warning(
                        "Unclassified oversized stream event (%d bytes > %d limit) for chat=%s; aborting turn to avoid hang.",
                        exc.bytes_read,
                        exc.limit_bytes,
                        chat_id,
                    )
                    state.oversized_terminal = True
                    state.active_tool = None
                    state.checkpoint_active = False
                    state.duration_seconds = time.monotonic() - turn_start
                    return state, False
                logger.warning(
                    "Skipped oversized %s stream event (%d bytes > %d limit) for chat=%s",
                    exc.event_kind,
                    exc.bytes_read,
                    exc.limit_bytes,
                    chat_id,
                )
                continue
            if not raw_line:
                return state, True
            last_activity_ts = time.monotonic()
            line = raw_line.decode("utf-8", errors="replace")
            changed = state.feed_line(line)

            if state.conversation_id and state.conversation_id != cfg.conversation_id:
                cfg.conversation_id = state.conversation_id
                self.store.save()

            if state.done:
                session.touch()
                state.duration_seconds = time.monotonic() - turn_start
                return state, False

            now = time.monotonic()
            if changed and (now - last_edit_ts) >= 1.5:
                preview = state.progress_preview(verbose=cfg.verbose)
                if preview and preview != last_preview:
                    try:
                        if status_msg_box[0] is None:
                            if not self.approval_bridge.has_pending_for_chat(chat_id):
                                status_msg_box[0] = await self.safe_reply_md(update, preview)
                                last_preview = preview
                                last_edit_ts = now
                        elif (
                            not self.approval_bridge.has_pending_for_chat(chat_id)
                            and self._is_above_approval_card(chat_id, status_msg_box[0])
                        ):
                            old_msg = status_msg_box[0]
                            new_msg = await self.safe_reply_md(update, preview)
                            status_msg_box[0] = new_msg
                            await self._retire_old_status_msg(old_msg)
                            last_preview = preview
                            last_edit_ts = now
                        else:
                            await self.safe_edit(status_msg_box[0], preview)
                            last_preview = preview
                            last_edit_ts = now
                    except TelegramError as exc:
                        logger.warning(
                            "Progress update failed for chat=%s (%s); continuing agy turn.",
                            chat_id,
                            exc,
                        )
                        last_edit_ts = now

    async def execute_prompt(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        prompt: str,
    ) -> None:
        chat_id = update.effective_chat.id
        if chat_id in self.running_chats:
            await self._enqueue_busy_prompt(chat_id, update, context, prompt)
            return

        lock = self.chat_locks[chat_id]
        self.running_chats.add(chat_id)
        self.cancelled_chats.discard(chat_id)
        try:
            async with lock:
                if chat_id in self.cancelled_chats or self._shutting_down:
                    await self._clear_chat_queue(chat_id)
                    return
                cur_update, cur_context, cur_prompt = update, context, prompt
                while True:
                    self.running_chats.add(chat_id)
                    was_cancelled = await self._run_single_prompt(
                        chat_id, cur_update, cur_context, cur_prompt
                    )
                    if (
                        was_cancelled
                        or chat_id in self.cancelled_chats
                        or self._shutting_down
                    ):
                        await self._clear_chat_queue(chat_id)
                        break
                    next_item: _QueuedTurn | None = None
                    while True:
                        q = self.pending_queues.get(chat_id)
                        if not q:
                            break
                        candidate = q[0]
                        if (
                            candidate.notice_done is not None
                            and not candidate.notice_done.is_set()
                        ):
                            await candidate.notice_done.wait()
                            if chat_id in self.cancelled_chats or self._shutting_down:
                                await self._clear_chat_queue(chat_id)
                                next_item = None
                                break
                            continue
                        q.popleft()
                        if candidate.retired or not candidate.accepted:
                            continue
                        next_item = candidate
                        break
                    if next_item is None:
                        if chat_id in self.cancelled_chats or self._shutting_down:
                            await self._clear_chat_queue(chat_id)
                        else:
                            self.running_chats.discard(chat_id)
                        break
                    next_item.retired = True
                    next_item.retire_fallback = None
                    await self._retire_queue_notice(next_item.notice_msg)
                    if chat_id in self.cancelled_chats or self._shutting_down:
                        await self._clear_chat_queue(chat_id)
                        break
                    cur_update = next_item.update
                    cur_context = next_item.context
                    cur_prompt = next_item.prompt
        finally:
            self.running_chats.discard(chat_id)
            self.cancelled_chats.discard(chat_id)

    async def _run_single_prompt(
        self,
        chat_id: int,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        prompt: str,
    ) -> bool:
        """Execute one locked prompt turn. Returns True if cancelled by /stop."""
        cfg = self.store.get(chat_id)
        stop_typing = asyncio.Event()
        typing_task = asyncio.create_task(
            self._typing_loop(context.bot, chat_id, stop_typing)
        )
        self.running_chats.add(chat_id)
        status_msg_box: list[Any] = [None]
        is_compact = prompt.lstrip().startswith("/compact")
        was_cancelled = False

        try:
            if self._undelivered_replies.get(chat_id):
                self._schedule_redelivery(chat_id, bot=context.bot, immediate=True)
            async def _abort_if_cancelled() -> bool:
                if chat_id in self.cancelled_chats or self._shutting_down:
                    await self._close_session(chat_id)
                    if status_msg_box[0] is not None:
                        await self.send_final_reply(
                            update, status_msg_box[0], "🛑 任务已中断。"
                        )
                    return True
                return False

            pre_compact_checkpoints: int | None = None
            if is_compact:
                if cfg.conversation_id:
                    pre_stats = await asyncio.to_thread(
                        read_context_stats, cfg.conversation_id
                    )
                    if pre_stats is not None:
                        pre_compact_checkpoints = pre_stats.checkpoints
                try:
                    status_msg_box[0] = await self.safe_reply_md(
                        update, "📦 正在压缩会话上下文，保留核心记忆..."
                    )
                except TelegramError as exc:
                    logger.warning(
                        "Initial /compact status reply failed for chat=%s (%s); continuing.",
                        chat_id,
                        exc,
                    )
            if await _abort_if_cancelled():
                was_cancelled = True
                return True

            session, reused = await self._get_or_start_session(chat_id, cfg)
            if await _abort_if_cancelled():
                was_cancelled = True
                return True

            try:
                state, hit_eof = await self._run_turn(
                    update, chat_id, cfg, prompt, session, status_msg_box
                )
            except (BrokenPipeError, ConnectionResetError):
                hit_eof = True
                state = StreamState(conversation_id=cfg.conversation_id)

            if (
                hit_eof
                and reused
                and chat_id not in self.cancelled_chats
                and not self._shutting_down
                and not state.has_turn_activity
            ):
                logger.warning(
                    "Idle warm agy session for chat=%s exited before turn activity; restarting once.",
                    chat_id,
                )
                await self._close_session(chat_id)
                if await _abort_if_cancelled():
                    was_cancelled = True
                    return True
                session = await self._start_session(chat_id, cfg)
                if await _abort_if_cancelled():
                    was_cancelled = True
                    return True
                state, hit_eof = await self._run_turn(
                    update, chat_id, cfg, prompt, session, status_msg_box
                )

            if await _abort_if_cancelled():
                was_cancelled = True
                return True

            if hit_eof:
                with suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(session.proc.wait(), timeout=1.0)
                err_tail = "\n".join(list(session.stderr_lines)[-20:]).strip()
                rc = session.proc.returncode
                await self._close_session(chat_id)
                final_text = state.final_text()
                if final_text == "(无输出)":
                    tool_note = (
                        f"\n已执行工具: {', '.join(state.tool_history[-5:])}"
                        if state.tool_history
                        else ""
                    )
                    final_text = (
                        f"❌ agy 会话意外退出 (code={rc}):{tool_note}\n"
                        f"{err_tail or '(无 stderr 输出)'}"
                    )
                elif not state.done:
                    err_note = f"\n```\n{err_tail[-600:]}\n```" if err_tail else ""
                    final_text = (
                        f"{final_text}\n\n"
                        f"⚠️ **注意：agy 会话在执行中途意外退出** (`code={rc}`)，"
                        f"为避免重复副作用未自动重跑。{err_note}"
                    )
            else:
                final_text = state.final_text()

            ctx_stats: ContextStats | None = None
            if (
                not hit_eof
                and not is_compact
                and (not state.final_result or state.saw_step_error)
                and cfg.conversation_id
            ):
                ctx_stats = await asyncio.to_thread(
                    read_context_stats, cfg.conversation_id
                )
                fallback_note = format_empty_turn_fallback(ctx_stats, state)
                if fallback_note:
                    if final_text == "(无输出)":
                        final_text = fallback_note
                    else:
                        final_text = f"{final_text}\n\n{fallback_note}"

            if (
                is_compact
                and not hit_eof
                and not state.is_error
                and not state.final_result
                and not state.assistant_chunks
            ):
                if state.checkpoint_failed:
                    final_text = (
                        "⚠️ **上下文压缩未完成**\n\n"
                        "> 压缩检查点步骤异常失败，上下文可能未被压缩；请发送 /context 核对或稍后重试。"
                    )
                else:
                    if ctx_stats is None:
                        ctx_stats = await asyncio.to_thread(
                            read_context_stats, cfg.conversation_id
                        )
                    new_transcript_checkpoint = bool(
                        pre_compact_checkpoints is not None
                        and ctx_stats is not None
                        and ctx_stats.compacted_after_last_call
                        and ctx_stats.checkpoints > pre_compact_checkpoints
                    )
                    if (
                        new_transcript_checkpoint
                        and ctx_stats is not None
                        and ctx_stats.pre_compact_context_tokens > 0
                    ):
                        final_text = (
                            "✅ **会话上下文已压缩**\n\n"
                            f"> 上下文已从 `{format_tokens(ctx_stats.pre_compact_context_tokens)}` "
                            f"压缩至摘要 `~{format_tokens(ctx_stats.context_tokens)}`，核心工作记忆已保留。"
                        )
                    elif state.checkpoint_succeeded or new_transcript_checkpoint:
                        final_text = (
                            "✅ **会话上下文已压缩**\n\n"
                            "> 历史对话已归纳为检查点摘要，核心工作记忆已保留。"
                        )
                    else:
                        final_text = (
                            "⚠️ **压缩结果未能确认**\n\n"
                            "> 本轮未收到压缩输出，也未检测到新的检查点记录；请发送 /context 核对当前上下文占用。"
                        )

            if state.oversized_events > 0:
                if state.oversized_terminal and not state.done:
                    await self._close_session(chat_id)
                    overflow_note = (
                        "⚠️ **提示**：本轮遇到无法识别类型的超长流输出事件（超过 8 MiB），"
                        "为避免永久等待已中止本轮并重置会话，结果可能不完整。"
                    )
                elif state.oversized_terminal:
                    overflow_note = (
                        "⚠️ **提示**：本轮结束事件超出单行大小上限（8 MiB）已被截断，"
                        "最终结果可能不完整。"
                    )
                else:
                    overflow_note = (
                        f"⚠️ **提示**：本轮有 {state.oversized_events} 条流输出事件超出单行大小上限（8 MiB）"
                        "已被跳过，可能缺失部分明细。"
                    )
                if final_text == "(无输出)":
                    final_text = overflow_note
                else:
                    final_text = f"{final_text}\n\n{overflow_note}"

            if cfg.verbose and not hit_eof and not state.is_error:
                if ctx_stats is None:
                    ctx_stats = await asyncio.to_thread(
                        read_context_stats, cfg.conversation_id
                    )
                footer = format_turn_footer(ctx_stats, state, fallback_model=cfg.model)
                if footer:
                    final_text = final_text + footer

            try:
                await self.send_final_reply(update, status_msg_box[0], final_text)
            except TelegramError as exc:
                logger.error(
                    "Failed to deliver final reply for chat=%s after completed turn: %s; buffering for redelivery.",
                    chat_id,
                    exc,
                )
                self._record_undelivered_reply(chat_id, final_text, bot=context.bot)
            return False

        except WorkdirNotAllowedError as exc:
            with suppress(TelegramError):
                await self.send_final_reply(
                    update,
                    status_msg_box[0],
                    f"🔒 **当前工作目录不在允许范围内**\n\n> 目录 `{exc.workdir}` 超出 `ALLOWED_WORKDIRS` 限制，已拒绝启动会话；请先发送 `/cd <允许目录>`。",
                )
            return False
        except WorkdirNotFoundError as exc:
            with suppress(TelegramError):
                await self.send_final_reply(
                    update,
                    status_msg_box[0],
                    f"❌ **当前工作目录不存在**\n\n> 目录 `{exc.workdir}` 已被删除或不可访问，为避免误操作其他位置已拒绝启动会话；请先发送 `/cd <有效目录>` 切换后再试。",
                )
            return False
        except asyncio.TimeoutError:
            mins = self.turn_idle_timeout / 60.0
            logger.warning(
                "Turn idle timeout reached (%.1f min) for chat=%s; closing stalled session.",
                mins,
                chat_id,
            )
            await self._close_session(chat_id, force=True)
            timeout_label = (
                f"{int(mins)} 分钟" if mins >= 1.0 and mins.is_integer() else f"{self.turn_idle_timeout:.0f} 秒"
            )
            with suppress(TelegramError):
                await self.send_final_reply(
                    update,
                    status_msg_box[0],
                    f"⏱️ **本轮任务已超时中止**\n\n> 连续 {timeout_label} 未收到 `agy` 输出，已自动终止卡死会话并释放队列；可直接重发任务或调整 `TURN_IDLE_TIMEOUT_MINUTES`。",
                )
            return False
        except FileNotFoundError:
            with suppress(TelegramError):
                await self.send_final_reply(
                    update,
                    status_msg_box[0],
                    f"❌ 找不到 agy 可执行文件: {self.agy_bin}\n请检查 .env 中的 AGY_BIN 配置。",
                )
            return False
        except Exception as exc:
            logger.exception("Error while running agy")
            await self._close_session(chat_id)
            with suppress(TelegramError):
                await self.send_final_reply(
                    update, status_msg_box[0], f"❌ 执行失败: {exc}"
                )
            return False
        finally:
            stop_typing.set()
            typing_task.cancel()
            _ = was_cancelled

    # ---------------- Undelivered Final Reply Recovery ----------------

    async def _send_direct_md(self, bot: Any, chat_id: int, text: str) -> None:
        """Send markdown text directly via bot.send_message with HTML->plain fallback."""
        for chunk in split_markdown_chunks(text):
            rendered = markdown_to_telegram_html(chunk)
            if rendered and len(rendered) <= 4096:
                try:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=rendered,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                    continue
                except BadRequest:
                    pass
            await bot.send_message(
                chat_id=chat_id,
                text=chunk[:4090],
                disable_web_page_preview=True,
            )

    async def _deliver_undelivered_for_chat(
        self, chat_id: int, bot: Any | None = None
    ) -> int:
        """Attempt to deliver buffered final replies for chat_id without re-running agy."""
        lock = self._redelivery_locks[chat_id]
        async with lock:
            q = self._undelivered_replies.get(chat_id)
            if not q:
                return 0
            tg_bot = bot or (self._bot_app.bot if self._bot_app is not None else None)
            if tg_bot is None or not callable(getattr(tg_bot, "send_message", None)):
                return 0
            delivered = 0
            while q:
                text = q.popleft()
                payload = f"📬 **补发此前未送达的回复**\n\n{text}"
                try:
                    await self._send_direct_md(tg_bot, chat_id, payload)
                except TelegramError as exc:
                    if q.maxlen is None or len(q) < q.maxlen:
                        q.appendleft(text)
                    logger.debug(
                        "Deferred redelivery still failing for chat=%s: %s", chat_id, exc
                    )
                    break
                except BaseException:
                    if q.maxlen is None or len(q) < q.maxlen:
                        q.appendleft(text)
                    raise
                delivered += 1
            if not q:
                self._undelivered_replies.pop(chat_id, None)
            return delivered

    async def _flush_all_undelivered_replies(self) -> int:
        total = 0
        for chat_id in list(self._undelivered_replies.keys()):
            total += await self._deliver_undelivered_for_chat(chat_id)
        return total

    def _schedule_redelivery(
        self, chat_id: int, bot: Any | None = None, *, immediate: bool = False
    ) -> None:
        if self._shutting_down or not self._undelivered_replies.get(chat_id):
            return
        existing = self._redelivery_tasks.get(chat_id)
        if existing and not existing.done():
            if not immediate or self._redelivery_locks[chat_id].locked():
                return
            existing.cancel()

        delays = (0.0, 5.0, 15.0, 30.0) if immediate else (5.0, 15.0, 30.0)

        async def _retry_loop() -> None:
            try:
                for delay in delays:
                    if delay > 0:
                        await asyncio.sleep(delay)
                    if self._shutting_down or not self._undelivered_replies.get(chat_id):
                        return
                    try:
                        await self._deliver_undelivered_for_chat(chat_id, bot=bot)
                    except Exception as exc:
                        logger.warning(
                            "Background redelivery error for chat=%s: %s", chat_id, exc
                        )
                        return
                    if not self._undelivered_replies.get(chat_id):
                        return
            except asyncio.CancelledError:
                return

        try:
            task = asyncio.create_task(_retry_loop())
        except RuntimeError:
            return
        self._redelivery_tasks[chat_id] = task

        def _cleanup(done_task: asyncio.Task[None]) -> None:
            if self._redelivery_tasks.get(chat_id) is done_task:
                self._redelivery_tasks.pop(chat_id, None)

        task.add_done_callback(_cleanup)

    def _record_undelivered_reply(
        self, chat_id: int, text: str, bot: Any | None = None
    ) -> None:
        if not text:
            return
        self._undelivered_replies[chat_id].append(text)
        self._schedule_redelivery(chat_id, bot=bot, immediate=False)

    # ---------------- Hot Restart & Application Lifecycle ----------------

    REQUIRED_CORE_MODULES: tuple[str, ...] = (
        "bot.py",
        "approval_bridge.py",
        "session_runtime.py",
        "agy_telemetry.py",
        "stream_parser.py",
        "tg_markdown.py",
        "approval_hook.py",
        "audit_log.py",
        "diagnostics.py",
        "agy_tg.py",
        "services/__init__.py",
        "services/session_service.py",
        "telemetry/__init__.py",
        "telemetry/command_guard.py",
        "telemetry/cli_parsers.py",
        "telemetry/session_reader.py",
        "ui/__init__.py",
        "ui/cards.py",
        "handlers/__init__.py",
        "handlers/commands.py",
        "handlers/messaging.py",
    )

    def _preflight_syntax_check(self) -> str | None:
        """Verify all required core modules exist and compile cleanly before restarting."""
        for fname in self.REQUIRED_CORE_MODULES:
            fpath = BASE_DIR / fname
            if not fpath.is_file():
                return f"缺少核心模块: {fname}"
            try:
                py_compile.compile(str(fpath), doraise=True)
            except py_compile.PyCompileError as exc:
                return f"{fname}: {exc.msg}"
        return None

    def _begin_restart(
        self, chat_id: int, message_id: int | None, app: Application
    ) -> None:
        try:
            RESTART_MARKER.write_text(
                json.dumps(
                    {
                        "chat_id": chat_id,
                        "message_id": message_id,
                        "ts": time.time(),
                    }
                ),
                encoding="utf-8",
            )
            with suppress(OSError):
                os.chmod(RESTART_MARKER, 0o600)
        except OSError as exc:
            logger.warning("Failed to write restart marker: %s", exc)
        self._restart_requested = True
        app.stop_running()

    async def cmd_restart(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        force = bool(context.args and context.args[0].strip().lower() in ("force", "-f"))
        if self.running_chats and not force:
            await update.effective_message.reply_text(
                "⏳ 当前有任务正在运行，请等待完成或先 /stop；"
                "如需强制重启请发送 <code>/restart force</code>。",
                parse_mode=ParseMode.HTML,
            )
            return

        syntax_err = self._preflight_syntax_check()
        if syntax_err:
            await update.effective_message.reply_text(
                "▎<b>重启已中止（代码语法检查未通过）</b>\n\n"
                f"<pre><code>{_h(syntax_err)}</code></pre>",
                parse_mode=ParseMode.HTML,
            )
            return

        msg = await update.effective_message.reply_text(
            self._build_restarting_card(),
            parse_mode=ParseMode.HTML,
        )
        self._begin_restart(chat_id, msg.message_id, context.application)

    async def _post_init(self, app: Application) -> None:
        """Start local approval bridge, run startup self-checks, and register bot commands."""
        self._bot_app = app
        self.approval_bridge.bind_bot(app.bot)
        await asyncio.to_thread(self._cleanup_old_uploads)
        await self.approval_bridge.start()

        checks = await asyncio.to_thread(
            run_startup_diagnostics,
            BASE_DIR,
            agy_bin=self.agy_bin,
            state_file=STATE_FILE,
            audit_log_path=self.audit_log_path,
        )
        self._startup_checks = checks
        ok_cnt, warn_cnt, fail_cnt = summarize_diagnostics(checks)
        logger.info(
            "Startup diagnostics: %d ok, %d warn, %d fail",
            ok_cnt,
            warn_cnt,
            fail_cnt,
        )
        for item in checks:
            if item.status != "ok":
                logger.warning(
                    "Startup check [%s] %s: %s",
                    item.status.upper(),
                    item.name,
                    item.detail,
                )

        if self.require_approval_hook:
            hook_check = next((c for c in checks if c.name == "hooks"), None)
            if hook_check is None or hook_check.status != "ok":
                detail = hook_check.detail if hook_check is not None else "未知钩子状态"
                logger.error(
                    "REQUIRE_APPROVAL_HOOK=true but approval hook check failed: %s",
                    detail,
                )
                await self.approval_bridge.stop()
                raise RuntimeError(
                    f"REQUIRE_APPROVAL_HOOK=true: 审批钩子健康检查未通过（{detail}）"
                )

        scopes = (
            BotCommandScopeDefault(),
            BotCommandScopeAllPrivateChats(),
            BotCommandScopeAllGroupChats(),
            BotCommandScopeAllChatAdministrators(),
        )
        for scope in scopes:
            try:
                await app.bot.delete_my_commands(scope=scope)
            except TelegramError as exc:
                logger.warning("Failed to clear commands for scope %s: %s", scope.type, exc)

        try:
            await app.bot.set_my_commands(
                list(BOT_COMMANDS),
                scope=BotCommandScopeAllPrivateChats(),
            )
            logger.info("Registered %d Telegram bot commands (private chats only).", len(BOT_COMMANDS))
        except TelegramError as exc:
            logger.warning("Failed to register Telegram bot commands: %s", exc)

        for uid in sorted(self.allowed_users)[:5]:
            self._schedule_prewarm(uid)

        self._pending_cleanup_task = asyncio.create_task(self._cleanup_stale_approvals())

        await self._notify_restart_complete(app)

    async def _notify_restart_complete(self, app: Application) -> None:
        if not RESTART_MARKER.is_file():
            return
        try:
            payload = json.loads(RESTART_MARKER.read_text(encoding="utf-8"))
        except Exception:
            payload = None
        try:
            RESTART_MARKER.unlink(missing_ok=True)
        except OSError:
            pass
        if not isinstance(payload, dict):
            return
        ts = float(payload.get("ts") or 0)
        if (time.time() - ts) > 120:
            return
        chat_id = payload.get("chat_id")
        message_id = payload.get("message_id")
        if not isinstance(chat_id, int):
            return
        elapsed = max(0.0, time.time() - ts)
        done_text, done_markup = self._build_restarted_card(chat_id, elapsed)
        if isinstance(message_id, int):
            try:
                await app.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=done_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=done_markup,
                )
                return
            except TelegramError:
                pass
        try:
            await app.bot.send_message(
                chat_id=chat_id,
                text=done_text,
                parse_mode=ParseMode.HTML,
                reply_markup=done_markup,
            )
        except TelegramError:
            pass

    async def _post_shutdown(self, app: Application) -> None:
        self._shutting_down = True
        for task in list(self._prewarm_tasks.values()):
            if not task.done():
                task.cancel()
        self._prewarm_tasks.clear()
        for task in list(self._redelivery_tasks.values()):
            if not task.done():
                task.cancel()
        self._redelivery_tasks.clear()
        for batch in list(self._media_groups.values()):
            if batch.flush_task and not batch.flush_task.done():
                batch.flush_task.cancel()
        self._media_groups.clear()
        self.pending_queues.clear()
        if self._pending_cleanup_task and not self._pending_cleanup_task.done():
            self._pending_cleanup_task.cancel()
            try:
                await self._pending_cleanup_task
            except asyncio.CancelledError:
                pass
        await self.approval_bridge.stop()
        for chat_id in list(self.sessions.keys()):
            await self._close_session(chat_id)

    def run(self) -> None:
        builder = (
            ApplicationBuilder()
            .token(self.token)
            .concurrent_updates(True)
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
        )
        if self.proxy_url:
            logger.info("Using Telegram proxy: %s", self.proxy_url)
            builder = builder.proxy(self.proxy_url).get_updates_proxy(self.proxy_url)

        app = builder.build()
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("help", self.cmd_start))
        app.add_handler(CommandHandler("new", self.cmd_new))
        app.add_handler(CommandHandler("stop", self.cmd_stop))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CommandHandler("context", self.cmd_context))
        app.add_handler(CommandHandler("compact", self.cmd_compact))
        app.add_handler(CommandHandler("memory", self.cmd_memory))
        app.add_handler(CommandHandler("usage", self.cmd_usage))
        app.add_handler(CommandHandler("cd", self.cmd_cd))
        app.add_handler(CommandHandler("model", self.cmd_model))
        app.add_handler(CommandHandler("effort", self.cmd_effort))
        app.add_handler(CommandHandler("mode", self.cmd_mode))
        app.add_handler(CommandHandler("sandbox", self.cmd_sandbox))
        app.add_handler(CommandHandler("verbose", self.cmd_verbose))
        app.add_handler(CommandHandler("resume", self.cmd_resume))
        app.add_handler(CommandHandler("restart", self.cmd_restart))
        app.add_handler(CallbackQueryHandler(self.on_status_callback, pattern=r"^status:"))
        app.add_handler(CallbackQueryHandler(self.on_settings_callback, pattern=r"^cfg:"))
        app.add_handler(CallbackQueryHandler(self.on_resume_callback, pattern=r"^resume:"))
        app.add_handler(CallbackQueryHandler(self.on_model_callback, pattern=r"^model:"))
        app.add_handler(CallbackQueryHandler(self.on_usage_callback, pattern=r"^usage:"))
        app.add_handler(CallbackQueryHandler(self.on_memory_callback, pattern=r"^memory:"))
        app.add_handler(CallbackQueryHandler(self.on_context_callback, pattern=r"^context:"))
        app.add_handler(CallbackQueryHandler(self.on_approval_callback, pattern=r"^approve:"))
        app.add_handler(CallbackQueryHandler(self.on_queue_callback, pattern=r"^queue:"))
        media_filter = (
            filters.Document.ALL
            | filters.PHOTO
            | filters.VOICE
            | filters.AUDIO
            | filters.VIDEO
            | filters.VIDEO_NOTE
        )
        app.add_handler(MessageHandler(media_filter, self.on_media))
        app.add_handler(MessageHandler(filters.COMMAND, self.on_passthrough_command))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text))

        logger.info(
            "Starting agy Telegram bot (agy=%s, allowed_users=%s)",
            self.agy_bin,
            sorted(self.allowed_users),
        )
        app.run_polling(drop_pending_updates=True)
        if self._restart_requested:
            logger.info("Re-executing bot process via os.execv...")
            os.environ["AGY_TG_HOT_RESTART"] = "1"
            os.environ["AGY_TG_PREV_ALLOW_UNSAFE"] = (
                "1" if self.allow_unsafe_mode else "0"
            )
            os.environ["AGY_TG_PREV_ALLOW_SANDBOX_OFF"] = (
                "1" if self.allow_sandbox_off else "0"
            )
            os.environ["AGY_TG_PREV_ALLOWED_USERS"] = ",".join(
                str(uid) for uid in sorted(self.allowed_users)
            )
            os.environ["AGY_TG_PREV_AGY_BIN"] = self.agy_bin
            os.environ["AGY_TG_PREV_PATH"] = self._startup_path
            os.environ["AGY_TG_PREV_REQUIRE_HOOK"] = (
                "1" if self.require_approval_hook else "0"
            )
            os.environ["AGY_TG_PREV_REQUIRE_FILE_APPROVAL"] = (
                "1" if self.require_file_approval else "0"
            )
            os.environ["AGY_TG_PREV_DENY_UNKNOWN_TOOLS"] = (
                "1" if self.deny_unknown_tools else "0"
            )
            os.environ["AGY_TG_PREV_STRICT_ENV"] = "1" if self.strict_env else "0"
            os.environ["AGY_TG_PREV_ALLOWED_WORKDIRS"] = ",".join(
                str(p) for p in self.allowed_workdirs
            )
            sys.stdout.flush()
            sys.stderr.flush()
            os.execv(
                sys.executable,
                [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
            )


def main() -> None:
    bot = AgyTelegramBot()
    bot.run()


if __name__ == "__main__":
    main()
