"""Telegram two-way conversational controller for Antigravity CLI (`agy`)."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import py_compile
import re
import secrets
import signal
import sys
import time
from collections import defaultdict, deque
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from telegram import (
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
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
from session_runtime import (
    MAX_UPLOAD_BYTES,
    BotStateStore,
    PendingApproval,
    PersistentSession,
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

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"
RESTART_MARKER = BASE_DIR / ".restart_notify.json"
UPLOAD_DIR = BASE_DIR / "uploads"
MODEL_CACHE_TTL = 300.0
APPROVAL_TIMEOUT = 120.0
MEDIA_GROUP_DEBOUNCE_SECS = 0.5
MAX_QUEUED_PROMPTS = 3
_UNSET = object()
_BOT_PRIVATE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "TELEGRAM_BOT_TOKEN",
        "ALLOWED_USER_IDS",
        "TELEGRAM_PROXY",
        "ALLOW_UNSAFE_MODE",
        "AGY_SKIP_PERMISSIONS",
        "AGY_TG_HOT_RESTART",
        "AGY_TG_PREV_ALLOW_UNSAFE",
    }
)


@dataclass
class _QueuedTurn:
    item_id: str
    update: Update
    context: ContextTypes.DEFAULT_TYPE
    prompt: str
    preview: str
    notice_msg: Any = None
    retired: bool = False
    retire_fallback: str | None = None


@dataclass
class _MediaGroupBatch:
    update: Update
    context: ContextTypes.DEFAULT_TYPE
    paths: list[Path] = field(default_factory=list)
    captions: list[str] = field(default_factory=list)
    quote_text: str = ""
    in_flight: int = 0
    flush_task: asyncio.Task[None] | None = None
    rejected_busy: bool = False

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


class AgyTelegramBot:
    def __init__(self) -> None:
        hot_restart = os.environ.pop("AGY_TG_HOT_RESTART", "") == "1"
        prev_allow_unsafe = os.environ.pop("AGY_TG_PREV_ALLOW_UNSAFE", None)
        load_dotenv(BASE_DIR / ".env", override=hot_restart)

        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not self.token:
            raise RuntimeError("Missing required environment variable: TELEGRAM_BOT_TOKEN")

        raw_allowed = os.environ.get("ALLOWED_USER_IDS", "").strip()
        self.allowed_users: set[int] = set()
        for part in raw_allowed.split(","):
            part = part.strip()
            if part:
                self.allowed_users.add(int(part))
        if not self.allowed_users:
            raise RuntimeError(
                "ALLOWED_USER_IDS must be set with at least one numeric Telegram user ID."
            )

        self.agy_bin = resolve_agy_bin()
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
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        with suppress(OSError):
            os.chmod(UPLOAD_DIR, 0o700)
        home_dir = str(Path.home())
        default_workdir = os.environ.get("AGY_WORKDIR", home_dir).strip() or home_dir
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
            sandbox=parse_bool(os.environ.get("AGY_SANDBOX"), default=True),
            skip_permissions=(env_skip_perms and self.allow_unsafe_mode),
            verbose=parse_bool(os.environ.get("AGY_VERBOSE"), default=False),
        )
        self.store = BotStateStore(STATE_FILE, defaults)
        if not self.allow_unsafe_mode:
            downgraded = False
            for chat_cfg in self.store.chats.values():
                if chat_cfg.skip_permissions:
                    chat_cfg.skip_permissions = False
                    downgraded = True
            if downgraded:
                self.store.save()
        self.env_models = parse_env_models(os.environ.get("AGY_MODELS", ""))
        self._cached_models: list[tuple[str, str]] = []
        self._models_cached_at: float = 0.0
        self._recent_sessions_cache: dict[int, list[SessionSummary]] = {}
        self._bot_app: Application | None = None
        self.approval_bridge = ApprovalBridge(
            allowed_users=self.allowed_users,
            approval_timeout=APPROVAL_TIMEOUT,
        )
        self._prewarm_tasks: dict[int, asyncio.Task[None]] = {}
        self._prewarm_sem: asyncio.Semaphore = asyncio.Semaphore(3)
        self._subcmd_sem: asyncio.Semaphore = asyncio.Semaphore(3)
        self._media_groups: dict[tuple[int, str], _MediaGroupBatch] = {}
        self.pending_queues: dict[int, deque[_QueuedTurn]] = defaultdict(deque)
        self._pending_cleanup_task: asyncio.Task[None] | None = None
        self._shutting_down: bool = False
        self._restart_requested: bool = False
        self.chat_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.sessions: dict[int, PersistentSession] = {}
        self.running_chats: set[int] = set()
        self.cancelled_chats: set[int] = set()

    def is_allowed(self, update: Update) -> bool:
        user = update.effective_user
        if user and user.id in self.allowed_users:
            return True
        if user:
            logger.warning(
                "Blocked unauthorized Telegram user id=%s username=%s",
                user.id,
                user.username,
            )
        return False

    def build_agy_cmd(
        self, cfg: ChatConfig, extra_dirs: list[str] | None = None
    ) -> list[str]:
        cmd = [
            self.agy_bin,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--add-dir",
            str(UPLOAD_DIR),
        ]
        if cfg.conversation_id:
            cmd.extend(["-r", cfg.conversation_id])
        for directory in extra_dirs or []:
            if directory != str(UPLOAD_DIR):
                cmd.extend(["--add-dir", directory])
        if cfg.model:
            cmd.extend(["--model", cfg.model])
        active_effort = cfg.effort or self.effort
        if active_effort and not has_explicit_effort_suffix(cfg.model):
            cmd.extend(["--effort", active_effort])
        if cfg.sandbox:
            cmd.append("--sandbox")
        if cfg.skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        elif cfg.mode:
            cmd.extend(["--mode", cfg.mode])
        if self.print_timeout and self.print_timeout != "0":
            cmd.extend(["--print-timeout", self.print_timeout])
        return cmd

    @staticmethod
    def should_enable_approval(cfg: ChatConfig) -> bool:
        """Enable Telegram PreToolUse approval only for accept-edits/auto modes."""
        return not cfg.skip_permissions and cfg.mode in ("accept-edits", "auto")

    @staticmethod
    def _build_child_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
        """Return a sanitized environment for agy child processes without Bot tokens/secrets."""
        src = base_env if base_env is not None else dict(os.environ)
        return {
            k: v
            for k, v in src.items()
            if k not in _BOT_PRIVATE_ENV_KEYS and not k.startswith("AGY_TG_")
        }

    async def _start_session(self, chat_id: int, cfg: ChatConfig) -> PersistentSession:
        workdir = cfg.workdir if Path(cfg.workdir).is_dir() else str(Path.home())
        cmd = self.build_agy_cmd(cfg)
        env = self._build_child_env()
        if cfg.skip_permissions:
            env["AGY_TG_SKIP_PERMS"] = "1"
        self.approval_bridge.inject_env(
            env,
            chat_id=chat_id,
            enabled=self.should_enable_approval(cfg),
        )

        logger.info(
            "Starting persistent agy session for chat=%s cwd=%s conv=%s",
            chat_id,
            workdir,
            cfg.conversation_id,
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=workdir,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=32 * 1024 * 1024,
            start_new_session=True,
        )
        try:
            session = PersistentSession(proc)
            self.sessions[chat_id] = session
            return session
        except BaseException:
            with suppress(ProcessLookupError, OSError):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            raise

    async def _get_or_start_session(
        self, chat_id: int, cfg: ChatConfig
    ) -> tuple[PersistentSession, bool]:
        """Return (session, reused)."""
        existing = self.sessions.get(chat_id)
        if existing and existing.alive:
            return existing, True
        if existing:
            await self._close_session(chat_id)
        return await self._start_session(chat_id, cfg), False

    async def _close_session(self, chat_id: int, force: bool = False) -> None:
        prewarm = self._prewarm_tasks.pop(chat_id, None)
        if prewarm and not prewarm.done() and asyncio.current_task() is not prewarm:
            prewarm.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await prewarm
        await self.approval_bridge.cancel_for_chat(chat_id)
        session = self.sessions.pop(chat_id, None)
        if session:
            await session.close(force=force)

    async def _prewarm_one(self, chat_id: int) -> None:
        if self._shutting_down:
            return
        lock = self.chat_locks[chat_id]
        if lock.locked():
            return
        async with lock:
            if self._shutting_down:
                return
            existing = self.sessions.get(chat_id)
            if existing and existing.alive:
                return
            cfg = self.store.get(chat_id)
            try:
                async with self._prewarm_sem:
                    await self._start_session(chat_id, cfg)
                logger.info("Prewarmed agy session for chat=%s", chat_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Prewarm failed for chat=%s: %s", chat_id, exc)

    def _schedule_prewarm(self, chat_id: int) -> None:
        if self._shutting_down:
            return
        prev = self._prewarm_tasks.get(chat_id)
        if prev and not prev.done():
            prev.cancel()
        task = asyncio.create_task(self._prewarm_one(chat_id))
        self._prewarm_tasks[chat_id] = task

        def _cleanup(done_task: asyncio.Task[None]) -> None:
            if self._prewarm_tasks.get(chat_id) is done_task:
                self._prewarm_tasks.pop(chat_id, None)

        task.add_done_callback(_cleanup)

    async def _restart_session_bg(self, chat_id: int) -> None:
        await self._close_session(chat_id)
        self._schedule_prewarm(chat_id)

    # ---------------- Background Maintenance & Approval Callback ----------------

    async def _reap_idle_sessions(self) -> int:
        """Close persistent agy child processes that have been idle past session_idle_timeout."""
        if self.session_idle_timeout <= 0:
            return 0
        now = time.monotonic()
        reaped = 0
        for chat_id, session in list(self.sessions.items()):
            if chat_id in self.running_chats or self.pending_queues.get(chat_id):
                continue
            lock = self.chat_locks[chat_id]
            if lock.locked():
                continue
            if (now - session.last_active_at) < self.session_idle_timeout:
                continue
            async with lock:
                cur = self.sessions.get(chat_id)
                if (
                    cur is None
                    or chat_id in self.running_chats
                    or self.pending_queues.get(chat_id)
                    or (time.monotonic() - cur.last_active_at) < self.session_idle_timeout
                ):
                    continue
                logger.info(
                    "Hibernating idle agy session for chat=%s (idle %.0fs) to free RAM.",
                    chat_id,
                    time.monotonic() - cur.last_active_at,
                )
                await self._close_session(chat_id)
                reaped += 1
        return reaped

    async def _cleanup_stale_approvals(self) -> None:
        """Periodically clean up stale approvals, idle sessions, and expired uploads."""
        last_upload_cleanup = time.monotonic()
        while not self._shutting_down:
            try:
                await asyncio.sleep(60)  # Run every minute
                self.approval_bridge.cleanup_stale(max_age_secs=300.0)
                await self._reap_idle_sessions()
                now = time.monotonic()
                if (now - last_upload_cleanup) >= 86400:
                    await asyncio.to_thread(self._cleanup_old_uploads)
                    last_upload_cleanup = now
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Background maintenance error: %s", exc)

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

    @staticmethod
    def _strip_html_fallback(html_text: str) -> str:
        plain = html.unescape(re.sub(r"<[^>]+>", "", html_text or "")).strip()
        return plain[:4090] if plain else "(无内容)"

    async def _reply_html_card(
        self,
        update: Update,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Any:
        if text and len(text) <= 4096:
            try:
                return await update.effective_message.reply_text(
                    text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
            except BadRequest as exc:
                logger.warning("HTML card reply fallback to plain text: %s", exc)
        return await update.effective_message.reply_text(
            self._strip_html_fallback(text),
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )

    async def _edit_html_card(
        self,
        query: Any,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        if text and len(text) <= 4096:
            try:
                await query.edit_message_text(
                    text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
                return
            except BadRequest as exc:
                if "Message is not modified" in str(exc):
                    return
                logger.warning("HTML card edit fallback to plain text: %s", exc)
            except TelegramError as exc:
                logger.debug("HTML card edit error: %s", exc)
                return

        try:
            await query.edit_message_text(
                self._strip_html_fallback(text),
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                logger.debug("Plain card edit ignored: %s", exc)
        except TelegramError as exc:
            logger.debug("Plain card edit error: %s", exc)

    async def safe_reply_md(self, update: Update, text: str) -> Any:
        rendered = markdown_to_telegram_html(text)
        if rendered and len(rendered) <= 4096:
            for attempt in range(2):
                try:
                    return await update.effective_message.reply_text(
                        rendered,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                except RetryAfter as exc:
                    if attempt == 0:
                        await asyncio.sleep(min(float(exc.retry_after) + 0.5, 12.0))
                        continue
                    break
                except BadRequest as exc:
                    logger.debug("HTML reply fallback to plain text: %s", exc)
                    break
        for attempt in range(2):
            try:
                return await update.effective_message.reply_text(text[:4090])
            except RetryAfter as exc:
                if attempt == 0:
                    await asyncio.sleep(min(float(exc.retry_after) + 0.5, 12.0))
                    continue
                raise

    async def safe_edit(self, message: Any, text: str) -> None:
        if not text:
            return
        rendered = markdown_to_telegram_html(text)
        if rendered and len(rendered) <= 4096:
            try:
                await message.edit_text(
                    rendered,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                return
            except RetryAfter as exc:
                logger.debug("Rate-limited during HTML edit (%ss); skipping preview.", exc.retry_after)
                return
            except BadRequest as exc:
                if "Message is not modified" in str(exc):
                    return
                logger.debug("HTML edit fallback to plain text: %s", exc)
            except TelegramError as exc:
                logger.debug("Telegram edit error: %s", exc)
                return

        trimmed = text[:4090]
        try:
            await message.edit_text(trimmed)
        except RetryAfter:
            return
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                logger.debug("Edit message ignored: %s", exc)
        except TelegramError as exc:
            logger.debug("Telegram edit error: %s", exc)

    def _is_above_approval_card(self, chat_id: int, status_msg: Any) -> bool:
        if status_msg is None:
            return False
        msg_id = getattr(status_msg, "message_id", None)
        last_app_id = self.approval_bridge.get_last_message_id(chat_id)
        if not isinstance(msg_id, int) or not isinstance(last_app_id, int):
            return False
        return msg_id < last_app_id

    async def _retire_old_status_msg(self, status_msg: Any) -> None:
        delete_fn = getattr(status_msg, "delete", None)
        if callable(delete_fn):
            try:
                await delete_fn()
                return
            except Exception as exc:
                logger.debug("Could not delete superseded status message: %s", exc)
        await self.safe_edit(status_msg, "⬇️ *回复已移至下方*")

    async def send_final_reply(
        self, update: Update, status_msg: Any | None, text: str
    ) -> None:
        chat = getattr(update, "effective_chat", None)
        chat_id = getattr(chat, "id", None)
        chunks = split_markdown_chunks(text)
        if status_msg is not None and isinstance(chat_id, int):
            if self._is_above_approval_card(chat_id, status_msg):
                old_msg = status_msg
                for chunk in chunks:
                    await self.safe_reply_md(update, chunk)
                await self._retire_old_status_msg(old_msg)
                return
        if status_msg is None:
            for chunk in chunks:
                await self.safe_reply_md(update, chunk)
        else:
            await self.safe_edit(status_msg, chunks[0])
            for extra in chunks[1:]:
                await self.safe_reply_md(update, extra)

    async def _typing_loop(self, bot: Any, chat_id: int, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            except TelegramError:
                pass
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=4.0)
            except asyncio.TimeoutError:
                continue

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

        while True:
            raw_line = await _readline_safe(session.proc.stdout)
            if not raw_line:
                return state, True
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
                        status_msg_box[0] = await self.safe_reply_md(update, preview)
                        await self._retire_old_status_msg(old_msg)
                        last_preview = preview
                        last_edit_ts = now
                    else:
                        await self.safe_edit(status_msg_box[0], preview)
                        last_preview = preview
                        last_edit_ts = now

    @staticmethod
    def _extract_reply_quote(msg: Any, max_chars: int = 1200) -> str:
        """Extract quoted text from Telegram swipe-to-reply or partial text quote."""
        if msg is None:
            return ""
        quote_obj = getattr(msg, "quote", None)
        quote_txt = (getattr(quote_obj, "text", None) or "").strip()
        if quote_txt:
            return quote_txt[:max_chars] + ("…" if len(quote_txt) > max_chars else "")
        reply = getattr(msg, "reply_to_message", None)
        if reply is None:
            return ""
        raw = (
            getattr(reply, "text", None) or getattr(reply, "caption", None) or ""
        ).strip()
        if not raw:
            return ""
        return raw[:max_chars] + ("…" if len(raw) > max_chars else "")

    @classmethod
    def _with_reply_quote(cls, msg: Any, prompt: str) -> str:
        quoted = cls._extract_reply_quote(msg)
        if not quoted:
            return prompt
        return f"[引用上下文]\n{quoted}\n\n[当前消息]\n{prompt}"

    async def _retire_queue_notice(
        self, notice_msg: Any, fallback_text: str | None = None
    ) -> None:
        if notice_msg is None:
            return
        delete_fn = getattr(notice_msg, "delete", None)
        if fallback_text is None and callable(delete_fn):
            try:
                await delete_fn()
                return
            except Exception as exc:
                logger.debug("Could not delete queue notice: %s", exc)
        if fallback_text:
            edit_fn = getattr(notice_msg, "edit_text", None)
            if callable(edit_fn):
                with suppress(TelegramError, Exception):
                    await edit_fn(fallback_text, reply_markup=None)

    async def _clear_chat_queue(
        self, chat_id: int, reason: str = "🛑 已随会话操作取消排队"
    ) -> int:
        q = self.pending_queues.get(chat_id)
        if not q:
            return 0
        items = list(q)
        q.clear()
        for item in items:
            item.retired = True
            item.retire_fallback = reason
            await self._retire_queue_notice(item.notice_msg, fallback_text=reason)
        return len(items)

    async def _enqueue_busy_prompt(
        self,
        chat_id: int,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        prompt: str,
    ) -> None:
        q = self.pending_queues[chat_id]
        if len(q) >= MAX_QUEUED_PROMPTS:
            await update.effective_message.reply_text(
                f"⏳ 待办队列已满（最多排队 {MAX_QUEUED_PROMPTS} 条），请等待当前任务完成或发送 /stop 中断。"
            )
            return
        item_id = secrets.token_hex(4)
        preview = " ".join(prompt.split())
        short_preview = preview[:60] + ("…" if len(preview) > 60 else "")
        item = _QueuedTurn(
            item_id=item_id,
            update=update,
            context=context,
            prompt=prompt,
            preview=short_preview,
        )
        q.append(item)
        pos = len(q)
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "❌ 取消排队", callback_data=f"queue:cancel:{item_id}"
                    )
                ]
            ]
        )
        item.notice_msg = await self._reply_html_card(
            update,
            f"📥 <b>已加入待办队列</b>（第 <b>{pos}</b> 条）\n\n"
            f"<blockquote><code>{_h(short_preview)}</code></blockquote>\n\n"
            "<i>当前任务结束后将自动接着执行</i>",
            reply_markup=markup,
        )
        if item.retired:
            await self._retire_queue_notice(
                item.notice_msg, fallback_text=item.retire_fallback
            )

    async def on_queue_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权操作", show_alert=True)
            return
        chat = update.effective_chat
        if not chat:
            await query.answer()
            return
        parts = (query.data or "").split(":", 2)
        if len(parts) != 3 or parts[1] != "cancel":
            await query.answer()
            return
        target_id = parts[2]
        q = self.pending_queues.get(chat.id)
        removed = False
        if q:
            for item in list(q):
                if item.item_id == target_id:
                    q.remove(item)
                    removed = True
                    break
        if removed:
            await query.answer("已取消排队")
            with suppress(TelegramError, Exception):
                await query.edit_message_text("🗑️ 已取消该条排队消息。", reply_markup=None)
        else:
            await query.answer("该消息已开始执行或已处理", show_alert=True)
            with suppress(TelegramError, Exception):
                await query.edit_message_reply_markup(reply_markup=None)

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
                    q = self.pending_queues.get(chat_id)
                    if not q:
                        self.running_chats.discard(chat_id)
                        break
                    next_item = q.popleft()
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
            if is_compact:
                status_msg_box[0] = await self.safe_reply_md(
                    update, "📦 正在压缩会话上下文，保留核心记忆..."
                )
            session, reused = await self._get_or_start_session(chat_id, cfg)
            try:
                state, hit_eof = await self._run_turn(
                    update, chat_id, cfg, prompt, session, status_msg_box
                )
            except (BrokenPipeError, ConnectionResetError):
                hit_eof = True
                state = StreamState(conversation_id=cfg.conversation_id)

            # Only auto-restart a warm session if it died idle before any turn activity
            if (
                hit_eof
                and reused
                and chat_id not in self.cancelled_chats
                and not state.has_turn_activity
            ):
                logger.warning(
                    "Idle warm agy session for chat=%s exited before turn activity; restarting once.",
                    chat_id,
                )
                await self._close_session(chat_id)
                session = await self._start_session(chat_id, cfg)
                state, hit_eof = await self._run_turn(
                    update, chat_id, cfg, prompt, session, status_msg_box
                )

            if chat_id in self.cancelled_chats:
                was_cancelled = True
                await self._close_session(chat_id)
                if status_msg_box[0] is not None:
                    await self.send_final_reply(
                        update, status_msg_box[0], "🛑 任务已中断。"
                    )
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
                if ctx_stats is None:
                    ctx_stats = await asyncio.to_thread(
                        read_context_stats, cfg.conversation_id
                    )
                if (
                    ctx_stats
                    and ctx_stats.compacted_after_last_call
                    and ctx_stats.pre_compact_context_tokens > 0
                ):
                    final_text = (
                        "✅ **会话上下文已压缩**\n\n"
                        f"> 上下文已从 `{format_tokens(ctx_stats.pre_compact_context_tokens)}` "
                        f"压缩至摘要 `~{format_tokens(ctx_stats.context_tokens)}`，核心工作记忆已保留。"
                    )
                else:
                    final_text = (
                        "✅ **会话上下文已压缩**\n\n"
                        "> 历史对话已归纳为检查点摘要，核心工作记忆已保留。"
                    )

            if cfg.verbose and not hit_eof and not state.is_error:
                if ctx_stats is None:
                    ctx_stats = await asyncio.to_thread(
                        read_context_stats, cfg.conversation_id
                    )
                footer = format_turn_footer(ctx_stats, state, fallback_model=cfg.model)
                if footer:
                    final_text = final_text + footer

            await self.send_final_reply(update, status_msg_box[0], final_text)
            return False

        except FileNotFoundError:
            await self.send_final_reply(
                update,
                status_msg_box[0],
                f"❌ 找不到 agy 可执行文件: {self.agy_bin}\n请检查 .env 中的 AGY_BIN 配置。",
            )
            return False
        except Exception as exc:
            logger.exception("Error while running agy")
            await self._close_session(chat_id)
            await self.send_final_reply(
                update, status_msg_box[0], f"❌ 执行失败: {exc}"
            )
            return False
        finally:
            stop_typing.set()
            typing_task.cancel()
            _ = was_cancelled

    # ---------------- Command Handlers ----------------

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        help_text = (
            "▎<b>Antigravity 控制台</b>\n"
            "<i>常驻会话已就绪 · 支持文字、语音、图片、音视频与文件连续对话（支持引用追问与忙时自动排队）</i>\n\n"
            "▸ <b>会话控制</b>\n"
            "· /compact — 压缩当前上下文（保留记忆）\n"
            "· /learn — 沉淀经验到长期记忆或技能库\n"
            "· /new — 开启新会话（清空上下文）\n"
            "· /stop — 立即中断当前任务\n"
            "· /resume <code>&lt;ID&gt;</code> — 恢复历史会话\n"
            "· /restart — 安全重启机器人\n\n"
            "▸ <b>状态与监控</b>\n"
            "· /status — 会话面板\n"
            "· /context — 上下文占用\n"
            "· /memory — 查看长期记忆与技能库\n"
            "· /usage — 账号剩余额度与 AI Credits\n\n"
            "▸ <b>运行配置</b>\n"
            "· /model — 选择模型与推理强度\n"
            "· /effort — 单独切换当前模型推理强度\n"
            "· /mode — 切换权限模式\n"
            "· /sandbox — 开关终端沙箱\n"
            "· /verbose — 开关进度与尾注\n"
            "· /cd <code>&lt;路径&gt;</code> — 切换工作目录\n\n"
            "<i>其他官方斜杠指令（如 /plan、/goal、/grill-me、/boost）可直接发送透传给 agy</i>"
        )
        await update.effective_message.reply_text(help_text, parse_mode=ParseMode.HTML)

    async def cmd_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        if await self._reject_if_running(update, chat_id):
            return
        await self._clear_chat_queue(chat_id)
        self.approval_bridge.clear_session_allowlist(chat_id)
        cfg = self.store.get(chat_id)
        cfg.conversation_id = None
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text("✨ 已开启新会话，后台正在预热全新上下文。")

    async def cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cleared_q = await self._clear_chat_queue(chat_id, reason="🛑 已随 /stop 取消排队")
        await self.approval_bridge.cancel_for_chat(chat_id)
        session = self.sessions.get(chat_id)
        if chat_id not in self.running_chats:
            if cleared_q:
                await update.effective_message.reply_text(
                    f"🛑 已清空 {cleared_q} 条待办排队消息。"
                )
            else:
                await update.effective_message.reply_text("当前没有正在运行的任务。")
            return
        self.cancelled_chats.add(chat_id)
        if session and session.alive:
            try:
                os.killpg(os.getpgid(session.proc.pid), signal.SIGTERM)
            except ProcessLookupError:
                pass

            async def _force_kill_if_stuck() -> None:
                await asyncio.sleep(3)
                if session.alive:
                    try:
                        os.killpg(os.getpgid(session.proc.pid), signal.SIGKILL)
                    except ProcessLookupError:
                        pass

            asyncio.create_task(_force_kill_if_stuck())
        q_note = f"（同时清空 {cleared_q} 条排队消息）" if cleared_q else ""
        await update.effective_message.reply_text(
            f"🛑 已发送中断信号，正在停止当前任务{q_note}..."
        )

    async def _gather_status_telemetry(
        self, cfg: ChatConfig
    ) -> tuple[ContextStats | None, tuple[bool, str] | None]:
        if self.should_enable_approval(cfg):
            return await asyncio.gather(
                asyncio.to_thread(read_context_stats, cfg.conversation_id),
                asyncio.to_thread(inspect_hook_health),
            )
        ctx_stats = await asyncio.to_thread(read_context_stats, cfg.conversation_id)
        return ctx_stats, None

    def _build_status_card(
        self,
        chat_id: int,
        ctx_stats: ContextStats | None | object = _UNSET,
        hook_health: tuple[bool, str] | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        cfg = self.store.get(chat_id)
        session = self.sessions.get(chat_id)
        prewarm_task = self._prewarm_tasks.get(chat_id)
        q_len = len(self.pending_queues.get(chat_id) or ())
        if chat_id in self.running_chats:
            run_state = f"🔵 处理中（排队 {q_len} 条）" if q_len else "🔵 处理中"
        elif session and session.alive:
            run_state = "🟢 在线 · 已就绪"
        elif prewarm_task and not prewarm_task.done():
            run_state = "🟡 预热中..."
        else:
            run_state = "🟢 在线 · 按需唤醒"

        mode_desc = "unsafe" if cfg.skip_permissions else cfg.mode
        resolved_stats = (
            read_context_stats(cfg.conversation_id)
            if ctx_stats is _UNSET
            else ctx_stats
        )
        assert resolved_stats is None or isinstance(resolved_stats, ContextStats)
        ctx_stats = resolved_stats
        if cfg.model:
            eff_tag = (
                f" · <code>{_h(cfg.effort)}</code>"
                if (cfg.effort and not has_explicit_effort_suffix(cfg.model))
                else ""
            )
            model_html = f"<b>{_h(cfg.model)}</b>{eff_tag}"
        elif ctx_stats and ctx_stats.last_model:
            eff_tag = f" · <code>{_h(cfg.effort)}</code>" if cfg.effort else ""
            model_html = f"<b>{_h(ctx_stats.last_model)}</b> <i>(默认)</i>{eff_tag}"
        else:
            eff_tag = f" · <code>{_h(cfg.effort)}</code>" if cfg.effort else ""
            model_html = f"<i>(默认)</i>{eff_tag}"

        if ctx_stats and (ctx_stats.model_calls > 0 or ctx_stats.checkpoints > 0):
            active_model = ctx_stats.last_model or cfg.model
            max_tokens = estimate_context_window(active_model)
            used = ctx_stats.context_tokens
            ratio = (used / max_tokens) if max_tokens > 0 else 0.0
            bar = _format_quota_bar(ratio)
            icon = _context_usage_icon(ratio)
            if ctx_stats.compacted_after_last_call:
                pre_note = (
                    f"（原 {format_tokens(ctx_stats.pre_compact_context_tokens)}）"
                    if ctx_stats.pre_compact_context_tokens > 0
                    else ""
                )
                ctx_section = (
                    "▸ <b>上下文占用</b>\n"
                    f"{icon} <code>{bar}</code>  <b>~{format_tokens(used)} / {format_tokens(max_tokens)}</b>\n"
                    f"· 📦 已压缩检查点{pre_note}  ·  对话 <b>{ctx_stats.user_turns}</b> 轮"
                )
            else:
                cache_pct = round(ctx_stats.cache_hit_ratio * 100)
                ctx_section = (
                    "▸ <b>上下文占用</b>\n"
                    f"{icon} <code>{bar}</code>  <b>{format_tokens(used)} / {format_tokens(max_tokens)}</b>\n"
                    f"· 缓存命中 <b>{cache_pct}%</b> ({format_tokens(ctx_stats.last_cache_read_tokens)})  ·  "
                    f"对话 <b>{ctx_stats.user_turns}</b> 轮"
                )
        else:
            ctx_section = (
                "▸ <b>上下文占用</b>\n"
                "🟢 <code>▱▱▱▱▱▱▱▱▱▱ 0%</code>  <i>(新会话)</i>"
            )

        conv_short = _h(cfg.conversation_id) if cfg.conversation_id else "<i>(新会话)</i>"
        conv_display = f"<code>{conv_short}</code>" if cfg.conversation_id else conv_short
        sandbox_badge = "开启" if cfg.sandbox else "关闭"
        verbose_badge = "开启" if cfg.verbose else "关闭"
        hook_warn_line = ""
        if self.should_enable_approval(cfg):
            hook_ok, hook_detail = (
                hook_health if hook_health is not None else inspect_hook_health()
            )
            if not hook_ok:
                hook_warn_line = f"\n· ⚠️ 钩子 <i>{_h(hook_detail)}</i>"

        text = (
            "▎<b>Antigravity 会话面板</b>\n\n"
            f"<blockquote>{run_state}\n"
            f"模型  {model_html}\n"
            f"目录  <code>{_h(cfg.workdir)}</code></blockquote>\n\n"
            f"{ctx_section}\n\n"
            "▸ <b>运行配置</b>\n"
            f"· 权限 <code>{_h(mode_desc)}</code>  ·  沙箱 <code>{sandbox_badge}</code>  ·  进度 <code>{verbose_badge}</code>\n"
            f"· 会话 {conv_display}{hook_warn_line}"
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 刷新状态", callback_data="status:refresh"),
                    InlineKeyboardButton("🗂️ 上下文档", callback_data="status:context"),
                ],
                [
                    InlineKeyboardButton("📈 账号额度", callback_data="status:usage"),
                    InlineKeyboardButton("🤖 切换模型", callback_data="status:model"),
                ],
                [
                    InlineKeyboardButton("📜 历史会话", callback_data="status:resume"),
                    InlineKeyboardButton("⚙️ 权限开关", callback_data="status:settings"),
                ],
            ]
        )
        return text, markup

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        ctx_stats, hook_health = await self._gather_status_telemetry(cfg)
        text, markup = self._build_status_card(
            chat_id, ctx_stats=ctx_stats, hook_health=hook_health
        )
        await self._reply_html_card(update, text, reply_markup=markup)

    async def on_status_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权操作", show_alert=True)
            return
        chat = update.effective_chat
        if not chat:
            await query.answer()
            return
        chat_id = chat.id
        action = (query.data or "").split(":", 1)[-1]

        if action == "context":
            cfg = self.store.get(chat_id)
            stats = await asyncio.to_thread(read_context_stats, cfg.conversation_id)
            text = format_context_report(cfg, stats)
            markup = self._context_keyboard()
            await query.answer()
        elif action == "usage":
            await query.answer("正在获取额度...")
            text = await self.fetch_usage_text()
            markup = self._usage_keyboard()
        elif action == "model":
            await query.answer("正在加载模型列表...")
            cfg = self.store.get(chat_id)
            models, err = await self.fetch_available_models(force_refresh=False)
            text, markup = self._build_model_picker(cfg, models, notice=err)
        elif action == "resume":
            cfg = self.store.get(chat_id)
            sessions = await asyncio.to_thread(list_recent_sessions, 8)
            text, markup = self._build_resume_card(chat_id, cfg, sessions=sessions)
            await query.answer()
        elif action == "settings":
            cfg = self.store.get(chat_id)
            text, markup = self._build_settings_card(cfg, chat_id=chat_id)
            await query.answer()
        else:
            cfg = self.store.get(chat_id)
            ctx_stats, hook_health = await self._gather_status_telemetry(cfg)
            text, markup = self._build_status_card(
                chat_id, ctx_stats=ctx_stats, hook_health=hook_health
            )
            await query.answer("已刷新")

        await self._edit_html_card(query, text, reply_markup=markup)

    def _memory_keyboard(self, view: str = "summary") -> InlineKeyboardMarkup:
        if view == "full":
            row1 = [
                InlineKeyboardButton("📋 返回摘要", callback_data="memory:summary"),
                InlineKeyboardButton("🔄 刷新记忆", callback_data="memory:full"),
            ]
        else:
            row1 = [
                InlineKeyboardButton("📖 查看全文", callback_data="memory:full"),
                InlineKeyboardButton("🔄 刷新记忆", callback_data="memory:summary"),
            ]
        return InlineKeyboardMarkup(
            [
                row1,
                [InlineKeyboardButton("📊 状态面板", callback_data="status:refresh")],
            ]
        )

    async def cmd_memory(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        view = (
            "full"
            if (context.args and context.args[0].strip().lower() in ("full", "all", "全文"))
            else "summary"
        )
        snap = await asyncio.to_thread(read_memory_snapshot, cfg.workdir)
        text = format_memory_report(snap, view=view)
        await self._reply_html_card(
            update, text, reply_markup=self._memory_keyboard(view=view)
        )

    async def on_memory_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权操作", show_alert=True)
            return
        chat = update.effective_chat
        if not chat:
            await query.answer()
            return
        cfg = self.store.get(chat.id)
        action = (query.data or "").split(":", 1)[-1]
        view = "full" if action == "full" else "summary"
        snap = await asyncio.to_thread(read_memory_snapshot, cfg.workdir)
        text = format_memory_report(snap, view=view)
        await query.answer("已刷新" if view == "summary" else "已展开全文")
        await self._edit_html_card(
            query, text, reply_markup=self._memory_keyboard(view=view)
        )

    def _context_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 刷新上下文", callback_data="context:refresh"),
                    InlineKeyboardButton("📦 压缩上下文", callback_data="context:compact"),
                ],
                [
                    InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
                ],
            ]
        )

    async def cmd_compact(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not cfg.conversation_id:
            await update.effective_message.reply_text("当前是新会话，暂无需要压缩的上下文。")
            return
        extra = " ".join(context.args).strip() if context.args else ""
        prompt = f"/compact {extra}" if extra else "/compact"
        await self.execute_prompt(update, context, prompt)

    async def cmd_context(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        stats = await asyncio.to_thread(read_context_stats, cfg.conversation_id)
        text = format_context_report(cfg, stats)
        await self._reply_html_card(update, text, reply_markup=self._context_keyboard())

    async def on_context_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权操作", show_alert=True)
            return
        chat = update.effective_chat
        if not chat:
            await query.answer()
            return
        chat_id = chat.id
        action = (query.data or "").split(":", 1)[-1]
        cfg = self.store.get(chat_id)

        if action == "compact":
            if not cfg.conversation_id:
                await query.answer("当前是新会话，暂无需要压缩的上下文", show_alert=True)
                return
            if self._is_chat_busy(chat_id):
                await query.answer("⏳ 当前有任务正在运行，请稍候", show_alert=True)
                return
            await query.answer("📦 正在压缩上下文...")
            await self.execute_prompt(update, context, "/compact")
            cfg = self.store.get(chat_id)
            stats = await asyncio.to_thread(read_context_stats, cfg.conversation_id)
            text = format_context_report(cfg, stats)
            await self._edit_html_card(
                query, text, reply_markup=self._context_keyboard()
            )
            return

        stats = await asyncio.to_thread(read_context_stats, cfg.conversation_id)
        text = format_context_report(cfg, stats)
        await query.answer("已刷新")
        await self._edit_html_card(query, text, reply_markup=self._context_keyboard())

    async def _run_agy_subcommand(
        self,
        subcmd: str,
        extra_args: list[str],
        timeout_msg: str,
        timeout: float = 15.0,
    ) -> tuple[int, str, str]:
        """Run a short-lived agy subcommand asynchronously with process-group cleanup."""
        async with self._subcmd_sem:
            try:
                proc = await asyncio.create_subprocess_exec(
                    self.agy_bin,
                    subcmd,
                    *extra_args,
                    env=self._build_child_env(),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                )
            except FileNotFoundError:
                return -1, "", f"找不到 agy 可执行文件: {self.agy_bin}"
            except Exception as exc:
                return -1, "", str(exc)

            async def _kill_proc_group() -> None:
                if proc.returncode is None:
                    with suppress(ProcessLookupError, OSError):
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                with suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)

            try:
                stdout_b, stderr_b = await asyncio.wait_for(
                    proc.communicate(), timeout=timeout
                )
            except asyncio.TimeoutError:
                await _kill_proc_group()
                return -1, "", timeout_msg
            except asyncio.CancelledError:
                await _kill_proc_group()
                raise

            rc = proc.returncode if proc.returncode is not None else -1
            return (
                rc,
                stdout_b.decode("utf-8", errors="replace"),
                stderr_b.decode("utf-8", errors="replace"),
            )

    async def fetch_credits_info(self) -> CreditsInfo:
        rc, out, err = await self._run_agy_subcommand(
            "-p",
            ["/credits", "--output-format", "json"],
            "查询 AI Credits 超时",
        )
        if rc == 0 and out.strip():
            return parse_agy_credits_output(out)
        detail = (err or out).strip()[:200]
        return CreditsInfo(logged_in=False, error=detail or f"code={rc}")

    async def fetch_usage_text(self) -> str:
        usage_res, credits_info = await asyncio.gather(
            self._run_agy_subcommand("usage", ["--json"], "查询剩余额度超时"),
            self.fetch_credits_info(),
        )
        rc, out, err = usage_res
        if rc == 0 and out.strip():
            return format_agy_usage_output(out, credits_info=credits_info)

        rc_txt, out_txt, err_txt = await self._run_agy_subcommand(
            "usage", [], "查询剩余额度超时"
        )
        if rc_txt == 0 and out_txt.strip():
            return format_agy_usage_output(out_txt, credits_info=credits_info)

        detail = (err or err_txt or out or out_txt).strip()
        if len(detail) > 500:
            detail = detail[:500] + "…"
        return (
            f"<b>❌ 查询剩余额度失败</b> <i>(code={rc})</i>\n\n"
            f"<pre><code>{_h(detail or '(无详细错误信息)')}</code></pre>"
        )

    def _usage_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 刷新额度", callback_data="usage:refresh"),
                    InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
                ]
            ]
        )

    async def cmd_usage(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except TelegramError:
            pass
        text = await self.fetch_usage_text()
        await self._reply_html_card(update, text, reply_markup=self._usage_keyboard())

    async def on_usage_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权限操作", show_alert=True)
            return

        if (query.data or "") == "usage:refresh":
            await query.answer("正在刷新额度...")
            text = await self.fetch_usage_text()
            await self._edit_html_card(query, text, reply_markup=self._usage_keyboard())

    async def cmd_cd(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not context.args:
            await update.effective_message.reply_text(
                f"▎<b>当前工作目录</b>\n\n"
                f"<blockquote><code>{_h(cfg.workdir)}</code></blockquote>\n\n"
                "<i>用法: <code>/cd /path/to/dir</code></i>",
                parse_mode=ParseMode.HTML,
            )
            return
        raw_target = " ".join(context.args).strip()
        if await self._reject_if_running(update, chat_id):
            return
        target = Path(raw_target).expanduser()
        if not target.is_absolute():
            target = (Path(cfg.workdir) / target).resolve()
        else:
            target = target.resolve()
        if not target.is_dir():
            await update.effective_message.reply_text(
                f"❌ 目录不存在: <code>{_h(target)}</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        cfg.workdir = str(target)
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"📂 工作目录已切换为: <code>{_h(cfg.workdir)}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def fetch_available_models(
        self, force_refresh: bool = False
    ) -> tuple[list[tuple[str, str]], str | None]:
        if self.env_models:
            return list(self.env_models), None

        now = time.monotonic()
        if (
            not force_refresh
            and self._cached_models
            and (now - self._models_cached_at) < MODEL_CACHE_TTL
        ):
            return list(self._cached_models), None

        rc_json, out_json, _ = await self._run_agy_subcommand(
            "models", ["--json"], "获取模型列表超时"
        )
        if rc_json == 0:
            models = parse_agy_models_output(out_json)
            if models:
                self._cached_models = models
                self._models_cached_at = time.monotonic()
                return list(models), None

        rc, out_txt, err_txt = await self._run_agy_subcommand(
            "models", [], "获取模型列表超时"
        )
        models = parse_agy_models_output(out_txt)
        if not models and err_txt:
            models = parse_agy_models_output(err_txt)
        if models:
            self._cached_models = models
            self._models_cached_at = time.monotonic()
            return list(models), None

        logger.warning(
            "agy models returned no parseable models (rc=%s) stdout=%r stderr=%r",
            rc,
            out_txt[:300],
            err_txt[:300],
        )
        snippet = (err_txt or out_txt).strip().splitlines()
        hint = snippet[0][:120] if snippet else f"exit code={rc}"
        return list(self._cached_models), f"未能从 `agy models` 解析出模型列表（{hint}）"

    def _build_model_picker(
        self,
        cfg: ChatConfig,
        models: list[tuple[str, str]],
        notice: str | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        families = group_models_by_family(models)
        current_label = ""
        for slug, label in models:
            if slug == cfg.model and label != slug:
                current_label = label
                break

        eff_note = (
            f" · 强度 <code>{_h(cfg.effort)}</code>"
            if (cfg.effort and not has_explicit_effort_suffix(cfg.model))
            else ""
        )
        if not cfg.model:
            cur_block = f"当前模型  <b>默认</b> <i>(跟随 agy 配置)</i>{eff_note}"
        elif current_label:
            cur_block = (
                f"当前模型  <b>{_h(current_label)}</b>{eff_note}\n"
                f"<code>{_h(cfg.model)}</code>"
            )
        else:
            cur_block = f"当前模型  <code>{_h(cfg.model)}</code>{eff_note}"

        lines = ["▎<b>选择模型</b>", "", f"<blockquote>{cur_block}</blockquote>"]
        if families:
            lines.append(
                "\n<i>第一步：先选择模型系列，下一步再选择推理强度</i>"
            )
        else:
            lines.append(
                "\n<i>暂未获取到可选模型，可点击下方刷新或发送 <code>/model &lt;模型名&gt;</code> 手动指定</i>"
            )
        if notice:
            lines.append(f"\n⚠️ <i>{_h(notice)}</i>")
        text = "\n".join(lines)

        default_mark = "✅ " if (not cfg.model and not cfg.effort) else ""
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    f"{default_mark}默认 (跟随 agy 配置)",
                    callback_data="model:default",
                )
            ]
        ]

        for f_idx, fam in enumerate(families[:30]):
            active_var = next((v for v in fam.variants if v.slug == cfg.model), None)
            if active_var is not None:
                if fam.uses_effort_flag:
                    tier_str = f" · {cfg.effort.capitalize()}" if cfg.effort else ""
                else:
                    tier_str = (
                        f" · {active_var.tier_short}"
                        if active_var.tier != "standard"
                        else ""
                    )
                btn_label = f"✅ {fam.name}{tier_str}  ▸"
            else:
                btn_label = f"{fam.name}  ▸"
            if len(btn_label) > 56:
                btn_label = btn_label[:53] + "..."
            rows.append(
                [InlineKeyboardButton(btn_label, callback_data=f"model:fam:{f_idx}")]
            )

        footer_row: list[InlineKeyboardButton] = []
        if not self.env_models:
            footer_row.append(
                InlineKeyboardButton("🔄 刷新列表", callback_data="model:refresh")
            )
        footer_row.append(
            InlineKeyboardButton("📊 状态面板", callback_data="status:refresh")
        )
        rows.append(footer_row)

        return text, InlineKeyboardMarkup(rows)

    def _build_effort_picker(
        self,
        cfg: ChatConfig,
        families: list[ModelFamily],
        fam_idx: int,
    ) -> tuple[str, InlineKeyboardMarkup]:
        fam = families[fam_idx]
        lines = [
            "▎<b>选择推理强度</b>",
            "",
            f"<blockquote>模型系列  <b>{_h(fam.name)}</b></blockquote>",
            "\n<i>第二步：选择思考深度（越高推理越深入，耗时略增）</i>",
        ]
        text = "\n".join(lines)

        rows: list[list[InlineKeyboardButton]] = []
        if fam.uses_effort_flag:
            slug = fam.variants[0].slug
            def_mark = "✅ " if (cfg.model == slug and not cfg.effort) else ""
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{def_mark}默认强度",
                        callback_data=f"model:eff:{fam_idx}:default",
                    )
                ]
            )
            pair: list[InlineKeyboardButton] = []
            for tier_val, _, tier_disp in EFFORT_FLAG_OPTIONS[1:]:
                mark = "✅ " if (cfg.model == slug and cfg.effort == tier_val) else ""
                pair.append(
                    InlineKeyboardButton(
                        f"{mark}{tier_disp}",
                        callback_data=f"model:eff:{fam_idx}:{tier_val}",
                    )
                )
                if len(pair) == 2:
                    rows.append(pair)
                    pair = []
            if pair:
                rows.append(pair)
        else:
            pair = []
            for v_idx, var in enumerate(fam.variants):
                mark = "✅ " if cfg.model == var.slug else ""
                pair.append(
                    InlineKeyboardButton(
                        f"{mark}{var.tier_display}",
                        callback_data=f"model:pick:{fam_idx}:{v_idx}",
                    )
                )
                if len(pair) == 2:
                    rows.append(pair)
                    pair = []
            if pair:
                rows.append(pair)

        rows.append(
            [
                InlineKeyboardButton("⬅️ 返回模型列表", callback_data="model:back"),
                InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    def _build_default_effort_picker(
        self, cfg: ChatConfig
    ) -> tuple[str, InlineKeyboardMarkup]:
        cur = cfg.effort or "默认"
        text = (
            "▎<b>切换推理强度</b>\n\n"
            f"<blockquote>当前模型  <b>默认</b>\n当前强度  <code>{_h(cur)}</code></blockquote>\n\n"
            "<i>选择默认模型的思考深度（或发 /model 先选模型系列）：</i>"
        )
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    f"{'✅ ' if not cfg.effort else ''}默认强度",
                    callback_data="model:geff:default",
                )
            ]
        ]
        pair: list[InlineKeyboardButton] = []
        for tier_val, _, tier_disp in EFFORT_FLAG_OPTIONS[1:]:
            mark = "✅ " if cfg.effort == tier_val else ""
            pair.append(
                InlineKeyboardButton(
                    f"{mark}{tier_disp}",
                    callback_data=f"model:geff:{tier_val}",
                )
            )
            if len(pair) == 2:
                rows.append(pair)
                pair = []
        if pair:
            rows.append(pair)
        rows.append(
            [
                InlineKeyboardButton("🤖 选择模型", callback_data="model:back"),
                InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    async def cmd_model(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not context.args:
            loading_msg = None
            if not self.env_models and not self._cached_models:
                loading_msg = await update.effective_message.reply_text(
                    "⏳ 正在获取可用模型列表..."
                )
            models, err = await self.fetch_available_models(force_refresh=False)
            text, markup = self._build_model_picker(cfg, models, notice=err)
            if loading_msg is not None:
                try:
                    await loading_msg.edit_text(
                        text, parse_mode=ParseMode.HTML, reply_markup=markup
                    )
                except TelegramError:
                    await update.effective_message.reply_text(
                        text, parse_mode=ParseMode.HTML, reply_markup=markup
                    )
            else:
                await update.effective_message.reply_text(
                    text, parse_mode=ParseMode.HTML, reply_markup=markup
                )
            return
        val = " ".join(context.args).strip()
        is_reset = val.lower() in ("default", "reset", "none")
        if not is_reset and not is_valid_model_spec(val):
            await update.effective_message.reply_text(
                "❌ 无效的模型标识格式（不支持空格或以 <code>-</code> 开头，请发送 <code>/model</code> 使用按钮选择）。",
                parse_mode=ParseMode.HTML,
            )
            return
        if await self._reject_if_running(update, chat_id):
            return
        cfg.model = "" if is_reset else val
        if not cfg.model or has_explicit_effort_suffix(cfg.model):
            cfg.effort = ""
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"🤖 模型已设置为: <code>{_h(cfg.model or '(默认)')}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_effort(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        models, _ = await self.fetch_available_models(force_refresh=False)
        families = group_models_by_family(models)

        active_fam_idx = -1
        for idx, fam in enumerate(families):
            if any(v.slug == cfg.model for v in fam.variants):
                active_fam_idx = idx
                break

        if not context.args:
            if active_fam_idx >= 0:
                text, markup = self._build_effort_picker(cfg, families, active_fam_idx)
            else:
                text, markup = self._build_default_effort_picker(cfg)
            await update.effective_message.reply_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup
            )
            return

        val = context.args[0].strip().lower()
        valid = ("default", "reset", "none", "minimal", "low", "medium", "high", "xhigh", "max")
        if val not in valid:
            await update.effective_message.reply_text(
                "❌ 无效推理强度。可选: <code>low, medium, high, xhigh, max, default</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        if await self._reject_if_running(update, chat_id):
            return

        if active_fam_idx >= 0 and not families[active_fam_idx].uses_effort_flag:
            fam = families[active_fam_idx]
            target_tier = "standard" if val in ("default", "reset", "none") else val
            matched = next((v for v in fam.variants if v.tier == target_tier), None)
            if matched is None:
                avail = ", ".join(v.tier for v in fam.variants)
                await update.effective_message.reply_text(
                    f"❌ 当前模型系列不支持 <code>{_h(val)}</code>，可选: <code>{_h(avail)}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            cfg.model = matched.slug
            cfg.effort = ""
            desc = matched.label
        else:
            cfg.effort = "" if val in ("default", "reset", "none") else val
            desc = cfg.effort or "(默认)"

        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"⚡ 推理强度已更新: <code>{_h(desc)}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def on_model_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权操作", show_alert=True)
            return

        chat = update.effective_chat
        if not chat:
            await query.answer()
            return
        chat_id = chat.id
        cfg = self.store.get(chat_id)
        data = query.data or ""

        if data == "model:refresh":
            await query.answer("正在刷新模型列表...")
            models, err = await self.fetch_available_models(force_refresh=True)
            text, markup = self._build_model_picker(cfg, models, notice=err)
            try:
                await query.edit_message_text(
                    text, parse_mode=ParseMode.HTML, reply_markup=markup
                )
            except BadRequest as exc:
                if "Message is not modified" not in str(exc):
                    logger.debug("Model refresh edit ignored: %s", exc)
            return

        models, err = await self.fetch_available_models(force_refresh=False)
        families = group_models_by_family(models)

        if data == "model:back":
            await query.answer()
            text, markup = self._build_model_picker(cfg, models, notice=err)
            try:
                await query.edit_message_text(
                    text, parse_mode=ParseMode.HTML, reply_markup=markup
                )
            except BadRequest as exc:
                if "Message is not modified" not in str(exc):
                    logger.debug("Model back edit ignored: %s", exc)
            return

        if data.startswith("model:fam:"):
            try:
                fam_idx = int(data[len("model:fam:") :])
            except ValueError:
                await query.answer("无效模型系列，请刷新", show_alert=True)
                return
            if not (0 <= fam_idx < len(families)):
                await query.answer("模型列表已更新，请重新选择", show_alert=True)
                text, markup = self._build_model_picker(cfg, models, notice=err)
                with suppress(TelegramError):
                    await query.edit_message_text(
                        text, parse_mode=ParseMode.HTML, reply_markup=markup
                    )
                return
            await query.answer()
            text, markup = self._build_effort_picker(cfg, families, fam_idx)
            try:
                await query.edit_message_text(
                    text, parse_mode=ParseMode.HTML, reply_markup=markup
                )
            except BadRequest as exc:
                if "Message is not modified" not in str(exc):
                    logger.debug("Effort step edit ignored: %s", exc)
            return

        if chat_id in self.running_chats:
            await query.answer("⏳ 当前有任务正在运行，请等待完成或先 /stop", show_alert=True)
            return

        render_step2_fam: int | None = None
        render_default_eff = False

        if data == "model:default":
            changed = bool(cfg.model or cfg.effort)
            cfg.model = ""
            cfg.effort = ""
            toast = "已恢复默认模型"
        elif data.startswith("model:pick:"):
            parts = data.split(":")
            try:
                fam_idx, var_idx = int(parts[2]), int(parts[3])
                var = families[fam_idx].variants[var_idx]
            except (IndexError, ValueError):
                await query.answer("列表已过期，请重新选择", show_alert=True)
                return
            changed = (cfg.model != var.slug) or bool(cfg.effort)
            cfg.model = var.slug
            cfg.effort = ""
            toast = f"已切换为 {var.label}"
            render_step2_fam = fam_idx
        elif data.startswith("model:eff:"):
            parts = data.split(":", 3)
            try:
                fam_idx = int(parts[2])
                eff_val = "" if parts[3] == "default" else parts[3]
                fam = families[fam_idx]
                slug = fam.variants[0].slug
            except (IndexError, ValueError):
                await query.answer("列表已过期，请重新选择", show_alert=True)
                return
            changed = (cfg.model != slug) or (cfg.effort != eff_val)
            cfg.model = slug
            cfg.effort = eff_val
            toast = f"已切换为 {fam.name}" + (f" ({eff_val})" if eff_val else "")
            render_step2_fam = fam_idx
        elif data.startswith("model:geff:"):
            raw_eff = data[len("model:geff:") :]
            eff_val = "" if raw_eff == "default" else raw_eff
            changed = cfg.effort != eff_val
            cfg.effort = eff_val
            toast = f"推理强度: {eff_val or '默认'}"
            render_default_eff = True
        elif data.startswith("model:set:"):
            new_model = data[len("model:set:") :].strip()
            if not is_valid_model_spec(new_model):
                await query.answer("无效的模型标识", show_alert=True)
                return
            changed = cfg.model != new_model
            cfg.model = new_model
            if has_explicit_effort_suffix(new_model):
                cfg.effort = ""
            toast = f"已切换为 {new_model}"
        else:
            await query.answer()
            return

        if changed:
            self.store.save()

        await query.answer(toast)

        if changed:
            await self._restart_session_bg(chat_id)

        if render_step2_fam is not None and 0 <= render_step2_fam < len(families):
            text, markup = self._build_effort_picker(cfg, families, render_step2_fam)
        elif render_default_eff:
            text, markup = self._build_default_effort_picker(cfg)
        else:
            text, markup = self._build_model_picker(cfg, models, notice=err)

        try:
            await query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                logger.debug("Model select edit ignored: %s", exc)

    def _build_settings_card(
        self, cfg: ChatConfig, chat_id: int | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        cur_mode = "unsafe" if cfg.skip_permissions else cfg.mode
        sandbox_str = "开启" if cfg.sandbox else "关闭"
        verbose_str = "开启" if cfg.verbose else "关闭"
        allowed_cmds = (
            self.approval_bridge.get_session_allowlist(chat_id)
            if chat_id is not None
            else []
        )
        allow_summary = f"\n会话放行  <code>{len(allowed_cmds)} 项</code>" if chat_id is not None else ""
        if allowed_cmds:
            shown = ", ".join(f"<code>{_h(k)}</code>" for k in allowed_cmds[:12])
            more = f" <i>等共 {len(allowed_cmds)} 项</i>" if len(allowed_cmds) > 12 else ""
            allow_block = f"\n\n▸ <b>本会话已放行命令</b>\n· {shown}{more}"
        else:
            allow_block = ""

        unsafe_desc = (
            "全自动免确认执行"
            if self.allow_unsafe_mode
            else "已在服务端锁定（需在 .env 开启 ALLOW_UNSAFE_MODE=true）"
        )
        text = (
            "▎<b>权限与运行开关</b>\n\n"
            f"<blockquote>权限模式  <code>{_h(cur_mode)}</code>\n"
            f"终端沙箱  <code>{sandbox_str}</code>\n"
            f"详细进度  <code>{verbose_str}</code>{allow_summary}</blockquote>\n\n"
            "▸ <b>模式说明</b>\n"
            "· <code>accept-edits</code> — 改文件自动放行，命令走按钮授权\n"
            "· <code>auto</code> — 由 agy 按风险自动判断\n"
            "· <code>plan</code> — 只读规划，不修改任何文件\n"
            f"· <code>unsafe</code> — {unsafe_desc}{allow_block}"
        )

        def _m_btn(name: str) -> InlineKeyboardButton:
            if name == "unsafe" and not self.allow_unsafe_mode:
                return InlineKeyboardButton("🔒 unsafe", callback_data="cfg:mode:unsafe")
            mark = "✅ " if cur_mode == name else ""
            return InlineKeyboardButton(f"{mark}{name}", callback_data=f"cfg:mode:{name}")

        rows: list[list[InlineKeyboardButton]] = [
            [_m_btn("accept-edits"), _m_btn("auto")],
            [_m_btn("plan"), _m_btn("unsafe")],
            [
                InlineKeyboardButton(
                    f"🛡️ 沙箱: {'开' if cfg.sandbox else '关'}",
                    callback_data="cfg:toggle:sandbox",
                ),
                InlineKeyboardButton(
                    f"📋 详细进度: {'开' if cfg.verbose else '关'}",
                    callback_data="cfg:toggle:verbose",
                ),
            ],
        ]
        if allowed_cmds:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🧹 清空已放行命令 ({len(allowed_cmds)})",
                        callback_data="cfg:allowlist:clear",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
                InlineKeyboardButton("🔄 重启机器人", callback_data="cfg:restart:ask"),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    async def on_settings_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权操作", show_alert=True)
            return
        chat = update.effective_chat
        if not chat:
            await query.answer()
            return
        chat_id = chat.id
        cfg = self.store.get(chat_id)
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            await query.answer()
            return

        kind, val = parts[1], parts[2]
        need_restart_session = False

        if kind == "mode":
            if chat_id in self.running_chats:
                await query.answer("⏳ 当前有任务运行中，请等待完成或先 /stop", show_alert=True)
                return
            if val not in ("auto", "accept-edits", "plan", "unsafe"):
                await query.answer("无效模式", show_alert=True)
                return
            if val == "unsafe" and not self.allow_unsafe_mode:
                await query.answer(
                    "🔒 unsafe 模式已在服务端禁用，需在服务器 .env 设置 ALLOW_UNSAFE_MODE=true",
                    show_alert=True,
                )
                return
            cur_mode = "unsafe" if cfg.skip_permissions else cfg.mode
            if cur_mode != val:
                if val == "unsafe":
                    cfg.skip_permissions = True
                else:
                    cfg.skip_permissions = False
                    cfg.mode = val
                self.store.save()
                need_restart_session = True
            toast = f"权限模式: {val}"
        elif kind == "toggle" and val == "sandbox":
            if chat_id in self.running_chats:
                await query.answer("⏳ 当前有任务运行中，请等待完成或先 /stop", show_alert=True)
                return
            cfg.sandbox = not cfg.sandbox
            self.store.save()
            need_restart_session = True
            toast = f"终端沙箱已{'开启' if cfg.sandbox else '关闭'}"
        elif kind == "toggle" and val == "verbose":
            cfg.verbose = not cfg.verbose
            self.store.save()
            toast = f"详细进度已{'开启' if cfg.verbose else '关闭'}"
        elif kind == "allowlist" and val == "clear":
            self.approval_bridge.clear_session_allowlist(chat_id)
            toast = "已清空本会话放行命令"
        elif kind == "restart" and val == "ask":
            await query.answer()
            confirm_markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ 确认重启", callback_data="cfg:restart:confirm"),
                        InlineKeyboardButton("❌ 取消", callback_data="status:settings"),
                    ]
                ]
            )
            try:
                await query.edit_message_text(
                    "▎<b>确认重启机器人</b>\n\n"
                    "<blockquote>重启前会自动检查代码语法，完成后原地更新通知并在后台预热会话。</blockquote>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=confirm_markup,
                )
            except TelegramError:
                pass
            return
        elif kind == "restart" and val == "confirm":
            if self.running_chats:
                await query.answer("⏳ 当前有任务运行中，请先等待完成或 /stop", show_alert=True)
                return
            syntax_err = self._preflight_syntax_check()
            if syntax_err:
                await query.answer("语法检查未通过，已中止重启", show_alert=True)
                try:
                    await query.edit_message_text(
                        "▎<b>重启已中止（代码语法错误）</b>\n\n"
                        f"<pre><code>{_h(syntax_err)}</code></pre>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(
                            [[InlineKeyboardButton("⚙️ 返回设置", callback_data="status:settings")]]
                        ),
                    )
                except TelegramError:
                    pass
                return
            await query.answer("正在重启...")
            msg_id = query.message.message_id if query.message else None
            try:
                await query.edit_message_text(
                    self._build_restarting_card(),
                    parse_mode=ParseMode.HTML,
                    reply_markup=None,
                )
            except TelegramError:
                pass
            self._begin_restart(chat_id, msg_id, context.application)
            return
        else:
            await query.answer()
            return

        await query.answer(toast)
        if need_restart_session:
            await self._restart_session_bg(chat_id)

        text, markup = self._build_settings_card(cfg, chat_id=chat_id)
        await self._edit_html_card(query, text, reply_markup=markup)

    async def cmd_mode(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        valid = ("auto", "accept-edits", "plan", "unsafe")
        if not context.args:
            text, markup = self._build_settings_card(cfg, chat_id=chat_id)
            await self._reply_html_card(update, text, reply_markup=markup)
            return
        val = context.args[0].strip().lower()
        if val not in valid:
            await update.effective_message.reply_text(
                f"❌ 无效模式。可选: <code>{', '.join(valid)}</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        if val == "unsafe" and not self.allow_unsafe_mode:
            await update.effective_message.reply_text(
                "🔒 <code>unsafe</code> 全自动免确认模式默认已在服务端锁定。\n"
                "确需启用请在服务器 <code>.env</code> 中设置 <code>ALLOW_UNSAFE_MODE=true</code> 后发送 /restart。",
                parse_mode=ParseMode.HTML,
            )
            return
        if await self._reject_if_running(update, chat_id):
            return
        if val == "unsafe":
            cfg.skip_permissions = True
        else:
            cfg.skip_permissions = False
            cfg.mode = val
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"🔐 权限模式已切换为: <code>{_h(val)}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_sandbox(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not context.args:
            text, markup = self._build_settings_card(cfg, chat_id=chat_id)
            await self._reply_html_card(update, text, reply_markup=markup)
            return
        val = context.args[0].strip().lower()
        if val in ("on", "true", "1"):
            new_sb = True
        elif val in ("off", "false", "0"):
            new_sb = False
        else:
            await update.effective_message.reply_text("用法: /sandbox on 或 /sandbox off")
            return
        if await self._reject_if_running(update, chat_id):
            return
        cfg.sandbox = new_sb
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"🛡️ 终端沙箱已{'开启' if cfg.sandbox else '关闭'}。"
        )

    async def cmd_verbose(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not context.args:
            text, markup = self._build_settings_card(cfg, chat_id=chat_id)
            await self._reply_html_card(update, text, reply_markup=markup)
            return
        val = context.args[0].strip().lower()
        if val in ("on", "true", "1"):
            cfg.verbose = True
        elif val in ("off", "false", "0"):
            cfg.verbose = False
        else:
            await update.effective_message.reply_text("用法: /verbose on 或 /verbose off")
            return
        self.store.save()
        if cfg.verbose:
            await update.effective_message.reply_text(
                "📋 已开启详细进度显示（执行中显示工具状态，回复末尾显示上下文与耗时）。"
            )
        else:
            await update.effective_message.reply_text(
                "📋 已关闭详细进度显示（仅显示回复正文）。"
            )

    def _build_resume_card(
        self,
        chat_id: int,
        cfg: ChatConfig,
        sessions: list[SessionSummary] | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        if sessions is None:
            sessions = list_recent_sessions(limit=8)
        self._recent_sessions_cache[chat_id] = sessions
        text = format_resume_report(cfg, sessions)
        cur_id = cfg.conversation_id or ""

        rows: list[list[InlineKeyboardButton]] = []
        for idx, item in enumerate(sessions):
            mark = "✅ " if item.conversation_id == cur_id else ""
            dt_str = datetime.fromtimestamp(item.updated_ts).astimezone().strftime("%m-%d %H:%M")
            topic = item.last_prompt or item.first_prompt or item.conversation_id[:8]
            if len(topic) > 18:
                topic = topic[:17] + "…"
            btn_label = f"{mark}{idx + 1}. {topic} · {dt_str}"
            cb = f"resume:set:{item.conversation_id}"
            if len(cb.encode("utf-8")) > 64:
                cb = f"resume:idx:{idx}"
            rows.append([InlineKeyboardButton(btn_label, callback_data=cb)])

        rows.append(
            [
                InlineKeyboardButton("🔄 刷新", callback_data="resume:refresh"),
                InlineKeyboardButton("✨ 新会话", callback_data="resume:new"),
                InlineKeyboardButton("📊 面板", callback_data="status:refresh"),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    async def cmd_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not context.args:
            sessions = await asyncio.to_thread(list_recent_sessions, 8)
            text, markup = self._build_resume_card(chat_id, cfg, sessions=sessions)
            await self._reply_html_card(update, text, reply_markup=markup)
            return
        target_id = context.args[0].strip()
        if not is_valid_conversation_id(target_id):
            await update.effective_message.reply_text(
                "❌ 无效的会话 ID 格式（仅允许字母、数字、<code>._-</code>，且不能以 <code>-</code> 开头）。",
                parse_mode=ParseMode.HTML,
            )
            return
        if await self._reject_if_running(update, chat_id):
            return
        self.approval_bridge.clear_session_allowlist(chat_id)
        cfg.conversation_id = target_id
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"🔗 已绑定会话 ID: <code>{_h(cfg.conversation_id)}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def on_resume_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权操作", show_alert=True)
            return
        chat = update.effective_chat
        if not chat:
            await query.answer()
            return
        chat_id = chat.id
        cfg = self.store.get(chat_id)
        data = query.data or ""

        if data == "resume:refresh":
            sessions = await asyncio.to_thread(list_recent_sessions, 8)
            text, markup = self._build_resume_card(chat_id, cfg, sessions=sessions)
            await query.answer("已刷新会话列表")
            await self._edit_html_card(query, text, reply_markup=markup)
            return

        if self._is_chat_busy(chat_id):
            await query.answer("⏳ 当前有任务运行中，请等待完成或先 /stop", show_alert=True)
            return

        if data == "resume:new":
            self.approval_bridge.clear_session_allowlist(chat_id)
            cfg.conversation_id = None
            self.store.save()
            await query.answer("已开启新会话")
            await self._restart_session_bg(chat_id)
        elif data.startswith("resume:set:"):
            target_id = data[len("resume:set:") :].strip()
            if cfg.conversation_id != target_id:
                self.approval_bridge.clear_session_allowlist(chat_id)
                cfg.conversation_id = target_id
                self.store.save()
                await query.answer(f"已切换到会话 {target_id[:8]}")
                await self._restart_session_bg(chat_id)
            else:
                await query.answer("当前已在该会话")
        elif data.startswith("resume:idx:"):
            try:
                idx = int(data[len("resume:idx:") :])
            except ValueError:
                await query.answer("无效选项，请刷新", show_alert=True)
                return
            cached = self._recent_sessions_cache.get(chat_id, [])
            if not (0 <= idx < len(cached)):
                await query.answer("列表已过期，请刷新", show_alert=True)
                return
            target_id = cached[idx].conversation_id
            if cfg.conversation_id != target_id:
                self.approval_bridge.clear_session_allowlist(chat_id)
                cfg.conversation_id = target_id
                self.store.save()
                await query.answer(f"已切换到会话 {target_id[:8]}")
                await self._restart_session_bg(chat_id)
            else:
                await query.answer("当前已在该会话")
        else:
            await query.answer()
            return

        sessions = await asyncio.to_thread(list_recent_sessions, 8)
        text, markup = self._build_resume_card(chat_id, cfg, sessions=sessions)
        await self._edit_html_card(query, text, reply_markup=markup)

    def _preflight_syntax_check(self) -> str | None:
        """Compile core modules before restarting so syntax errors never brick the bot."""
        for fname in (
            "bot.py",
            "approval_bridge.py",
            "session_runtime.py",
            "agy_telemetry.py",
            "stream_parser.py",
            "tg_markdown.py",
            "approval_hook.py",
        ):
            fpath = BASE_DIR / fname
            if not fpath.is_file():
                continue
            try:
                py_compile.compile(str(fpath), doraise=True)
            except py_compile.PyCompileError as exc:
                return f"{fname}: {exc.msg}"
        return None

    def _begin_restart(self, chat_id: int, message_id: int | None, app: Application) -> None:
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

    async def cmd_restart(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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

    @staticmethod
    def _build_restarting_card() -> str:
        return (
            "▎<b>Antigravity 正在重启</b>\n\n"
            "<blockquote>🔄 语法预检已通过，正在重载代码...\n"
            "<i>稍后将原地更新状态并自动预热会话</i></blockquote>"
        )

    def _build_restarted_card(
        self, chat_id: int, elapsed_secs: float
    ) -> tuple[str, InlineKeyboardMarkup]:
        cfg = self.store.get(chat_id)
        model_disp = f"<b>{_h(cfg.model)}</b>" if cfg.model else "<i>(默认)</i>"
        if cfg.effort and not has_explicit_effort_suffix(cfg.model):
            model_disp += f" · <code>{_h(cfg.effort)}</code>"
        if cfg.conversation_id:
            conv_disp = f"<code>{_h(cfg.conversation_id[:8])}…</code> <i>(已续接 · 预热中)</i>"
        else:
            conv_disp = "<i>(新会话 · 预热中)</i>"
        text = (
            "▎<b>Antigravity 已重启就绪</b>\n\n"
            f"<blockquote>🟢 在线 · 已加载最新代码（耗时 {elapsed_secs:.1f}s）\n"
            f"模型  {model_disp}\n"
            f"目录  <code>{_h(cfg.workdir)}</code>\n"
            f"会话  {conv_disp}</blockquote>"
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
                    InlineKeyboardButton("🗂️ 上下文档", callback_data="status:context"),
                ]
            ]
        )
        return text, markup

    # ---------------- Message Handlers ----------------

    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update) or not update.effective_message:
            return
        msg = update.effective_message
        text = (msg.text or "").strip()
        if not text:
            return
        prompt = self._with_reply_quote(msg, text)
        await self.execute_prompt(update, context, prompt)

    async def on_passthrough_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Forward unregistered official agy slash commands (e.g. /learn, /plan, /goal)."""
        if not self.is_allowed(update) or not update.effective_message:
            return
        raw_text = (update.effective_message.text or "").strip()
        prompt, hint = normalize_passthrough_command(raw_text)
        if hint:
            await update.effective_message.reply_text(f"ℹ️ {hint}")
            return
        if not prompt:
            return
        await self.execute_prompt(update, context, prompt)

    async def _flush_media_group(self, chat_id: int, group_id: str) -> None:
        try:
            await asyncio.sleep(MEDIA_GROUP_DEBOUNCE_SECS)
        except asyncio.CancelledError:
            return
        batch = self._media_groups.pop((chat_id, group_id), None)
        if not batch or batch.rejected_busy or not batch.paths:
            return
        combined_caption = " ".join(batch.captions).strip()
        if len(batch.paths) == 1:
            prompt = (
                f"用户通过 Telegram 发送了一个文件，已保存到本地路径: {batch.paths[0]}\n"
                f"用户说明: {combined_caption or '请查看并分析这个文件。'}"
            )
        else:
            paths_str = "\n".join(f"- {p}" for p in batch.paths)
            prompt = (
                f"用户通过 Telegram 批量发送了 {len(batch.paths)} 个文件，已保存到本地路径:\n{paths_str}\n"
                f"用户说明: {combined_caption or '请一并查看并分析这些文件。'}"
            )
        if batch.quote_text:
            prompt = f"[引用上下文]\n{batch.quote_text}\n\n[当前消息]\n{prompt}"
        await self.execute_prompt(batch.update, batch.context, prompt)

    async def on_media(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update) or not update.effective_message:
            return
        msg = update.effective_message
        doc = getattr(msg, "document", None)
        photos = getattr(msg, "photo", None)
        voice = getattr(msg, "voice", None)
        audio = getattr(msg, "audio", None)
        video = getattr(msg, "video", None)
        video_note = getattr(msg, "video_note", None)
        if not (doc or photos or voice or audio or video or video_note):
            return
        chat_id = update.effective_chat.id
        group_id = getattr(msg, "media_group_id", None)
        queue_full = self._is_chat_busy(chat_id) and (
            len(self.pending_queues.get(chat_id) or ()) >= MAX_QUEUED_PROMPTS
        )

        if group_id:
            key = (chat_id, str(group_id))
            batch = self._media_groups.get(key)
            if queue_full:
                if batch is None:
                    err_batch = _MediaGroupBatch(
                        update=update, context=context, rejected_busy=True
                    )
                    self._media_groups[key] = err_batch
                    err_batch.flush_task = asyncio.create_task(
                        self._flush_media_group(chat_id, str(group_id))
                    )
                    await msg.reply_text(
                        f"⏳ 待办队列已满（最多排队 {MAX_QUEUED_PROMPTS} 条），请等待当前任务完成或发送 /stop 中断。"
                    )
                return
        elif queue_full:
            await msg.reply_text(
                f"⏳ 待办队列已满（最多排队 {MAX_QUEUED_PROMPTS} 条），请等待当前任务完成或发送 /stop 中断。"
            )
            return

        default_instruction = "请查看并分析这个文件。"
        kind_label = "文件"
        if doc:
            file_size = getattr(doc, "file_size", 0) or 0
            file_obj = doc
            safe_name = sanitize_upload_filename(
                getattr(doc, "file_name", None), fallback=f"doc_{msg.message_id}"
            )
            rel_name = f"{int(time.time())}_{msg.message_id}_{safe_name}"
        elif photos:
            file_obj = photos[-1]
            file_size = getattr(file_obj, "file_size", 0) or 0
            rel_name = f"{int(time.time())}_photo_{msg.message_id}.jpg"
        elif voice:
            file_obj = voice
            file_size = getattr(voice, "file_size", 0) or 0
            rel_name = f"{int(time.time())}_voice_{msg.message_id}.ogg"
            kind_label = "语音消息"
            default_instruction = "请读取这段语音音频理解用户的口述指令，并直接回复或执行对应操作。"
        elif audio:
            file_obj = audio
            file_size = getattr(audio, "file_size", 0) or 0
            safe_name = sanitize_upload_filename(
                getattr(audio, "file_name", None),
                fallback=f"audio_{msg.message_id}.mp3",
            )
            rel_name = f"{int(time.time())}_{msg.message_id}_{safe_name}"
            kind_label = "音频文件"
            default_instruction = "请读取并分析这段音频文件。"
        elif video:
            file_obj = video
            file_size = getattr(video, "file_size", 0) or 0
            safe_name = sanitize_upload_filename(
                getattr(video, "file_name", None),
                fallback=f"video_{msg.message_id}.mp4",
            )
            rel_name = f"{int(time.time())}_{msg.message_id}_{safe_name}"
            kind_label = "视频文件"
            default_instruction = "请查看并分析这段视频文件。"
        else:
            file_obj = video_note
            file_size = getattr(video_note, "file_size", 0) or 0
            rel_name = f"{int(time.time())}_videonote_{msg.message_id}.mp4"
            kind_label = "视频消息"
            default_instruction = "请查看这段视频消息并按内容回应。"

        if file_size > MAX_UPLOAD_BYTES:
            size_mb = file_size / (1024 * 1024)
            await msg.reply_text(
                f"❌ 文件过大（{size_mb:.1f} MB，超出 Telegram Bot 20 MB 下载上限），请压缩后再发送或直接在服务器路径读取。"
            )
            return

        chat_upload_dir = UPLOAD_DIR / str(chat_id)
        chat_upload_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with suppress(OSError):
            os.chmod(chat_upload_dir, 0o700)
        dest = chat_upload_dir / rel_name

        batch_ref: _MediaGroupBatch | None = None
        if group_id:
            key = (chat_id, str(group_id))
            batch_ref = self._media_groups.get(key)
            if batch_ref is None:
                batch_ref = _MediaGroupBatch(update=update, context=context)
                self._media_groups[key] = batch_ref
            if not batch_ref.quote_text:
                batch_ref.quote_text = self._extract_reply_quote(msg)
            if batch_ref.flush_task and not batch_ref.flush_task.done():
                batch_ref.flush_task.cancel()
            batch_ref.in_flight += 1

        try:
            tg_file = await file_obj.get_file()
            await tg_file.download_to_drive(custom_path=str(dest))
            with suppress(OSError):
                os.chmod(dest, 0o600)
        except BadRequest as exc:
            if "too big" in str(exc).lower():
                await msg.reply_text(
                    "❌ 文件超出 Telegram Bot 20 MB 下载上限，请压缩后再发送或直接在服务器路径读取。"
                )
            else:
                await msg.reply_text(f"❌ 下载附件失败: {exc}")
            return
        except (TelegramError, OSError) as exc:
            logger.warning("Failed to download Telegram media: %s", exc)
            await msg.reply_text(f"❌ 下载或保存附件失败: {exc}")
            return
        else:
            caption = (getattr(msg, "caption", None) or "").strip()
            if batch_ref is not None:
                batch_ref.paths.append(dest)
                if caption:
                    batch_ref.captions.append(caption)
        finally:
            if batch_ref is not None and group_id:
                batch_ref.in_flight = max(0, batch_ref.in_flight - 1)
                if batch_ref.in_flight == 0:
                    if batch_ref.paths:
                        batch_ref.flush_task = asyncio.create_task(
                            self._flush_media_group(chat_id, str(group_id))
                        )
                    else:
                        self._media_groups.pop((chat_id, str(group_id)), None)

        if group_id:
            return

        caption = (getattr(msg, "caption", None) or "").strip()
        prompt = (
            f"用户通过 Telegram 发送了一个{kind_label}，已保存到本地路径: {dest}\n"
            f"用户说明: {caption or default_instruction}"
        )
        prompt = self._with_reply_quote(msg, prompt)
        await self.execute_prompt(update, context, prompt)

    def _cleanup_old_uploads(self) -> None:
        if self.upload_retention_days <= 0 or not UPLOAD_DIR.is_dir():
            return
        cutoff = time.time() - (self.upload_retention_days * 86400)
        removed = 0
        try:
            for path in UPLOAD_DIR.rglob("*"):
                if not path.is_file():
                    continue
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    continue
        except OSError:
            return
        if removed:
            logger.info("Cleaned up %d expired file(s) from uploads/", removed)

    async def _post_init(self, app: Application) -> None:
        """Start local approval bridge and register current Telegram bot commands."""
        self._bot_app = app
        self.approval_bridge.bind_bot(app.bot)
        await asyncio.to_thread(self._cleanup_old_uploads)
        await self.approval_bridge.start()
        hook_ok, hook_detail = await asyncio.to_thread(inspect_hook_health)
        if not hook_ok:
            logger.warning("Approval hook health check warning: %s", hook_detail)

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
                scope=BotCommandScopeDefault(),
            )
            logger.info("Registered %d Telegram bot commands.", len(BOT_COMMANDS))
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
