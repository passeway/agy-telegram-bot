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
        "approval_audit.jsonl",
        "approval_audit.jsonl.1",
        "approval_audit.jsonl.lock",
        ".restart_notify.json",
    }
)
PROTECTED_BOT_SUFFIXES = frozenset(
    {".py", ".pyw", ".pyc", ".pyo", ".pyd", ".so", ".pth", ".sh"}
)
_AUDIT_DISABLE_VALUES = frozenset({"off", "none", "false", "0"})
_EXEC_HOOK_RE = re.compile(
    r"\bexec\s+(?P<py>\"[^\"]+\"|'[^']+'|[^\s;]+)\s+(?P<script>\"[^\"]+\"|'[^']+'|[^\s;]+)"
)


def _strip_shell_quotes(token: str) -> str:
    val = token.strip().rstrip(";")
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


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
            try:
                paths.add(sibling.resolve())
            except OSError:
                paths.add(sibling)
    return paths


def emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def is_protected_file_target(
    tool_args: dict[str, Any], cwd: str, app_dir: Path | None = None
) -> bool:
    """Return True if a write_file/edit_file call targets a security-critical config or bot runtime file."""
    raw_path = str(
        tool_args.get("Path")
        or tool_args.get("path")
        or tool_args.get("TargetFile")
        or ""
    ).strip()
    if not raw_path:
        return False

    base_cwd = Path(cwd) if cwd else Path.cwd()
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = base_cwd / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        return True

    fname = resolved.name
    if fname == ".env" or (fname.startswith(".env.") and fname != ".env.example"):
        return True
    if fname == "hooks.json" or fname.endswith(".service"):
        return True

    gemini_dir = (Path.home() / ".gemini").resolve()
    if resolved == gemini_dir or gemini_dir in resolved.parents:
        return True

    protected_dir = (app_dir if app_dir is not None else BOT_APP_DIR).resolve()
    for subdir_name in (".venv", ".git", "handlers", "services", "telemetry", "ui"):
        sub_dir = protected_dir / subdir_name
        if resolved == sub_dir or sub_dir in resolved.parents:
            return True

    if resolved in _resolve_protected_audit_paths(protected_dir):
        return True

    if resolved.parent == protected_dir:
        if (
            fname in PROTECTED_BOT_FILENAMES
            or fname.startswith("approval_audit.jsonl")
            or resolved.suffix.lower() in PROTECTED_BOT_SUFFIXES
        ):
            return True

    return False


def build_hook_entry(python_bin: str | Path, hook_script: str | Path) -> dict[str, Any]:
    """Build the `telegram-approval` hook block for `~/.gemini/config/hooks.json`."""
    run_cmd = (
        f'if [ -n "$AGY_TG_APPROVAL_URL" ]; then exec {python_bin} {hook_script}; '
        'elif [ "$AGY_TG_SKIP_PERMS" = "1" ]; then printf \'{"decision":"allow"}\\n\'; '
        'else printf \'{"decision":"ask"}\\n\'; fi'
    )
    edit_cmd = (
        f'if [ -n "$AGY_TG_APPROVAL_URL" ]; then exec {python_bin} {hook_script}; '
        'elif [ "$AGY_TG_SKIP_PERMS" = "1" ]; then printf \'{"decision":"allow"}\\n\'; '
        f'elif [ -x "{python_bin}" ]; then exec {python_bin} {hook_script}; '
        'else printf \'{"decision":"allow"}\\n\'; fi'
    )
    return {
        "enabled": True,
        "PreToolUse": [
            {
                "matcher": "run_command",
                "hooks": [
                    {
                        "type": "command",
                        "command": run_cmd,
                        "timeout": 130,
                    }
                ],
            },
            {
                "matcher": "write_file|edit_file",
                "hooks": [
                    {
                        "type": "command",
                        "command": edit_cmd,
                        "timeout": 130,
                    }
                ],
            },
        ],
    }


def merge_hooks_json(
    hooks_path: Path,
    python_bin: Path | None = None,
    hook_script: Path | None = None,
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

    existing["telegram-approval"] = build_hook_entry(py, script)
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
    """Verify every `exec <python> <approval_hook.py>` in a hook command points to valid files."""
    matches = list(_EXEC_HOOK_RE.finditer(cmd))
    if not matches:
        return False, "钩子命令缺少有效的 exec <python> <approval_hook.py> 调用"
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


def inspect_hook_health(hooks_path: Path | None = None) -> tuple[bool, str]:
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

    has_run_rule = False
    has_write_file_rule = False
    has_edit_file_rule = False
    path_errors: list[str] = []

    for entry in pre_list:
        if not isinstance(entry, dict):
            continue
        matcher = str(entry.get("matcher") or "").strip()
        tokens = {part.strip() for part in matcher.split("|") if part.strip()}
        hooks = entry.get("hooks") if isinstance(entry.get("hooks"), list) else []
        cmd = str(hooks[0].get("command") or "") if (hooks and isinstance(hooks[0], dict)) else ""
        if "approval_hook.py" not in cmd:
            continue

        if tokens == {"run_command"} and '"decision":"ask"' in cmd:
            ok_paths, err = _validate_hook_command_paths(cmd)
            if not ok_paths:
                path_errors.append(f"run_command 规则异常: {err}")
            else:
                has_run_rule = True
        elif "run_command" not in tokens and ({"write_file", "edit_file"} & tokens):
            ok_paths, err = _validate_hook_command_paths(cmd)
            if not ok_paths:
                path_errors.append(f"文件保护规则异常: {err}")
            else:
                if "write_file" in tokens:
                    has_write_file_rule = True
                if "edit_file" in tokens:
                    has_edit_file_rule = True

    if path_errors:
        return False, "；".join(path_errors)
    if not has_run_rule:
        return False, "缺少有效的 run_command 审批钩子规则，请运行 approval_hook.py --install 修复"
    missing_file_tools: list[str] = []
    if not has_write_file_rule:
        missing_file_tools.append("write_file")
    if not has_edit_file_rule:
        missing_file_tools.append("edit_file")
    if missing_file_tools:
        return (
            False,
            f"文件保护钩子缺少 {'/'.join(missing_file_tools)} 匹配规则，请运行 approval_hook.py --install 升级",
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
    # Bypass HTTP_PROXY/HTTPS_PROXY when talking to 127.0.0.1
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=125.0) as resp:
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

    # Non-protected project file edits pass immediately without popup (both in Telegram and SSH).
    if tool_name in ("write_file", "edit_file") and not is_protected_file_target(
        tool_args, cwd
    ):
        emit({"decision": "allow"})
        return 0

    approval_url = os.environ.get("AGY_TG_APPROVAL_URL", "").strip()
    approval_token = os.environ.get("AGY_TG_APPROVAL_TOKEN", "").strip()
    raw_chat_id = os.environ.get("AGY_TG_CHAT_ID", "").strip()

    # Outside agy-telegram-bot (e.g. direct SSH terminal agy), ask user normally with Always Allow cache.
    if not approval_url or not approval_token or not raw_chat_id:
        emit({"decision": "ask"})
        return 0

    try:
        chat_id = int(raw_chat_id)
    except ValueError:
        emit({"decision": "ask"})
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
