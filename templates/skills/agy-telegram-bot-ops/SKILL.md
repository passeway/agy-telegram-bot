---
name: agy-telegram-bot-ops
description: >-
  Use this skill when developing, reviewing, testing, or deploying changes to
  agy-telegram-bot (the Telegram controller for official agy CLI).
---

# `agy-telegram-bot` Development & Operations Runbook

## Architecture Map

- `bot.py`: Telegram command/callback handlers, prewarming, and hot `/restart`.
- `approval_bridge.py`: Loopback `127.0.0.1:0` HTTP approval bridge, session allowlist, and Telegram button approval callbacks.
- `session_runtime.py`: `BotStateStore` (`.lock` atomic persistence), `PersistentSession`, `PendingApproval`, `_readline_safe`, and input/command validators.
- `agy_telemetry.py`: `agy` CLI output parsers (`models`, `usage`, `/credits`), `transcript.jsonl` context/checkpoint telemetry, local read-only `/memory` snapshot, and HTML card builders.
- `stream_parser.py`: NDJSON `stream-json` event stream parser.
- `tg_markdown.py`: Markdown-to-Telegram-HTML converter and fence-safe chunk splitter.
- `approval_hook.py`: Stdlib-only `PreToolUse` hook (`run_command` + protected `write_file|edit_file` gating, `--install` lossless merger) invoked by `~/.gemini/config/hooks.json`.
- `requirements.txt` & `requirements-dev.txt`: Pinned runtime dependency (`python-telegram-bot[socks]`) and dev test runner (`pytest`).

## Verification Checklist (Before Finishing Any Code Change)

1. Run the full unit test suite inside the sandbox:
   ```bash
   .venv/bin/pytest test_core_parsers.py test_parser.py -q
   ```
2. If `install-service.sh` was modified:
   - Verify no backticks or unescaped command substitutions appear inside unquoted `<<EOF` heredocs (even in comments).
   - Run `bash -n install-service.sh`.
3. Never run `systemctl restart agy-telegram-bot` from inside an active `agy` turn; instead instruct the user to send `/restart` in Telegram (which runs `_preflight_syntax_check()` before `os.execv`).

## Operational Constraints

- Do not add `NoNewPrivileges`-implying directives to `agy-telegram-bot.service` (breaks `agy --sandbox`).
- Tune `MemoryHigh` / `MemoryMax` in `install-service.sh` according to host RAM (`1024M` / `1400M` default for 2 GB VPS).
- Keep `/status` 3×2 grid buttons uniformly 4 Chinese characters (`刷新状态`, `上下文档`, `账号额度`, `切换模型`, `历史会话`, `权限开关`).
- Keep `_run_agy_subcommand` on native `asyncio.create_subprocess_exec` + `os.killpg` + `asyncio.Semaphore(3)` (never replace with `ThreadPoolExecutor + subprocess.run`, which leaks orphan language-server children on timeout).
- Keep `approval_hook.py` pure Python stdlib (`urllib.request` with `ProxyHandler({})`) with zero third-party deps (no `aiohttp`).
- Keep `BotStateStore.save()` locking a dedicated `state.json.lock` (`open(..., "a+")`) across `.tmp` write, `fsync`, and atomic `replace`.
