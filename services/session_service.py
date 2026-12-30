"""Persistent agy session lifecycle and CLI telemetry queries (`SessionServiceMixin`)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from agy_telemetry import (
    ChatConfig,
    CreditsInfo,
    _h,
    format_agy_usage_output,
    has_explicit_effort_suffix,
    parse_agy_agents_output,
    parse_agy_credits_output,
    parse_agy_models_output,
)
from session_runtime import PersistentSession

logger = logging.getLogger("agy-telegram-bot")


class WorkdirNotFoundError(NotADirectoryError):
    """Raised when a chat's configured working directory does not exist."""

    def __init__(self, workdir: str) -> None:
        self.workdir = workdir
        super().__init__(f"Configured workdir does not exist: {workdir}")


class WorkdirNotAllowedError(PermissionError):
    """Raised when a chat's working directory falls outside ALLOWED_WORKDIRS."""

    def __init__(self, workdir: str) -> None:
        self.workdir = workdir
        super().__init__(f"Configured workdir is outside ALLOWED_WORKDIRS: {workdir}")


def parse_allowed_workdirs(raw: str | None) -> tuple[Path, ...]:
    """Parse comma-separated ALLOWED_WORKDIRS into normalized resolved Path roots."""
    if not raw or not raw.strip():
        return ()
    roots: list[Path] = []
    for part in raw.split(","):
        val = part.strip()
        if not val:
            continue
        p = Path(val).expanduser()
        try:
            roots.append(p.resolve())
        except OSError:
            roots.append(Path(os.path.normpath(str(p))))
    return tuple(roots)


def is_workdir_allowed(target: Path, allowed_roots: tuple[Path, ...]) -> bool:
    """Return True if allowed_roots is empty or target (lexical + resolved) is within an allowed root."""
    if not allowed_roots:
        return True
    try:
        resolved = target.resolve()
    except OSError:
        return False
    return any(
        resolved == root or root in resolved.parents
        for root in allowed_roots
    )


_STRICT_CHILD_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TMPDIR",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NO_PROXY",
        "no_proxy",
    }
)

_BOT_PRIVATE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "TELEGRAM_BOT_TOKEN",
        "ALLOWED_USER_IDS",
        "TELEGRAM_PROXY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "ALLOW_UNSAFE_MODE",
        "ALLOW_SANDBOX_OFF",
        "REQUIRE_APPROVAL_HOOK",
        "AGY_REQUIRE_FILE_APPROVAL",
        "AGY_DENY_UNKNOWN_TOOLS",
        "AGY_STRICT_ENV",
        "ALLOWED_WORKDIRS",
        "AGY_SKIP_PERMISSIONS",
        "AGY_AUDIT_LOG",
        "AGY_BIN",
        "AGY_TG_HOT_RESTART",
        "AGY_TG_PREV_ALLOW_UNSAFE",
        "AGY_TG_PREV_ALLOW_SANDBOX_OFF",
        "AGY_TG_PREV_ALLOWED_USERS",
        "AGY_TG_PREV_AGY_BIN",
        "AGY_TG_PREV_PATH",
        "AGY_TG_PREV_REQUIRE_HOOK",
        "AGY_TG_PREV_REQUIRE_FILE_APPROVAL",
        "AGY_TG_PREV_DENY_UNKNOWN_TOOLS",
        "AGY_TG_PREV_STRICT_ENV",
        "AGY_TG_PREV_ALLOWED_WORKDIRS",
    }
)


