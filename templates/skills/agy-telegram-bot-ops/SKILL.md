---
name: agy-telegram-bot-ops
description: >-
  Use this skill when developing, reviewing, testing, or deploying changes to
  agy-telegram-bot (the Telegram controller for official agy CLI).
---

# `agy-telegram-bot` Development & Operations Runbook

## Architecture Map

- `bot.py`: Core config assembly, hot `/restart`, and handler registration.
- `handlers/commands.py`, `handlers/config_commands.py` & `handlers/messaging.py`: Telegram slash command/panel callbacks (session/status vs model/effort/agent/settings), safe HTML/Markdown transport, reply quotes, busy prompt queue, and media group aggregation.
- `services/session_service.py`: Persistent `agy` session lifecycle, prewarming, idle hibernation, and `agy` subcommand telemetry queries.
- `services/turn_runner.py`: Core persistent-session turn loop, streaming progress updates, compact/EOF/overflow result formatting (`TurnRunnerMixin`).
- `services/scheduler.py`: Built-in 5-field cron scheduler & `0600` atomic `schedules.json` persistence (`ScheduleStore`, `SchedulerMixin`) for proactive Telegram pushes (`/cron`).
- `services/redelivery.py`: Chunk-safe, `RetryAfter`-aware undelivered final reply recovery queue (`RedeliveryMixin`, `PartialReplyDeliveryError`).
- `services/security_policy.py`: Declarative security policy resolution and monotonic hot-restart freeze enforcement.
- `ui/cards.py`: Telegram HTML dashboard, model/effort/agent pickers, settings, resume, and restart card builders.
- `approval_bridge.py` & `audit_log.py`: Loopback `127.0.0.1:0` HTTP approval bridge, session allowlist, Telegram button approval callbacks, and `0600` rotating JSONL audit trail (`approval_audit.jsonl`).
- `diagnostics.py` & `agy_tg.py`: Shared startup/CLI health checks and lightweight `agy-tg` CLI (`doctor`, `status`, `logs`, `audit`).
- `session_runtime.py`: `BotStateStore` (`.lock` atomic persistence), `PersistentSession`, `PendingApproval`, `_readline_safe`, and input/command validators.
- `telemetry/`: `command_guard.py` (strict read-only allowlist & trusted `PATH` verification), `cli_parsers.py` (`agy` CLI output parsers & formatters), `session_reader.py` (`transcript.jsonl` telemetry, session history & read-only `/memory` snapshot); `agy_telemetry.py` serves as backward-compatible re-export facade.
- `stream_parser.py`: NDJSON `stream-json` event stream parser.
- `tg_markdown.py`: Markdown-to-Telegram-HTML converter and fence-safe chunk splitter (keeps short code blocks intact).
- `approval_hook.py`: Stdlib-only `PreToolUse` hook (`*` wildcard coverage; in `auto`+`--sandbox` delegates safe sandboxed `run_command` to official `agy` while gating `BypassSandbox`, critical shell targets, high-risk/MCP tools, and tiered `critical` vs `bot_code` files; `--install` lossless merger) invoked by `~/.gemini/config/hooks.json`.
- `install.sh` & `install-service.sh`: One-click installer/updater and systemd/hook/CLI deployment script.
- `tests/` & `conftest.py`: Modular unit test suite with runtime file isolation.
- `requirements.txt` & `requirements-dev.txt`: Pinned runtime dependency (`python-telegram-bot[socks]`) and dev test runner (`pytest`).

## Verification Checklist (Before Finishing Any Code Change)

1. Run the full unit test suite inside the sandbox:
   ```bash
   .venv/bin/pytest tests -q
   ```
2. If `install.sh` or `install-service.sh` was modified:
   - Verify no backticks or unescaped command substitutions appear inside unquoted `<<EOF` heredocs (even in comments).
   - Run `bash -n install.sh install-service.sh`.
3. Never run `systemctl restart agy-telegram-bot` from inside an active `agy` turn; instead instruct the user to send `/restart` in Telegram (which runs `_preflight_syntax_check()` before `os.execv`).

## Operational Constraints

- Do not add `NoNewPrivileges`-implying directives to `agy-telegram-bot.service` (breaks `agy --sandbox`).
- Tune `MemoryHigh` / `MemoryMax` in `install-service.sh` according to host RAM (`1024M` / `1400M` default for 2 GB VPS).
- Keep `/status` 3×2 grid buttons uniformly 4 Chinese characters (`刷新状态`, `上下文档`, `账号额度`, `切换模型`, `历史会话`, `权限开关`).
- Keep `_run_agy_subcommand` on native `asyncio.create_subprocess_exec` + `os.killpg` + `asyncio.Semaphore(3)` (never replace with `ThreadPoolExecutor + subprocess.run`, which leaks orphan language-server children on timeout).
- Keep `approval_hook.py` pure Python stdlib (`urllib.request` with `ProxyHandler({})`) with zero third-party deps (no `aiohttp`).
- Keep `BotStateStore.save()` locking a dedicated `state.json.lock` (`open(..., "a+")`) across `.tmp` write, `fsync`, and atomic `replace`.
