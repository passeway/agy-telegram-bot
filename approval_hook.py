"""Antigravity CLI PreToolUse hook that delegates command & protected-file approval to agy-telegram-bot."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# Official PreToolUse decisions per Antigravity hooks.md contract
VALID_DECISIONS = frozenset({"allow", "deny", "ask", "force_ask"})
HOOK_SCRIPT_PATH = Path(__file__).resolve()
BOT_APP_DIR = HOOK_SCRIPT_PATH.parent
PROTECTED_BOT_FILENAMES = frozenset(
    {
        "bot.py",
        "approval_hook.py",
        "approval_bridge.py",
        "session_runtime.py",
        "agy_telemetry.py",
        "stream_parser.py",
        "tg_markdown.py",
        "audit_log.py",
        "diagnostics.py",
        "agy_tg.py",
        "install-service.sh",
        "state.json",
        "state.tmp",
        "state.json.lock",
        "schedules.json",
        "schedules.tmp",
        "schedules.json.lock",
        "approval_audit.jsonl",
        "approval_audit.jsonl.1",
        "approval_audit.jsonl.lock",
        ".restart_notify.json",
    }
)
CRITICAL_BOT_FILENAMES = frozenset(
    {
        "approval_hook.py",
        "approval_bridge.py",
        "audit_log.py",
        "install-service.sh",
        "state.json",
        "state.tmp",
        "state.json.lock",
        "schedules.json",
        "schedules.tmp",
        "schedules.json.lock",
        "approval_audit.jsonl",
        "approval_audit.jsonl.1",
        "approval_audit.jsonl.lock",
        ".restart_notify.json",
    }
)
CRITICAL_BOT_REL_FILES: tuple[tuple[str, ...], ...] = (
    ("services", "security_policy.py"),
    ("telemetry", "command_guard.py"),
)
PROTECTED_BOT_SUFFIXES = frozenset(
    {".py", ".pyw", ".pyc", ".pyo", ".pyd", ".so", ".pth", ".sh"}
)
CRITICAL_BOT_SUFFIXES = frozenset(
    {".pyc", ".pyo", ".pyd", ".so", ".pth", ".sh"}
)
READONLY_FILE_TOOLS = frozenset(
    {
        "read_file",
        "view_file",
        "view_file_outline",
        "view_code_item",
        "list_dir",
        "find_by_name",
        "grep_search",
    }
)
SAFE_READONLY_TOOLS = frozenset(
    {
        "search_web",
        "update_steps",
        "ask_question",
        "send_message",
    }
) | READONLY_FILE_TOOLS
READ_TARGET_PATH_KEYS: tuple[str, ...] = (
    "Path",
    "path",
    "AbsolutePath",
    "DirectoryPath",
    "SearchPath",
    "SearchDirectory",
    "TargetFile",
    "file_path",
    "FilePath",
    "target_path",
    "Destination",
)
_CREDENTIAL_READ_HOME_DIRS: tuple[tuple[str, ...], ...] = (
    (".ssh",),
    (".aws",),
    (".kube",),
    (".gnupg",),
    (".config", "gh"),
)
_CREDENTIAL_READ_HOME_FILES = frozenset(
    {
        ".netrc",
        ".npmrc",
        ".pypirc",
    }
)
_CREDENTIAL_READ_SYSTEM_PATHS: tuple[str, ...] = (
    "/etc/shadow",
    "/etc/gshadow",
    "/etc/sudoers",
    "/etc/sudoers.d",
)
RECURSIVE_CONTENT_SEARCH_TOOLS = frozenset({"grep_search"})
_PROC_SECRET_NAMES = frozenset({"environ", "mem"})
_GEMINI_SAFE_READ_SUBDIRS: tuple[tuple[str, ...], ...] = (
    ("antigravity-cli", "brain"),
    ("antigravity-cli", "builtin"),
)
KNOWN_APPROVAL_TOOLS = frozenset(
    {
        "run_command",
        "schedule",
        "run_workflow",
        "invoke_subagent",
        "define_subagent",
        "swarm",
        "manage_task",
        "manage_subagents",
    }
)
_HOME_SENSITIVE_REL_DIRS: tuple[tuple[str, ...], ...] = (
    (".ssh",),
    (".aws",),
    (".kube",),
    (".gnupg",),
    (".config", "gh"),
    (".config", "systemd"),
)
_HOME_SENSITIVE_FILES = frozenset(
    {
        ".bashrc",
        ".bash_profile",
        ".bash_login",
        ".profile",
        ".zshrc",
        ".zprofile",
        ".zshenv",
        ".gitconfig",
        ".netrc",
        ".npmrc",
        ".pypirc",
    }
)
_SYSTEM_SENSITIVE_PATHS: tuple[str, ...] = (
    "/etc/cron.d",
    "/etc/cron.daily",
    "/etc/cron.hourly",
    "/etc/cron.weekly",
    "/etc/cron.monthly",
    "/etc/crontab",
    "/etc/sudoers",
    "/etc/sudoers.d",
    "/etc/systemd",
    "/var/spool/cron",
)
_AUDIT_DISABLE_VALUES = frozenset({"off", "none", "false", "0"})
_TRUE_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
DEFAULT_APPROVAL_TIMEOUT = 120
MIN_APPROVAL_TIMEOUT = 30
MAX_APPROVAL_TIMEOUT = 600
_HOOK_CALL_RE = re.compile(
    r"""(?:\bexec\s+|then\s+)(?P<py>'[^']+'|"[^"]+"|[^\s;]+)\s+(?P<script>'[^']+'|"[^"]+"|[^\s;]+)"""
)
_CRITICAL_SHELL_TARGET_RE = re.compile(
    r"""(?:^|[\s/'\"=,:;()&|<>])("""
    r"""\.env(?:\.[A-Za-z0-9._-]+)?|"""
    r"""hooks\.json|"""
    r"""approval_hook\.py|"""
    r"""approval_bridge\.py|"""
    r"""security_policy\.py|"""
    r"""command_guard\.py|"""
    r"""audit_log\.py|"""
    r"""state\.json(?:\.lock)?|"""
    r"""state\.tmp|"""
    r"""schedules\.json(?:\.lock)?|"""
    r"""schedules\.tmp|"""
    r"""approval_audit\.jsonl(?:\.1|\.lock)?|"""
    r"""install(?:-service)?\.sh|"""
    r"""agy-ipv4-bin|"""
    r"""agy-tg|"""
    r"""\.ssh|"""
    r"""\.gemini|"""
    r"""\.aws|"""
    r"""\.kube|"""
    r"""\.gnupg|"""
    r"""\.config/(?:gh|systemd)|"""
    r"""\.(?:bashrc|bash_profile|bash_login|profile|zshrc|zprofile|zshenv|gitconfig|netrc|npmrc|pypirc)|"""
    r"""/etc/(?:sudoers(?:\.d)?|crontab|cron\.[a-z]+|systemd)|"""
    r"""/var/spool/cron|"""
    r"""agy-telegram-bot\.service"""
    r""")(?:$|[\s/'\"=,:;()&|<>])""",
    re.IGNORECASE,
)


