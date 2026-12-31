"""Telegram two-way conversational controller for Antigravity CLI (`agy`)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import py_compile
import sys
import time
from collections import defaultdict, deque
from contextlib import suppress
from pathlib import Path

os.environ.setdefault("PTB_TIMEDELTA", "1")

from telegram import (
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import NetworkError, TelegramError, TimedOut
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
    ChatConfig,
    SessionSummary,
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
from approval_hook import resolve_approval_timeout
from audit_log import resolve_audit_log_path
from diagnostics import (
    CheckResult,
    run_startup_diagnostics,
    summarize_diagnostics,
)
from handlers import (
    CommandHandlersMixin,
    MessagingMixin,
    _MediaGroupBatch,
    _QueuedTurn,
)
from services import (
    RedeliveryMixin,
    SchedulerMixin,
    ScheduleStore,
    SessionServiceMixin,
    TurnRunnerMixin,
    export_hot_restart_env,
    pop_hot_restart_prev_state,
    resolve_security_policy,
)
from session_runtime import (
    _VALID_EFFORTS,
    _VALID_MODES,
    BotStateStore,
    PersistentSession,
    _readline_safe,
    is_valid_agent_spec,
    is_valid_conversation_id,
    is_valid_model_spec,
    load_dotenv,
    normalize_passthrough_command,
    parse_bool,
    sanitize_upload_filename,
)
from ui import CardsMixin

__all__ = [
    "APPROVAL_TIMEOUT",
    "AUDIT_LOG_FILE",
    "AgyTelegramBot",
    "BASE_DIR",
    "BOT_COMMANDS",
    "BotStateStore",
    "ChatConfig",
    "MEDIA_GROUP_DEBOUNCE_SECS",
    "MODEL_CACHE_TTL",
    "RESTART_MARKER",
    "SCHEDULES_FILE",
    "STATE_FILE",
    "UPLOAD_DIR",
    "_readline_safe",
    "approval_command_key",
    "estimate_context_window",
    "format_agy_usage_output",
    "format_context_report",
    "format_empty_turn_fallback",
    "format_memory_report",
    "format_resume_report",
    "format_tokens",
    "format_turn_footer",
    "group_models_by_family",
    "has_explicit_effort_suffix",
    "is_valid_conversation_id",
    "is_valid_model_spec",
    "list_recent_sessions",
    "load_dotenv",
    "main",
    "normalize_passthrough_command",
    "parse_agy_credits_output",
    "parse_agy_models_output",
    "parse_env_models",
    "read_context_stats",
    "read_memory_snapshot",
    "sanitize_upload_filename",
]

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"
SCHEDULES_FILE = BASE_DIR / "schedules.json"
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
    BotCommand("agent", "查看或切换自定义 Agent"),
    BotCommand("mode", "切换执行权限模式"),
    BotCommand("sandbox", "开启或关闭终端沙箱"),
    BotCommand("verbose", "开启或关闭工具调用进度显示"),
    BotCommand("resume", "切换到指定历史会话"),
    BotCommand("cron", "查看或管理定时推送任务"),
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
    TurnRunnerMixin,
    SchedulerMixin,
    RedeliveryMixin,
    CardsMixin,
    CommandHandlersMixin,
    MessagingMixin,
):
    def __init__(self) -> None:
        hot_restart, prev_state = pop_hot_restart_prev_state()
        load_dotenv(BASE_DIR / ".env", override=hot_restart)

        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not self.token:
            raise RuntimeError("Missing required environment variable: TELEGRAM_BOT_TOKEN")

        policy = resolve_security_policy(hot_restart, prev_state)
        self._startup_path: str = policy.startup_path
        self.allowed_users: set[int] = policy.allowed_users
        self.agy_bin: str = policy.agy_bin
        self.allowed_workdirs: tuple[Path, ...] = policy.allowed_workdirs
        self.require_approval_hook: bool = policy.require_approval_hook
        self.require_file_approval: bool = policy.require_file_approval
        self.deny_unknown_tools: bool = policy.deny_unknown_tools
        self.strict_env: bool = policy.strict_env
        self.allow_sandbox_off: bool = policy.allow_sandbox_off
        self.allow_unsafe_mode: bool = policy.allow_unsafe_mode

        raw_effort = os.environ.get("AGY_EFFORT", "").strip().lower()
        if raw_effort and raw_effort not in _VALID_EFFORTS:
            logger.warning("Ignoring invalid AGY_EFFORT=%r in .env; using default.", raw_effort)
            raw_effort = ""
        self.effort = raw_effort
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
        self.approval_timeout: float = float(
            resolve_approval_timeout(
                app_dir=BASE_DIR, default=int(APPROVAL_TIMEOUT)
            )
        )

        UPLOAD_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        with suppress(OSError):
            os.chmod(UPLOAD_DIR, 0o700)
        home_dir = str(Path.home())
        default_workdir = os.environ.get("AGY_WORKDIR", home_dir).strip() or home_dir
        raw_default_model = os.environ.get("AGY_MODEL", "").strip()
        if raw_default_model and not is_valid_model_spec(raw_default_model):
            logger.warning("Ignoring invalid AGY_MODEL=%r in .env; using default.", raw_default_model)
            raw_default_model = ""
        raw_default_mode = (os.environ.get("AGY_MODE", "accept-edits").strip() or "accept-edits").lower()
        if raw_default_mode not in _VALID_MODES:
            logger.warning("Ignoring invalid AGY_MODE=%r in .env; falling back to accept-edits.", raw_default_mode)
            raw_default_mode = "accept-edits"
        raw_default_agent = os.environ.get("AGY_AGENT", "").strip()
        if raw_default_agent and not is_valid_agent_spec(raw_default_agent):
            logger.warning("Ignoring invalid AGY_AGENT=%r in .env; using default.", raw_default_agent)
            raw_default_agent = ""
        defaults = ChatConfig(
            conversation_id=None,
            workdir=default_workdir,
            model=raw_default_model,
            effort=self.effort,
            mode=raw_default_mode,
            sandbox=(True if not self.allow_sandbox_off else policy.env_sandbox),
            skip_permissions=(policy.env_skip_perms and self.allow_unsafe_mode),
            verbose=parse_bool(os.environ.get("AGY_VERBOSE"), default=False),
            agent=raw_default_agent,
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
        self._cached_agents: list[tuple[str, str]] = []
        self._agents_cached_at: float = 0.0
        self._recent_agents_cache: dict[int, list[tuple[str, str]]] = {}
        self._recent_sessions_cache: dict[int, list[SessionSummary]] = {}
        self._startup_checks: list[CheckResult] = []
        self._bot_app: Application | None = None
        self.audit_log_path: Path | None = _resolve_audit_log_path()
        self.approval_bridge = ApprovalBridge(
            allowed_users=self.allowed_users,
            approval_timeout=self.approval_timeout,
            audit_log_path=self.audit_log_path,
            require_file_approval=self.require_file_approval,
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
        self.schedule_store = ScheduleStore(
            SCHEDULES_FILE, allowed_users=self.allowed_users
        )
        self._scheduler_task: asyncio.Task[None] | None = None
        self._scheduled_job_tasks: set[asyncio.Task[None]] = set()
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
        "services/redelivery.py",
        "services/scheduler.py",
        "services/security_policy.py",
        "services/session_service.py",
        "services/turn_runner.py",
        "telemetry/__init__.py",
        "telemetry/command_guard.py",
        "telemetry/cli_parsers.py",
        "telemetry/session_reader.py",
        "ui/__init__.py",
        "ui/cards.py",
        "handlers/__init__.py",
        "handlers/commands.py",
        "handlers/config_commands.py",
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

        if self._undelivered_replies:
            with suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(self._flush_all_undelivered_replies(), timeout=3.0)

        msg_id: int | None = None
        try:
            msg = await update.effective_message.reply_text(
                self._build_restarting_card(),
                parse_mode=ParseMode.HTML,
            )
            msg_id = msg.message_id
        except TelegramError as exc:
            logger.warning("Failed to send restarting card before hot reload: %s", exc)
        self._begin_restart(chat_id, msg_id, context.application)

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
        self._scheduler_task = asyncio.create_task(self._scheduler_loop())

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
        if self._scheduler_task and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
        for task in list(self._scheduled_job_tasks):
            if not task.done():
                task.cancel()
        self._scheduled_job_tasks.clear()
        if self._pending_cleanup_task and not self._pending_cleanup_task.done():
            self._pending_cleanup_task.cancel()
            try:
                await self._pending_cleanup_task
            except asyncio.CancelledError:
                pass
        await self.approval_bridge.stop()
        for chat_id in list(self.sessions.keys()):
            await self._close_session(chat_id)

    async def _on_error(
        self, update: object, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Log transient Telegram network jitter concisely without full traceback spam."""
        err = context.error
        if isinstance(err, (TimedOut, NetworkError)):
            logger.warning("Transient Telegram network error: %s", err)
            return
        logger.error("Unhandled Telegram handler error: %s", err, exc_info=err)

    def _build_application(self) -> Application:
        builder = (
            ApplicationBuilder()
            .token(self.token)
            .concurrent_updates(True)
            .connect_timeout(15.0)
            .read_timeout(30.0)
            .write_timeout(30.0)
            .pool_timeout(10.0)
            .get_updates_connect_timeout(15.0)
            .get_updates_read_timeout(30.0)
            .get_updates_write_timeout(30.0)
            .get_updates_pool_timeout(10.0)
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
        )
        if self.proxy_url:
            logger.info("Using Telegram proxy: %s", self.proxy_url)
            builder = builder.proxy(self.proxy_url).get_updates_proxy(self.proxy_url)

        app = builder.build()
        app.add_error_handler(self._on_error)
        return app

    def run(self) -> None:
        app = self._build_application()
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
        app.add_handler(CommandHandler("agent", self.cmd_agent))
        app.add_handler(CommandHandler("mode", self.cmd_mode))
        app.add_handler(CommandHandler("sandbox", self.cmd_sandbox))
        app.add_handler(CommandHandler("verbose", self.cmd_verbose))
        app.add_handler(CommandHandler("resume", self.cmd_resume))
        app.add_handler(CommandHandler("cron", self.cmd_cron))
        app.add_handler(CommandHandler("restart", self.cmd_restart))
        app.add_handler(CallbackQueryHandler(self.on_status_callback, pattern=r"^status:"))
        app.add_handler(CallbackQueryHandler(self.on_settings_callback, pattern=r"^cfg:"))
        app.add_handler(CallbackQueryHandler(self.on_resume_callback, pattern=r"^resume:"))
        app.add_handler(CallbackQueryHandler(self.on_cron_callback, pattern=r"^cron:"))
        app.add_handler(CallbackQueryHandler(self.on_model_callback, pattern=r"^model:"))
        app.add_handler(CallbackQueryHandler(self.on_agent_callback, pattern=r"^agent:"))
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
            export_hot_restart_env(self)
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
