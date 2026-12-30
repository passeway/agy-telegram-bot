"""Shared startup and CLI diagnostics for agy-telegram-bot (stdlib-only)."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from approval_hook import inspect_hook_health, resolve_approval_timeout
from audit_log import resolve_audit_log_path
from session_runtime import (
    _VALID_EFFORTS,
    _VALID_MODES,
    is_valid_agent_spec,
    is_valid_model_spec,
    parse_dotenv_file,
    resolve_agy_bin,
)

CheckStatus = Literal["ok", "warn", "fail"]
_AUDIT_PATH_UNSET = object()


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: CheckStatus
    detail: str
    hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_env_keys(env_path: Path) -> dict[str, str]:
    """Parse key=value pairs from .env via shared single-source parser."""
    return parse_dotenv_file(env_path)


def _check_file_mode_private(path: Path, max_group_other_mask: int = 0o077) -> tuple[bool, str]:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        return False, f"无法读取权限: {exc}"
    if mode & max_group_other_mask:
        return False, f"当前权限 {oct(mode)[2:]}"
    return True, oct(mode)[2:]


def check_env_file(env_file: Path) -> CheckResult:
    if not env_file.is_file():
        return CheckResult(
            name="env",
            status="fail",
            detail=f"未找到配置文件 {env_file}",
            hint=f"请先创建并填写: cp {env_file.parent / '.env.example'} {env_file}",
        )
    try:
        kv = _parse_env_keys(env_file)
    except OSError as exc:
        return CheckResult(
            name="env",
            status="fail",
            detail=f"无法读取 {env_file}: {exc}",
        )

    missing = [k for k in ("TELEGRAM_BOT_TOKEN", "ALLOWED_USER_IDS") if not kv.get(k)]
    if missing:
        return CheckResult(
            name="env",
            status="fail",
            detail=f"缺少必填配置: {', '.join(missing)}",
            hint=f"请编辑 {env_file} 补全上述字段",
        )

    allowed_raw = kv.get("ALLOWED_USER_IDS", "")
    ids = [p.strip() for p in allowed_raw.split(",") if p.strip()]
    if not ids or not all(p.lstrip("-").isdigit() for p in ids):
        return CheckResult(
            name="env",
            status="fail",
            detail="ALLOWED_USER_IDS 格式无效（需为逗号分隔的数字 ID）",
            hint=f"请检查 {env_file} 中的 ALLOWED_USER_IDS",
        )

    multi_user_hint = (
        "注意：多个白名单用户共享同一 Linux 账号权限，单人自用建议仅保留 1 个 User ID"
        if len(ids) > 1
        else ""
    )
    config_warnings: list[str] = []
    raw_mode = kv.get("AGY_MODE", "").strip().lower()
    if raw_mode and raw_mode not in _VALID_MODES:
        config_warnings.append(f"AGY_MODE={raw_mode} 无效")
    raw_effort = kv.get("AGY_EFFORT", "").strip().lower()
    if raw_effort and raw_effort not in _VALID_EFFORTS:
        config_warnings.append(f"AGY_EFFORT={raw_effort} 无效")
    raw_model = kv.get("AGY_MODEL", "").strip()
    if raw_model and not is_valid_model_spec(raw_model):
        config_warnings.append("AGY_MODEL 格式无效")
    raw_agent = kv.get("AGY_AGENT", "").strip()
    if raw_agent and not is_valid_agent_spec(raw_agent):
        config_warnings.append("AGY_AGENT 格式无效")
    raw_timeout = kv.get("APPROVAL_TIMEOUT_SECONDS", "").strip()
    if raw_timeout:
        try:
            float(raw_timeout)
        except ValueError:
            config_warnings.append(f"APPROVAL_TIMEOUT_SECONDS={raw_timeout} 非数字")

    private_ok, mode_info = _check_file_mode_private(env_file)
    if not private_ok or config_warnings:
        detail_parts = [f"配置已就绪（白名单 {len(ids)} 人）"]
        hint_parts: list[str] = []
        if not private_ok:
            detail_parts.append(f"权限过宽（{mode_info}）")
            hint_parts.append(f"建议收紧权限: chmod 600 {env_file}")
        if config_warnings:
            detail_parts.append("配置项异常: " + "、".join(config_warnings))
            hint_parts.append(f"请检查 {env_file} 中的上述可选配置")
        if multi_user_hint:
            hint_parts.append(multi_user_hint)
        return CheckResult(
            name="env",
            status="warn",
            detail="，但".join([detail_parts[0], "；".join(detail_parts[1:])]),
            hint="；".join(hint_parts),
        )
    return CheckResult(
        name="env",
        status="ok",
        detail=f"配置完整（白名单 {len(ids)} 人，权限 {mode_info}）",
        hint=multi_user_hint,
    )


def check_state_file(state_file: Path) -> CheckResult:
    if not state_file.exists():
        return CheckResult(
            name="state",
            status="ok",
            detail="状态文件尚未创建（首次启动时自动初始化）",
        )
    if not state_file.is_file():
        return CheckResult(
            name="state",
            status="fail",
            detail=f"{state_file} 不是普通文件",
        )
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return CheckResult(
                name="state",
                status="fail",
                detail=f"{state_file.name} 根节点不是 JSON 对象",
            )
    except Exception as exc:
        return CheckResult(
            name="state",
            status="fail",
            detail=f"{state_file.name} JSON 解析失败: {exc}",
        )

    private_ok, mode_info = _check_file_mode_private(state_file)
    if not private_ok:
        return CheckResult(
            name="state",
            status="warn",
            detail=f"已记录 {len(data)} 个会话，但权限过宽（{mode_info}）",
            hint=f"建议收紧权限: chmod 600 {state_file}",
        )
    return CheckResult(
        name="state",
        status="ok",
        detail=f"可读正常（{len(data)} 个会话，权限 {mode_info}）",
    )


def check_hooks(
    hooks_path: Path | None = None,
    app_dir: Path | None = None,
    *,
    env_file: Path | None = None,
) -> CheckResult:
    req_timeout = resolve_approval_timeout(app_dir=app_dir, env_file=env_file)
    ok, detail = inspect_hook_health(hooks_path, required_timeout=req_timeout)
    if ok:
        return CheckResult(name="hooks", status="ok", detail=detail)
    install_cmd = (
        f"{app_dir / '.venv/bin/python'} {app_dir / 'approval_hook.py'} --install"
        if app_dir is not None
        else "python3 approval_hook.py --install"
    )
    return CheckResult(
        name="hooks",
        status="warn",
        detail=detail,
        hint=f"运行安装/修复命令: {install_cmd}",
    )


def check_agy_cli(agy_bin: str | None = None) -> CheckResult:
    resolved = agy_bin or resolve_agy_bin()
    bin_path = Path(resolved)
    if bin_path.is_absolute():
        exists = bin_path.is_file() and os.access(bin_path, os.X_OK)
        actual = str(bin_path) if exists else None
    else:
        actual = shutil.which(resolved)

    if not actual:
        return CheckResult(
            name="agy_cli",
            status="fail",
            detail=f"未找到可执行 agy CLI: {resolved}",
            hint="确认 agy 已安装并在 PATH 中，或在 .env 中设置 AGY_BIN",
        )

    try:
        proc = subprocess.run(
            [actual, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        raw_out = (proc.stdout or proc.stderr or "").strip()
        first_line = raw_out.splitlines()[0].strip() if raw_out else ""
        if proc.returncode == 0:
            ver_text = first_line or "可用"
            return CheckResult(
                name="agy_cli",
                status="ok",
                detail=f"{ver_text} ({actual})",
            )
        return CheckResult(
            name="agy_cli",
            status="warn",
            detail=f"agy --version 返回退出码 {proc.returncode}: {first_line or '无输出'}",
        )
    except subprocess.TimeoutExpired:
        return CheckResult(
            name="agy_cli",
            status="warn",
            detail=f"agy --version 检查超时 ({actual})",
        )
    except OSError as exc:
        return CheckResult(
            name="agy_cli",
            status="fail",
            detail=f"无法执行 {actual}: {exc}",
        )


def check_workdir(workdir: str | None = None) -> CheckResult:
    target = Path(workdir or os.environ.get("AGY_WORKDIR", "") or str(Path.home()))
    if not target.exists():
        return CheckResult(
            name="workdir",
            status="warn",
            detail=f"默认工作目录不存在: {target}",
            hint=f"mkdir -p {target} 或调整 .env 中 AGY_WORKDIR",
        )
    if not target.is_dir():
        return CheckResult(
            name="workdir",
            status="fail",
            detail=f"默认工作目录不是目录: {target}",
        )
    if not os.access(target, os.R_OK | os.X_OK):
        return CheckResult(
            name="workdir",
            status="fail",
            detail=f"无权访问工作目录: {target}",
        )
    return CheckResult(name="workdir", status="ok", detail=str(target))


def check_runtime_paths(
    app_dir: Path,
    audit_log_path: Path | None = None,
    *,
    audit_disabled: bool = False,
) -> CheckResult:
    issues: list[str] = []
    fix_cmds: list[str] = []
    uploads_dir = app_dir / "uploads"
    if uploads_dir.exists():
        ok_u, mode_u = _check_file_mode_private(uploads_dir)
        if not ok_u:
            issues.append(f"uploads/ {mode_u}")
            fix_cmds.append(f"chmod 700 {uploads_dir}")

    if audit_disabled:
        if issues:
            return CheckResult(
                name="permissions",
                status="warn",
                detail=f"审批审计已关闭；且敏感路径权限偏宽: {', '.join(issues)}",
                hint="; ".join(fix_cmds),
            )
        return CheckResult(
            name="permissions",
            status="warn",
            detail="uploads/ 权限正常（审批审计已通过 AGY_AUDIT_LOG 显式关闭）",
        )

    audit_path = audit_log_path or (app_dir / "approval_audit.jsonl")
    for candidate in (audit_path, audit_path.with_name(audit_path.name + ".1")):
        if candidate.is_file():
            ok_a, mode_a = _check_file_mode_private(candidate)
            if not ok_a:
                issues.append(f"{candidate.name} {mode_a}")
                fix_cmds.append(f"chmod 600 {candidate}")

    if issues:
        return CheckResult(
            name="permissions",
            status="warn",
            detail=f"敏感运行路径权限偏宽: {', '.join(issues)}",
            hint=f"建议收紧: {'; '.join(fix_cmds)}",
        )
    return CheckResult(
        name="permissions",
        status="ok",
        detail=f"uploads/ 与审计日志权限正常 ({audit_path})",
    )


def run_startup_diagnostics(
    app_dir: Path,
    *,
    agy_bin: str | None = None,
    hooks_path: Path | None = None,
    state_file: Path | None = None,
    env_file: Path | None = None,
    workdir: str | None = None,
    audit_log_path: Path | None | object = _AUDIT_PATH_UNSET,
    check_cli: bool = True,
    load_env_for_defaults: bool = False,
) -> list[CheckResult]:
    """Run all local health checks without reading any ~/.gemini credentials/tokens."""
    resolved_env = env_file or (app_dir / ".env")
    env_kv: dict[str, str] = {}
    if load_env_for_defaults and resolved_env.is_file():
        try:
            env_kv = _parse_env_keys(resolved_env)
        except OSError:
            env_kv = {}

    if agy_bin is None and load_env_for_defaults and not os.environ.get("AGY_BIN"):
        agy_bin = env_kv.get("AGY_BIN") or None
    if workdir is None and load_env_for_defaults and not os.environ.get("AGY_WORKDIR"):
        workdir = env_kv.get("AGY_WORKDIR") or None

    if audit_log_path is _AUDIT_PATH_UNSET:
        resolved_audit = resolve_audit_log_path(app_dir, env_file=resolved_env)
    else:
        resolved_audit = audit_log_path  # type: ignore[assignment]
    audit_disabled = resolved_audit is None

    resolved_state = state_file or (app_dir / "state.json")
    checks = [
        check_env_file(resolved_env),
        check_state_file(resolved_state),
        check_hooks(hooks_path=hooks_path, app_dir=app_dir, env_file=resolved_env),
    ]
    if check_cli:
        checks.append(check_agy_cli(agy_bin=agy_bin))
    checks.append(check_workdir(workdir=workdir))
    checks.append(
        check_runtime_paths(
            app_dir,
            audit_log_path=resolved_audit,
            audit_disabled=audit_disabled,
        )
    )
    return checks


def summarize_diagnostics(checks: list[CheckResult]) -> tuple[int, int, int]:
    ok = sum(1 for c in checks if c.status == "ok")
    warn = sum(1 for c in checks if c.status == "warn")
    fail = sum(1 for c in checks if c.status == "fail")
    return ok, warn, fail


def format_diagnostics_cli(checks: list[CheckResult]) -> str:
    badge = {"ok": "[ OK ]", "warn": "[WARN]", "fail": "[FAIL]"}
    lines = ["agy-telegram-bot 健康自检", "-" * 48]
    for item in checks:
        lines.append(f"{badge[item.status]} {item.name:<12} {item.detail}")
        if item.hint:
            lines.append(f"       -> {item.hint}")
    ok, warn, fail = summarize_diagnostics(checks)
    lines.append("-" * 48)
    lines.append(f"汇总: {ok} 通过, {warn} 警告, {fail} 失败")
    return "\n".join(lines)


def format_non_hook_warnings_for_status(checks: list[CheckResult]) -> str:
    """Return compact warning summary for `/status` excluding hooks (shown separately)."""
    problems = [
        f"{c.name}: {c.detail}"
        for c in checks
        if c.status in ("warn", "fail") and c.name != "hooks"
    ]
    if not problems:
        return ""
    joined = "；".join(problems[:2])
    if len(problems) > 2:
        joined += f"（另 {len(problems) - 2} 项）"
    return joined
