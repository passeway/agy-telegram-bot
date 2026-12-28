#!/usr/bin/env python3
"""Lightweight operations CLI (`agy-tg`) for agy-telegram-bot."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from audit_log import (  # noqa: E402
    count_audit_entries,
    format_audit_entries_cli,
    read_recent_audit_entries,
    resolve_audit_log_path,
)
from diagnostics import (  # noqa: E402
    format_diagnostics_cli,
    run_startup_diagnostics,
    summarize_diagnostics,
)

DEFAULT_SERVICE = "agy-telegram-bot.service"


def _query_systemd_status(service: str) -> dict[str, Any]:
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return {"available": False, "state": "unavailable", "detail": "systemctl not found"}
    try:
        proc = subprocess.run(
            [
                systemctl,
                "show",
                service,
                "--no-pager",
                "--property=LoadState,ActiveState,SubState,MainPID,MemoryCurrent",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": False, "state": "unavailable", "detail": str(exc)}

    if proc.returncode != 0 and not proc.stdout.strip():
        err = " ".join((proc.stderr or "").split())[:100] or f"exit {proc.returncode}"
        return {"available": False, "state": "unavailable", "detail": err}

    props: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()

    mem_bytes: int | None = None
    raw_mem = props.get("MemoryCurrent", "")
    if raw_mem.isdigit():
        mem_bytes = int(raw_mem)

    return {
        "available": True,
        "service": service,
        "load_state": props.get("LoadState", "unknown"),
        "active_state": props.get("ActiveState", "unknown"),
        "sub_state": props.get("SubState", "unknown"),
        "main_pid": int(props["MainPID"]) if props.get("MainPID", "").isdigit() else 0,
        "memory_bytes": mem_bytes,
    }


def _read_sessions_summary(state_file: Path) -> list[dict[str, Any]]:
    if not state_file.is_file():
        return []
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    sessions: list[dict[str, Any]] = []
    for chat_id, cfg in raw.items():
        if not isinstance(cfg, dict):
            continue
        sessions.append(
            {
                "chat_id": str(chat_id),
                "conversation_id": cfg.get("conversation_id") or "",
                "workdir": cfg.get("workdir") or "",
                "model": cfg.get("model") or "(默认)",
                "effort": cfg.get("effort") or "",
                "agent": cfg.get("agent") or "",
                "mode": "unsafe" if cfg.get("skip_permissions") else (cfg.get("mode") or "accept-edits"),
                "sandbox": bool(cfg.get("sandbox", True)),
            }
        )
    return sessions


def _format_bytes_human(num_bytes: int | None) -> str:
    if num_bytes is None or num_bytes < 0:
        return "-"
    mib = num_bytes / (1024 * 1024)
    if mib >= 1024:
        return f"{mib / 1024:.2f} GiB"
    return f"{mib:.1f} MiB"


def _resolve_audit_path(app_dir: Path) -> Path | None:
    return resolve_audit_log_path(app_dir, env_file=app_dir / ".env")


def cmd_doctor(args: argparse.Namespace) -> int:
    app_dir = Path(args.app_dir).resolve()
    audit_path = _resolve_audit_path(app_dir)
    checks = run_startup_diagnostics(
        app_dir,
        audit_log_path=audit_path,
        check_cli=not args.no_cli,
        load_env_for_defaults=True,
    )
    ok, warn, fail = summarize_diagnostics(checks)
    if args.json:
        print(
            json.dumps(
                {
                    "summary": {"ok": ok, "warn": warn, "fail": fail},
                    "checks": [c.to_dict() for c in checks],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(format_diagnostics_cli(checks))
    return 1 if fail > 0 else 0


def cmd_status(args: argparse.Namespace) -> int:
    app_dir = Path(args.app_dir).resolve()
    state_file = app_dir / "state.json"
    audit_path = _resolve_audit_path(app_dir)
    svc = _query_systemd_status(args.service)
    sessions = _read_sessions_summary(state_file)
    if audit_path is None:
        audit_total, audit_latest = 0, None
    else:
        audit_total, audit_latest = count_audit_entries(audit_path)

    payload = {
        "app_dir": str(app_dir),
        "service": svc,
        "sessions": sessions,
        "audit": {
            "enabled": audit_path is not None,
            "path": str(audit_path) if audit_path is not None else None,
            "count": audit_total,
            "latest_ts": audit_latest,
        },
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    lines = ["agy-telegram-bot 运行状态", "-" * 48]
    if svc.get("available"):
        mem_str = _format_bytes_human(svc.get("memory_bytes"))
        pid = svc.get("main_pid") or "-"
        lines.append(
            f"服务状态 : {svc.get('active_state')} ({svc.get('sub_state')})  PID={pid}  内存={mem_str}"
        )
    else:
        lines.append(f"服务状态 : 不可查询 ({svc.get('detail')})")

    if audit_path is None:
        lines.append("审批审计 : 已关闭（AGY_AUDIT_LOG 已禁用）")
    else:
        default_audit = (app_dir / "approval_audit.jsonl").resolve()
        path_note = f" [{audit_path}]" if audit_path.resolve() != default_audit else ""
        lines.append(
            f"审批审计 : {audit_total} 条"
            + (f"（最近 {audit_latest}）" if audit_latest else "")
            + path_note
        )
    lines.append(f"活跃配置 : {len(sessions)} 个会话 ({state_file.name})")
    for s in sessions:
        conv = s["conversation_id"] or "(新会话)"
        eff = f"/{s['effort']}" if s["effort"] else ""
        ag = f" | agent={s['agent']}" if s.get("agent") else ""
        sb = "sandbox=on" if s["sandbox"] else "sandbox=off"
        lines.append(
            f"  - chat={s['chat_id']} | mode={s['mode']} | {sb} | model={s['model']}{eff}{ag}"
        )
        lines.append(f"    workdir={s['workdir']} | conv={conv}")
    print("\n".join(lines))
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    journalctl = shutil.which("journalctl")
    if not journalctl:
        print("未找到 journalctl 命令。", file=sys.stderr)
        return 1
    cmd = [journalctl, "-u", args.service, "-n", str(max(1, args.lines))]
    if args.follow:
        cmd.append("-f")
    else:
        cmd.append("--no-pager")
    try:
        proc = subprocess.run(cmd, check=False)
        return proc.returncode
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        print(f"执行 journalctl 失败: {exc}", file=sys.stderr)
        return 1


def cmd_audit(args: argparse.Namespace) -> int:
    app_dir = Path(args.app_dir).resolve()
    audit_path = _resolve_audit_path(app_dir)
    if audit_path is None:
        if args.json:
            print(
                json.dumps(
                    {"enabled": False, "path": None, "entries": []},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print("审批审计已关闭（AGY_AUDIT_LOG 已禁用）。")
        return 0
    entries = read_recent_audit_entries(
        audit_path,
        limit=max(1, args.lines),
        decision_filter=args.decision,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "enabled": True,
                    "path": str(audit_path),
                    "entries": entries,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    print(format_audit_entries_cli(entries))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-tg",
        description="agy-telegram-bot 轻量运维 CLI（自检 / 状态 / 日志 / 审批审计）",
    )
    parser.add_argument(
        "--app-dir",
        default=str(APP_DIR),
        help="项目根目录路径（默认: 脚本所在目录）",
    )
    parser.add_argument(
        "--service",
        default=DEFAULT_SERVICE,
        help=f"systemd 服务名（默认: {DEFAULT_SERVICE}）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="检查配置、权限、钩子、工作区与 agy CLI 状态")
    p_doc.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_doc.add_argument(
        "--no-cli",
        action="store_true",
        help="跳过 agy --version 子进程检测",
    )
    p_doc.set_defaults(func=cmd_doctor)

    p_st = sub.add_parser("status", help="查看 systemd 服务状态、当前会话与审计统计")
    p_st.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_st.set_defaults(func=cmd_status)

    p_logs = sub.add_parser("logs", help="查看最近服务日志（journalctl 封装）")
    p_logs.add_argument("-n", "--lines", type=int, default=50, help="显示最近行数（默认 50）")
    p_logs.add_argument("-f", "--follow", action="store_true", help="持续跟踪新日志")
    p_logs.set_defaults(func=cmd_logs)

    p_aud = sub.add_parser("audit", help="查看命令与受控文件审批审计日志")
    p_aud.add_argument("-n", "--lines", type=int, default=20, help="显示最近条数（默认 20）")
    p_aud.add_argument(
        "--decision",
        choices=("allow", "deny"),
        default=None,
        help="按决策结果过滤",
    )
    p_aud.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_aud.set_defaults(func=cmd_audit)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
