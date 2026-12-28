"""Strict read-only command allowlist and trusted PATH executable verification."""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

SHELL_META_RE = re.compile(r"(?:[;&|><`()\r\n]|\$)")
MAX_SESSION_ALLOW_CMD_LEN = 512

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


def _is_trusted_resolved_target(resolved: Path) -> bool:
    """Return True if a fully resolved executable path resides inside trusted system read-only trees."""
    return str(resolved).startswith(TRUSTED_SYSTEM_TARGET_PREFIXES)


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
    """Return an exact normalized session-allowlist key ONLY for short, strictly read-only system commands."""
    text = (command or "").strip()
    if (
        not text
        or len(text) > MAX_SESSION_ALLOW_CMD_LEN
        or bypass_sandbox
        or SHELL_META_RE.search(text)
    ):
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
    normalized = shlex.join([exe_low, *args])
    if exe_low == "journalctl":
        return normalized
    if exe_low in SAFE_SESSION_SUBCOMMANDS:
        if len(tokens) >= 2 and not tokens[1].startswith("-"):
            sub = tokens[1].lower()
            if sub in SAFE_SESSION_SUBCOMMANDS[exe_low]:
                return normalized
        return None
    if exe_low in SAFE_SESSION_BINARIES:
        return normalized
    return None


def explain_command_approval_reason(
    command: str,
    bypass_sandbox: bool = False,
    *,
    allow_key: str | None = None,
) -> str:
    """Return a concise human-readable reason explaining why a command triggered approval."""
    if bypass_sandbox:
        return "请求在沙箱外运行 (BypassSandbox)，仅限单次授权"
    if allow_key:
        return "纯只读系统命令（可加入本会话自动放行）"
    text = (command or "").strip()
    if len(text) > MAX_SESSION_ALLOW_CMD_LEN:
        return f"命令超过 {MAX_SESSION_ALLOW_CMD_LEN} 字符上限，仅限单次授权"
    if SHELL_META_RE.search(text):
        return "包含 Shell 管道/连接符/重定向或变量展开，仅限单次授权"
    return "非纯只读白名单命令（可能修改状态或受仓库配置影响），需人工确认"