class SessionServiceMixin:
    """Session process management, prewarming, hibernation, and agy subcommand telemetry."""

    def build_agy_cmd(
        self: Any, cfg: ChatConfig, extra_dirs: list[str] | None = None
    ) -> list[str]:
        upload_dir_str = str(self._get_upload_dir())
        cmd = [
            self.agy_bin,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--add-dir",
            upload_dir_str,
        ]
        if cfg.conversation_id:
            cmd.extend(["-r", cfg.conversation_id])
        for directory in extra_dirs or []:
            if directory != upload_dir_str:
                cmd.extend(["--add-dir", directory])
        if cfg.model:
            cmd.extend(["--model", cfg.model])
        active_effort = cfg.effort or self.effort
        if active_effort and not has_explicit_effort_suffix(cfg.model):
            cmd.extend(["--effort", active_effort])
        if cfg.agent:
            cmd.extend(["--agent", cfg.agent])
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
    def _build_child_env(
        base_env: dict[str, str] | None = None,
        *,
        strict: bool = False,
    ) -> dict[str, str]:
        """Return a sanitized environment for agy child processes without Bot tokens/secrets."""
        src = base_env if base_env is not None else dict(os.environ)
        cleaned = {
            k: v
            for k, v in src.items()
            if k not in _BOT_PRIVATE_ENV_KEYS and not k.startswith("AGY_TG_")
        }
        if strict:
            return {k: v for k, v in cleaned.items() if k in _STRICT_CHILD_ENV_ALLOWLIST}
        return cleaned

    def _build_session_env(
        self: Any, chat_id: int, cfg: ChatConfig
    ) -> dict[str, str]:
        """Construct child env for persistent agy session with runtime bridge & audit paths."""
        env = self._build_child_env(strict=bool(getattr(self, "strict_env", False)))
        env["AGY_TG_MODE"] = "unsafe" if cfg.skip_permissions else (cfg.mode or "accept-edits")
        env["AGY_TG_SANDBOX"] = "1" if cfg.sandbox else "0"
        if cfg.skip_permissions:
            env["AGY_TG_SKIP_PERMS"] = "1"
        if getattr(self, "require_file_approval", False):
            env["AGY_TG_REQUIRE_FILE_APPROVAL"] = "1"
        if getattr(self, "deny_unknown_tools", False):
            env["AGY_TG_DENY_UNKNOWN_TOOLS"] = "1"
        audit_path = getattr(self, "audit_log_path", None)
        if audit_path is not None:
            try:
                env["AGY_TG_AUDIT_LOG"] = str(Path(audit_path).resolve())
            except OSError:
                env["AGY_TG_AUDIT_LOG"] = str(audit_path)
        agy_bin = getattr(self, "agy_bin", "")
        if agy_bin:
            env["AGY_TG_AGY_BIN"] = str(agy_bin)
        self.approval_bridge.inject_env(
            env,
            chat_id=chat_id,
            enabled=self.should_enable_approval(cfg),
        )
        return env

    async def _start_session(
        self: Any, chat_id: int, cfg: ChatConfig
    ) -> PersistentSession:
        workdir_path = Path(cfg.workdir)
        if not workdir_path.is_dir():
            raise WorkdirNotFoundError(cfg.workdir)
        allowed_roots = getattr(self, "allowed_workdirs", ())
        if allowed_roots and not is_workdir_allowed(workdir_path, allowed_roots):
            raise WorkdirNotAllowedError(cfg.workdir)
        workdir = str(workdir_path)
        cmd = self.build_agy_cmd(cfg)
        env = self._build_session_env(chat_id, cfg)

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
        self: Any, chat_id: int, cfg: ChatConfig
    ) -> tuple[PersistentSession, bool]:
        """Return (session, reused)."""
        existing = self.sessions.get(chat_id)
        if existing and existing.alive:
            return existing, True
        if existing:
            await self._close_session(chat_id)
        return await self._start_session(chat_id, cfg), False

    async def _close_session(
        self: Any, chat_id: int, force: bool = False
    ) -> None:
        prewarm = self._prewarm_tasks.pop(chat_id, None)
        if prewarm and not prewarm.done() and asyncio.current_task() is not prewarm:
            prewarm.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await prewarm
        await self.approval_bridge.cancel_for_chat(chat_id)
        session = self.sessions.pop(chat_id, None)
        if session:
            await session.close(force=force)

    async def _prewarm_one(self: Any, chat_id: int) -> None:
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

    def _schedule_prewarm(self: Any, chat_id: int) -> None:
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

    async def _restart_session_bg(self: Any, chat_id: int) -> None:
        await self._close_session(chat_id)
        self._schedule_prewarm(chat_id)

    async def _reap_idle_sessions(self: Any) -> int:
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

    async def _cleanup_stale_approvals(self: Any) -> None:
        """Periodically clean up stale approvals, idle sessions, and expired uploads."""
        last_upload_cleanup = time.monotonic()
        while not self._shutting_down:
            try:
                await asyncio.sleep(60)
                stale_age = max(300.0, float(getattr(self, "approval_timeout", 120.0)) + 60.0)
                self.approval_bridge.cleanup_stale(max_age_secs=stale_age)
                await self._reap_idle_sessions()
                flush_undelivered = getattr(self, "_flush_all_undelivered_replies", None)
                if callable(flush_undelivered):
                    await flush_undelivered()
                now = time.monotonic()
                if (now - last_upload_cleanup) >= 86400:
                    await asyncio.to_thread(self._cleanup_old_uploads)
                    last_upload_cleanup = now
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Background maintenance error: %s", exc)

    # ---------------- agy Subcommand & Telemetry Queries ----------------

    async def _run_agy_subcommand(
        self: Any,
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
                    env=self._build_child_env(
                        strict=bool(getattr(self, "strict_env", False))
                    ),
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

    async def fetch_credits_info(self: Any) -> CreditsInfo:
        rc, out, err = await self._run_agy_subcommand(
            "-p",
            ["/credits", "--output-format", "json"],
            "查询 AI Credits 超时",
        )
        if rc == 0 and out.strip():
            return parse_agy_credits_output(out)
        detail = (err or out).strip()[:200]
        return CreditsInfo(logged_in=False, error=detail or f"code={rc}")

    async def fetch_usage_text(self: Any) -> str:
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

    async def fetch_available_models(
        self: Any, force_refresh: bool = False
    ) -> tuple[list[tuple[str, str]], str | None]:
        if self.env_models:
            return list(self.env_models), None

        now = time.monotonic()
        if (
            not force_refresh
            and self._cached_models
            and (now - self._models_cached_at) < self._get_model_cache_ttl()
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

    async def fetch_available_agents(
        self: Any, force_refresh: bool = False
    ) -> tuple[list[tuple[str, str]], str | None]:
        now = time.monotonic()
        cached = getattr(self, "_cached_agents", None) or []
        cached_at = float(getattr(self, "_agents_cached_at", 0.0) or 0.0)
        if not force_refresh and cached and (now - cached_at) < self._get_model_cache_ttl():
            return list(cached), None

        rc_json, out_json, _ = await self._run_agy_subcommand(
            "agents", ["--json"], "获取 Agent 列表超时"
        )
        if rc_json == 0:
            agents = parse_agy_agents_output(out_json)
            if agents:
                self._cached_agents = agents
                self._agents_cached_at = time.monotonic()
                return list(agents), None

        rc, out_txt, err_txt = await self._run_agy_subcommand(
            "agents", [], "获取 Agent 列表超时"
        )
        agents = parse_agy_agents_output(out_txt)
        if not agents and err_txt:
            agents = parse_agy_agents_output(err_txt)
        if agents:
            self._cached_agents = agents
            self._agents_cached_at = time.monotonic()
            return list(agents), None

        if rc == 0:
            self._cached_agents = []
            self._agents_cached_at = time.monotonic()
            return [], None

        snippet = (err_txt or out_txt).strip().splitlines()
        hint = snippet[0][:120] if snippet else f"exit code={rc}"
        return list(cached), f"未能从 `agy agents` 获取列表（{hint}）"