_BOT_CODE_TOKEN_SPLIT_RE = re.compile(r"""[\s'\"=,:;()&|<>`]+""")


def command_touches_bot_code_target(
    command: str,
    cwd: str = "",
    *,
    app_dir: Path | None = None,
    home_dir: Path | None = None,
) -> bool:
    """Return True if a shell command runs inside, or references a path under, the Bot app code tree.

    Path-like tokens are resolved against `cwd` and classified with the same rules as
    write_file/edit_file, so unrelated projects that merely contain `ui/` or `services/`
    directories are not flagged. Running any command with `cwd` inside the Bot app directory
    is always treated as touching Bot code (covers `cd handlers && sed -i ... commands.py`).
    This remains a best-effort lexical guard; obfuscated shell strings can still evade it.
    """
    text = (command or "").strip()
    if not text:
        return False
    raw_app_dir = app_dir if app_dir is not None else BOT_APP_DIR
    app_variants = _path_variants(raw_app_dir)
    base_cwd = Path(cwd) if cwd else Path.cwd()
    for cwd_variant in _path_variants(base_cwd):
        if any(_is_same_or_under(cwd_variant, a) for a in app_variants):
            return True
    for token in _BOT_CODE_TOKEN_SPLIT_RE.split(text):
        token = token.strip()
        if not token or token.startswith("-") or "\x00" in token:
            continue
        candidate = Path(token).expanduser()
        if not candidate.is_absolute():
            candidate = base_cwd / candidate
        lexical = Path(os.path.normpath(str(candidate)))
        if not any(
            _is_same_or_under(v, a)
            for v in _path_variants(lexical)
            for a in app_variants
        ):
            continue
        if lexical in app_variants:
            return True
        tier = classify_protected_file_target(
            {"Path": str(lexical)}, str(base_cwd), app_dir=raw_app_dir, home_dir=home_dir
        )
        if tier != "none":
            return True
    return False


