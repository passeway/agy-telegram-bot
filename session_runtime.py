"""Runtime primitives for agy-telegram-bot: state store, persistent session, and input validation."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import shutil
import signal
import time
from collections import deque
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from agy_telemetry import ChatConfig

logger = logging.getLogger("agy-telegram-bot")

MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # Telegram Bot API download limit (20 MiB)
MAX_STREAM_LINE_BYTES = 8 * 1024 * 1024  # Max single NDJSON event line retained in RAM (8 MiB)
CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,127}$")
MODEL_SPEC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_UNSAFE_FILENAME_RE = re.compile(r"[\x00-\x1f\x7f/\\:*?\"<>|\r\n]+")
_SLASH_CMD_RE = re.compile(r"^/([A-Za-z0-9_-]+)(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$", re.DOTALL)
_BLOCKED_PASSTHROUGH_HINTS: dict[str, str] = {
    "exit": "常驻会话无需退出；如需重置上下文请发送 /new，中断当前任务请发送 /stop。",
    "quit": "常驻会话无需退出；如需重置上下文请发送 /new，中断当前任务请发送 /stop。",
    "clear": "如需清空上下文重开会话请发送 /new；如需保留核心记忆压缩请发送 /compact。",
    "login": "登录与登出涉及交互式认证流程，请在服务器 SSH 终端直接运行 agy 完成。",
    "logout": "登录与登出涉及交互式认证流程，请在服务器 SSH 终端直接运行 agy 完成。",
    "config": "请使用 /status 或 /mode 在 Telegram 内直接调整运行配置。",
    "settings": "请使用 /status 或 /mode 在 Telegram 内直接调整运行配置。",
}


def normalize_passthrough_command(raw_text: str) -> tuple[str | None, str | None]:
    """Normalize an unregistered Telegram /command for passthrough to agy.

    Returns (normalized_prompt, rejection_hint).
    """
    text = (raw_text or "").strip()
    match = _SLASH_CMD_RE.match(text)
    if not match:
        return None, None
    cmd_name = match.group(1)
    cmd_lower = cmd_name.lower()
    if cmd_lower in _BLOCKED_PASSTHROUGH_HINTS:
        return None, _BLOCKED_PASSTHROUGH_HINTS[cmd_lower]
    rest = (match.group(2) or "").strip()
    normalized = f"/{cmd_name} {rest}" if rest else f"/{cmd_name}"
    return normalized, None


def is_valid_conversation_id(value: str) -> bool:
    """Validate a user-supplied conversation ID to prevent flag injection or path traversal."""
    cid = (value or "").strip()
    if not cid or ".." in cid:
        return False
    return bool(CONVERSATION_ID_RE.fullmatch(cid))


def is_valid_model_spec(value: str) -> bool:
    """Validate a user-supplied model slug/identifier to prevent CLI flag injection."""
    spec = (value or "").strip()
    if not spec or ".." in spec:
        return False
    return bool(MODEL_SPEC_RE.fullmatch(spec))


def sanitize_upload_filename(raw_name: str | None, fallback: str = "file") -> str:
    """Sanitize a Telegram upload filename for safe local storage and prompt interpolation."""
    base = Path(raw_name or "").name.strip()
    cleaned = _UNSAFE_FILENAME_RE.sub("_", base).strip(". ")
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > 120:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and 0 < len(ext) <= 16:
            cleaned = stem[: 120 - len(ext) - 1] + "." + ext
        else:
            cleaned = cleaned[:120]
    return cleaned


_VALID_MODES = frozenset({"accept-edits", "auto", "plan"})
_VALID_EFFORTS = frozenset(
    {"", "minimal", "low", "medium", "med", "high", "xhigh", "extra-high", "max"}
)


def parse_dotenv_file(env_path: Path) -> dict[str, str]:
    """Parse key=value pairs from a .env file without mutating os.environ (strips export/quotes/inline comments)."""
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            comment_match = re.search(r"\s+#", value)
            if comment_match:
                value = value[: comment_match.start()].rstrip()
        if key:
            values[key] = value
    return values


def load_dotenv(env_path: Path, override: bool = False) -> None:
    """Load key=value pairs from .env (optionally overriding existing env vars on hot restart)."""
    for key, value in parse_dotenv_file(env_path).items():
        if override or key not in os.environ:
            os.environ[key] = value


def parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def resolve_agy_bin() -> str:
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin:
        return env_bin
    ipv4_bin = Path.home() / ".local" / "agy-ipv4-bin" / "agy"
    if ipv4_bin.exists():
        return str(ipv4_bin)
    found = shutil.which("agy")
    return found or "agy"


@dataclass
class PendingApproval:
    request_id: str
    chat_id: int
    command: str
    cwd: str
    bypass_sandbox: bool
    allow_key: str | None
    future: asyncio.Future[dict[str, str]]
    message: Any = None
    created_at: float = 0.0
    tool_name: str = "run_command"


class BotStateStore:
    def __init__(self, path: Path, defaults: ChatConfig) -> None:
        self.path = path
        self.defaults = defaults
        self.chats: dict[int, ChatConfig] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            for chat_id_str, cfg in raw.items():
                if not isinstance(cfg, dict):
                    continue
                try:
                    cid = int(chat_id_str)
                except (TypeError, ValueError):
                    continue
                raw_conv = cfg.get("conversation_id")
                conv_id = (
                    raw_conv.strip()
                    if isinstance(raw_conv, str) and is_valid_conversation_id(raw_conv)
                    else None
                )
                raw_workdir = cfg.get("workdir")
                workdir = (
                    raw_workdir.strip()
                    if isinstance(raw_workdir, str) and raw_workdir.strip()
                    else self.defaults.workdir
                )
                raw_model = cfg.get("model", self.defaults.model)
                model = (
                    raw_model.strip()
                    if isinstance(raw_model, str)
                    and (not raw_model.strip() or is_valid_model_spec(raw_model))
                    else self.defaults.model
                )
                raw_effort = cfg.get("effort", self.defaults.effort)
                effort = (
                    raw_effort.strip().lower()
                    if isinstance(raw_effort, str)
                    and raw_effort.strip().lower() in _VALID_EFFORTS
                    else self.defaults.effort
                )
                raw_mode = cfg.get("mode", self.defaults.mode)
                mode = (
                    raw_mode.strip().lower()
                    if isinstance(raw_mode, str)
                    and raw_mode.strip().lower() in _VALID_MODES
                    else self.defaults.mode
                )
                self.chats[cid] = ChatConfig(
                    conversation_id=conv_id,
                    workdir=workdir,
                    model=model,
                    effort=effort,
                    mode=mode,
                    sandbox=bool(cfg.get("sandbox", self.defaults.sandbox)),
                    skip_permissions=bool(
                        cfg.get("skip_permissions", self.defaults.skip_permissions)
                    ),
                    verbose=bool(cfg.get("verbose", self.defaults.verbose)),
                )
        except Exception as exc:
            logger.warning("Failed to load state file %s: %s", self.path, exc)

    def save(self) -> None:
        payload = {str(cid): asdict(cfg) for cid, cfg in self.chats.items()}
        lock_path = self.path.with_name(self.path.name + ".lock")
        tmp_path = self.path.with_suffix(".tmp")
        with open(lock_path, "a+", encoding="utf-8") as lock_f:
            with suppress(OSError):
                os.chmod(lock_path, 0o600)
            fcntl.flock(lock_f, fcntl.LOCK_EX)
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                with suppress(OSError):
                    os.chmod(tmp_path, 0o600)
                tmp_path.replace(self.path)
            finally:
                fcntl.flock(lock_f, fcntl.LOCK_UN)

    def get(self, chat_id: int) -> ChatConfig:
        if chat_id not in self.chats:
            self.chats[chat_id] = ChatConfig(**asdict(self.defaults))
            self.save()
        return self.chats[chat_id]


class StreamLineTooLongError(ValueError):
    """Raised when a single stream-json line exceeds MAX_STREAM_LINE_BYTES after draining to newline/EOF."""

    def __init__(self, bytes_read: int, limit_bytes: int) -> None:
        self.bytes_read = bytes_read
        self.limit_bytes = limit_bytes
        super().__init__(
            f"Stream line exceeded limit ({bytes_read} bytes > {limit_bytes} bytes)"
        )


async def _readline_safe(
    stream: asyncio.StreamReader,
    max_bytes: int = MAX_STREAM_LINE_BYTES,
    *,
    raise_on_overflow: bool = False,
) -> bytes:
    """Read one line from StreamReader, draining oversized lines cleanly to newline/EOF."""
    chunks: list[bytes] = []
    total_bytes = 0
    overflowed = False

    def _accumulate(part: bytes) -> None:
        nonlocal total_bytes, overflowed
        if not part:
            return
        total_bytes += len(part)
        if not overflowed:
            if total_bytes > max_bytes:
                overflowed = True
                chunks.clear()
            else:
                chunks.append(part)

    while True:
        try:
            part = await stream.readuntil(b"\n")
            _accumulate(part)
            break
        except asyncio.IncompleteReadError as exc:
            _accumulate(exc.partial)
            break
        except asyncio.LimitOverrunError as exc:
            if exc.consumed > 0:
                part = await stream.readexactly(exc.consumed)
                _accumulate(part)
            else:
                drained = await stream.read(65536)
                if not drained:
                    break
                _accumulate(drained)

    if overflowed:
        if raise_on_overflow:
            raise StreamLineTooLongError(total_bytes, max_bytes)
        logger.warning(
            "Truncated oversized stream line (%d bytes > %d limit)",
            total_bytes,
            max_bytes,
        )
        return (
            f"[stream line exceeded limit: {total_bytes} bytes > {max_bytes} bytes]\n"
        ).encode("ascii")

    return b"".join(chunks)


class PersistentSession:
    """Long-lived `agy --input-format stream-json --output-format stream-json` process."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc
        self.last_active_at: float = time.monotonic()
        self.stderr_lines: deque[str] = deque(maxlen=50)
        self.stderr_task: asyncio.Task[None] = asyncio.create_task(self._drain_stderr())

    def touch(self) -> None:
        self.last_active_at = time.monotonic()

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None

    async def _drain_stderr(self) -> None:
        if self.proc.stderr is None:
            return
        try:
            while True:
                raw = await _readline_safe(self.proc.stderr)
                if not raw:
                    break
                self.stderr_lines.append(raw.decode("utf-8", errors="replace").rstrip())
        except asyncio.CancelledError:
            pass

    async def send_turn(self, prompt: str) -> None:
        if self.proc.stdin is None or not self.alive:
            raise BrokenPipeError("Persistent agy session is not running")
        self.touch()
        payload = json.dumps(
            {"event": "user", "message": {"content": prompt}},
            ensure_ascii=False,
        )
        self.proc.stdin.write((payload + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def close(self, force: bool = False) -> None:
        if self.proc.stdin is not None and not self.proc.stdin.is_closing():
            try:
                self.proc.stdin.close()
            except Exception:
                pass
        if self.alive:
            try:
                pgid = os.getpgid(self.proc.pid)
                os.killpg(pgid, signal.SIGKILL if force else signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(self.proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
        if not self.stderr_task.done():
            self.stderr_task.cancel()
