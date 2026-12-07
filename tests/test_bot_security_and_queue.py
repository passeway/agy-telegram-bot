"""Unit tests for stream_parser and bot configuration/command building."""

import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agy_telemetry import format_credits_value
from bot import (
    AgyTelegramBot,
    BotStateStore,
    ChatConfig,
    _readline_safe,
    approval_command_key,
    estimate_context_window,
    format_agy_usage_output,
    format_context_report,
    format_empty_turn_fallback,
    format_memory_report,
    format_resume_report,
    format_tokens,
    format_turn_footer,
    group_models_by_family,
    has_explicit_effort_suffix,
    is_valid_conversation_id,
    is_valid_model_spec,
    list_recent_sessions,
    load_dotenv,
    normalize_passthrough_command,
    parse_agy_credits_output,
    parse_agy_models_output,
    parse_env_models,
    read_context_stats,
    read_memory_snapshot,
    sanitize_upload_filename,
)
from stream_parser import StreamState
from tg_markdown import markdown_to_telegram_html, split_markdown_chunks



class TestBotSecurityAndQueue(unittest.TestCase):
    def setUp(self) -> None:
        import bot as bot_mod

        self._iso_tmp = tempfile.TemporaryDirectory()
        iso_dir = Path(self._iso_tmp.name)
        self._orig_state_file = bot_mod.STATE_FILE
        self._orig_audit_file = bot_mod.AUDIT_LOG_FILE
        self._orig_restart_marker = bot_mod.RESTART_MARKER
        bot_mod.STATE_FILE = iso_dir / "state.json"
        bot_mod.AUDIT_LOG_FILE = iso_dir / "approval_audit.jsonl"
        bot_mod.RESTART_MARKER = iso_dir / ".restart_notify.json"

    def tearDown(self) -> None:
        import bot as bot_mod

        bot_mod.STATE_FILE = self._orig_state_file
        bot_mod.AUDIT_LOG_FILE = self._orig_audit_file
        bot_mod.RESTART_MARKER = self._orig_restart_marker
        self._iso_tmp.cleanup()

    def test_final_reply_relocates_below_approval_card(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()

            async def _run() -> None:
                reply_mock = AsyncMock(return_value=SimpleNamespace(message_id=105))
                upd = SimpleNamespace(
                    effective_chat=SimpleNamespace(id=42),
                    effective_message=SimpleNamespace(reply_text=reply_mock),
                )

                # 1. No newer approval card -> edits status_msg in place
                st_msg1 = SimpleNamespace(
                    message_id=102, edit_text=AsyncMock(), delete=AsyncMock()
                )
                bot.approval_bridge.last_prompt_message_id[42] = 100
                await bot.send_final_reply(upd, st_msg1, "普通回复")
                st_msg1.edit_text.assert_awaited_once()
                st_msg1.delete.assert_not_awaited()
                reply_mock.assert_not_awaited()

                # 2. Approval card (id=104) appeared AFTER status_msg (id=102) ->
                #    sends fresh reply at bottom and deletes superseded upper status_msg
                st_msg2 = SimpleNamespace(
                    message_id=102, edit_text=AsyncMock(), delete=AsyncMock()
                )
                bot.approval_bridge.last_prompt_message_id[42] = 104
                await bot.send_final_reply(upd, st_msg2, "沉底回复")
                reply_mock.assert_awaited_once()
                st_msg2.delete.assert_awaited_once()
                st_msg2.edit_text.assert_not_awaited()

            asyncio.run(_run())
        finally:
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users

    def test_reply_quote_and_voice_video_media_support(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        import bot as bot_mod

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        old_upload_dir = bot_mod.UPLOAD_DIR
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            with tempfile.TemporaryDirectory() as tmp:
                bot_mod.UPLOAD_DIR = Path(tmp) / "uploads"
                bot = AgyTelegramBot()
                bot.execute_prompt = AsyncMock()  # type: ignore[method-assign]

                async def _run() -> None:
                    # 1. Swipe-to-reply quote context on text message
                    msg_q = SimpleNamespace(
                        text="把上面这个函数改成异步",
                        quote=None,
                        reply_to_message=SimpleNamespace(
                            text="def fetch_data():\n    return requests.get(url)"
                        ),
                    )
                    upd_q = SimpleNamespace(
                        effective_user=SimpleNamespace(id=42, username="owner"),
                        effective_chat=SimpleNamespace(id=42),
                        effective_message=msg_q,
                    )
                    await bot.on_text(upd_q, SimpleNamespace())
                    sent_prompt = bot.execute_prompt.call_args.args[2]
                    self.assertIn("[引用上下文]", sent_prompt)
                    self.assertIn("def fetch_data()", sent_prompt)
                    self.assertIn("把上面这个函数改成异步", sent_prompt)

                    # 2. Voice message (.ogg) support
                    bot.execute_prompt.reset_mock()

                    async def _fake_get_file() -> Any:
                        async def _dl(custom_path: str) -> None:
                            Path(custom_path).write_bytes(b"ogg-audio")

                        return SimpleNamespace(download_to_drive=_dl)

                    voice_msg = SimpleNamespace(
                        message_id=301,
                        media_group_id=None,
                        document=None,
                        photo=None,
                        voice=SimpleNamespace(file_size=4096, get_file=_fake_get_file),
                        audio=None,
                        video=None,
                        video_note=None,
                        caption="",
                        quote=SimpleNamespace(text="报错行号 42"),
                        reply_to_message=None,
                        reply_text=AsyncMock(),
                    )
                    upd_v = SimpleNamespace(
                        effective_user=SimpleNamespace(id=42, username="owner"),
                        effective_chat=SimpleNamespace(id=42),
                        effective_message=voice_msg,
                    )
                    await bot.on_media(upd_v, SimpleNamespace())
                    bot.execute_prompt.assert_awaited_once()
                    v_prompt = bot.execute_prompt.call_args.args[2]
                    self.assertIn("语音消息", v_prompt)
                    self.assertIn("_voice_301.ogg", v_prompt)
                    self.assertIn("口述指令", v_prompt)
                    self.assertIn("报错行号 42", v_prompt)

                asyncio.run(_run())
        finally:
            bot_mod.UPLOAD_DIR = old_upload_dir
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users

    def test_busy_queue_drain_and_cancel_callback(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()

            executed: list[str] = []
            turn1_started = asyncio.Event()
            release_turn1 = asyncio.Event()

            async def _fake_single(
                chat_id: int, upd: Any, ctx: Any, prompt: str
            ) -> bool:
                executed.append(prompt)
                if prompt == "第一条":
                    bot.running_chats.add(chat_id)
                    turn1_started.set()
                    await release_turn1.wait()
                    bot.running_chats.discard(chat_id)
                return False

            bot._run_single_prompt = _fake_single  # type: ignore[method-assign]

            async def _run() -> None:
                def _mk_upd() -> Any:
                    notice = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
                    return SimpleNamespace(
                        effective_user=SimpleNamespace(id=42, username="owner"),
                        effective_chat=SimpleNamespace(id=42),
                        effective_message=SimpleNamespace(
                            reply_text=AsyncMock(return_value=notice)
                        ),
                    )

                ctx = SimpleNamespace()
                u1, u2, u3 = _mk_upd(), _mk_upd(), _mk_upd()

                t1 = asyncio.create_task(bot.execute_prompt(u1, ctx, "第一条"))
                await turn1_started.wait()

                # Enqueue 2nd and 3rd while 1st is running
                await bot.execute_prompt(u2, ctx, "第二条将被取消")
                await bot.execute_prompt(u3, ctx, "第三条自动接续")
                self.assertEqual(len(bot.pending_queues[42]), 2)

                # Cancel 2nd item via inline button callback
                cancel_id = bot.pending_queues[42][0].item_id
                cb_query = SimpleNamespace(
                    data=f"queue:cancel:{cancel_id}",
                    answer=AsyncMock(),
                    edit_message_text=AsyncMock(),
                    edit_message_reply_markup=AsyncMock(),
                )
                cb_upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42),
                    callback_query=cb_query,
                )
                await bot.on_queue_callback(cb_upd, ctx)
                self.assertEqual(len(bot.pending_queues[42]), 1)

                release_turn1.set()
                await t1
                self.assertEqual(executed, ["第一条", "第三条自动接续"])
                self.assertEqual(len(bot.pending_queues[42]), 0)

            asyncio.run(_run())
        finally:
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users

    def test_idle_session_hibernation_and_allowlist_settings_card(self) -> None:
        import time as time_mod
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()
            bot.session_idle_timeout = 60.0

            closed_chats: list[int] = []

            async def _fake_close(cid: int, force: bool = False) -> None:
                bot.sessions.pop(cid, None)
                closed_chats.append(cid)

            bot._close_session = _fake_close  # type: ignore[method-assign]

            async def _run() -> None:
                now = time_mod.monotonic()
                bot.sessions[42] = SimpleNamespace(  # type: ignore[assignment]
                    alive=True, last_active_at=now - 120.0
                )
                bot.sessions[43] = SimpleNamespace(  # type: ignore[assignment]
                    alive=True, last_active_at=now - 10.0
                )
                reaped = await bot._reap_idle_sessions()
                self.assertEqual(reaped, 1)
                self.assertEqual(closed_chats, [42])
                self.assertIn(43, bot.sessions)

                # Settings card displays session allowlist and clear button works
                bot.approval_bridge.session_allowed_cmds[42].update({"git status", "free"})
                cfg = bot.store.get(42)
                card_text, card_markup = bot._build_settings_card(cfg, chat_id=42)
                self.assertIn("会话放行  <code>2 项</code>", card_text)
                self.assertIn("git status", card_text)
                all_cbs = [
                    btn.callback_data
                    for row in card_markup.inline_keyboard
                    for btn in row
                ]
                self.assertIn("cfg:allowlist:clear", all_cbs)

                q = SimpleNamespace(
                    data="cfg:allowlist:clear",
                    answer=AsyncMock(),
                    edit_message_text=AsyncMock(),
                )
                upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42),
                    callback_query=q,
                )
                await bot.on_settings_callback(upd, SimpleNamespace())
                self.assertEqual(bot.approval_bridge.get_session_allowlist(42), [])

            asyncio.run(_run())
        finally:
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users

    def test_unsafe_mode_server_side_lock(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        old_allow_unsafe = os.environ.get("ALLOW_UNSAFE_MODE")
        old_skip_perms = os.environ.get("AGY_SKIP_PERMISSIONS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            os.environ["ALLOW_UNSAFE_MODE"] = "false"
            os.environ["AGY_SKIP_PERMISSIONS"] = "false"

            bot_locked = AgyTelegramBot()
            self.assertFalse(bot_locked.allow_unsafe_mode)

            async def _run_locked() -> None:
                msg = SimpleNamespace(reply_text=AsyncMock())
                upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42),
                    effective_message=msg,
                )
                await bot_locked.cmd_mode(upd, SimpleNamespace(args=["unsafe"]))
                self.assertFalse(bot_locked.store.get(42).skip_permissions)
                self.assertIn("ALLOW_UNSAFE_MODE=true", msg.reply_text.call_args.args[0])

                q = SimpleNamespace(
                    data="cfg:mode:unsafe",
                    answer=AsyncMock(),
                    edit_message_text=AsyncMock(),
                )
                cb_upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42),
                    callback_query=q,
                )
                await bot_locked.on_settings_callback(cb_upd, SimpleNamespace())
                self.assertFalse(bot_locked.store.get(42).skip_permissions)
                q.answer.assert_awaited_once()

            asyncio.run(_run_locked())

            # Enabling ALLOW_UNSAFE_MODE=true permits switching to unsafe
            os.environ["ALLOW_UNSAFE_MODE"] = "true"
            bot_unlocked = AgyTelegramBot()
            bot_unlocked._restart_session_bg = AsyncMock()  # type: ignore[method-assign]
            self.assertTrue(bot_unlocked.allow_unsafe_mode)

            async def _run_unlocked() -> None:
                with tempfile.TemporaryDirectory() as tmp:
                    bot_unlocked.store = BotStateStore(
                        Path(tmp) / "state.json", ChatConfig(workdir=tmp)
                    )
                    msg = SimpleNamespace(reply_text=AsyncMock())
                    upd = SimpleNamespace(
                        effective_user=SimpleNamespace(id=42, username="owner"),
                        effective_chat=SimpleNamespace(id=42),
                        effective_message=msg,
                    )
                    await bot_unlocked.cmd_mode(upd, SimpleNamespace(args=["unsafe"]))
                    self.assertTrue(bot_unlocked.store.get(42).skip_permissions)

            asyncio.run(_run_unlocked())
        finally:
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users
            if old_allow_unsafe is None:
                os.environ.pop("ALLOW_UNSAFE_MODE", None)
            else:
                os.environ["ALLOW_UNSAFE_MODE"] = old_allow_unsafe
            if old_skip_perms is None:
                os.environ.pop("AGY_SKIP_PERMISSIONS", None)
            else:
                os.environ["AGY_SKIP_PERMISSIONS"] = old_skip_perms

    def test_child_env_strips_secrets_and_blocks_hot_restart_escalation(self) -> None:
        sample_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/root",
            "TELEGRAM_BOT_TOKEN": "999999:SUPER_SECRET_TOKEN",
            "ALLOWED_USER_IDS": "42",
            "TELEGRAM_PROXY": "socks5://127.0.0.1:1080",
            "ALLOW_UNSAFE_MODE": "true",
            "AGY_SKIP_PERMISSIONS": "true",
            "AGY_TG_HOT_RESTART": "1",
        }
        cleaned = AgyTelegramBot._build_child_env(sample_env)
        self.assertEqual(cleaned["PATH"], "/usr/bin:/bin")
        self.assertEqual(cleaned["HOME"], "/root")
        self.assertNotIn("TELEGRAM_BOT_TOKEN", cleaned)
        self.assertNotIn("ALLOWED_USER_IDS", cleaned)
        self.assertNotIn("TELEGRAM_PROXY", cleaned)
        self.assertNotIn("ALLOW_UNSAFE_MODE", cleaned)
        self.assertNotIn("AGY_SKIP_PERMISSIONS", cleaned)
        self.assertNotIn("AGY_TG_HOT_RESTART", cleaned)

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        old_allow_unsafe = os.environ.get("ALLOW_UNSAFE_MODE")
        old_skip_perms = os.environ.get("AGY_SKIP_PERMISSIONS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            os.environ["ALLOW_UNSAFE_MODE"] = "true"
            os.environ["AGY_SKIP_PERMISSIONS"] = "false"
            os.environ["AGY_TG_HOT_RESTART"] = "1"
            os.environ["AGY_TG_PREV_ALLOW_UNSAFE"] = "0"

            bot = AgyTelegramBot()
            self.assertFalse(bot.allow_unsafe_mode)
        finally:
            os.environ.pop("AGY_TG_HOT_RESTART", None)
            os.environ.pop("AGY_TG_PREV_ALLOW_UNSAFE", None)
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users
            if old_allow_unsafe is None:
                os.environ.pop("ALLOW_UNSAFE_MODE", None)
            else:
                os.environ["ALLOW_UNSAFE_MODE"] = old_allow_unsafe
            if old_skip_perms is None:
                os.environ.pop("AGY_SKIP_PERMISSIONS", None)
            else:
                os.environ["AGY_SKIP_PERMISSIONS"] = old_skip_perms

    def test_protected_file_edit_gating_and_hooks_json_auto_merge(self) -> None:
        from approval_hook import (
            inspect_hook_health,
            is_protected_file_target,
            merge_hooks_json,
        )

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "bot_app"
            app_dir.mkdir(parents=True)

            # Normal files pass without popup
            self.assertFalse(
                is_protected_file_target({"Path": str(app_dir / "README.md")}, tmp, app_dir=app_dir)
            )
            self.assertFalse(
                is_protected_file_target({"Path": str(app_dir / ".env.example")}, tmp, app_dir=app_dir)
            )
            self.assertFalse(
                is_protected_file_target({"Path": str(Path(tmp) / "src" / "main.py")}, tmp, app_dir=app_dir)
            )

            # Security-critical files (including sibling imported modules, .venv, state.json) require approval
            (app_dir / ".venv" / "lib").mkdir(parents=True)
            for protected in (
                app_dir / ".env",
                app_dir / ".env.local",
                app_dir / "bot.py",
                app_dir / "approval_hook.py",
                app_dir / "approval_bridge.py",
                app_dir / "session_runtime.py",
                app_dir / "agy_telemetry.py",
                app_dir / "stream_parser.py",
                app_dir / "tg_markdown.py",
                app_dir / "sitecustomize.py",
                app_dir / "state.json",
                app_dir / "install-service.sh",
                app_dir / ".venv" / "lib" / "site.py",
                Path(tmp) / "hooks.json",
                Path(tmp) / "agy-telegram-bot.service",
            ):
                self.assertTrue(
                    is_protected_file_target({"Path": str(protected)}, tmp, app_dir=app_dir),
                    msg=f"Expected {protected} to be protected",
                )

            # SSH mode (no AGY_TG_*): normal file edit returns "allow", protected file edit returns "ask"
            import subprocess
            import sys

            hook_script_real = Path(__file__).resolve().parent.parent / "approval_hook.py"
            clean_env = {
                k: v for k, v in os.environ.items() if not k.startswith("AGY_TG_")
            }
            proc_normal = subprocess.run(
                [sys.executable, str(hook_script_real)],
                input=json.dumps(
                    {
                        "toolCall": {
                            "name": "edit_file",
                            "args": {"Path": str(Path(tmp) / "src" / "main.py")},
                        },
                        "cwd": tmp,
                    }
                ),
                capture_output=True,
                text=True,
                env=clean_env,
                timeout=5,
            )
            self.assertEqual(json.loads(proc_normal.stdout.strip()), {"decision": "allow"})

            proc_prot = subprocess.run(
                [sys.executable, str(hook_script_real)],
                input=json.dumps(
                    {
                        "toolCall": {
                            "name": "edit_file",
                            "args": {"Path": str(Path(tmp) / ".env")},
                        },
                        "cwd": tmp,
                    }
                ),
                capture_output=True,
                text=True,
                env=clean_env,
                timeout=5,
            )
            self.assertEqual(json.loads(proc_prot.stdout.strip()), {"decision": "ask"})

            # Non-destructive merge into existing hooks.json + 0600 permissions + health check
            hooks_file = Path(tmp) / "hooks.json"
            ok_missing, _ = inspect_hook_health(hooks_file)
            self.assertFalse(ok_missing)

            hooks_file.write_text(
                json.dumps({"custom-linter": {"enabled": True, "PostToolUse": []}}),
                encoding="utf-8",
            )
            ok_no_tg, _ = inspect_hook_health(hooks_file)
            self.assertFalse(ok_no_tg)

            (app_dir / "approval_hook.py").write_text("# hook\n", encoding="utf-8")
            merge_hooks_json(
                hooks_file,
                python_bin=Path(sys.executable),
                hook_script=app_dir / "approval_hook.py",
            )
            self.assertEqual(hooks_file.stat().st_mode & 0o777, 0o600)
            merged = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertIn("custom-linter", merged)
            self.assertIn("telegram-approval", merged)
            ok_merged, detail = inspect_hook_health(hooks_file)
            self.assertTrue(ok_merged, msg=detail)

    def test_prewarm_lock_does_not_strand_prompt_and_state_validation(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        with tempfile.TemporaryDirectory() as tmp:
            # 1. load_dotenv strips inline comments on unquoted values & handles export prefix
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "export TEST_DOTENV_EXPORT=exported_ok\n"
                "TEST_DOTENV_COMMENT=accept-edits # trailing comment\n"
                "TEST_DOTENV_HASH=abc#123\n"
                'TEST_DOTENV_QUOTED="keep # inside quotes"\n',
                encoding="utf-8",
            )
            try:
                load_dotenv(env_file, override=True)
                self.assertEqual(os.environ.get("TEST_DOTENV_EXPORT"), "exported_ok")
                self.assertEqual(os.environ.get("TEST_DOTENV_COMMENT"), "accept-edits")
                self.assertEqual(os.environ.get("TEST_DOTENV_HASH"), "abc#123")
                self.assertEqual(os.environ.get("TEST_DOTENV_QUOTED"), "keep # inside quotes")
            finally:
                for k in (
                    "TEST_DOTENV_EXPORT",
                    "TEST_DOTENV_COMMENT",
                    "TEST_DOTENV_HASH",
                    "TEST_DOTENV_QUOTED",
                ):
                    os.environ.pop(k, None)

            # 2. BotStateStore._load sanitizes flag-injected / invalid fields
            state_path = Path(tmp) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "42": {
                            "conversation_id": "--dangerously-skip-permissions",
                            "workdir": "",
                            "model": "--bad-flag",
                            "effort": "invalid_tier",
                            "mode": "--evil-mode",
                            "sandbox": True,
                        }
                    }
                ),
                encoding="utf-8",
            )
            store = BotStateStore(
                state_path, ChatConfig(workdir="/safe", mode="accept-edits")
            )
            loaded = store.get(42)
            self.assertIsNone(loaded.conversation_id)
            self.assertEqual(loaded.workdir, "/safe")
            self.assertEqual(loaded.model, "")
            self.assertEqual(loaded.effort, "")
            self.assertEqual(loaded.mode, "accept-edits")

        # 3. Prompt arriving while _prewarm_one holds chat_locks[chat_id] waits & executes instead of stranding in queue
        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()
            executed: list[str] = []

            async def _fake_single(
                chat_id: int, upd: Any, ctx: Any, prompt: str
            ) -> bool:
                executed.append(prompt)
                return False

            bot._run_single_prompt = _fake_single  # type: ignore[method-assign]
            bot._enqueue_busy_prompt = AsyncMock()  # type: ignore[method-assign]

            async def _run() -> None:
                prewarm_holding = asyncio.Event()
                release_prewarm = asyncio.Event()

                async def _fake_prewarm() -> None:
                    async with bot.chat_locks[42]:
                        prewarm_holding.set()
                        await release_prewarm.wait()

                pw_task = asyncio.create_task(_fake_prewarm())
                await prewarm_holding.wait()

                upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42),
                    effective_message=SimpleNamespace(reply_text=AsyncMock()),
                )
                prompt_task = asyncio.create_task(
                    bot.execute_prompt(upd, SimpleNamespace(), "预热期间首条消息")
                )
                await asyncio.sleep(0.02)
                bot._enqueue_busy_prompt.assert_not_awaited()

                release_prewarm.set()
                await asyncio.gather(pw_task, prompt_task)
                self.assertEqual(executed, ["预热期间首条消息"])
                self.assertNotIn(42, bot.running_chats)

            asyncio.run(_run())
        finally:
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users

if __name__ == "__main__":
    unittest.main()