def command_touches_critical_target(command: str) -> bool:
    """Return True if a shell command references security-critical configs, credentials, or hook files."""
    text = (command or "").strip()
    if not text:
        return False
    for match in _CRITICAL_SHELL_TARGET_RE.finditer(text):
        token = match.group(1).strip().rstrip("/").lower()
        if token == ".env.example":
            continue
        return True
    # Also guard custom AGY_AUDIT_LOG paths configured via runtime/process environment
    for env_key in ("AGY_TG_AUDIT_LOG", "AGY_AUDIT_LOG"):
        raw_audit = (os.environ.get(env_key) or "").strip()
        if not raw_audit or raw_audit.lower() in _AUDIT_DISABLE_VALUES:
            continue
        audit_name = Path(raw_audit).name
        for candidate in {raw_audit, audit_name}:
            if not candidate:
                continue
            pat = re.compile(
                r"""(?:^|[\s/'\"=,:;()&|<>])"""
                + re.escape(candidate)
                + r"""(?:\.1|\.lock)?(?:$|[\s/'\"=,:;()&|<>])""",
                re.IGNORECASE,
            )
            if pat.search(text):
                return True
    return False


def _env_flag_enabled(*keys: str) -> bool:
    for key in keys:
        val = os.environ.get(key)
        if val is not None and val.strip().lower() in _TRUE_ENV_VALUES:
            return True
    return False


