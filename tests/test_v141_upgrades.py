"""Unit tests for v1.4.1 upgrades: hooks/timeout sync, approval reasons, xhigh/none effort, /agent, chunked redelivery, and declarative freeze."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram.error import RetryAfter, TelegramError

import agy_tg
import bot as bot_mod
from agy_telemetry import (
    EFFORT_FLAG_OPTIONS,
    EFFORT_TIER_META,
    ChatConfig,
    explain_command_approval_reason,
    parse_agy_agents_output,
)
from approval_bridge import ApprovalBridge, BOT_CODE_SESSION_ALLOW_KEY
from approval_hook import (
    build_hook_entry,
    classify_protected_file_target,
    command_touches_critical_target,
    inspect_hook_health,
    merge_hooks_json,
    resolve_approval_timeout,
)
from bot import AgyTelegramBot
from diagnostics import check_env_file, check_hooks
from services import (
    PartialReplyDeliveryError,
    export_hot_restart_env,
    pop_hot_restart_prev_state,
    resolve_security_policy,
)
from session_runtime import BotStateStore, is_valid_agent_spec

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestV141Upgrades(unittest.TestCase):
    def setUp(self) -> None:
        self._iso_tmp = tempfile.TemporaryDirectory()
        iso_dir = Path(self._iso_tmp.name)
        self._orig_state_file = bot_mod.STATE_FILE
        self._orig_audit_file = bot_mod.AUDIT_LOG_FILE
        self._orig_restart_marker = bot_mod.RESTART_MARKER
        bot_mod.STATE_FILE = iso_dir / "state.json"
        bot_mod.AUDIT_LOG_FILE = iso_dir / "approval_audit.jsonl"
        bot_mod.RESTART_MARKER = iso_dir / ".restart_notify.json"
        self._tracked_keys = (
            "TELEGRAM_BOT_TOKEN",
            "ALLOWED_USER_IDS",
            "APPROVAL_TIMEOUT_SECONDS",
            "AGY_TG_APPROVAL_TIMEOUT",
            "AGY_AGENT",
            "AGY_TG_HOT_RESTART",
            "AGY_TG_PREV_PATH",
            "AGY_TG_PREV_ALLOWED_USERS",
            "AGY_TG_PREV_AGY_BIN",
            "AGY_TG_PREV_ALLOWED_WORKDIRS",
            "AGY_TG_PREV_ALLOW_UNSAFE",
            "AGY_TG_PREV_ALLOW_SANDBOX_OFF",
            "AGY_TG_PREV_REQUIRE_HOOK",
            "AGY_TG_PREV_REQUIRE_FILE_APPROVAL",
            "AGY_TG_PREV_DENY_UNKNOWN_TOOLS",
            "AGY_TG_PREV_STRICT_ENV",
            "ALLOW_UNSAFE_MODE",
            "ALLOW_SANDBOX_OFF",
            "REQUIRE_APPROVAL_HOOK",
            "AGY_REQUIRE_FILE_APPROVAL",
            "AGY_DENY_UNKNOWN_TOOLS",
            "AGY_STRICT_ENV",
            "ALLOWED_WORKDIRS",
        )
        self._old_env = {k: os.environ.get(k) for k in self._tracked_keys}
        for k in self._tracked_keys:
            os.environ.pop(k, None)
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
        os.environ["ALLOWED_USER_IDS"] = "42"

    def tearDown(self) -> None:
        bot_mod.STATE_FILE = self._orig_state_file
        bot_mod.AUDIT_LOG_FILE = self._orig_audit_file
        bot_mod.RESTART_MARKER = self._orig_restart_marker
        self._iso_tmp.cleanup()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_repo_hooks_template_matches_wildcard_v14_contract(self) -> None:
        template_path = REPO_ROOT / "hooks.json"
        data = json.loads(template_path.read_text(encoding="utf-8"))
        tg = data["telegram-approval"]
        self.assertTrue(tg["enabled"])
        rules = tg["PreToolUse"]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["matcher"], "*")
        hook_cfg = rules[0]["hooks"][0]
        self.assertIn('"decision":"deny"', hook_cfg["command"])
        self.assertIn("approval_hook.py", hook_cfg["command"])
        self.assertGreaterEqual(hook_cfg["timeout"], 130)

    def test_approval_timeout_single_source_and_hook_timeout_mismatch_detection(self) -> None:
        # 1. Blank .env.example key resolves to default 120
        self.assertEqual(
            resolve_approval_timeout(env_file=REPO_ROOT / ".env.example"), 120
        )
        # 2. Clamping and invalid fallback
        self.assertEqual(resolve_approval_timeout("5"), 30)
        self.assertEqual(resolve_approval_timeout("9999"), 600)
        self.assertEqual(resolve_approval_timeout("not-a-num"), 120)
        self.assertEqual(resolve_approval_timeout("300"), 300)

        # 3. Hook install syncs timeout from .env and check_hooks flags mismatch if hooks.json lags behind
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            env_file = app_dir / ".env"
            env_file.write_text("APPROVAL_TIMEOUT_SECONDS=300\n", encoding="utf-8")
            fake_py = app_dir / "python3"
            fake_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_py, 0o755)
            fake_hook = app_dir / "approval_hook.py"
            fake_hook.write_text("# hook\n", encoding="utf-8")
            hooks_file = app_dir / "hooks.json"

            # Stale 130s hook fails health check against 300s .env timeout
            stale_entry = build_hook_entry(fake_py, fake_hook, hook_timeout=130)
            hooks_file.write_text(
                json.dumps({"telegram-approval": stale_entry}), encoding="utf-8"
            )
            ok_stale, detail_stale = inspect_hook_health(hooks_file, required_timeout=300)
            self.assertFalse(ok_stale)
            self.assertIn("小于审批超时", detail_stale)
            res_diag = check_hooks(hooks_file, app_dir=app_dir, env_file=env_file)
            self.assertEqual(res_diag.status, "warn")
            self.assertIn("300s", res_diag.detail)

            # Re-running merge_hooks_json syncs timeout to 315s -> healthy
            merge_hooks_json(hooks_file, fake_py, fake_hook)
            merged = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertEqual(
                merged["telegram-approval"]["PreToolUse"][0]["hooks"][0]["timeout"],
                315,
            )
            res_ok = check_hooks(hooks_file, app_dir=app_dir, env_file=env_file)
            self.assertEqual(res_ok.status, "ok")

        # 4. ApprovalBridge injects and clears AGY_TG_APPROVAL_TIMEOUT
        os.environ["APPROVAL_TIMEOUT_SECONDS"] = "240"
        with patch.object(bot_mod, "load_dotenv"):
            bot = AgyTelegramBot()
        self.assertEqual(bot.approval_timeout, 240.0)
        self.assertEqual(bot.approval_bridge.approval_timeout, 240.0)
        bot.approval_bridge.url = "http://127.0.0.1:9999/approve"
        env_map: dict[str, str] = {}
        bot.approval_bridge.inject_env(env_map, chat_id=42, enabled=True)
        self.assertEqual(env_map["AGY_TG_APPROVAL_TIMEOUT"], "240")
        bot.approval_bridge.inject_env(env_map, chat_id=42, enabled=False)
        self.assertNotIn("AGY_TG_APPROVAL_TIMEOUT", env_map)

    def test_approval_cards_show_explicit_flag_reasons(self) -> None:
        self.assertIn("BypassSandbox", explain_command_approval_reason("ls", bypass_sandbox=True))
        self.assertIn("纯只读", explain_command_approval_reason("free -h", allow_key="free -h"))
        self.assertIn("Shell 管道", explain_command_approval_reason("echo hi | grep hi"))
        self.assertIn("非纯只读", explain_command_approval_reason("rm -rf /tmp/x"))

        async def _run() -> None:
            cards: list[str] = []

            async def _cap(chat_id: int, text: str, **_kw: object) -> object:
                cards.append(text)
                return SimpleNamespace(message_id=10 + len(cards), edit_text=AsyncMock())

            bridge = ApprovalBridge(allowed_users={42}, approval_timeout=0.02)
            bridge.bind_bot(SimpleNamespace(send_message=_cap))

            await bridge.request_telegram_approval(
                42, "run_command", {"CommandLine": "cat /etc/hosts | wc -l"}, "/root"
            )
            await bridge.request_telegram_approval(
                42, "write_file", {"Path": "/root/agy-telegram-bot/.env"}, "/root"
            )
            await bridge.request_telegram_approval(
                42, "write_file", {"Path": "/tmp/ordinary_note.txt"}, "/tmp"
            )
            await bridge.request_telegram_approval(
                42, "schedule", {"DurationSeconds": 60, "Prompt": "ping"}, "/root"
            )
            await bridge.request_telegram_approval(
                42, "mcp_custom_action", {"x": 1}, "/root"
            )

            self.assertIn("原因", cards[0])
            self.assertIn("Shell 管道", cards[0])
            self.assertIn("受控敏感/安全核心路径", cards[1])
            self.assertIn("AGY_REQUIRE_FILE_APPROVAL", cards[2])
            self.assertIn("内置高风险", cards[3])
            self.assertIn("外部 MCP 或未知工具", cards[4])

        asyncio.run(_run())

    def test_xhigh_and_none_effort_picker_and_commands(self) -> None:
        tiers = [t[0] for t in EFFORT_FLAG_OPTIONS]
        self.assertIn("xhigh", tiers)
        self.assertIn("none", tiers)
        for t in tiers:
            if t:
                self.assertIn(t, EFFORT_TIER_META)

        bot = AgyTelegramBot()
        bot._restart_session_bg = AsyncMock()  # type: ignore[method-assign]
        bot.fetch_available_models = AsyncMock(return_value=([("gemini-4-neon", "Gemini Neon")], None))  # type: ignore[method-assign]
        owner = SimpleNamespace(id=42, username="owner")
        priv_chat = SimpleNamespace(id=42, type="private")

        # Effort picker renders xhigh & none buttons
        _, markup = bot._build_default_effort_picker(bot.store.get(42))
        flat_cb = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertIn("model:geff:xhigh", flat_cb)
        self.assertIn("model:geff:none", flat_cb)

        async def _run() -> None:
            for arg, expected in (("xhigh", "xhigh"), ("none", "none"), ("default", "")):
                msg = SimpleNamespace(reply_text=AsyncMock())
                upd = SimpleNamespace(
                    effective_user=owner,
                    effective_chat=priv_chat,
                    effective_message=msg,
                )
                await bot.cmd_effort(upd, SimpleNamespace(args=[arg]))
                self.assertEqual(bot.store.get(42).effort, expected)

        asyncio.run(_run())

        # StateStore reloads both none and xhigh cleanly
        with tempfile.TemporaryDirectory() as tmp:
            sf = Path(tmp) / "state.json"
            sf.write_text(json.dumps({"42": {"effort": "none", "agent": "reviewer"}}), encoding="utf-8")
            store = BotStateStore(sf, ChatConfig(workdir=tmp))
            self.assertEqual(store.get(42).effort, "none")
            self.assertEqual(store.get(42).agent, "reviewer")

    def test_agent_parser_validation_command_and_cmd_building(self) -> None:
        # Parser supports JSON & text tables
        parsed_json = parse_agy_agents_output(
            json.dumps([{"name": "reviewer", "description": "Code review agent"}, "research"])
        )
        self.assertEqual(
            parsed_json,
            [("reviewer", "Code review agent"), ("research", "")],
        )
        parsed_txt = parse_agy_agents_output(
            "NAME       DESCRIPTION\n----       -----------\n* ops-bot  Linux server ops\n"
        )
        self.assertEqual(parsed_txt, [("ops-bot", "Linux server ops")])

        # Validation rejects flag injection & traversal
        self.assertTrue(is_valid_agent_spec("reviewer"))
        self.assertTrue(is_valid_agent_spec("team/code-review:v1"))
        self.assertFalse(is_valid_agent_spec("--dangerously-skip-permissions"))
        self.assertFalse(is_valid_agent_spec("-a"))
        self.assertFalse(is_valid_agent_spec("../evil"))
        self.assertFalse(is_valid_agent_spec("bad name"))

        bot = AgyTelegramBot()
        bot._restart_session_bg = AsyncMock()  # type: ignore[method-assign]
        bot.fetch_available_agents = AsyncMock(  # type: ignore[method-assign]
            return_value=([("reviewer", "Code review")], None)
        )
        owner = SimpleNamespace(id=42, username="owner")
        priv_chat = SimpleNamespace(id=42, type="private")

        async def _run() -> None:
            # Invalid agent rejected
            msg_bad = SimpleNamespace(reply_text=AsyncMock())
            upd_bad = SimpleNamespace(
                effective_user=owner, effective_chat=priv_chat, effective_message=msg_bad
            )
            await bot.cmd_agent(upd_bad, SimpleNamespace(args=["--help"]))
            self.assertIn("无效的 Agent", msg_bad.reply_text.call_args.args[0])
            self.assertEqual(bot.store.get(42).agent, "")
            bot._restart_session_bg.assert_not_awaited()

            # Valid agent set -> included in build_agy_cmd and /status card
            msg_ok = SimpleNamespace(reply_text=AsyncMock())
            upd_ok = SimpleNamespace(
                effective_user=owner, effective_chat=priv_chat, effective_message=msg_ok
            )
            await bot.cmd_agent(upd_ok, SimpleNamespace(args=["reviewer"]))
            self.assertEqual(bot.store.get(42).agent, "reviewer")
            cmd = bot.build_agy_cmd(bot.store.get(42))
            self.assertIn("--agent", cmd)
            self.assertEqual(cmd[cmd.index("--agent") + 1], "reviewer")

            status_html, _ = bot._build_status_card(42, ctx_stats=None, hook_health=(True, "ok"))
            self.assertIn("角色", status_html)
            self.assertIn("reviewer", status_html)

            # Reset via callback agent:default
            q_def = SimpleNamespace(
                data="agent:default",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            await bot.on_agent_callback(
                SimpleNamespace(callback_query=q_def, effective_user=owner, effective_chat=priv_chat),
                SimpleNamespace(),
            )
            self.assertEqual(bot.store.get(42).agent, "")

        asyncio.run(_run())

        # agy-tg status reflects agent field when configured
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            (app_dir / "state.json").write_text(
                json.dumps({"42": {"workdir": tmp, "agent": "ops-bot"}}),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = agy_tg.main(["--app-dir", tmp, "status"])
            self.assertEqual(rc, 0)
            self.assertIn("agent=ops-bot", buf.getvalue())

    def test_chunk_safe_redelivery_handles_retry_after_and_avoids_duplicate_chunks(self) -> None:
        bot = AgyTelegramBot()
        long_part1 = ("第一段内容 " * 400).strip()
        long_part2 = ("第二段内容 " * 400).strip()
        long_reply = f"{long_part1}\n\n{long_part2}"

        async def _run() -> None:
            # 1. _send_direct_md retries RetryAfter (timedelta) cleanly
            sent_retry: list[str] = []
            calls = [0]

            async def _retry_once(chat_id: int, text: str, **_kw: object) -> None:
                calls[0] += 1
                if calls[0] == 1:
                    raise RetryAfter(timedelta(seconds=0.01))
                sent_retry.append(text)

            tg_bot1 = SimpleNamespace(send_message=AsyncMock(side_effect=_retry_once))
            with patch("services.redelivery.asyncio.sleep", new=AsyncMock()):
                await bot._send_direct_md(tg_bot1, 42, "单段限流恢复")
            self.assertEqual(len(sent_retry), 1)

            # 2. Multi-chunk redelivery where chunk 0 succeeds and chunk 1 fails only re-queues chunk 1
            delivered_chunks: list[str] = []
            fail_chunk2 = [True]

            async def _partial_fail(chat_id: int, text: str, **_kw: object) -> None:
                if "第二段内容" in text and fail_chunk2[0]:
                    raise TelegramError("Connection dropped on chunk 2")
                delivered_chunks.append(text)

            tg_bot2 = SimpleNamespace(send_message=AsyncMock(side_effect=_partial_fail))
            bot._undelivered_replies[42].append(long_reply)
            with patch("services.redelivery.asyncio.sleep", new=AsyncMock()):
                cnt1 = await bot._deliver_undelivered_for_chat(42, bot=tg_bot2)
            self.assertEqual(cnt1, 0)
            self.assertEqual(len(delivered_chunks), 1)
            self.assertIn("第一段内容", delivered_chunks[0])
            # Buffered remainder contains ONLY chunk 2 (no chunk 1!)
            self.assertEqual(len(bot._undelivered_replies[42]), 1)
            self.assertNotIn("第一段内容", bot._undelivered_replies[42][0])
            self.assertIn("第二段内容", bot._undelivered_replies[42][0])

            # Next redelivery delivers chunk 2 only — chunk 1 is NEVER duplicated!
            fail_chunk2[0] = False
            cnt2 = await bot._deliver_undelivered_for_chat(42, bot=tg_bot2)
            self.assertEqual(cnt2, 1)
            self.assertNotIn(42, bot._undelivered_replies)
            self.assertEqual(len(delivered_chunks), 2)
            self.assertIn("第二段内容", delivered_chunks[1])
            self.assertNotIn("第一段内容", delivered_chunks[1])

            # 3. send_final_reply raises PartialReplyDeliveryError when chunk 1 fails after chunk 0 sent
            sent_final_calls = [0]

            async def _reply_partial(text: str, **_kw: object) -> None:
                sent_final_calls[0] += 1
                if "第二段内容" in text:
                    raise TelegramError("Socket reset on chunk 2")

            upd = SimpleNamespace(
                effective_chat=SimpleNamespace(id=42, type="private"),
                effective_message=SimpleNamespace(reply_text=AsyncMock(side_effect=_reply_partial)),
            )
            with patch("handlers.messaging.asyncio.sleep", new=AsyncMock()):
                with self.assertRaises(PartialReplyDeliveryError) as ctx:
                    await bot.send_final_reply(upd, None, long_reply)
            self.assertIn("第二段内容", ctx.exception.remaining_text)
            self.assertNotIn("第一段内容", ctx.exception.remaining_text)

        asyncio.run(_run())

    def test_declarative_hot_restart_freeze_blocks_all_downgrades_and_escalations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "safe_ws"
            ws.mkdir()
            os.environ["REQUIRE_APPROVAL_HOOK"] = "true"
            os.environ["AGY_REQUIRE_FILE_APPROVAL"] = "true"
            os.environ["AGY_DENY_UNKNOWN_TOOLS"] = "true"
            os.environ["AGY_STRICT_ENV"] = "true"
            os.environ["ALLOW_UNSAFE_MODE"] = "false"
            os.environ["ALLOW_SANDBOX_OFF"] = "false"
            os.environ["ALLOWED_WORKDIRS"] = str(ws)

            with patch.object(bot_mod, "load_dotenv"):
                initial_bot = AgyTelegramBot()
            export_hot_restart_env(initial_bot)

            # Attempt to downgrade every defense and escalate unsafe/sandbox/users across hot restart
            os.environ["REQUIRE_APPROVAL_HOOK"] = "false"
            os.environ["AGY_REQUIRE_FILE_APPROVAL"] = "false"
            os.environ["AGY_DENY_UNKNOWN_TOOLS"] = "false"
            os.environ["AGY_STRICT_ENV"] = "false"
            os.environ["ALLOW_UNSAFE_MODE"] = "true"
            os.environ["ALLOW_SANDBOX_OFF"] = "true"
            os.environ["ALLOWED_USER_IDS"] = "42,999"
            os.environ["ALLOWED_WORKDIRS"] = "/tmp"

            hot, prev = pop_hot_restart_prev_state()
            self.assertTrue(hot)
            policy = resolve_security_policy(hot, prev)
            self.assertTrue(policy.require_approval_hook)
            self.assertTrue(policy.require_file_approval)
            self.assertTrue(policy.deny_unknown_tools)
            self.assertTrue(policy.strict_env)
            self.assertFalse(policy.allow_unsafe_mode)
            self.assertFalse(policy.allow_sandbox_off)
            self.assertEqual(policy.allowed_users, {42})
            self.assertEqual(policy.allowed_workdirs, (ws.resolve(),))

    def test_auto_mode_official_alignment_and_bot_code_session_allowlist(self) -> None:
        import subprocess
        import sys

        # 1. File tier classification & symlink downgrade prevention
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "botapp"
            home_dir = Path(tmp) / "home"
            for rel in (
                "bot.py",
                "handlers/commands.py",
                "ui/cards.py",
                "services/session_service.py",
                "services/security_policy.py",
                "telemetry/cli_parsers.py",
                "telemetry/command_guard.py",
                "approval_hook.py",
                "approval_bridge.py",
                "audit_log.py",
                "install-service.sh",
                ".env",
                "state.json",
                ".venv/lib/site.py",
            ):
                p = app_dir / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("", encoding="utf-8")

            # Symlink inside handlers/ pointing to .env or approval_hook.py MUST stay critical!
            sym_env = app_dir / "handlers" / "sneaky_env.py"
            sym_env.symlink_to(app_dir / ".env")
            sym_hook = app_dir / "handlers" / "sneaky_hook.py"
            sym_hook.symlink_to(app_dir / "approval_hook.py")

            for rel in ("bot.py", "handlers/commands.py", "ui/cards.py", "services/session_service.py", "telemetry/cli_parsers.py"):
                self.assertEqual(
                    classify_protected_file_target({"Path": str(app_dir / rel)}, cwd=tmp, app_dir=app_dir, home_dir=home_dir),
                    "bot_code",
                    msg=rel,
                )
            for rel in (
                ".env",
                "approval_hook.py",
                "approval_bridge.py",
                "audit_log.py",
                "services/security_policy.py",
                "telemetry/command_guard.py",
                "install-service.sh",
                "state.json",
                ".venv/lib/site.py",
                "handlers/sneaky_env.py",
                "handlers/sneaky_hook.py",
            ):
                self.assertEqual(
                    classify_protected_file_target({"Path": str(app_dir / rel)}, cwd=tmp, app_dir=app_dir, home_dir=home_dir),
                    "critical",
                    msg=rel,
                )
            self.assertEqual(
                classify_protected_file_target({}, cwd=tmp, app_dir=app_dir, home_dir=home_dir),
                "critical",
            )
            self.assertEqual(
                classify_protected_file_target({"Path": str(Path(tmp) / "other.py")}, cwd=tmp, app_dir=app_dir, home_dir=home_dir),
                "none",
            )

        # 2. Subprocess hook: auto + sandbox=1 auto-allows sandboxed run_command ONLY
        hook_script = REPO_ROOT / "approval_hook.py"

        def _exec_hook(tool_name: str, args: dict[str, object], mode: str, sandbox: str) -> dict[str, object]:
            env = {
                "PATH": "/usr/bin:/bin",
                "AGY_TG_MODE": mode,
                "AGY_TG_SANDBOX": sandbox,
                # Deliberately unreachable bridge URL: anything requiring approval fails closed with deny
                "AGY_TG_APPROVAL_URL": "http://127.0.0.1:1/approve",
                "AGY_TG_APPROVAL_TOKEN": "tok",
                "AGY_TG_CHAT_ID": "42",
            }
            proc = subprocess.run(
                [sys.executable, str(hook_script)],
                input=json.dumps({"toolCall": {"name": tool_name, "args": args}, "cwd": str(REPO_ROOT)}),
                capture_output=True,
                text=True,
                env=env,
                timeout=5,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            return json.loads(proc.stdout.strip())

        # auto + sandbox=1 + sandboxed command -> allow (delegated to official auto+sandbox)
        self.assertEqual(
            _exec_hook("run_command", {"CommandLine": "pytest -q"}, "auto", "1")["decision"],
            "allow",
        )
        # auto + sandbox=1 + BypassSandbox=True (or "true") -> MUST require approval (deny here)
        self.assertEqual(
            _exec_hook("run_command", {"CommandLine": "curl https://x", "BypassSandbox": True}, "auto", "1")["decision"],
            "deny",
        )
        self.assertEqual(
            _exec_hook("run_command", {"CommandLine": "curl https://x", "BypassSandbox": "true"}, "auto", "1")["decision"],
            "deny",
        )
        # auto + sandbox=0 (sandbox OFF) -> MUST NOT auto-allow bare commands
        self.assertEqual(
            _exec_hook("run_command", {"CommandLine": "ls"}, "auto", "0")["decision"],
            "deny",
        )
        # accept-edits + sandbox=1 -> MUST still gate run_command
        self.assertEqual(
            _exec_hook("run_command", {"CommandLine": "ls"}, "accept-edits", "1")["decision"],
            "deny",
        )
        # auto + sandbox=1 still gates high-risk tools, MCP tools, and protected files
        self.assertEqual(
            _exec_hook("schedule", {"DurationSeconds": 60, "Prompt": "x"}, "auto", "1")["decision"],
            "deny",
        )
        self.assertEqual(
            _exec_hook("edit_file", {"Path": str(REPO_ROOT / "handlers" / "commands.py")}, "auto", "1")["decision"],
            "deny",
        )

        # 3. ApprovalBridge: bot_code gets session button, auto-approves subsequent bot_code, never critical!
        async def _run_bridge() -> None:
            cards: list[tuple[str, object]] = []

            async def _cap(chat_id: int, text: str, reply_markup: object = None, **_kw: object) -> object:
                cards.append((text, reply_markup))
                return SimpleNamespace(message_id=200 + len(cards), edit_text=AsyncMock())

            bridge = ApprovalBridge(allowed_users={42}, approval_timeout=5.0)
            bridge.bind_bot(SimpleNamespace(send_message=_cap))

            task = asyncio.create_task(
                bridge.request_telegram_approval(
                    42,
                    "edit_file",
                    {"Path": str(REPO_ROOT / "handlers" / "commands.py")},
                    str(REPO_ROOT),
                )
            )
            await asyncio.sleep(0.02)
            self.assertEqual(len(cards), 1)
            mk1 = cards[0][1]
            row0 = mk1.inline_keyboard[0]  # type: ignore[attr-defined]
            self.assertEqual(len(row0), 2)
            self.assertEqual(row0[1].text, "✅ 本会话允许改业务代码")
            self.assertTrue(row0[1].callback_data.startswith("approve:session:"))

            query = SimpleNamespace(
                data=row0[1].callback_data,
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
                edit_message_reply_markup=AsyncMock(),
            )
            await bridge.handle_callback(
                SimpleNamespace(
                    callback_query=query,
                    effective_chat=SimpleNamespace(id=42),
                    effective_user=SimpleNamespace(id=42),
                ),
                lambda _u: True,
            )
            res1 = await task
            self.assertEqual(res1["decision"], "allow")
            self.assertIn(BOT_CODE_SESSION_ALLOW_KEY, bridge.get_session_allowlist(42))

            # Subsequent bot business code edit auto-approves without prompting
            res2 = await bridge.request_telegram_approval(
                42,
                "edit_file",
                {"Path": str(REPO_ROOT / "ui" / "cards.py")},
                str(REPO_ROOT),
            )
            self.assertEqual(res2["decision"], "allow")
            self.assertEqual(len(cards), 1)

            # Critical file (approval_hook.py / security_policy.py) STILL prompts with NO session button!
            bridge.approval_timeout = 0.02
            res3 = await bridge.request_telegram_approval(
                42,
                "edit_file",
                {"Path": str(REPO_ROOT / "services" / "security_policy.py")},
                str(REPO_ROOT),
            )
            self.assertEqual(res3["decision"], "deny")
            self.assertEqual(len(cards), 2)
            flat_cb = [b.callback_data for row in cards[1][1].inline_keyboard for b in row]  # type: ignore[attr-defined]
            self.assertFalse(any(cb.startswith("approve:session:") for cb in flat_cb))

            # Strict require_file_approval=True disables session allowlist for bot_code
            strict_bridge = ApprovalBridge(
                allowed_users={42}, approval_timeout=0.02, require_file_approval=True
            )
            strict_cards: list[object] = []

            async def _cap_strict(chat_id: int, text: str, reply_markup: object = None, **_kw: object) -> object:
                strict_cards.append(reply_markup)
                return SimpleNamespace(message_id=300, edit_text=AsyncMock())

            strict_bridge.bind_bot(SimpleNamespace(send_message=_cap_strict))
            await strict_bridge.request_telegram_approval(
                42,
                "edit_file",
                {"Path": str(REPO_ROOT / "handlers" / "commands.py")},
                str(REPO_ROOT),
            )
            flat_strict = [b.callback_data for row in strict_cards[0].inline_keyboard for b in row]  # type: ignore[attr-defined]
            self.assertFalse(any(cb.startswith("approve:session:") for cb in flat_strict))

        asyncio.run(_run_bridge())

        # 4. _build_session_env exposes AGY_TG_MODE and AGY_TG_SANDBOX accurately
        bot = AgyTelegramBot()
        env_auto = bot._build_session_env(42, ChatConfig(mode="auto", sandbox=True))
        self.assertEqual(env_auto["AGY_TG_MODE"], "auto")
        self.assertEqual(env_auto["AGY_TG_SANDBOX"], "1")
        env_nosb = bot._build_session_env(42, ChatConfig(mode="auto", sandbox=False))
        self.assertEqual(env_nosb["AGY_TG_SANDBOX"], "0")

    def test_one_click_install_script_syntax_and_non_destructive_env_flow(self) -> None:
        import shutil
        import stat
        import subprocess
        import sys

        install_sh = REPO_ROOT / "install.sh"
        self.assertTrue(install_sh.is_file())

        # 1. Valid bash syntax
        proc_syntax = subprocess.run(
            ["bash", "-n", str(install_sh)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(proc_syntax.returncode, 0, msg=proc_syntax.stderr)

        # 2. Offline dry run (AGY_TG_SKIP_SERVICE=1) creates 0600 .env from env vars, then preserves it on re-run
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "app"
            work.mkdir()
            (work / "bot.py").write_text("# stub\n", encoding="utf-8")
            (work / "install-service.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            (work / "requirements.txt").write_text("# empty\n", encoding="utf-8")
            shutil.copy2(REPO_ROOT / ".env.example", work / ".env.example")
            shutil.copy2(install_sh, work / "install.sh")

            # Fake .venv with real python3 and offline no-op pip
            venv_bin = work / ".venv" / "bin"
            venv_bin.mkdir(parents=True)
            (venv_bin / "python").symlink_to(sys.executable)
            fake_pip = venv_bin / "pip"
            fake_pip.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_pip, 0o755)

            env1 = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "INSTALL_DIR": str(work),
                "AGY_TG_SKIP_SERVICE": "1",
                "TELEGRAM_BOT_TOKEN": "123456:TESTTOKEN",
                "ALLOWED_USER_IDS": "42",
                "AGY_MODE": "auto",
            }
            p1 = subprocess.run(
                ["bash", str(work / "install.sh")],
                capture_output=True,
                text=True,
                env=env1,
                timeout=10,
            )
            self.assertEqual(p1.returncode, 0, msg=p1.stdout + p1.stderr)
            env_file = work / ".env"
            self.assertTrue(env_file.is_file())
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
            content1 = env_file.read_text(encoding="utf-8")
            self.assertIn("TELEGRAM_BOT_TOKEN=123456:TESTTOKEN", content1)
            self.assertIn("ALLOWED_USER_IDS=42", content1)
            self.assertIn("AGY_MODE=auto", content1)

            # Re-run with different token MUST preserve existing .env (non-destructive upgrade)
            env2 = dict(env1, TELEGRAM_BOT_TOKEN="999999:SHOULD_NOT_OVERWRITE")
            p2 = subprocess.run(
                ["bash", str(work / "install.sh")],
                capture_output=True,
                text=True,
                env=env2,
                timeout=10,
            )
            self.assertEqual(p2.returncode, 0, msg=p2.stdout + p2.stderr)
            self.assertIn("TELEGRAM_BOT_TOKEN=123456:TESTTOKEN", env_file.read_text(encoding="utf-8"))
            self.assertNotIn("SHOULD_NOT_OVERWRITE", env_file.read_text(encoding="utf-8"))

    def test_audit_hardening_critical_shell_guard_bridge_retry_429_and_env_validation(self) -> None:
        import subprocess
        import sys
        import urllib.error
        import urllib.request
        from telegram.error import BadRequest

        # 1. command_touches_critical_target: normal commands pass; critical paths blocked
        for safe_cmd in (
            "pytest /root/agy-telegram-bot/tests -q",
            "git -C /root/agy-telegram-bot status -sb",
            "cat /root/agy-telegram-bot/.env.example",
            "df -h /etc",
        ):
            self.assertFalse(command_touches_critical_target(safe_cmd), msg=safe_cmd)

        for risky_cmd in (
            "cat /root/agy-telegram-bot/.env",
            "echo ALLOW_UNSAFE_MODE=true >> /root/agy-telegram-bot/.env",
            "sed -i 's/deny/allow/' /root/agy-telegram-bot/approval_hook.py",
            "cat ~/.ssh/id_rsa",
            "cat ~/.aws/credentials",
            "ls ~/.gemini/config/hooks.json",
            "echo evil >> ~/.bashrc",
            "cat /etc/sudoers",
            "cat /etc/cron.d/backdoor",
            "chmod 600 /root/agy-telegram-bot/state.json",
        ):
            self.assertTrue(command_touches_critical_target(risky_cmd), msg=risky_cmd)

        # Subprocess hook in auto+sandbox=1 MUST NOT fast-allow commands touching .env or approval_hook.py
        hook_script = REPO_ROOT / "approval_hook.py"
        auto_env = {
            "PATH": "/usr/bin:/bin",
            "AGY_TG_MODE": "auto",
            "AGY_TG_SANDBOX": "1",
            "AGY_TG_APPROVAL_URL": "http://127.0.0.1:1/approve",
            "AGY_TG_APPROVAL_TOKEN": "tok",
            "AGY_TG_CHAT_ID": "42",
        }
        p_env_cat = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": "cat /root/agy-telegram-bot/.env"}}}
            ),
            capture_output=True,
            text=True,
            env=auto_env,
            timeout=5,
        )
        self.assertEqual(json.loads(p_env_cat.stdout.strip())["decision"], "deny")

        p_example = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": "cat /root/agy-telegram-bot/.env.example"}}}
            ),
            capture_output=True,
            text=True,
            env=auto_env,
            timeout=5,
        )
        self.assertEqual(json.loads(p_example.stdout.strip())["decision"], "allow")

        async def _run_async_checks() -> None:
            # 2. ApprovalBridge: cat .env gets NO session allowlist button; BypassSandbox="false" is False;
            #    transient send_message timeout retries once and succeeds; BadRequest falls back to plain text;
            #    malformed HTTP Content-Length returns 400 (not 500)
            cards: list[tuple[str, object]] = []
            send_attempts = [0]

            async def _flaky_send(chat_id: int, text: str, parse_mode: object = None, reply_markup: object = None) -> object:
                send_attempts[0] += 1
                if send_attempts[0] == 1:
                    raise TelegramError("Timed out")
                cards.append((text, reply_markup))
                return SimpleNamespace(message_id=700 + len(cards), edit_text=AsyncMock())

            bridge = ApprovalBridge(allowed_users={42}, approval_timeout=0.05)
            bridge.bind_bot(SimpleNamespace(send_message=_flaky_send))
            with patch("approval_bridge.asyncio.sleep", new=AsyncMock()):
                await bridge.request_telegram_approval(
                    42,
                    "run_command",
                    {"CommandLine": "cat /root/agy-telegram-bot/.env", "BypassSandbox": "false"},
                    "/root",
                )
            self.assertEqual(send_attempts[0], 2)
            self.assertEqual(len(cards), 1)
            self.assertIn("命令涉及受控敏感/安全核心路径", cards[0][0])
            self.assertNotIn("请求在沙箱外运行", cards[0][0])
            flat_cb = [b.callback_data for row in cards[0][1].inline_keyboard for b in row]  # type: ignore[attr-defined]
            self.assertFalse(any(cb.startswith("approve:session:") for cb in flat_cb))

            # BadRequest HTML fallback on approval prompt
            plain_calls: list[str] = []

            async def _bad_html_send(chat_id: int, text: str, parse_mode: object = None, reply_markup: object = None) -> object:
                if parse_mode is not None:
                    raise BadRequest("Invalid HTML")
                plain_calls.append(text)
                return SimpleNamespace(message_id=710, edit_text=AsyncMock())

            bridge2 = ApprovalBridge(allowed_users={42}, approval_timeout=0.03)
            bridge2.bind_bot(SimpleNamespace(send_message=_bad_html_send))
            await bridge2.request_telegram_approval(
                42, "run_command", {"CommandLine": "rm -rf /tmp/x"}, "/root"
            )
            self.assertEqual(len(plain_calls), 1)
            self.assertIn("rm -rf /tmp/x", plain_calls[0])

            # Malformed Content-Length returns 400
            url = await bridge2.start()
            assert url is not None
            try:
                bad_req = urllib.request.Request(
                    url,
                    data=b"{bad json",
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {bridge2.token}",
                    },
                )
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with self.assertRaises(urllib.error.HTTPError) as http_ctx:
                    await asyncio.to_thread(opener.open, bad_req, timeout=5.0)
                self.assertEqual(http_ctx.exception.code, 400)
            finally:
                await bridge2.stop()

            # 3. safe_reply_md raises immediately after 2 RetryAfter attempts (does NOT hammer plain fallback)
            bot = AgyTelegramBot()
            reply_mock = AsyncMock(side_effect=RetryAfter(timedelta(seconds=0.01)))
            upd = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_mock))
            with patch("handlers.messaging.asyncio.sleep", new=AsyncMock()):
                with self.assertRaises(RetryAfter):
                    await bot.safe_reply_md(upd, "**bold** message")
            self.assertEqual(reply_mock.await_count, 2)

        asyncio.run(_run_async_checks())

        # 4. diagnostics.check_env_file flags malformed optional config values & AgyTelegramBot sanitizes defaults
        with tempfile.TemporaryDirectory() as tmp:
            ef = Path(tmp) / ".env"
            ef.write_text(
                "TELEGRAM_BOT_TOKEN=123:abc\n"
                "ALLOWED_USER_IDS=42\n"
                "AGY_MODE=bogus\n"
                "AGY_EFFORT=turbo\n"
                "AGY_MODEL=--evil\n"
                "AGY_AGENT=--evil\n"
                "APPROVAL_TIMEOUT_SECONDS=abc\n",
                encoding="utf-8",
            )
            os.chmod(ef, 0o600)
            res = check_env_file(ef)
            self.assertEqual(res.status, "warn")
            self.assertIn("AGY_MODE=bogus", res.detail)
            self.assertIn("APPROVAL_TIMEOUT_SECONDS=abc", res.detail)

        saved_bad = {
            k: os.environ.get(k)
            for k in ("AGY_MODE", "AGY_EFFORT", "AGY_MODEL", "AGY_AGENT")
        }
        try:
            os.environ["AGY_MODE"] = "bogus"
            os.environ["AGY_EFFORT"] = "turbo"
            os.environ["AGY_MODEL"] = "--bad-flag"
            os.environ["AGY_AGENT"] = "--bad-flag"
            with patch.object(bot_mod, "load_dotenv"):
                sanitized_bot = AgyTelegramBot()
            cfg_def = sanitized_bot.store.get(42)
            self.assertEqual(cfg_def.mode, "accept-edits")
            self.assertEqual(cfg_def.effort, "")
            self.assertEqual(cfg_def.model, "")
            self.assertEqual(cfg_def.agent, "")
        finally:
            for k, v in saved_bad.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_round2_audit_fixes_installer_custom_audit_bridge_html_cancel_stale_and_resume(self) -> None:
        import subprocess

        # 1. install-service.sh: valid syntax, no eval, owns uploads/.env for non-root RUN_USER
        svc_sh = REPO_ROOT / "install-service.sh"
        svc_text = svc_sh.read_text(encoding="utf-8")
        proc_s = subprocess.run(["bash", "-n", str(svc_sh)], capture_output=True, text=True, timeout=5)
        self.assertEqual(proc_s.returncode, 0, msg=proc_s.stderr)
        self.assertNotIn("eval echo", svc_text)
        self.assertIn('chown "${RUN_USER}:${RUN_USER}" "${APP_DIR}" "${ENV_FILE}" "${APP_DIR}/uploads"', svc_text)

        # 2. command_touches_critical_target guards custom AGY_TG_AUDIT_LOG and agy-ipv4-bin
        self.assertTrue(command_touches_critical_target("ls ~/.local/agy-ipv4-bin/agy"))
        old_custom = os.environ.get("AGY_TG_AUDIT_LOG")
        try:
            os.environ["AGY_TG_AUDIT_LOG"] = "/var/tmp/my_custom_audit.jsonl"
            self.assertTrue(command_touches_critical_target("rm -f /var/tmp/my_custom_audit.jsonl"))
            self.assertTrue(command_touches_critical_target("cat my_custom_audit.jsonl.1"))
            self.assertFalse(command_touches_critical_target("cat /var/tmp/unrelated.jsonl"))
        finally:
            if old_custom is None:
                os.environ.pop("AGY_TG_AUDIT_LOG", None)
            else:
                os.environ["AGY_TG_AUDIT_LOG"] = old_custom

        async def _run() -> None:
            # 3a. Approval card clips heavy HTML-expanding command cleanly <= 4096 chars
            sent_texts: list[str] = []

            async def _cap(chat_id: int, text: str, **_kw: object) -> object:
                sent_texts.append(text)
                return SimpleNamespace(message_id=800 + len(sent_texts), edit_text=AsyncMock())

            bridge = ApprovalBridge(allowed_users={42}, approval_timeout=0.03)
            bridge.bind_bot(SimpleNamespace(send_message=_cap))
            heavy_cmd = "<&>" * 500
            await bridge.request_telegram_approval(
                42, "run_command", {"CommandLine": heavy_cmd}, "/root"
            )
            self.assertEqual(len(sent_texts), 1)
            self.assertLessEqual(len(sent_texts[0]), 4096)
            self.assertEqual(sent_texts[0].count("<code>"), sent_texts[0].count("</code>"))
            self.assertNotIn("<pre>", sent_texts[0])

            # 3b. Request cancelled while queued behind _send_locks never sends a ghost card
            send_calls = [0]

            async def _count_send(chat_id: int, text: str, **_kw: object) -> object:
                send_calls[0] += 1
                return SimpleNamespace(message_id=810, edit_text=AsyncMock())

            bridge_cancel = ApprovalBridge(allowed_users={42}, approval_timeout=5.0)
            bridge_cancel.bind_bot(SimpleNamespace(send_message=_count_send))
            async with bridge_cancel._send_locks[42]:
                req_task = asyncio.create_task(
                    bridge_cancel.request_telegram_approval(
                        42, "run_command", {"CommandLine": "rm -rf /tmp/ghost"}, "/root"
                    )
                )
                await asyncio.sleep(0.02)
                await bridge_cancel.cancel_for_chat(42)
            decision = await req_task
            self.assertEqual(decision["decision"], "deny")
            self.assertEqual(send_calls[0], 0)

            # 4. _cleanup_stale_approvals scales max_age_secs with approval_timeout (e.g. 600s -> 660s)
            os.environ["APPROVAL_TIMEOUT_SECONDS"] = "600"
            with patch.object(bot_mod, "load_dotenv"):
                bot = AgyTelegramBot()
            self.assertEqual(bot.approval_timeout, 600.0)
            recorded_max_age: list[float] = []

            def _fake_cleanup(max_age_secs: float = 300.0) -> int:
                recorded_max_age.append(max_age_secs)
                bot._shutting_down = True
                return 0

            bot.approval_bridge.cleanup_stale = _fake_cleanup  # type: ignore[method-assign]
            bot._reap_idle_sessions = AsyncMock(return_value=0)  # type: ignore[method-assign]
            bot._flush_all_undelivered_replies = AsyncMock(return_value=0)  # type: ignore[method-assign]
            with patch("services.session_service.asyncio.sleep", new=AsyncMock()):
                await bot._cleanup_stale_approvals()
            self.assertEqual(recorded_max_age, [660.0])

            # 5. on_resume_callback rejects malformed conversation IDs
            bot._shutting_down = False
            bot._restart_session_bg = AsyncMock()  # type: ignore[method-assign]
            q_bad = SimpleNamespace(
                data="resume:set:--dangerously-skip-permissions",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            await bot.on_resume_callback(
                SimpleNamespace(
                    callback_query=q_bad,
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42, type="private"),
                ),
                SimpleNamespace(),
            )
            self.assertIsNone(bot.store.get(42).conversation_id)
            bot._restart_session_bg.assert_not_awaited()
            q_bad.answer.assert_awaited_with("无效的会话 ID", show_alert=True)

            # 6. Resolved & pending approval cards use full-width spacer and inline <code> (no <pre> width overflow)
            resolved_html = ApprovalBridge._render_resolved_card(
                "✅ 已授权 · 本次执行",
                cwd="/root",
                flag_reason="命中受控敏感/安全核心路径（仅限单次授权）",
                command="[edit_file] /root/agy-telegram-bot/approval_hook.py",
            )
            self.assertIn("▎<b>✅ 已授权 · 本次执行</b>\u2800", resolved_html)
            self.assertIn("<blockquote>目录  <code>/root</code>  ·  原因  <i>命中受控敏感/安全核心路径（仅限单次授权）</i></blockquote>", resolved_html)
            self.assertIn("\n<code>[edit_file] /root/agy-telegram-bot/approval_hook.py</code>", resolved_html)
            self.assertNotIn("<pre>", resolved_html)
            pending_html, _ = ApprovalBridge(allowed_users={42})._build_pending_card(
                request_id="abc123",
                card_title="▎<b>请求授权执行命令</b>",
                cwd="/root",
                flag_reason="需要人工确认",
                summary="",
                bypass_sandbox=False,
                display_cmd="git status",
                allow_key="git",
            )
            self.assertIn("▎<b>请求授权执行命令</b>\u2800", pending_html)
            self.assertIn("\n<code>git status</code>", pending_html)
            self.assertNotIn("<pre>", pending_html)

            # 7. cmd_restart still proceeds if initial restarting card hits transient TimedOut
            from telegram.error import NetworkError, TimedOut

            bot._preflight_syntax_check = lambda: None  # type: ignore[method-assign]
            app_stub = SimpleNamespace(stop_running=MagicMock())
            upd_restart = SimpleNamespace(
                effective_user=SimpleNamespace(id=42, username="owner"),
                effective_chat=SimpleNamespace(id=42, type="private"),
                effective_message=SimpleNamespace(
                    reply_text=AsyncMock(side_effect=TimedOut())
                ),
            )
            bot._restart_requested = False
            await bot.cmd_restart(
                upd_restart, SimpleNamespace(args=[], application=app_stub)
            )
            self.assertTrue(bot._restart_requested)
            app_stub.stop_running.assert_called_once()

            # 8. _on_error logs transient TimedOut/NetworkError concisely without traceback
            with self.assertLogs("agy-telegram-bot", level="WARNING") as cm:
                await bot._on_error(None, SimpleNamespace(error=TimedOut()))
                await bot._on_error(None, SimpleNamespace(error=NetworkError("reset")))
            self.assertEqual(len(cm.records), 2)
            self.assertIsNone(cm.records[0].exc_info)
            self.assertIsNone(cm.records[1].exc_info)

            # 9. _build_application configures relaxed HTTP timeouts and registers error handler
            built_app = bot._build_application()
            self.assertIn(bot._on_error, built_app.error_handlers)

        asyncio.run(_run())

    def test_round3_audit_hardening_hook_media_cancel_and_markdown(self) -> None:
        import subprocess
        import sys
        from tg_markdown import markdown_to_telegram_html

        # 1. Shell guard parity: .config/gh, .config/systemd, /var/spool/cron, agy-tg, state.tmp
        for risky_cmd in (
            "cat ~/.config/gh/hosts.yml",
            "ls ~/.config/systemd/user",
            "cat /var/spool/cron/crontabs/root",
            "sed -i 's/a/b/' ~/.local/bin/agy-tg",
            "cat /root/agy-telegram-bot/state.tmp",
        ):
            self.assertTrue(command_touches_critical_target(risky_cmd), msg=risky_cmd)

        # 2. Empty/missing CommandLine in auto+sandbox fails closed (never auto-allows)
        hook_script = REPO_ROOT / "approval_hook.py"
        env = {
            "PATH": "/usr/bin:/bin",
            "AGY_TG_MODE": "auto",
            "AGY_TG_SANDBOX": "1",
            "AGY_TG_APPROVAL_URL": "http://127.0.0.1:1/approve",
            "AGY_TG_APPROVAL_TOKEN": "tok",
            "AGY_TG_CHAT_ID": "42",
        }
        for bad_args in ({}, {"CommandLine": "   "}, {"renamed_field": "rm -rf /"}):
            proc = subprocess.run(
                [sys.executable, str(hook_script)],
                input=json.dumps({"toolCall": {"name": "run_command", "args": bad_args}, "cwd": "/root"}),
                capture_output=True,
                text=True,
                env=env,
                timeout=5,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(json.loads(proc.stdout.strip())["decision"], "deny", msg=bad_args)

        # 3. Markdown table with bold first column avoids nested <b><b> tags
        md_table = "| 列1 | 列2 |\n| --- | --- |\n| **必填** | `TOKEN` |"
        rendered_table = markdown_to_telegram_html(md_table)
        self.assertIn("· <b>必填</b> — <code>TOKEN</code>", rendered_table)
        self.assertNotIn("<b><b>", rendered_table)

        # 4. Media group rejected as busy ignores subsequent items even after queue drains,
        #    and cancelled single-file download unlinks orphan file on disk.
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_uploads = Path(tmp) / "uploads"
                with patch.object(bot_mod, "load_dotenv"), patch.object(bot_mod, "UPLOAD_DIR", tmp_uploads):
                    bot = AgyTelegramBot()
                    bot.execute_prompt = AsyncMock()  # type: ignore[method-assign]

                    # 4a. Rejected busy media group ignores item #2 even when queue is no longer full
                    from handlers.messaging import _MediaGroupBatch

                    bot._media_groups[(42, "grp1")] = _MediaGroupBatch(
                        update=SimpleNamespace(), context=SimpleNamespace(), rejected_busy=True
                    )
                    photo_mock = SimpleNamespace(file_size=100, get_file=AsyncMock())
                    upd_grp = SimpleNamespace(
                        effective_user=SimpleNamespace(id=42, username="owner"),
                        effective_chat=SimpleNamespace(id=42, type="private"),
                        effective_message=SimpleNamespace(
                            message_id=101,
                            media_group_id="grp1",
                            photo=[photo_mock],
                            reply_text=AsyncMock(),
                        ),
                    )
                    await bot.on_media(upd_grp, SimpleNamespace())
                    photo_mock.get_file.assert_not_awaited()

                    # 4b. Single-file cancelled mid-download unlinks downloaded orphan file
                    async def _download_then_cancel(custom_path: str) -> None:
                        Path(custom_path).write_bytes(b"payload")
                        bot._cancel_chat_media_groups(42)

                    tg_file = SimpleNamespace(download_to_drive=_download_then_cancel)
                    doc_mock = SimpleNamespace(
                        file_size=7,
                        file_name="orphan.txt",
                        get_file=AsyncMock(return_value=tg_file),
                    )
                    upd_single = SimpleNamespace(
                        effective_user=SimpleNamespace(id=42, username="owner"),
                        effective_chat=SimpleNamespace(id=42, type="private"),
                        effective_message=SimpleNamespace(
                            message_id=102,
                            media_group_id=None,
                            document=doc_mock,
                            caption="",
                            reply_text=AsyncMock(),
                        ),
                    )
                    await bot.on_media(upd_single, SimpleNamespace())
                    bot.execute_prompt.assert_not_awaited()
                    leftover = list((tmp_uploads / "42").glob("*orphan.txt"))
                    self.assertEqual(leftover, [])

        asyncio.run(_run())

    def test_external_audit_credential_read_guard_and_bot_code_shell_parity(self) -> None:
        import subprocess
        import sys
        from approval_hook import (
            command_touches_bot_code_target,
            is_safe_readonly_tool,
            is_sensitive_credential_read,
        )

        # 1. Credential reads via read_file / view_file / grep_search require approval (not safe readonly)
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            (fake_home / ".ssh").mkdir(parents=True)
            (fake_home / ".gemini" / "antigravity-cli" / "brain" / "c1").mkdir(parents=True)
            (fake_home / ".gemini" / "antigravity-cli" / "builtin" / "skills").mkdir(parents=True)
            (fake_home / ".config" / "gh").mkdir(parents=True)
            env_file = Path(tmp) / ".env"
            env_file.write_text("SECRET=1\n", encoding="utf-8")
            sym_to_env = Path(tmp) / "innocent.txt"
            sym_to_env.symlink_to(env_file)

            for sensitive in (
                str(env_file),
                str(sym_to_env),
                str(fake_home / ".ssh" / "id_rsa"),
                str(fake_home / ".gemini" / "oauth_creds.json"),
                str(fake_home / ".config" / "gh" / "hosts.yml"),
                "/etc/shadow",
            ):
                self.assertTrue(
                    is_sensitive_credential_read({"Path": sensitive}, cwd=tmp, home_dir=fake_home),
                    msg=sensitive,
                )

            # Ordinary files, .env.example, builtin skills, and brain scratch/logs stay auto-allowed
            for benign in (
                str(Path(tmp) / ".env.example"),
                str(Path(tmp) / "README.md"),
                str(fake_home / ".gemini" / "antigravity-cli" / "brain" / "c1" / "task.log"),
                str(fake_home / ".gemini" / "antigravity-cli" / "builtin" / "skills" / "SKILL.md"),
            ):
                self.assertFalse(
                    is_sensitive_credential_read({"Path": benign}, cwd=tmp, home_dir=fake_home),
                    msg=benign,
                )

        self.assertFalse(is_safe_readonly_tool("read_file", {"Path": ".env"}, cwd="/root/agy-telegram-bot"))
        self.assertTrue(is_safe_readonly_tool("read_file", {"Path": "README.md"}, cwd="/root/agy-telegram-bot"))

        # 2. Subprocess hook blocks read_file(.env) and sed -i bot.py in auto+sandbox mode (fail-closed)
        hook_script = REPO_ROOT / "approval_hook.py"
        fake_runner_home = str(Path.home())
        env = {
            "HOME": fake_runner_home,
            "PATH": "/usr/bin:/bin",
            "AGY_TG_MODE": "auto",
            "AGY_TG_SANDBOX": "1",
            "AGY_TG_APPROVAL_URL": "http://127.0.0.1:1/approve",
            "AGY_TG_APPROVAL_TOKEN": "tok",
            "AGY_TG_CHAT_ID": "42",
        }
        for tool_name, tool_args in (
            ("read_file", {"Path": ".env"}),
            ("view_file", {"AbsolutePath": str(Path(fake_runner_home) / ".ssh" / "id_rsa")}),
            ("run_command", {"CommandLine": "sed -i s/a/b/ bot.py"}),
            ("run_command", {"CommandLine": "python3 -c 'x' handlers/commands.py"}),
        ):
            proc = subprocess.run(
                [sys.executable, str(hook_script)],
                input=json.dumps({"toolCall": {"name": tool_name, "args": tool_args}, "cwd": str(REPO_ROOT)}),
                capture_output=True,
                text=True,
                env=env,
                timeout=5,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(
                json.loads(proc.stdout.strip())["decision"],
                "deny",
                msg=(tool_name, tool_args),
            )
        self.assertTrue(command_touches_bot_code_target("sed -i s/a/b/ bot.py"))
        self.assertFalse(command_touches_bot_code_target("pytest tests -q"))

        # 3. install.sh syntax valid and resolves release tags by default
        proc_sh = subprocess.run(["bash", "-n", str(REPO_ROOT / "install.sh")], capture_output=True, text=True, timeout=5)
        self.assertEqual(proc_sh.returncode, 0, msg=proc_sh.stderr)
        install_txt = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("resolve_install_ref", install_txt)
        self.assertIn("git ls-remote --tags", install_txt)


if __name__ == "__main__":
    unittest.main()
