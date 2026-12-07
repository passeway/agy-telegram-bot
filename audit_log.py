"""Structured JSONL audit log for Telegram command/file approval decisions."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("agy-telegram-bot")

DEFAULT_MAX_AUDIT_BYTES = 2 * 1024 * 1024  # 2 MiB rotation threshold for small VPS
AUDIT_DISABLE_VALUES: frozenset[str] = frozenset({"off", "none", "false", "0"})


def _read_key_from_dotenv(env_path: Path, target_key: str) -> str | None:
    """Read a single key from a .env file without mutating os.environ."""
    if not env_path.is_file():
        return None
    try:
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    found: str | None = None
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        if key != target_key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            comment_match = re.search(r"\s+#", value)
            if comment_match:
                value = value[: comment_match.start()].rstrip()
        found = value
    return found


def resolve_audit_log_path(
    app_dir: Path,
    *,
    default_path: Path | None = None,
    raw_value: str | None = None,
    env_file: Path | None = None,
) -> Path | None:
    """Resolve AGY_AUDIT_LOG consistently for bot, diagnostics, and CLI.

    - Unset or blank (`AGY_AUDIT_LOG=`) -> default_path (or app_dir / 'approval_audit.jsonl')
    - Explicit disable (`off` / `none` / `false` / `0`) -> None
    - Custom path -> expanded/resolved Path (relative paths anchored at app_dir)
    """
    fallback = default_path if default_path is not None else (app_dir / "approval_audit.jsonl")
    if raw_value is not None:
        raw: str | None = raw_value
    elif "AGY_AUDIT_LOG" in os.environ:
        raw = os.environ["AGY_AUDIT_LOG"]
    elif env_file is not None:
        raw = _read_key_from_dotenv(env_file, "AGY_AUDIT_LOG")
    else:
        raw = None

    if raw is None:
        return fallback
    val = raw.strip()
    if not val:
        return fallback
    if val.lower() in AUDIT_DISABLE_VALUES:
        return None
    candidate = Path(val).expanduser()
    if not candidate.is_absolute():
        candidate = app_dir / candidate
    try:
        return candidate.resolve()
    except OSError:
        return candidate


def _iter_audit_files(path: Path) -> list[Path]:
    """Return existing audit log files from oldest (.1 backup) to newest (active)."""
    files: list[Path] = []
    backup = path.with_name(path.name + ".1")
    if backup.is_file():
        files.append(backup)
    if path.is_file():
        files.append(path)
    return files


class ApprovalAuditLog:
    """Append-only, 0600-protected JSONL audit trail with size rotation."""

    def __init__(
        self,
        path: Path,
        max_bytes: int = DEFAULT_MAX_AUDIT_BYTES,
    ) -> None:
        self.path = path
        self.max_bytes = max(64 * 1024, max_bytes)

    def record(
        self,
        *,
        chat_id: int,
        decision: str,
        action: str,
        tool_name: str,
        target: str,
        cwd: str = "",
        bypass_sandbox: bool = False,
        allow_key: str | None = None,
        request_id: str | None = None,
        actor_id: int | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "chat_id": int(chat_id),
            "actor_id": int(actor_id) if actor_id is not None else None,
            "request_id": request_id or "",
            "tool": tool_name or "run_command",
            "target": (target or "")[:1500],
            "cwd": cwd or "",
            "bypass_sandbox": bool(bypass_sandbox),
            "allow_key": allow_key or "",
            "decision": decision,
            "action": action,
            "reason": (reason or "")[:300],
        }
        try:
            self._append_locked(entry)
        except OSError as exc:
            logger.warning("Failed to write approval audit entry to %s: %s", self.path, exc)
        return entry

    def _append_locked(self, entry: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with open(lock_path, "a+", encoding="utf-8") as lock_f:
            with suppress(OSError):
                os.chmod(lock_path, 0o600)
            fcntl.flock(lock_f, fcntl.LOCK_EX)
            try:
                if self.path.is_file():
                    with suppress(OSError):
                        if self.path.stat().st_size >= self.max_bytes:
                            backup = self.path.with_name(self.path.name + ".1")
                            self.path.replace(backup)
                            with suppress(OSError):
                                os.chmod(backup, 0o600)
                fd = os.open(
                    str(self.path),
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                    0o600,
                )
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(line)
                    f.flush()
                with suppress(OSError):
                    os.chmod(self.path, 0o600)
            finally:
                fcntl.flock(lock_f, fcntl.LOCK_UN)


def read_recent_audit_entries(
    path: Path,
    limit: int = 20,
    decision_filter: str | None = None,
) -> list[dict[str, Any]]:
    """Read up to `limit` most recent audit entries across rotated `.1` and active files."""
    files = _iter_audit_files(path)
    if not files:
        return []
    entries: list[dict[str, Any]] = []
    norm_filter = (decision_filter or "").strip().lower()
    for fpath in files:
        try:
            raw_lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in raw_lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if norm_filter and str(obj.get("decision", "")).lower() != norm_filter:
                continue
            entries.append(obj)
    if limit > 0 and len(entries) > limit:
        entries = entries[-limit:]
    return entries


def count_audit_entries(path: Path) -> tuple[int, str | None]:
    """Return (total_entries, latest_timestamp) across rotated `.1` and active files."""
    files = _iter_audit_files(path)
    if not files:
        return 0, None
    total = 0
    latest_ts: str | None = None
    for fpath in files:
        try:
            with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                for raw in f:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict):
                        total += 1
                        ts = obj.get("ts")
                        if isinstance(ts, str) and ts:
                            latest_ts = ts
        except OSError:
            continue
    return total, latest_ts


def format_audit_entries_cli(entries: list[dict[str, Any]]) -> str:
    """Format audit entries cleanly for terminal output (`agy-tg audit`)."""
    if not entries:
        return "暂无审批审计记录。"
    lines: list[str] = []
    for item in entries:
        ts = str(item.get("ts") or "-")
        decision = str(item.get("decision") or "?").upper()
        action = str(item.get("action") or "-")
        tool = str(item.get("tool") or "run_command")
        actor = item.get("actor_id")
        chat_id = item.get("chat_id")
        who = f"user={actor}" if actor is not None else f"chat={chat_id}"
        target = " ".join(str(item.get("target") or "").split())
        if len(target) > 100:
            target = target[:97] + "..."
        bypass = " [BYPASS_SANDBOX]" if item.get("bypass_sandbox") else ""
        lines.append(
            f"[{ts}] {decision:<5} ({action:<12}) {who} | {tool}{bypass} | {target}"
        )
    return "\n".join(lines)