def _is_truthy_arg(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_ENV_VALUES
    return False


def resolve_approval_timeout(
    raw_value: str | int | float | None = None,
    *,
    app_dir: Path | None = None,
    env_file: Path | None = None,
    default: int = DEFAULT_APPROVAL_TIMEOUT,
) -> int:
    """Resolve approval timeout seconds (30..600, default 120) from a single shared source."""
    candidate: str | int | float | None = raw_value
    if candidate is None:
        for env_key in ("AGY_TG_APPROVAL_TIMEOUT", "APPROVAL_TIMEOUT_SECONDS"):
            env_val = os.environ.get(env_key)
            if env_val is not None and env_val.strip():
                candidate = env_val
                break
    if candidate is None:
        target_env = env_file if env_file is not None else ((app_dir or BOT_APP_DIR) / ".env")
        file_val = _read_env_value_from_file(target_env, "APPROVAL_TIMEOUT_SECONDS")
        if file_val is not None and file_val.strip():
            candidate = file_val
    if candidate is None:
        return default
    try:
        parsed = int(float(str(candidate).strip()))
    except (TypeError, ValueError):
        return default
    return max(MIN_APPROVAL_TIMEOUT, min(MAX_APPROVAL_TIMEOUT, parsed))


def extract_read_target_path(tool_args: dict[str, Any]) -> str:
    """Extract target path from read/search/list tools."""
    if not isinstance(tool_args, dict):
        return ""
    for key in READ_TARGET_PATH_KEYS:
        val = tool_args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def is_sensitive_credential_read(
    tool_args: dict[str, Any],
    cwd: str,
    *,
    app_dir: Path | None = None,
    home_dir: Path | None = None,
    tool_name: str = "",
) -> bool:
    """Return True if a read-only file/search tool targets sensitive credentials or secrets."""
    raw_path = extract_read_target_path(tool_args)
    if not raw_path:
        # A missing or unrecognized path is not evidence that the read is safe.
        return True

    base_cwd = Path(cwd) if cwd else Path.cwd()
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = base_cwd / candidate

    lexical = Path(os.path.normpath(str(candidate)))
    try:
        resolved = candidate.resolve()
    except OSError:
        return True
    target_paths = (lexical, resolved)

    home = home_dir if home_dir is not None else Path.home()
    home_variants = _path_variants(home)
    gemini_variants = _path_variants(home / ".gemini")
    gemini_safe_dirs: list[Path] = []
    for gdir in gemini_variants:
        for rel in _GEMINI_SAFE_READ_SUBDIRS:
            gemini_safe_dirs.extend(_path_variants(gdir.joinpath(*rel)))

    cred_dirs: list[Path] = []
    for rel_parts in _CREDENTIAL_READ_HOME_DIRS:
        cred_dirs.extend(_path_variants(home.joinpath(*rel_parts)))
    for sys_path_str in _CREDENTIAL_READ_SYSTEM_PATHS:
        cred_dirs.extend(_path_variants(Path(sys_path_str)))

    raw_app_dir = app_dir if app_dir is not None else BOT_APP_DIR
    recursive_search = (tool_name or "").strip() in RECURSIVE_CONTENT_SEARCH_TOOLS
    protected_roots: list[Path] = [
        *cred_dirs,
        *gemini_variants,
        *_path_variants(raw_app_dir / ".env"),
    ]
    for fname_cred in _CREDENTIAL_READ_HOME_FILES:
        protected_roots.extend(_path_variants(home / fname_cred))

    proc_root = Path("/proc")
    for target in target_paths:
        fname = target.name
        if fname == ".env" or (fname.startswith(".env.") and fname != ".env.example"):
            return True
        # /proc/<pid>/environ and /proc/<pid>/mem expose process secrets (e.g. the Bot token).
        if _is_same_or_under(target, proc_root) and (
            fname in _PROC_SECRET_NAMES or recursive_search
        ):
            return True
        # Recursive content search rooted at an ancestor of credential dirs (e.g. grep over $HOME, /,
        # /proc, or the Bot app directory containing .env) would read those secrets too.
        if recursive_search and (
            _is_same_or_under(proc_root, target)
            or any(_is_same_or_under(root, target) for root in protected_roots)
        ):
            return True
        if any(_is_same_or_under(target, cdir) for cdir in cred_dirs):
            return True
        if target.parent in home_variants and fname in _CREDENTIAL_READ_HOME_FILES:
            return True
        if any(_is_same_or_under(target, gdir) for gdir in gemini_variants):
            if not any(_is_same_or_under(target, sdir) for sdir in gemini_safe_dirs):
                return True
    return False


def is_safe_readonly_tool(
    tool_name: str, tool_args: dict[str, Any], cwd: str = ""
) -> bool:
    """Return True only for built-in read-only/UI tools that never mutate state or read credentials."""
    name = (tool_name or "").strip()
    if name in READONLY_FILE_TOOLS:
        return not is_sensitive_credential_read(tool_args, cwd, tool_name=name)
    if name in SAFE_READONLY_TOOLS:
        return True
    if name == "manage_task":
        action = str(tool_args.get("Action") or tool_args.get("action") or "").strip().lower()
        return action in ("list", "status")
    if name == "manage_subagents":
        action = str(tool_args.get("Action") or tool_args.get("action") or "").strip().lower()
        return action == "list"
    return False


def is_known_tool(tool_name: str) -> bool:
    """Return True if tool_name belongs to the known built-in Antigravity toolset."""
    name = (tool_name or "").strip()
    return (
        name in SAFE_READONLY_TOOLS
        or name in KNOWN_APPROVAL_TOOLS
        or name in ("write_file", "edit_file")
    )


def _shell_single_quote(value: str) -> str:
    """Wrap a path in POSIX single quotes so spaces and shell metacharacters are never expanded."""
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _strip_shell_quotes(token: str) -> str:
    val = token.strip().rstrip(";")
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def _path_variants(path: Path) -> set[Path]:
    """Return both lexical (symlink-preserving) and resolved forms of a path."""
    variants: set[Path] = set()
    try:
        variants.add(Path(os.path.normpath(str(path))))
    except OSError:
        variants.add(path)
    try:
        variants.add(path.resolve())
    except OSError:
        pass
    return variants


def _is_same_or_under(target: Path, parent: Path) -> bool:
    return target == parent or parent in target.parents


def _read_env_value_from_file(env_path: Path, target_key: str) -> str | None:
    """Read a single key from .env without mutating os.environ (stdlib-only)."""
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


def _resolve_protected_audit_paths(app_dir: Path) -> set[Path]:
    """Return resolved paths for active audit logs (runtime env + process env + .env) and their .1/.lock siblings."""
    candidates: list[Path] = []
    sources = (
        os.environ.get("AGY_TG_AUDIT_LOG"),
        os.environ.get("AGY_AUDIT_LOG"),
        _read_env_value_from_file(app_dir / ".env", "AGY_AUDIT_LOG"),
    )
    saw_explicit_value = False
    for raw in sources:
        if raw is None:
            continue
        val = raw.strip()
        if not val or val.lower() in _AUDIT_DISABLE_VALUES:
            continue
        saw_explicit_value = True
        p = Path(val).expanduser()
        if not p.is_absolute():
            p = app_dir / p
        candidates.append(p)

    if not saw_explicit_value:
        candidates.append(app_dir / "approval_audit.jsonl")

    paths: set[Path] = set()
    for base in candidates:
        for sibling in (
            base,
            base.with_name(base.name + ".1"),
            base.with_name(base.name + ".lock"),
        ):
            paths.update(_path_variants(sibling))
    return paths


def _resolve_protected_launcher_paths(
    app_dir: Path, home_dir: Path | None = None
) -> tuple[set[Path], set[Path]]:
    """Return (protected_dirs, protected_files) covering agy / agy-tg launchers."""
    home = home_dir if home_dir is not None else Path.home()
    dirs: set[Path] = set()
    files: set[Path] = set()

    ipv4_dir = home / ".local" / "agy-ipv4-bin"
    dirs.update(_path_variants(ipv4_dir))

    fixed_launchers = (
        ipv4_dir / "agy",
        home / ".local" / "bin" / "agy",
        home / ".local" / "bin" / "agy-tg",
    )
    for launcher in fixed_launchers:
        files.update(_path_variants(launcher))

    dynamic_bins: list[str] = []
    for raw in (
        os.environ.get("AGY_TG_AGY_BIN"),
        os.environ.get("AGY_BIN"),
        _read_env_value_from_file(app_dir / ".env", "AGY_BIN"),
        shutil.which("agy"),
    ):
        if raw and raw.strip():
            dynamic_bins.append(raw.strip())

    for raw_bin in dynamic_bins:
        p = Path(raw_bin).expanduser()
        if not p.is_absolute():
            found = shutil.which(raw_bin)
            if not found:
                continue
            p = Path(found)
        files.update(_path_variants(p))

    return dirs, files


def emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


FILE_TARGET_PATH_KEYS: tuple[str, ...] = (
    "Path",
    "path",
    "TargetFile",
    "file_path",
    "FilePath",
    "target_path",
    "Destination",
)


def extract_file_target_path(tool_args: dict[str, Any]) -> str:
    """Extract target file path consistently for both hook protection and Telegram approval cards."""
    if not isinstance(tool_args, dict):
        return ""
    for key in FILE_TARGET_PATH_KEYS:
        val = tool_args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def classify_protected_file_target(
    tool_args: dict[str, Any],
    cwd: str,
    app_dir: Path | None = None,
    home_dir: Path | None = None,
) -> str:
    """Classify a write_file/edit_file target as 'critical', 'bot_code', or 'none'.

    - 'critical': credentials, hooks, security core, launchers, system files, or unresolvable paths (per-call only).
    - 'bot_code': ordinary bot application source files under app_dir (eligible for session allowlist).
    - 'none': regular non-protected project files.
    """
    raw_path = extract_file_target_path(tool_args)
    if not raw_path:
        # Fail-closed: if a write/edit tool payload omits or renames its path field, require single-use approval.
        return "critical"

    base_cwd = Path(cwd) if cwd else Path.cwd()
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = base_cwd / candidate

    lexical = Path(os.path.normpath(str(candidate)))
    try:
        resolved = candidate.resolve()
    except OSError:
        return "critical"

    target_paths = (lexical, resolved)

    home = home_dir if home_dir is not None else Path.home()
    home_variants = _path_variants(home)
    gemini_variants = _path_variants(home / ".gemini")
    sensitive_dirs: list[Path] = list(gemini_variants)
    for rel_parts in _HOME_SENSITIVE_REL_DIRS:
        sensitive_dirs.extend(_path_variants(home.joinpath(*rel_parts)))
    for sys_path_str in _SYSTEM_SENSITIVE_PATHS:
        sensitive_dirs.extend(_path_variants(Path(sys_path_str)))

    raw_app_dir = app_dir if app_dir is not None else BOT_APP_DIR
    app_dir_variants = _path_variants(raw_app_dir)
    critical_subdirs: list[Path] = []
    bot_code_subdirs: list[Path] = []
    critical_rel_files: set[Path] = set()
    for base_dir in app_dir_variants:
        for subdir_name in (".venv", ".git", "__pycache__"):
            critical_subdirs.append(base_dir / subdir_name)
        for subdir_name in ("handlers", "services", "telemetry", "ui"):
            bot_code_subdirs.append(base_dir / subdir_name)
        for rel_parts in CRITICAL_BOT_REL_FILES:
            critical_rel_files.update(_path_variants(base_dir.joinpath(*rel_parts)))

    protected_audit_paths = _resolve_protected_audit_paths(raw_app_dir.resolve())
    launcher_dirs, launcher_files = _resolve_protected_launcher_paths(
        raw_app_dir.resolve(), home_dir=home
    )

    # First pass: ANY lexical or resolved match against a critical path ALWAYS wins (blocks symlink downgrade).
    for target in target_paths:
        fname = target.name
        if fname == ".env" or (fname.startswith(".env.") and fname != ".env.example"):
            return "critical"
        if fname == "hooks.json" or fname.endswith(".service"):
            return "critical"
        if any(_is_same_or_under(target, sdir) for sdir in sensitive_dirs):
            return "critical"
        if target.parent in home_variants and fname in _HOME_SENSITIVE_FILES:
            return "critical"
        if any(_is_same_or_under(target, sdir) for sdir in critical_subdirs):
            return "critical"
        if target in critical_rel_files:
            return "critical"
        if target in protected_audit_paths:
            return "critical"
        if target in launcher_files or any(
            _is_same_or_under(target, ldir) for ldir in launcher_dirs
        ):
            return "critical"
        if target.parent in app_dir_variants:
            if (
                fname in CRITICAL_BOT_FILENAMES
                or fname.startswith("approval_audit.jsonl")
                or target.suffix.lower() in CRITICAL_BOT_SUFFIXES
            ):
                return "critical"

    # Second pass: non-critical bot application source files under app_dir.
    for target in target_paths:
        fname = target.name
        if any(_is_same_or_under(target, sdir) for sdir in bot_code_subdirs):
            if target.suffix.lower() in CRITICAL_BOT_SUFFIXES:
                return "critical"
            return "bot_code"
        if target.parent in app_dir_variants:
            if (
                fname in PROTECTED_BOT_FILENAMES
                or target.suffix.lower() in PROTECTED_BOT_SUFFIXES
            ):
                return "bot_code"

    return "none"


def is_protected_file_target(
    tool_args: dict[str, Any],
    cwd: str,
    app_dir: Path | None = None,
    home_dir: Path | None = None,
) -> bool:
    """Return True if a write_file/edit_file call targets a security-critical config, runtime, or launcher file."""
    return (
        classify_protected_file_target(
            tool_args, cwd, app_dir=app_dir, home_dir=home_dir
        )
        != "none"
    )


def build_hook_entry(
    python_bin: str | Path,
    hook_script: str | Path,
    *,
    hook_timeout: int | None = None,
) -> dict[str, Any]:
    """Build a fail-closed wildcard (`*`) `telegram-approval` hook block for `~/.gemini/config/hooks.json`."""
    py_q = _shell_single_quote(str(python_bin))
    script_q = _shell_single_quote(str(hook_script))
    if hook_timeout is None:
        script_dir = Path(hook_script).expanduser().parent
        approval_t = resolve_approval_timeout(app_dir=script_dir)
        effective_timeout = max(130, approval_t + 15)
    else:
        effective_timeout = max(35, int(hook_timeout))
    invoke_fail_closed = (
        f"if [ -x {py_q} ] && [ -f {script_q} ]; then "
        f"{py_q} {script_q} || printf '{{\"decision\":\"deny\",\"reason\":\"Approval hook execution failed.\"}}\\n'; "
        f"else printf '{{\"decision\":\"deny\",\"reason\":\"Approval hook runtime missing.\"}}\\n'; fi"
    )
    all_tools_cmd = (
        'if [ "$AGY_TG_SKIP_PERMS" = "1" ]; then printf \'{"decision":"allow"}\\n\'; '
        f"else {invoke_fail_closed}; fi"
    )
    return {
        "enabled": True,
        "PreToolUse": [
            {
                "matcher": "*",
                "hooks": [
                    {
                        "type": "command",
                        "command": all_tools_cmd,
                        "timeout": effective_timeout,
                    }
                ],
            }
        ],
    }


def merge_hooks_json(
    hooks_path: Path,
    python_bin: Path | None = None,
    hook_script: Path | None = None,
    *,
    hook_timeout: int | None = None,
) -> None:
    """Create or non-destructively merge `telegram-approval` into a `hooks.json` file."""
    py = python_bin if python_bin is not None else Path(sys.executable)
    script = hook_script if hook_script is not None else HOOK_SCRIPT_PATH
    existing: dict[str, Any] = {}
    if hooks_path.is_file():
        raw = hooks_path.read_text(encoding="utf-8")
        if raw.strip():
            loaded = json.loads(raw)
            if not isinstance(loaded, dict):
                raise ValueError(f"{hooks_path} top-level JSON must be an object")
            existing = loaded

    existing["telegram-approval"] = build_hook_entry(
        py, script, hook_timeout=hook_timeout
    )
    hooks_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_path = hooks_path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    tmp_path.replace(hooks_path)


def _validate_hook_command_paths(cmd: str) -> tuple[bool, str]:
    """Verify hook command uses fail-closed deny fallback and points to valid Python & hook script."""
    if '"decision":"deny"' not in cmd:
        return False, "钩子命令缺少 fail-closed 拒绝兜底，请运行 approval_hook.py --install 升级"
    if "else printf '{\"decision\":\"allow\"}\\n'" in cmd:
        return False, "钩子命令包含不安全的 fail-open allow 兜底，请运行 approval_hook.py --install 升级"
    matches = list(_HOOK_CALL_RE.finditer(cmd))
    if not matches:
        return False, "钩子命令缺少有效的 <python> <approval_hook.py> 调用"
    saw_hook = False
    for match in matches:
        py_raw = _strip_shell_quotes(match.group("py"))
        script_raw = _strip_shell_quotes(match.group("script"))
        script_path = Path(script_raw).expanduser()
        if script_path.name != "approval_hook.py":
            continue
        saw_hook = True
        py_path = Path(py_raw).expanduser()
        if py_path.is_absolute():
            if not (py_path.is_file() and os.access(py_path, os.X_OK)):
                return False, f"钩子 Python 不可执行或不存在: {py_raw}"
        elif not shutil.which(py_raw):
            return False, f"钩子 Python 不在 PATH 中: {py_raw}"
        if not script_path.is_file():
            return False, f"钩子脚本不存在: {script_raw}"
    if not saw_hook:
        return False, "钩子命令未指向 approval_hook.py"
    return True, ""


def inspect_hook_health(
    hooks_path: Path | None = None,
    *,
    required_timeout: int | None = None,
) -> tuple[bool, str]:
    """Read-only check verifying `telegram-approval` is installed, complete, and executable."""
    target = (
        hooks_path
        if hooks_path is not None
        else (Path.home() / ".gemini" / "config" / "hooks.json")
    )
    if not target.is_file():
        return False, "未检测到 ~/.gemini/config/hooks.json"
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, f"hooks.json 解析失败 ({exc})"
    if not isinstance(data, dict):
        return False, "hooks.json 顶层格式无效"
    tg_cfg = data.get("telegram-approval")
    if not isinstance(tg_cfg, dict):
        return False, "hooks.json 缺少 telegram-approval 配置段"
    if tg_cfg.get("enabled") is False:
        return False, "telegram-approval 钩子已被设为 disabled"
    pre_list = tg_cfg.get("PreToolUse")
    if not isinstance(pre_list, list) or not pre_list:
        return False, "telegram-approval 缺少 PreToolUse 规则"

    has_wildcard_rule = False
    wildcard_timeout: int | None = None
    path_errors: list[str] = []

    for entry in pre_list:
        if not isinstance(entry, dict):
            continue
        matcher = str(entry.get("matcher") or "").strip()
        hooks = entry.get("hooks") if isinstance(entry.get("hooks"), list) else []
        first_hook = hooks[0] if (hooks and isinstance(hooks[0], dict)) else {}
        cmd = str(first_hook.get("command") or "")
        if "approval_hook.py" not in cmd:
            continue

        ok_paths, err = _validate_hook_command_paths(cmd)
        if not ok_paths:
            path_errors.append(f"{matcher or '*'} 规则异常: {err}")
        elif matcher == "*":
            has_wildcard_rule = True
            raw_t = first_hook.get("timeout")
            if isinstance(raw_t, (int, float)):
                wildcard_timeout = int(raw_t)

    if path_errors:
        return False, "；".join(path_errors)
    if not has_wildcard_rule:
        return (
            False,
            "钩子规则未覆盖全部工具（缺少 * 匹配），请运行 approval_hook.py --install 升级",
        )
    req_t = required_timeout
    if req_t is None and os.environ.get("APPROVAL_TIMEOUT_SECONDS", "").strip():
        req_t = resolve_approval_timeout(os.environ.get("APPROVAL_TIMEOUT_SECONDS"))
    if req_t is not None and wildcard_timeout is not None and wildcard_timeout < (req_t + 5):
        return (
            False,
            f"钩子超时 ({wildcard_timeout}s) 小于审批超时 ({req_t}s)，请运行 approval_hook.py --install 同步",
        )
    return True, "正常"


def _post_approval(
    approval_url: str,
    approval_token: str,
    chat_id: int,
    tool_name: str,
    tool_args: dict[str, Any],
    cwd: str,
    conversation_id: str,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Send approval request to the bot's local loopback callback server (stdlib-only)."""
    body = json.dumps(
        {
            "chat_id": chat_id,
            "tool_name": tool_name,
            "tool_args": tool_args,
            "cwd": cwd,
            "conversation_id": conversation_id,
            "path_env": os.environ.get("PATH", ""),
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(
        approval_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {approval_token}",
        },
    )
    http_timeout = (
        max(10.0, float(timeout))
        if timeout is not None
        else float(resolve_approval_timeout(app_dir=BOT_APP_DIR) + 5)
    )
    # Bypass HTTP_PROXY/HTTPS_PROXY when talking to 127.0.0.1
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=http_timeout) as resp:
        raw_resp = resp.read().decode("utf-8", errors="replace")

    parsed = json.loads(raw_resp)
    if isinstance(parsed, dict) and parsed.get("decision") in VALID_DECISIONS:
        out: dict[str, Any] = {"decision": parsed["decision"]}
        if isinstance(parsed.get("reason"), str) and parsed["reason"].strip():
            out["reason"] = parsed["reason"].strip()
        return out
    raise ValueError(f"Invalid approval response: {parsed}")


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--install":
        target = (
            Path(sys.argv[2]).expanduser()
            if len(sys.argv) >= 3
            else (Path.home() / ".gemini" / "config" / "hooks.json")
        )
        merge_hooks_json(target)
        sys.stdout.write(f"已写入/合并 Telegram 授权钩子配置: {target}\n")
        return 0

    if os.environ.get("AGY_TG_SKIP_PERMS", "").strip() == "1":
        emit({"decision": "allow"})
        return 0

    raw_stdin = sys.stdin.read()
    try:
        hook_input = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except json.JSONDecodeError:
        hook_input = {}

    tool_call = hook_input.get("toolCall")
    if not isinstance(tool_call, dict):
        tool_call = {}

    tool_name = str(tool_call.get("name") or "run_command")
    tool_args_raw = tool_call.get("args")
    tool_args: dict[str, Any] = tool_args_raw if isinstance(tool_args_raw, dict) else {}
    cwd = str(hook_input.get("cwd") or "")
    conversation_id = str(hook_input.get("conversationId") or "")

    # Safe built-in read-only / UI tools pass without confirmation popup (except credential reads).
    if is_safe_readonly_tool(tool_name, tool_args, cwd=cwd):
        emit({"decision": "allow"})
        return 0

    # In official-aligned `auto` + `--sandbox` mode, delegate sandboxed `run_command` to agy's native
    # auto/sandbox engine while continuing to gate BypassSandbox, commands referencing critical/bot_code files,
    # sensitive file edits, and high-risk/MCP tools.
    tg_mode = os.environ.get("AGY_TG_MODE", "").strip().lower()
    tg_sandbox = os.environ.get("AGY_TG_SANDBOX", "").strip() == "1"
    if tool_name == "run_command" and tg_mode == "auto" and tg_sandbox:
        bypass_sandbox = _is_truthy_arg(
            tool_args.get("BypassSandbox")
            if "BypassSandbox" in tool_args
            else tool_args.get("bypassSandbox")
        )
        cmd_line = str(
            tool_args.get("CommandLine")
            or tool_args.get("command")
            or tool_args.get("commandLine")
            or tool_args.get("cmd")
            or ""
        )
        if (
            cmd_line.strip()
            and not bypass_sandbox
            and not command_touches_critical_target(cmd_line)
            and not command_touches_bot_code_target(cmd_line, cwd)
        ):
            emit({"decision": "allow"})
            return 0

    require_all_file_approval = _env_flag_enabled(
        "AGY_TG_REQUIRE_FILE_APPROVAL", "AGY_REQUIRE_FILE_APPROVAL"
    )
    # Non-protected project file edits pass immediately unless AGY_REQUIRE_FILE_APPROVAL=true.
    if (
        tool_name in ("write_file", "edit_file")
        and not require_all_file_approval
        and not is_protected_file_target(tool_args, cwd)
    ):
        emit({"decision": "allow"})
        return 0

    deny_unknown_tools = _env_flag_enabled(
        "AGY_TG_DENY_UNKNOWN_TOOLS", "AGY_DENY_UNKNOWN_TOOLS"
    )
    if not is_known_tool(tool_name) and deny_unknown_tools:
        emit(
            {
                "decision": "deny",
                "reason": f"Unknown/MCP tool '{tool_name}' denied by AGY_DENY_UNKNOWN_TOOLS.",
            }
        )
        return 0

    approval_url = os.environ.get("AGY_TG_APPROVAL_URL", "").strip()
    approval_token = os.environ.get("AGY_TG_APPROVAL_TOKEN", "").strip()
    raw_chat_id = os.environ.get("AGY_TG_CHAT_ID", "").strip()

    # Outside agy-telegram-bot (e.g. direct SSH terminal agy), ask user normally with Always Allow cache.
    if not approval_url and not approval_token and not raw_chat_id:
        emit({"decision": "ask"})
        return 0

    if not approval_url or not approval_token or not raw_chat_id:
        emit(
            {
                "decision": "deny",
                "reason": "Incomplete Telegram approval environment configuration.",
            }
        )
        return 0

    try:
        chat_id = int(raw_chat_id)
    except ValueError:
        emit(
            {
                "decision": "deny",
                "reason": "Invalid AGY_TG_CHAT_ID in Telegram approval environment.",
            }
        )
        return 0

    try:
        result = _post_approval(
            approval_url=approval_url,
            approval_token=approval_token,
            chat_id=chat_id,
            tool_name=tool_name,
            tool_args=tool_args,
            cwd=cwd,
            conversation_id=conversation_id,
        )
        emit(result)
        return 0
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        sys.stderr.write(f"telegram approval hook error: {exc}\n")

    emit(
        {
            "decision": "deny",
            "reason": "Telegram approval request failed or timed out.",
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
