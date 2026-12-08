"""Regression tests for reliability fixes: final reply delivery, oversized stream lines, turn idle timeout, and strict hook gate."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import RetryAfter, TelegramError

import bot as bot_mod
from bot import AgyTelegramBot
from diagnostics import CheckResult
from session_runtime import StreamLineTooLongError, _readline_safe


class TestReliabilityHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._iso_tmp = tempfile.TemporaryDirectory()
        iso_dir = Path(self._iso_tmp.name)
        self._orig_state_file = bot_mod.STATE_FILE
        self._orig_audit_file = bot_mod.AUDIT_LOG_FILE
        self._orig_restart_marker = bot_mod.RESTART_MARKER
        bot_mod.STATE_FILE = iso_dir / "state.json"
        bot_mod.AUDIT_LOG_FILE = iso_dir / "approval_audit.jsonl"
        bot_mod.RESTART_MARKER = iso_dir / ".restart_notify.json"
        self._old_env = {
            k: os.environ.get(k)
            for k in (
                "TELEGRAM_BOT_TOKEN",
                "ALLOWED_USER_IDS",
                "TURN_IDLE_TIMEOUT_MINUTES",
                "REQUIRE_APPROVAL_HOOK",
                "AGY_TG_HOT_RESTART",
                "AGY_TG_PREV_REQUIRE_HOOK",
            )
        }
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
        os.environ["ALLOWED_USER_IDS"] = "42"
        os.environ.pop("TURN_IDLE_TIMEOUT_MINUTES", None)
        os.environ.pop("REQUIRE_APPROVAL_HOOK", None)
        os.environ.pop("AGY_TG_HOT_RESTART", None)
        os.environ.pop("AGY_TG_PREV_REQUIRE_HOOK", None)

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

    def test_send_final_reply_retries_rate_limit_and_falls_back_on_error(self) -> None:
        bot = AgyTelegramBot()

        async def _run() -> None:
            # 1. Preview safe_edit (retry_on_rate_limit=False) skips immediately on RetryAfter -> returns False
            preview_msg = SimpleNamespace(
                edit_text=AsyncMock(side_effect=RetryAfter(0.01))
            )
            ok_preview = await bot.safe_edit(preview_msg, "preview")
            self.assertFalse(ok_preview)
            self.assertEqual(preview_msg.edit_text.await_count, 1)

            # 2. Final reply retries once on RetryAfter and succeeds without sending duplicate reply
            flaky_msg = SimpleNamespace(
                message_id=20,
                edit_text=AsyncMock(side_effect=[RetryAfter(0.01), None]),
                delete=AsyncMock(),
            )
            upd_retry = SimpleNamespace(
                effective_chat=SimpleNamespace(id=42),
                effective_message=SimpleNamespace(reply_text=AsyncMock()),
            )
            with patch("handlers.messaging.asyncio.sleep", new=AsyncMock()):
                await bot.send_final_reply(upd_retry, flaky_msg, "最终答复成功")
            self.assertEqual(flaky_msg.edit_text.await_count, 2)
            upd_retry.effective_message.reply_text.assert_not_awaited()

            # 3. Persistent TelegramError during final edit falls back to safe_reply_md and cleans old message
            broken_msg = SimpleNamespace(
                message_id=21,
                edit_text=AsyncMock(side_effect=TelegramError("Network timeout")),
                delete=AsyncMock(),
            )
            upd_fallback = SimpleNamespace(
                effective_chat=SimpleNamespace(id=42),
                effective_message=SimpleNamespace(reply_text=AsyncMock()),
            )
            await bot.send_final_reply(upd_fallback, broken_msg, "补发最终答复")
            upd_fallback.effective_message.reply_text.assert_awaited_once()
            sent_text = upd_fallback.effective_message.reply_text.call_args[0][0]
            self.assertIn("补发最终答复", sent_text)
            broken_msg.delete.assert_awaited_once()

        asyncio.run(_run())

    def test_readline_safe_overflow_raises_recovers_next_event_and_eof(self) -> None:
        async def _run() -> None:
            reader = asyncio.StreamReader(limit=256)
            huge_line = b'{"event":"delta","text":"' + (b"A" * 1024) + b'"}\n'
            next_event = b'{"event":"result","result":"recovered"}\n'
            eof_huge = b'{"event":"tail","text":"' + (b"B" * 600)

            reader.feed_data(huge_line + next_event + eof_huge)
            reader.feed_eof()

            # 1. Oversized line drains completely and raises StreamLineTooLongError
            with self.assertRaises(StreamLineTooLongError) as ctx1:
                await _readline_safe(reader, max_bytes=200, raise_on_overflow=True)
            self.assertEqual(ctx1.exception.bytes_read, len(huge_line))
            self.assertEqual(ctx1.exception.limit_bytes, 200)

            # 2. Next line after overflow is aligned and intact
            line2 = await _readline_safe(reader, max_bytes=200, raise_on_overflow=True)
            self.assertEqual(json.loads(line2.decode("utf-8"))["result"], "recovered")

            # 3. Oversized line terminated by EOF raises cleanly, then subsequent read returns EOF b""
            with self.assertRaises(StreamLineTooLongError) as ctx2:
                await _readline_safe(reader, max_bytes=200, raise_on_overflow=True)
            self.assertEqual(ctx2.exception.bytes_read, len(eof_huge))

            eof_line = await _readline_safe(reader, max_bytes=200, raise_on_overflow=True)
            self.assertEqual(eof_line, b"")

        asyncio.run(_run())

    def test_turn_reports_skipped_oversized_event_and_recovers_result(self) -> None:
        bot = AgyTelegramBot()

        async def _run() -> None:
            reader = asyncio.StreamReader(limit=256)
            huge_line = b'{"event":"assistant","text":"' + (b"Z" * 1024) + b'"}\n'
            ok_result = b'{"event":"result","result":"done-after-overflow"}\n'
            reader.feed_data(huge_line + ok_result)
            reader.feed_eof()

            fake_session = SimpleNamespace(
                alive=True,
                proc=SimpleNamespace(stdout=reader, returncode=None),
                stderr_lines=[],
                send_turn=AsyncMock(),
                touch=lambda: None,
            )
            bot._get_or_start_session = AsyncMock(return_value=(fake_session, False))  # type: ignore[method-assign]
            sent: list[str] = []

            async def fake_send_final(_upd: object, _msg: object, text: str) -> None:
                sent.append(text)

            bot.send_final_reply = fake_send_final  # type: ignore[method-assign]
            update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=42),
                effective_message=SimpleNamespace(reply_text=AsyncMock()),
            )
            context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))

            orig_readline = bot_mod._readline_safe

            async def small_limit_readline(stream: asyncio.StreamReader, **kwargs: object) -> bytes:
                return await orig_readline(stream, max_bytes=200, raise_on_overflow=True)

            with patch.object(bot_mod, "_readline_safe", side_effect=small_limit_readline):
                cancelled = await bot._run_single_prompt(42, update, context, "test")

            self.assertFalse(cancelled)
            self.assertEqual(len(sent), 1)
            self.assertIn("done-after-overflow", sent[0])
            self.assertIn("超出单行大小上限", sent[0])

        asyncio.run(_run())

    def test_turn_idle_timeout_aborts_stalled_session_but_respects_pending_approval(self) -> None:
        os.environ["TURN_IDLE_TIMEOUT_MINUTES"] = "0.002"  # ~0.12s
        bot = AgyTelegramBot()
        self.assertGreater(bot.turn_idle_timeout, 0.0)

        async def _run() -> None:
            # 1. Stalled stdout triggers timeout, closes session with force=True, and notifies user
            stalled_reader = asyncio.StreamReader()
            fake_session = SimpleNamespace(
                alive=True,
                proc=SimpleNamespace(stdout=stalled_reader, returncode=None),
                stderr_lines=[],
                send_turn=AsyncMock(),
                touch=lambda: None,
            )
            bot._get_or_start_session = AsyncMock(return_value=(fake_session, False))  # type: ignore[method-assign]
            bot._close_session = AsyncMock()  # type: ignore[method-assign]
            sent: list[str] = []

            async def fake_send_final(_upd: object, _msg: object, text: str) -> None:
                sent.append(text)

            bot.send_final_reply = fake_send_final  # type: ignore[method-assign]
            update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=42),
                effective_message=SimpleNamespace(reply_text=AsyncMock()),
            )
            context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))

            await bot._run_single_prompt(42, update, context, "hang")
            bot._close_session.assert_awaited_once_with(42, force=True)
            self.assertEqual(len(sent), 1)
            self.assertIn("超时中止", sent[0])

            # 2. While waiting for user approval button, idle timeout does NOT kill the turn
            sent.clear()
            bot._close_session.reset_mock()
            approval_reader = asyncio.StreamReader()
            fake_session2 = SimpleNamespace(
                alive=True,
                proc=SimpleNamespace(stdout=approval_reader, returncode=None),
                stderr_lines=[],
                send_turn=AsyncMock(),
                touch=lambda: None,
            )
            bot._get_or_start_session = AsyncMock(return_value=(fake_session2, False))  # type: ignore[method-assign]
            pending_flag = [True]
            bot.approval_bridge.has_pending_for_chat = lambda cid: pending_flag[0]  # type: ignore[method-assign]

            async def feed_after_approval() -> None:
                await asyncio.sleep(0.18)
                pending_flag[0] = False
                approval_reader.feed_data(b'{"event":"result","result":"approved-ok"}\n')
                approval_reader.feed_eof()

            feeder = asyncio.create_task(feed_after_approval())
            await bot._run_single_prompt(42, update, context, "needs approval")
            await feeder
            bot._close_session.assert_not_awaited()
            self.assertEqual(sent, ["approved-ok"])

        asyncio.run(_run())

    def test_require_approval_hook_startup_gate_and_hot_restart_freeze(self) -> None:
        async def _run() -> None:
            fake_app = SimpleNamespace(
                bot=SimpleNamespace(
                    delete_my_commands=AsyncMock(),
                    set_my_commands=AsyncMock(),
                )
            )
            unhealthy_checks = [
                CheckResult(name="env", status="ok", detail="ok"),
                CheckResult(name="hooks", status="warn", detail="hooks.json missing"),
            ]

            # 1. Default (REQUIRE_APPROVAL_HOOK=false): startup succeeds despite hook warning
            bot_default = AgyTelegramBot()
            self.assertFalse(bot_default.require_approval_hook)
            bot_default.approval_bridge.start = AsyncMock()  # type: ignore[method-assign]
            bot_default.approval_bridge.stop = AsyncMock()  # type: ignore[method-assign]
            bot_default._schedule_prewarm = lambda _uid: None  # type: ignore[method-assign]
            with patch.object(bot_mod, "run_startup_diagnostics", return_value=unhealthy_checks):
                await bot_default._post_init(fake_app)
                if bot_default._pending_cleanup_task:
                    bot_default._pending_cleanup_task.cancel()
            bot_default.approval_bridge.stop.assert_not_awaited()

            # 2. Strict mode (REQUIRE_APPROVAL_HOOK=true): unhealthy hooks abort startup
            os.environ["REQUIRE_APPROVAL_HOOK"] = "true"
            bot_strict = AgyTelegramBot()
            self.assertTrue(bot_strict.require_approval_hook)
            bot_strict.approval_bridge.start = AsyncMock()  # type: ignore[method-assign]
            bot_strict.approval_bridge.stop = AsyncMock()  # type: ignore[method-assign]
            with patch.object(bot_mod, "run_startup_diagnostics", return_value=unhealthy_checks):
                with self.assertRaises(RuntimeError) as ctx:
                    await bot_strict._post_init(fake_app)
            self.assertIn("REQUIRE_APPROVAL_HOOK=true", str(ctx.exception))
            bot_strict.approval_bridge.stop.assert_awaited_once()

            # 3. Hot restart cannot downgrade REQUIRE_APPROVAL_HOOK from true to false
            os.environ["REQUIRE_APPROVAL_HOOK"] = "false"
            os.environ["AGY_TG_HOT_RESTART"] = "1"
            os.environ["AGY_TG_PREV_REQUIRE_HOOK"] = "1"
            bot_frozen = AgyTelegramBot()
            self.assertTrue(bot_frozen.require_approval_hook)

        asyncio.run(_run())

    def test_self_audit_regressions_empty_path_dotenv_comments_timedelta_and_transient_retry(self) -> None:
        import subprocess
        import sys
        from datetime import timedelta

        from approval_hook import is_protected_file_target
        from diagnostics import check_env_file
        from handlers.messaging import _retry_after_seconds

        # 1. P1: missing/unknown path key in write_file/edit_file fails closed (True); file_path supported
        self.assertTrue(is_protected_file_target({}, cwd="/tmp"))
        self.assertTrue(is_protected_file_target({"unexpected_key": "/tmp/a.txt"}, cwd="/tmp"))
        self.assertTrue(
            is_protected_file_target({"file_path": "/tmp/sub/.env"}, cwd="/tmp")
        )

        # 2. P2: invalid AGY_TG_CHAT_ID in Telegram mode fails closed with "deny" (not "ask")
        hook_script = Path(__file__).resolve().parent.parent / "approval_hook.py"
        bad_chat_env = {
            "PATH": "/usr/bin:/bin",
            "AGY_TG_APPROVAL_URL": "http://127.0.0.1:1/approve",
            "AGY_TG_APPROVAL_TOKEN": "tok",
            "AGY_TG_CHAT_ID": "not-a-number",
        }
        proc = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}),
            capture_output=True,
            text=True,
            env=bad_chat_env,
            timeout=5,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout.strip())["decision"], "deny")

        # 3. P2: diagnostics check_env_file strips inline comments consistently with load_dotenv
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "TELEGRAM_BOT_TOKEN=123:abc # bot token\n"
                "ALLOWED_USER_IDS=42,99 # owner ids\n",
                encoding="utf-8",
            )
            os.chmod(env_file, 0o600)
            res = check_env_file(env_file)
            self.assertEqual(res.status, "ok", msg=res.detail)
            self.assertIn("白名单 2 人", res.detail)

        # 4. P2: _retry_after_seconds handles both timedelta and numeric values without warnings
        self.assertEqual(_retry_after_seconds(RetryAfter(timedelta(seconds=2.5))), 2.5)
        self.assertEqual(_retry_after_seconds(RetryAfter(3)), 3.0)

        # 5. P3: safe_reply_md retries once on transient network TelegramError
        bot = AgyTelegramBot()

        async def _run_retry() -> None:
            upd = SimpleNamespace(
                effective_message=SimpleNamespace(
                    reply_text=AsyncMock(side_effect=[TelegramError("Transient reset"), "sent"])
                )
            )
            with patch("handlers.messaging.asyncio.sleep", new=AsyncMock()):
                out = await bot.safe_reply_md(upd, "恢复后的回复")
            self.assertEqual(out, "sent")
            self.assertEqual(upd.effective_message.reply_text.await_count, 2)

        asyncio.run(_run_retry())

    def test_partial_output_error_and_failed_result_never_hide_failure(self) -> None:
        from stream_parser import StreamState

        # 1. Partial assistant output followed by error event keeps partial text AND error
        s1 = StreamState()
        s1.feed_line(
            '{"event":"step_update","step_update":{"step_type":"agent_response","state":"RUNNING","text_delta":"已完成第一步"}}'
        )
        s1.feed_line('{"event":"error","error":{"message":"Upstream disconnected"}}')
        out1 = s1.final_text()
        self.assertTrue(s1.is_error)
        self.assertIn("已完成第一步", out1)
        self.assertIn("❌ 错误: Upstream disconnected", out1)

        # 2. FAILED result carrying partial text + explicit error keeps both
        s2 = StreamState()
        s2.feed_line(
            '{"event":"result","result":{"status":"FAILED","response":"部分结果","error":"Quota limit"}}'
        )
        out2 = s2.final_text()
        self.assertTrue(s2.is_error)
        self.assertIn("部分结果", out2)
        self.assertIn("❌ 错误: Quota limit", out2)

        # 3. FAILED result carrying partial text WITHOUT error string still marks failure
        s3 = StreamState()
        s3.feed_line(
            '{"event":"result","result":{"status":"FAILED","text":"半截输出"}}'
        )
        out3 = s3.final_text()
        self.assertTrue(s3.is_error)
        self.assertIn("半截输出", out3)
        self.assertIn("❌ 执行失败", out3)

        # 4. Mid-turn step error followed by SUCCESS result clears transient error
        s4 = StreamState()
        s4.feed_line(
            '{"event":"step_update","step_update":{"step_type":"run_command","state":"ERROR","error":"transient fail"}}'
        )
        self.assertTrue(s4.is_error)
        s4.feed_line(
            '{"event":"result","result":{"status":"SUCCESS","response":"已自动恢复完成"}}'
        )
        self.assertFalse(s4.is_error)
        self.assertEqual(s4.final_text(), "已自动恢复完成")

    def test_oversized_terminal_result_with_open_stream_never_hangs(self) -> None:
        bot = AgyTelegramBot()
        self.assertEqual(bot.turn_idle_timeout, 0.0)

        async def _run() -> None:
            orig_readline = bot_mod._readline_safe

            async def small_limit_readline(stream: asyncio.StreamReader, **kwargs: object) -> bytes:
                return await orig_readline(stream, max_bytes=200, raise_on_overflow=True)

            # Case A: Oversized result (head key) with stream kept open (no EOF) ends immediately
            for label, payload in (
                ("head-key", b'{"event":"result","result":"' + (b"R" * 1200) + b'"}\n'),
                ("tail-key", b'{"result":"' + (b"T" * 1200) + b'","event":"result"}\n'),
            ):
                reader = asyncio.StreamReader(limit=256)
                reader.feed_data(
                    '{"event":"step_update","step_update":{"step_type":"agent_response","state":"RUNNING","text_delta":"前段内容"}}\n'.encode(
                        "utf-8"
                    )
                )
                reader.feed_data(payload)
                # Intentionally do NOT call reader.feed_eof() to simulate persistent alive agy session!

                fake_session = SimpleNamespace(
                    alive=True,
                    proc=SimpleNamespace(stdout=reader, returncode=None),
                    stderr_lines=[],
                    send_turn=AsyncMock(),
                    touch=lambda: None,
                )
                bot._get_or_start_session = AsyncMock(return_value=(fake_session, False))  # type: ignore[method-assign]
                bot._close_session = AsyncMock()  # type: ignore[method-assign]
                sent: list[str] = []

                async def fake_send_final(_upd: object, _msg: object, text: str) -> None:
                    sent.append(text)

                bot.send_final_reply = fake_send_final  # type: ignore[method-assign]
                update = SimpleNamespace(
                    effective_chat=SimpleNamespace(id=42),
                    effective_message=SimpleNamespace(reply_text=AsyncMock()),
                )
                context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))

                with patch.object(bot_mod, "_readline_safe", side_effect=small_limit_readline):
                    cancelled = await asyncio.wait_for(
                        bot._run_single_prompt(42, update, context, f"test-{label}"),
                        timeout=2.0,
                    )

                self.assertFalse(cancelled, msg=label)
                bot._close_session.assert_not_awaited()
                self.assertEqual(len(sent), 1, msg=label)
                self.assertIn("前段内容", sent[0], msg=label)
                self.assertIn("结束事件超出单行大小上限", sent[0], msg=label)

            # Case B: Unclassified oversized event with open stream aborts and closes session instead of hanging
            unclassified_reader = asyncio.StreamReader(limit=256)
            unclassified_reader.feed_data(b'{"opaque_blob":"' + (b"U" * 1200) + b'"}\n')
            fake_session_u = SimpleNamespace(
                alive=True,
                proc=SimpleNamespace(stdout=unclassified_reader, returncode=None),
                stderr_lines=[],
                send_turn=AsyncMock(),
                touch=lambda: None,
            )
            bot._get_or_start_session = AsyncMock(return_value=(fake_session_u, False))  # type: ignore[method-assign]
            bot._close_session = AsyncMock()  # type: ignore[method-assign]
            sent_u: list[str] = []

            async def fake_send_final_u(_upd: object, _msg: object, text: str) -> None:
                sent_u.append(text)

            bot.send_final_reply = fake_send_final_u  # type: ignore[method-assign]
            with patch.object(bot_mod, "_readline_safe", side_effect=small_limit_readline):
                await asyncio.wait_for(
                    bot._run_single_prompt(42, update, context, "test-unclassified"),
                    timeout=2.0,
                )
            bot._close_session.assert_awaited_once_with(42)
            self.assertEqual(len(sent_u), 1)
            self.assertIn("无法识别类型的超长流输出事件", sent_u[0])

        asyncio.run(_run())

    def test_progress_reply_telegram_error_does_not_kill_running_session(self) -> None:
        bot = AgyTelegramBot()

        async def _run() -> None:
            reader = asyncio.StreamReader()
            reader.feed_data(
                '{"event":"step_update","step_update":{"step_type":"agent_response","state":"RUNNING","text_delta":"正在处理..."}}\n'.encode(
                    "utf-8"
                )
            )
            reader.feed_data('{"event":"result","result":"最终任务完成"}\n'.encode("utf-8"))
            reader.feed_eof()

            fake_session = SimpleNamespace(
                alive=True,
                proc=SimpleNamespace(stdout=reader, returncode=None),
                stderr_lines=[],
                send_turn=AsyncMock(),
                touch=lambda: None,
            )
            bot._get_or_start_session = AsyncMock(return_value=(fake_session, False))  # type: ignore[method-assign]
            bot._close_session = AsyncMock()  # type: ignore[method-assign]
            # Progress preview uses safe_reply_md -> fails with TelegramError
            bot.safe_reply_md = AsyncMock(side_effect=TelegramError("Bad Gateway"))  # type: ignore[method-assign]
            sent: list[str] = []

            async def fake_send_final(_upd: object, _msg: object, text: str) -> None:
                sent.append(text)

            bot.send_final_reply = fake_send_final  # type: ignore[method-assign]
            update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=42),
                effective_message=SimpleNamespace(reply_text=AsyncMock()),
            )
            context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))

            cancelled = await bot._run_single_prompt(42, update, context, "do work")
            self.assertFalse(cancelled)
            bot.safe_reply_md.assert_awaited()
            bot._close_session.assert_not_awaited()
            self.assertEqual(sent, ["最终任务完成"])

        asyncio.run(_run())

    def test_compact_requires_evidence_before_reporting_success(self) -> None:
        from agy_telemetry import ContextStats
        from stream_parser import StreamState

        bot = AgyTelegramBot()

        async def _run() -> None:
            cfg = bot.store.get(42)
            cfg.conversation_id = "conv-compact-1"
            bot.store.save()

            update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=42),
                effective_message=SimpleNamespace(reply_text=AsyncMock()),
            )
            context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))
            bot._get_or_start_session = AsyncMock(  # type: ignore[method-assign]
                return_value=(SimpleNamespace(alive=True), True)
            )
            bot.safe_reply_md = AsyncMock(return_value=SimpleNamespace(message_id=10))  # type: ignore[method-assign]
            sent: list[str] = []

            async def fake_send_final(_upd: object, _msg: object, text: str) -> None:
                sent.append(text)

            bot.send_final_reply = fake_send_final  # type: ignore[method-assign]

            # 1. No text, no saw_checkpoint, no ctx_stats -> unconfirmed (NOT success!)
            empty_state = StreamState(conversation_id="conv-compact-1", done=True)
            bot._run_turn = AsyncMock(return_value=(empty_state, False))  # type: ignore[method-assign]
            with patch.object(bot_mod, "read_context_stats", return_value=None):
                await bot._run_single_prompt(42, update, context, "/compact")
            self.assertIn("压缩结果未能确认", sent[-1])
            self.assertNotIn("已压缩", sent[-1])

            # 1b. Non-None ctx_stats with compacted_after_last_call=False -> still unconfirmed
            stats_uncompacted = ContextStats(
                conversation_id="conv-compact-1",
                last_input_tokens=50000,
                compacted_after_last_call=False,
            )
            with patch.object(bot_mod, "read_context_stats", return_value=stats_uncompacted):
                await bot._run_single_prompt(42, update, context, "/compact")
            self.assertIn("压缩结果未能确认", sent[-1])

            # 1c. checkpoint ERROR followed by empty SUCCESS result must NEVER report compressed
            err_ckpt_state = StreamState(conversation_id="conv-compact-1")
            err_ckpt_state.feed_line(
                '{"event":"step_update","step_update":{"step_type":"checkpoint","state":"RUNNING"}}'
            )
            err_ckpt_state.feed_line(
                '{"event":"step_update","step_update":{"step_type":"checkpoint","state":"ERROR"}}'
            )
            err_ckpt_state.feed_line('{"event":"result","result":{"status":"SUCCESS"}}')
            self.assertTrue(err_ckpt_state.checkpoint_failed)
            self.assertFalse(err_ckpt_state.checkpoint_succeeded)
            self.assertNotIn("已压缩", err_ckpt_state.final_text())
            stale_stats = ContextStats(
                conversation_id="conv-compact-1",
                last_input_tokens=4000,
                pre_compact_context_tokens=60000,
                compacted_after_last_call=True,
            )
            bot._run_turn = AsyncMock(return_value=(err_ckpt_state, False))  # type: ignore[method-assign]
            with patch.object(bot_mod, "read_context_stats", return_value=stale_stats):
                await bot._run_single_prompt(42, update, context, "/compact")
            self.assertIn("上下文压缩未完成", sent[-1])
            self.assertNotIn("已压缩", sent[-1])

            # 1d. checkpoint RUNNING without DONE followed by empty SUCCESS -> unconfirmed
            incomplete_ckpt = StreamState(conversation_id="conv-compact-1")
            incomplete_ckpt.feed_line(
                '{"event":"step_update","step_update":{"step_type":"checkpoint","state":"RUNNING"}}'
            )
            incomplete_ckpt.feed_line('{"event":"result","result":{"status":"SUCCESS"}}')
            self.assertFalse(incomplete_ckpt.checkpoint_succeeded)
            self.assertNotIn("已压缩", incomplete_ckpt.final_text())
            bot._run_turn = AsyncMock(return_value=(incomplete_ckpt, False))  # type: ignore[method-assign]
            with patch.object(bot_mod, "read_context_stats", return_value=None):
                await bot._run_single_prompt(42, update, context, "/compact")
            self.assertIn("压缩结果未能确认", sent[-1])

            # 1e. checkpoint ERROR followed by NON-EMPTY SUCCESS result still surfaces failure
            err_ckpt_with_text = StreamState(conversation_id="conv-compact-1")
            err_ckpt_with_text.feed_line(
                '{"event":"step_update","step_update":{"step_type":"checkpoint","state":"ERROR"}}'
            )
            err_ckpt_with_text.feed_line(
                '{"event":"result","result":{"status":"SUCCESS","response":"继续保持当前会话"}}'
            )
            out_with_text = err_ckpt_with_text.final_text()
            self.assertIn("继续保持当前会话", out_with_text)
            self.assertIn("上下文压缩未完成", out_with_text)
            bot._run_turn = AsyncMock(return_value=(err_ckpt_with_text, False))  # type: ignore[method-assign]
            with patch.object(bot_mod, "read_context_stats", return_value=None):
                await bot._run_single_prompt(42, update, context, "/compact")
            self.assertIn("继续保持当前会话", sent[-1])
            self.assertIn("上下文压缩未完成", sent[-1])

            # 1f. Stale old transcript CHECKPOINT (count unchanged before/after) must NOT confirm this /compact
            stale_old = ContextStats(
                conversation_id="conv-compact-1",
                last_input_tokens=4000,
                pre_compact_context_tokens=60000,
                checkpoints=1,
                compacted_after_last_call=True,
            )
            bot._run_turn = AsyncMock(return_value=(empty_state, False))  # type: ignore[method-assign]
            with patch.object(
                bot_mod, "read_context_stats", side_effect=[stale_old, stale_old]
            ):
                await bot._run_single_prompt(42, update, context, "/compact")
            self.assertIn("压缩结果未能确认", sent[-1])
            self.assertNotIn("已压缩", sent[-1])

            # 2. checkpoint RUNNING -> DONE -> confirmed success
            ckpt_state = StreamState(conversation_id="conv-compact-1")
            ckpt_state.feed_line(
                '{"event":"step_update","step_update":{"step_type":"checkpoint","state":"RUNNING"}}'
            )
            ckpt_state.feed_line(
                '{"event":"step_update","step_update":{"step_type":"checkpoint","state":"DONE"}}'
            )
            ckpt_state.feed_line('{"event":"result","result":{"status":"SUCCESS"}}')
            self.assertTrue(ckpt_state.checkpoint_succeeded)
            self.assertFalse(ckpt_state.checkpoint_failed)
            bot._run_turn = AsyncMock(return_value=(ckpt_state, False))  # type: ignore[method-assign]
            with patch.object(bot_mod, "read_context_stats", return_value=None):
                await bot._run_single_prompt(42, update, context, "/compact")
            self.assertIn("会话上下文已压缩", sent[-1])

            # 3. Brand-new transcript checkpoint (checkpoints 0 -> 1) -> confirmed success with token summary
            stats_before = ContextStats(
                conversation_id="conv-compact-1",
                last_input_tokens=60000,
                checkpoints=0,
                compacted_after_last_call=False,
            )
            stats_ok = ContextStats(
                conversation_id="conv-compact-1",
                last_input_tokens=4000,
                pre_compact_context_tokens=60000,
                checkpoints=1,
                compacted_after_last_call=True,
            )
            bot._run_turn = AsyncMock(return_value=(empty_state, False))  # type: ignore[method-assign]
            with patch.object(
                bot_mod, "read_context_stats", side_effect=[stats_before, stats_ok]
            ):
                await bot._run_single_prompt(42, update, context, "/compact")
            self.assertIn("会话上下文已压缩", sent[-1])
            self.assertIn("60.0K", sent[-1])

            # 4. Transcript reader ignores non-success CHECKPOINT statuses (ERROR/CANCELLED/RUNNING)
            from agy_telemetry import read_context_stats

            with tempfile.TemporaryDirectory() as brain_tmp:
                brain_dir = Path(brain_tmp)
                cid = "conv-transcript-ckpt"
                log_dir = brain_dir / cid / ".system_generated" / "logs"
                log_dir.mkdir(parents=True)
                transcript = log_dir / "transcript.jsonl"
                transcript.write_text(
                    "\n".join(
                        [
                            json.dumps(
                                {
                                    "type": "PLANNER_RESPONSE",
                                    "status": "DONE",
                                    "input_tokens": 50000,
                                    "output_tokens": 200,
                                }
                            ),
                            json.dumps(
                                {
                                    "type": "CHECKPOINT",
                                    "status": "ERROR",
                                    "error": "checkpoint write failed",
                                    "output_tokens": 100,
                                }
                            ),
                            json.dumps(
                                {
                                    "type": "CHECKPOINT",
                                    "status": "RUNNING",
                                    "output_tokens": 100,
                                }
                            ),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                s_fail = read_context_stats(cid, brain_dir=brain_dir)
                assert s_fail is not None
                self.assertEqual(s_fail.checkpoints, 0)
                self.assertFalse(s_fail.compacted_after_last_call)
                self.assertEqual(s_fail.last_input_tokens, 50000)
                self.assertIn("checkpoint write failed", s_fail.last_turn_error)

                with transcript.open("a", encoding="utf-8") as fh:
                    fh.write(
                        json.dumps(
                            {
                                "type": "CHECKPOINT",
                                "status": "DONE",
                                "output_tokens": 3500,
                            }
                        )
                        + "\n"
                    )
                s_done = read_context_stats(cid, brain_dir=brain_dir)
                assert s_done is not None
                self.assertEqual(s_done.checkpoints, 1)
                self.assertTrue(s_done.compacted_after_last_call)
                self.assertEqual(s_done.last_input_tokens, 3500)
                self.assertEqual(s_done.pre_compact_context_tokens, 50000)

        asyncio.run(_run())

    def test_is_allowed_enforces_private_chat_only(self) -> None:
        from telegram.constants import ChatType

        bot = AgyTelegramBot()
        owner = SimpleNamespace(id=42, username="owner")
        stranger = SimpleNamespace(id=999, username="stranger")

        # Allowed: whitelisted user in private chat (str or ChatType enum)
        self.assertTrue(
            bot.is_allowed(
                SimpleNamespace(
                    effective_user=owner,
                    effective_chat=SimpleNamespace(id=42, type="private"),
                )
            )
        )
        self.assertTrue(
            bot.is_allowed(
                SimpleNamespace(
                    effective_user=owner,
                    effective_chat=SimpleNamespace(id=42, type=ChatType.PRIVATE),
                )
            )
        )

        # Blocked: whitelisted user in group / supergroup / channel / missing chat / mismatched chat_id
        for bad_chat in (
            SimpleNamespace(id=-100123456, type="group"),
            SimpleNamespace(id=-100999888, type=ChatType.SUPERGROUP),
            SimpleNamespace(id=-100777666, type="channel"),
            SimpleNamespace(id=-42),
            SimpleNamespace(id=999, type="private"),
            None,
        ):
            self.assertFalse(
                bot.is_allowed(
                    SimpleNamespace(effective_user=owner, effective_chat=bad_chat)
                ),
                msg=f"Expected non-private chat {bad_chat!r} to be blocked",
            )

        # Blocked: unauthorized user even in private chat
        self.assertFalse(
            bot.is_allowed(
                SimpleNamespace(
                    effective_user=stranger,
                    effective_chat=SimpleNamespace(id=999, type="private"),
                )
            )
        )

        # End-to-end handler check: owner message in a group chat is silently ignored
        bot.execute_prompt = AsyncMock()  # type: ignore[method-assign]
        group_upd = SimpleNamespace(
            effective_user=owner,
            effective_chat=SimpleNamespace(id=-100123456, type="supergroup"),
            effective_message=SimpleNamespace(text="hello", reply_text=AsyncMock()),
        )
        asyncio.run(bot.on_text(group_upd, SimpleNamespace()))
        bot.execute_prompt.assert_not_awaited()
        group_upd.effective_message.reply_text.assert_not_awaited()

    def test_stop_cancels_pending_and_inflight_media_groups(self) -> None:
        old_upload_dir = bot_mod.UPLOAD_DIR
        old_debounce = bot_mod.MEDIA_GROUP_DEBOUNCE_SECS
        try:
            with tempfile.TemporaryDirectory() as tmp:
                bot_mod.UPLOAD_DIR = Path(tmp) / "uploads"
                bot_mod.MEDIA_GROUP_DEBOUNCE_SECS = 0.08
                bot = AgyTelegramBot()
                bot.execute_prompt = AsyncMock()  # type: ignore[method-assign]

                async def _run() -> None:
                    download_gate = asyncio.Event()

                    async def _slow_get_file() -> object:
                        async def _dl(custom_path: str) -> None:
                            await download_gate.wait()
                            Path(custom_path).write_bytes(b"img")

                        return SimpleNamespace(download_to_drive=_dl)

                    owner = SimpleNamespace(id=42, username="owner")
                    priv_chat = SimpleNamespace(id=42, type="private")
                    p1_msg = SimpleNamespace(
                        message_id=301,
                        media_group_id="album-cancel-1",
                        document=None,
                        photo=[SimpleNamespace(get_file=_slow_get_file)],
                        caption="分析图片",
                        reply_text=AsyncMock(),
                    )
                    p1_upd = SimpleNamespace(
                        effective_user=owner,
                        effective_chat=priv_chat,
                        effective_message=p1_msg,
                    )
                    # Start downloading photo 1 (stays in-flight while /stop arrives)
                    dl_task = asyncio.create_task(bot.on_media(p1_upd, SimpleNamespace()))
                    await asyncio.sleep(0.02)

                    stop_msg = SimpleNamespace(reply_text=AsyncMock())
                    stop_upd = SimpleNamespace(
                        effective_user=owner,
                        effective_chat=priv_chat,
                        effective_message=stop_msg,
                    )
                    await bot.cmd_stop(stop_upd, SimpleNamespace())
                    stop_reply = stop_msg.reply_text.call_args.args[0]
                    self.assertIn("取消 1 组待处理媒体附件", stop_reply)
                    self.assertNotIn("没有正在运行的任务", stop_reply)

                    # Finish photo 1 download AND receive late photo 2 in same cancelled group
                    download_gate.set()
                    await dl_task

                    p2_msg = SimpleNamespace(
                        message_id=302,
                        media_group_id="album-cancel-1",
                        document=None,
                        photo=[SimpleNamespace(get_file=_slow_get_file)],
                        caption="",
                        reply_text=AsyncMock(),
                    )
                    p2_upd = SimpleNamespace(
                        effective_user=owner,
                        effective_chat=priv_chat,
                        effective_message=p2_msg,
                    )
                    await bot.on_media(p2_upd, SimpleNamespace())
                    await asyncio.sleep(0.15)
                    bot.execute_prompt.assert_not_awaited()

                asyncio.run(_run())
        finally:
            bot_mod.UPLOAD_DIR = old_upload_dir
            bot_mod.MEDIA_GROUP_DEBOUNCE_SECS = old_debounce

    def test_missing_workdir_refuses_start_instead_of_home_fallback(self) -> None:
        from services import WorkdirNotFoundError

        bot = AgyTelegramBot()
        missing_dir = "/nonexistent/agy-deleted-workdir-xyz"
        cfg = bot.store.get(42)
        cfg.workdir = missing_dir
        bot.store.save()

        async def _run() -> None:
            with patch("services.session_service.asyncio.create_subprocess_exec") as mock_exec:
                with self.assertRaises(WorkdirNotFoundError):
                    await bot._start_session(42, cfg)
                mock_exec.assert_not_called()

            sent: list[str] = []

            async def fake_send_final(_upd: object, _msg: object, text: str) -> None:
                sent.append(text)

            bot.send_final_reply = fake_send_final  # type: ignore[method-assign]
            update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=42, type="private"),
                effective_message=SimpleNamespace(reply_text=AsyncMock()),
            )
            context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))
            await bot._run_single_prompt(42, update, context, "hello")
            self.assertEqual(len(sent), 1)
            self.assertIn("当前工作目录不存在", sent[0])
            self.assertIn(missing_dir, sent[0])

        asyncio.run(_run())

    def test_queue_notice_failure_rolls_back_unpopped_item_and_handles_popped_race(self) -> None:
        bot = AgyTelegramBot()

        async def _run() -> None:
            update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=42, type="private"),
                effective_message=SimpleNamespace(reply_text=AsyncMock()),
            )
            ctx = SimpleNamespace()

            # Case A: Notice fails before runner pops item -> item rolled back from queue
            bot._reply_html_card = AsyncMock(side_effect=TelegramError("Timeout"))  # type: ignore[method-assign]
            await bot._enqueue_busy_prompt(42, update, ctx, "first task")
            self.assertEqual(len(bot.pending_queues[42]), 0)

            # Case B: Turn 1 finishes while Turn 2's queue notice is still in-flight -> runner waits for notice!
            #   B1: Notice fails -> Turn 2 must NEVER execute
            ran_prompts: list[str] = []
            turn1_gate = asyncio.Event()
            notice_gate = asyncio.Event()
            notice_should_fail = [True]

            async def _fake_run_single(cid: int, _u: object, _c: object, p: str) -> bool:
                ran_prompts.append(p)
                if p == "turn1":
                    await turn1_gate.wait()
                return False

            async def _gated_notice(*_args: object, **_kwargs: object) -> object:
                await notice_gate.wait()
                if notice_should_fail[0]:
                    raise TelegramError("Timeout while turn1 finished")
                return SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())

            bot._run_single_prompt = _fake_run_single  # type: ignore[method-assign]
            bot._reply_html_card = AsyncMock(side_effect=_gated_notice)  # type: ignore[method-assign]

            t1 = asyncio.create_task(bot.execute_prompt(update, ctx, "turn1"))
            await asyncio.sleep(0.02)
            t2 = asyncio.create_task(bot.execute_prompt(update, ctx, "turn2-fail"))
            await asyncio.sleep(0.02)
            # Turn 1 finishes BEFORE Turn 2's notice resolves
            turn1_gate.set()
            await asyncio.sleep(0.02)
            self.assertEqual(ran_prompts, ["turn1"])  # Turn 2 has NOT started yet
            notice_gate.set()
            await asyncio.gather(t1, t2)
            self.assertEqual(ran_prompts, ["turn1"])  # Notice failed -> Turn 2 NEVER ran!
            self.assertEqual(len(bot.pending_queues[42]), 0)

            #   B2: Notice succeeds -> Turn 2 runs cleanly once notice confirms
            ran_prompts.clear()
            turn1_gate.clear()
            notice_gate.clear()
            notice_should_fail[0] = False

            t1b = asyncio.create_task(bot.execute_prompt(update, ctx, "turn1"))
            await asyncio.sleep(0.02)
            t2b = asyncio.create_task(bot.execute_prompt(update, ctx, "turn2-ok"))
            await asyncio.sleep(0.02)
            turn1_gate.set()
            await asyncio.sleep(0.02)
            self.assertEqual(ran_prompts, ["turn1"])
            notice_gate.set()
            await asyncio.gather(t1b, t2b)
            self.assertEqual(ran_prompts, ["turn1", "turn2-ok"])

        asyncio.run(_run())

    def test_undelivered_final_reply_buffered_and_redelivered_without_rerunning_agy(self) -> None:
        bot = AgyTelegramBot()

        async def _run() -> None:
            reader = asyncio.StreamReader()
            reader.feed_data('{"event":"result","result":"已完成重要部署"}\n'.encode("utf-8"))
            reader.feed_eof()
            fake_session = SimpleNamespace(
                alive=True,
                proc=SimpleNamespace(stdout=reader, returncode=None),
                stderr_lines=[],
                send_turn=AsyncMock(),
                touch=lambda: None,
            )
            bot._get_or_start_session = AsyncMock(return_value=(fake_session, False))  # type: ignore[method-assign]
            bot._close_session = AsyncMock()  # type: ignore[method-assign]
            bot.send_final_reply = AsyncMock(side_effect=TelegramError("Telegram down"))  # type: ignore[method-assign]

            send_calls: list[str] = []

            async def _slow_send_message(chat_id: int, text: str, **_kwargs: object) -> None:
                await asyncio.sleep(0.04)
                send_calls.append(text)

            fake_tg_bot = SimpleNamespace(
                send_chat_action=AsyncMock(),
                send_message=AsyncMock(side_effect=_slow_send_message),
            )
            update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=42, type="private"),
                effective_message=SimpleNamespace(reply_text=AsyncMock()),
            )
            context = SimpleNamespace(bot=fake_tg_bot)

            await bot._run_single_prompt(42, update, context, "deploy")
            bot._close_session.assert_not_awaited()
            self.assertEqual(list(bot._undelivered_replies[42]), ["已完成重要部署"])

            # Cancel background retry task so test stays instant, then race TWO concurrent redeliveries
            for task in list(bot._redelivery_tasks.values()):
                task.cancel()
            bot._redelivery_tasks.clear()

            d1, d2 = await asyncio.gather(
                bot._deliver_undelivered_for_chat(42, bot=fake_tg_bot),
                bot._deliver_undelivered_for_chat(42, bot=fake_tg_bot),
            )
            self.assertEqual(d1 + d2, 1)
            self.assertNotIn(42, bot._undelivered_replies)
            self.assertEqual(len(send_calls), 1)
            self.assertIn("补发此前未送达的回复", send_calls[0])
            self.assertIn("已完成重要部署", send_calls[0])
            # agy session was only invoked once (never re-run for redelivery)
            self.assertEqual(fake_session.send_turn.await_count, 1)

            # Pre-turn background flush must NOT block new turn even if redelivery is slow/failing
            bot._undelivered_replies[42].append("旧回复")
            redelivery_gate = asyncio.Event()

            async def _blocked_redelivery(_cid: int, bot: object = None) -> int:
                await redelivery_gate.wait()
                raise RuntimeError("boom")

            bot._deliver_undelivered_for_chat = AsyncMock(side_effect=_blocked_redelivery)  # type: ignore[method-assign]
            reader2 = asyncio.StreamReader()
            reader2.feed_data('{"event":"result","result":"新任务正常完成"}\n'.encode("utf-8"))
            reader2.feed_eof()
            fake_session2 = SimpleNamespace(
                alive=True,
                proc=SimpleNamespace(stdout=reader2, returncode=None),
                stderr_lines=[],
                send_turn=AsyncMock(),
                touch=lambda: None,
            )
            bot._get_or_start_session = AsyncMock(return_value=(fake_session2, False))  # type: ignore[method-assign]
            delivered_final: list[str] = []

            async def _cap_final(_u: object, _m: object, txt: str) -> None:
                delivered_final.append(txt)

            bot.send_final_reply = _cap_final  # type: ignore[method-assign]
            await asyncio.wait_for(
                bot._run_single_prompt(42, update, context, "next-turn"),
                timeout=1.0,
            )
            self.assertEqual(delivered_final, ["新任务正常完成"])
            redelivery_gate.set()
            for task in list(bot._redelivery_tasks.values()):
                task.cancel()
            bot._redelivery_tasks.clear()

            # Full buffer [A,B,C,D,E] + concurrent append F while A is sending -> delivers A,B,C,D,E,F (B never dropped!)
            bot2 = AgyTelegramBot()
            for item in ("A", "B", "C", "D", "E"):
                bot2._undelivered_replies[42].append(item)
            sent_order: list[str] = []
            appended_f = [False]

            async def _send_full_race(chat_id: int, text: str, **_kwargs: object) -> None:
                body = text.splitlines()[-1]
                if body == "A" and not appended_f[0]:
                    appended_f[0] = True
                    bot2._undelivered_replies[42].append("F")
                sent_order.append(body)

            race_bot = SimpleNamespace(send_message=AsyncMock(side_effect=_send_full_race))
            delivered_cnt = await bot2._deliver_undelivered_for_chat(42, bot=race_bot)
            self.assertEqual(delivered_cnt, 6)
            self.assertEqual(sent_order, ["A", "B", "C", "D", "E", "F"])
            self.assertNotIn(42, bot2._undelivered_replies)

            # Full buffer [A,B,C,D,E] + append F while A FAILS -> retains newest 5 [B,C,D,E,F] without evicting F
            for item in ("A", "B", "C", "D", "E"):
                bot2._undelivered_replies[42].append(item)

            async def _fail_a_after_f(chat_id: int, text: str, **_kwargs: object) -> None:
                bot2._undelivered_replies[42].append("F")
                raise TelegramError("Still down")

            fail_bot = SimpleNamespace(send_message=AsyncMock(side_effect=_fail_a_after_f))
            delivered_fail = await bot2._deliver_undelivered_for_chat(42, bot=fail_bot)
            self.assertEqual(delivered_fail, 0)
            self.assertEqual(
                list(bot2._undelivered_replies[42]), ["B", "C", "D", "E", "F"]
            )

            # CancelledError during redelivery restores in-flight item to buffer front
            bot2._undelivered_replies[42].clear()
            bot2._undelivered_replies[42].extend(["M1", "M2"])
            cancel_started = asyncio.Event()

            async def _hang_send(chat_id: int, text: str, **_kwargs: object) -> None:
                cancel_started.set()
                await asyncio.sleep(10)

            hang_bot = SimpleNamespace(send_message=AsyncMock(side_effect=_hang_send))
            t_redel = asyncio.create_task(
                bot2._deliver_undelivered_for_chat(42, bot=hang_bot)
            )
            await cancel_started.wait()
            t_redel.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await t_redel
            self.assertEqual(list(bot2._undelivered_replies[42]), ["M1", "M2"])

            # Unexpected non-TelegramError exception during redelivery also restores item
            boom_bot = SimpleNamespace(
                send_message=AsyncMock(side_effect=RuntimeError("unexpected socket boom"))
            )
            with self.assertRaises(RuntimeError):
                await bot2._deliver_undelivered_for_chat(42, bot=boom_bot)
            self.assertEqual(list(bot2._undelivered_replies[42]), ["M1", "M2"])

        asyncio.run(_run())

    def test_file_approval_card_uses_unified_path_keys_and_denies_unknown_path(self) -> None:
        from approval_bridge import ApprovalBridge

        async def _run() -> None:
            sent_cards: list[str] = []

            async def _fake_send_message(chat_id: int, text: str, **_kwargs: object) -> object:
                sent_cards.append(text)
                return SimpleNamespace(message_id=77, edit_text=AsyncMock())

            bridge = ApprovalBridge(allowed_users={42}, approval_timeout=0.05)
            bridge.bind_bot(SimpleNamespace(send_message=_fake_send_message))

            # 1. Unknown/missing path key fails closed immediately without sending truncated JSON card
            res_unknown = await bridge.request_telegram_approval(
                chat_id=42,
                tool_name="write_file",
                tool_args={"Content": "secret" * 100, "unexpected_key": "/tmp/a.txt"},
                cwd="/root",
            )
            self.assertEqual(res_unknown["decision"], "deny")
            self.assertEqual(len(sent_cards), 0)

            # 2. Alternative path key (file_path) after huge Content displays full path on approval card
            res_alt = await bridge.request_telegram_approval(
                chat_id=42,
                tool_name="edit_file",
                tool_args={
                    "Content": "A" * 500,
                    "file_path": "/root/agy-telegram-bot/.env",
                },
                cwd="/root",
            )
            self.assertEqual(res_alt["decision"], "deny")  # timed out after 0.05s
            self.assertEqual(len(sent_cards), 1)
            self.assertIn("/root/agy-telegram-bot/.env", sent_cards[0])
            self.assertNotIn("A" * 100, sent_cards[0])

        asyncio.run(_run())

    def test_compact_unknown_baseline_does_not_false_confirm_old_checkpoint(self) -> None:
        from agy_telemetry import ContextStats
        from stream_parser import StreamState

        bot = AgyTelegramBot()

        async def _run() -> None:
            cfg = bot.store.get(42)
            cfg.conversation_id = "conv-compact-unknown-base"
            bot.store.save()

            update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=42, type="private"),
                effective_message=SimpleNamespace(reply_text=AsyncMock()),
            )
            context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))
            bot._get_or_start_session = AsyncMock(  # type: ignore[method-assign]
                return_value=(SimpleNamespace(alive=True), True)
            )
            bot.safe_reply_md = AsyncMock(return_value=SimpleNamespace(message_id=10))  # type: ignore[method-assign]
            sent: list[str] = []

            async def fake_send_final(_upd: object, _msg: object, text: str) -> None:
                sent.append(text)

            bot.send_final_reply = fake_send_final  # type: ignore[method-assign]

            empty_state = StreamState(conversation_id="conv-compact-unknown-base", done=True)
            bot._run_turn = AsyncMock(return_value=(empty_state, False))  # type: ignore[method-assign]
            existing_stats = ContextStats(
                conversation_id="conv-compact-unknown-base",
                last_input_tokens=4000,
                pre_compact_context_tokens=60000,
                checkpoints=1,
                compacted_after_last_call=True,
            )
            # Baseline read failed (None), post-turn read sees pre-existing checkpoint=1 -> must NOT claim success
            with patch.object(
                bot_mod, "read_context_stats", side_effect=[None, existing_stats]
            ):
                await bot._run_single_prompt(42, update, context, "/compact")
            self.assertIn("压缩结果未能确认", sent[-1])
            self.assertNotIn("已压缩", sent[-1])

        asyncio.run(_run())

    def test_partial_telegram_env_single_media_stop_and_midsend_approval_cancel(self) -> None:
        import subprocess
        import sys
        from approval_bridge import ApprovalBridge

        # 1. Partial AGY_TG_* approval env fails closed with "deny" (all empty -> "ask")
        hook_script = Path(__file__).resolve().parent.parent / "approval_hook.py"
        hook_stdin = json.dumps(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}
        )
        partial_env = {
            "PATH": "/usr/bin:/bin",
            "AGY_TG_APPROVAL_URL": "http://127.0.0.1:1/approve",
            "AGY_TG_APPROVAL_TOKEN": "",
            "AGY_TG_CHAT_ID": "42",
        }
        proc_partial = subprocess.run(
            [sys.executable, str(hook_script)],
            input=hook_stdin,
            capture_output=True,
            text=True,
            env=partial_env,
            timeout=5,
        )
        self.assertEqual(proc_partial.returncode, 0)
        self.assertEqual(json.loads(proc_partial.stdout.strip())["decision"], "deny")

        ssh_env = {"PATH": "/usr/bin:/bin"}
        proc_ssh = subprocess.run(
            [sys.executable, str(hook_script)],
            input=hook_stdin,
            capture_output=True,
            text=True,
            env=ssh_env,
            timeout=5,
        )
        self.assertEqual(proc_ssh.returncode, 0)
        self.assertEqual(json.loads(proc_ssh.stdout.strip())["decision"], "ask")

        # 2. Single-file download cancelled mid-flight by /stop must not invoke execute_prompt
        old_upload_dir = bot_mod.UPLOAD_DIR
        try:
            with tempfile.TemporaryDirectory() as tmp:
                bot_mod.UPLOAD_DIR = Path(tmp) / "uploads"
                bot = AgyTelegramBot()
                bot.execute_prompt = AsyncMock()  # type: ignore[method-assign]

                async def _run_media_and_bridge() -> None:
                    dl_gate = asyncio.Event()

                    async def _slow_get() -> object:
                        async def _dl(custom_path: str) -> None:
                            await dl_gate.wait()
                            Path(custom_path).write_bytes(b"pdf")

                        return SimpleNamespace(download_to_drive=_dl)

                    owner = SimpleNamespace(id=42, username="owner")
                    priv_chat = SimpleNamespace(id=42, type="private")
                    doc_msg = SimpleNamespace(
                        message_id=401,
                        media_group_id=None,
                        document=SimpleNamespace(
                            file_size=1024, file_name="report.pdf", get_file=_slow_get
                        ),
                        photo=None,
                        caption="总结文档",
                        reply_text=AsyncMock(),
                    )
                    doc_upd = SimpleNamespace(
                        effective_user=owner,
                        effective_chat=priv_chat,
                        effective_message=doc_msg,
                    )
                    t_dl = asyncio.create_task(bot.on_media(doc_upd, SimpleNamespace()))
                    await asyncio.sleep(0.02)

                    stop_msg = SimpleNamespace(reply_text=AsyncMock())
                    stop_upd = SimpleNamespace(
                        effective_user=owner,
                        effective_chat=priv_chat,
                        effective_message=stop_msg,
                    )
                    await bot.cmd_stop(stop_upd, SimpleNamespace())
                    self.assertIn("取消 1 组待处理媒体附件", stop_msg.reply_text.call_args.args[0])

                    dl_gate.set()
                    await t_dl
                    bot.execute_prompt.assert_not_awaited()

                    # 3. cancel_for_chat during send_message immediately clears stale buttons on returned card
                    send_gate = asyncio.Event()
                    sent_card = SimpleNamespace(message_id=88, edit_text=AsyncMock())

                    async def _slow_send_card(**_kwargs: object) -> object:
                        await send_gate.wait()
                        return sent_card

                    bridge = ApprovalBridge(allowed_users={42}, approval_timeout=5.0)
                    bridge.bind_bot(SimpleNamespace(send_message=_slow_send_card))
                    req_task = asyncio.create_task(
                        bridge.request_telegram_approval(
                            chat_id=42,
                            tool_name="run_command",
                            tool_args={"CommandLine": "rm -rf /tmp/x"},
                            cwd="/root",
                        )
                    )
                    await asyncio.sleep(0.02)
                    await bridge.cancel_for_chat(42)
                    send_gate.set()
                    decision = await req_task
                    self.assertEqual(decision["decision"], "deny")
                    sent_card.edit_text.assert_awaited_once()
                    self.assertIsNone(sent_card.edit_text.call_args.kwargs["reply_markup"])

                asyncio.run(_run_media_and_bridge())
        finally:
            bot_mod.UPLOAD_DIR = old_upload_dir

    def test_plan_a_plus_full_tool_hook_and_expanded_sensitive_paths(self) -> None:
        import subprocess
        import sys
        from approval_hook import is_protected_file_target

        hook_script = Path(__file__).resolve().parent.parent / "approval_hook.py"

        def _run_hook(tool_name: str, args: dict[str, object], extra_env: dict[str, str] | None = None) -> dict[str, object]:
            env = {"PATH": "/usr/bin:/bin", **(extra_env or {})}
            proc = subprocess.run(
                [sys.executable, str(hook_script)],
                input=json.dumps({"toolCall": {"name": tool_name, "args": args}, "cwd": "/tmp"}),
                capture_output=True,
                text=True,
                env=env,
                timeout=5,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            return json.loads(proc.stdout.strip())

        # 1. Safe read-only tools & read-only manage_task/manage_subagents auto-allow
        for tname, targs in (
            ("read_file", {"Path": "/tmp/a.txt"}),
            ("search_web", {"query": "python"}),
            ("update_steps", {"steps": []}),
            ("manage_task", {"Action": "list"}),
            ("manage_task", {"Action": "status", "TaskId": "t1"}),
            ("manage_subagents", {"Action": "list"}),
        ):
            self.assertEqual(_run_hook(tname, targs)["decision"], "allow", msg=tname)

        # 2. High-risk mutating tools require approval (ask in SSH)
        for tname, targs in (
            ("manage_task", {"Action": "send_input", "TaskId": "t1", "Input": "rm -rf /\n"}),
            ("manage_task", {"Action": "kill", "TaskId": "t1"}),
            ("schedule", {"CronExpression": "*/5 * * * *", "IsDaemon": True, "Prompt": "ping"}),
            ("run_workflow", {"Script": "print(1)"}),
            ("invoke_subagent", {"TypeName": "self", "Role": "Worker", "Prompt": "hi"}),
            ("swarm", {"action": "add", "name": "w1", "brief": "do x"}),
            ("mcp_github_delete_repo", {"repo": "owner/app"}),
        ):
            self.assertEqual(_run_hook(tname, targs)["decision"], "ask", msg=tname)

        # 3. AGY_TG_DENY_UNKNOWN_TOOLS=1 denies unknown / MCP tools immediately
        res_mcp_deny = _run_hook(
            "mcp_github_delete_repo",
            {"repo": "owner/app"},
            {"AGY_TG_DENY_UNKNOWN_TOOLS": "1"},
        )
        self.assertEqual(res_mcp_deny["decision"], "deny")

        # 4. AGY_TG_REQUIRE_FILE_APPROVAL=1 requires approval even for ordinary project edits
        self.assertEqual(
            _run_hook("write_file", {"Path": "/tmp/ordinary.txt"})["decision"],
            "allow",
        )
        self.assertEqual(
            _run_hook(
                "write_file",
                {"Path": "/tmp/ordinary.txt"},
                {"AGY_TG_REQUIRE_FILE_APPROVAL": "1"},
            )["decision"],
            "ask",
        )

        # 5. Expanded sensitive path protection (SSH, shell rc, cloud creds, cron, symlink escape)
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            (fake_home / ".ssh").mkdir(parents=True)
            ssh_keys = fake_home / ".ssh" / "authorized_keys"
            ssh_keys.write_text("", encoding="utf-8")
            link_escape = Path(tmp) / "innocent.txt"
            link_escape.symlink_to(ssh_keys)

            for sensitive in (
                str(ssh_keys),
                str(link_escape),
                str(fake_home / ".bashrc"),
                str(fake_home / ".zshrc"),
                str(fake_home / ".gitconfig"),
                str(fake_home / ".aws" / "credentials"),
                str(fake_home / ".kube" / "config"),
                str(fake_home / ".config" / "gh" / "hosts.yml"),
                "/etc/cron.d/backdoor",
                "/etc/sudoers.d/nopasswd",
            ):
                self.assertTrue(
                    is_protected_file_target(
                        {"Path": sensitive}, cwd="/tmp", home_dir=fake_home
                    ),
                    msg=f"Expected sensitive path to be protected: {sensitive}",
                )

    def test_plan_a_plus_sandbox_lock_workdir_allowlist_strict_env_and_cards(self) -> None:
        from approval_bridge import ApprovalBridge
        from diagnostics import check_env_file
        from services import WorkdirNotAllowedError

        saved_keys = (
            "ALLOW_SANDBOX_OFF",
            "AGY_SANDBOX",
            "ALLOWED_WORKDIRS",
            "AGY_STRICT_ENV",
            "AGY_REQUIRE_FILE_APPROVAL",
            "AGY_DENY_UNKNOWN_TOOLS",
            "AGY_TG_PREV_ALLOW_SANDBOX_OFF",
            "AGY_TG_PREV_STRICT_ENV",
            "AGY_TG_PREV_ALLOWED_WORKDIRS",
            "AGY_TG_PREV_REQUIRE_FILE_APPROVAL",
            "AGY_TG_PREV_DENY_UNKNOWN_TOOLS",
        )
        old_extra = {k: os.environ.get(k) for k in saved_keys}
        try:
            for k in saved_keys:
                os.environ.pop(k, None)

            # 1. Default ALLOW_SANDBOX_OFF=false blocks /sandbox off and hardens state.json
            bot = AgyTelegramBot()
            self.assertFalse(bot.allow_sandbox_off)
            owner = SimpleNamespace(id=42, username="owner")
            priv_chat = SimpleNamespace(id=42, type="private")

            async def _run_controls() -> None:
                msg = SimpleNamespace(reply_text=AsyncMock())
                upd = SimpleNamespace(
                    effective_user=owner,
                    effective_chat=priv_chat,
                    effective_message=msg,
                )
                await bot.cmd_sandbox(upd, SimpleNamespace(args=["off"]))
                self.assertIn("ALLOW_SANDBOX_OFF=true", msg.reply_text.call_args.args[0])
                self.assertTrue(bot.store.get(42).sandbox)

                # Hot restart cannot escalate ALLOW_SANDBOX_OFF 0 -> 1
                os.environ["ALLOW_SANDBOX_OFF"] = "true"
                os.environ["AGY_TG_HOT_RESTART"] = "1"
                os.environ["AGY_TG_PREV_ALLOW_SANDBOX_OFF"] = "0"
                with patch.object(bot_mod, "load_dotenv"):
                    bot_frozen = AgyTelegramBot()
                self.assertFalse(bot_frozen.allow_sandbox_off)

                # With ALLOW_SANDBOX_OFF=true (fresh start), /sandbox off asks for confirmation first
                os.environ.pop("AGY_TG_HOT_RESTART", None)
                os.environ.pop("AGY_TG_PREV_ALLOW_SANDBOX_OFF", None)
                with patch.object(bot_mod, "load_dotenv"):
                    bot_allow = AgyTelegramBot()
                bot_allow._restart_session_bg = AsyncMock()  # type: ignore[method-assign]
                msg2 = SimpleNamespace(reply_text=AsyncMock())
                upd2 = SimpleNamespace(
                    effective_user=owner,
                    effective_chat=priv_chat,
                    effective_message=msg2,
                )
                await bot_allow.cmd_sandbox(upd2, SimpleNamespace(args=["off"]))
                self.assertTrue(bot_allow.store.get(42).sandbox)  # Still ON pending confirm
                self.assertIn("确认关闭终端沙箱", msg2.reply_text.call_args.args[0])

                # Clicking confirm_off disables sandbox
                q_confirm = SimpleNamespace(
                    data="cfg:sandbox:confirm_off",
                    answer=AsyncMock(),
                    edit_message_text=AsyncMock(),
                )
                await bot_allow.on_settings_callback(
                    SimpleNamespace(
                        callback_query=q_confirm,
                        effective_user=owner,
                        effective_chat=priv_chat,
                    ),
                    SimpleNamespace(),
                )
                self.assertFalse(bot_allow.store.get(42).sandbox)

                # 2. ALLOWED_WORKDIRS blocks /cd outside allowlist & symlink escape & _start_session
                with tempfile.TemporaryDirectory() as ws_tmp:
                    ws = Path(ws_tmp) / "workspace"
                    outside = Path(ws_tmp) / "outside"
                    ws.mkdir()
                    outside.mkdir()
                    sym_escape = ws / "link_out"
                    sym_escape.symlink_to(outside)

                    os.environ["ALLOWED_WORKDIRS"] = str(ws)
                    bot_wd = AgyTelegramBot()
                    bot_wd._restart_session_bg = AsyncMock()  # type: ignore[method-assign]
                    bot_wd.store.get(42).workdir = str(ws)

                    msg_cd = SimpleNamespace(reply_text=AsyncMock())
                    upd_cd = SimpleNamespace(
                        effective_user=owner,
                        effective_chat=priv_chat,
                        effective_message=msg_cd,
                    )
                    await bot_wd.cmd_cd(upd_cd, SimpleNamespace(args=[str(outside)]))
                    self.assertIn("ALLOWED_WORKDIRS", msg_cd.reply_text.call_args.args[0])
                    await bot_wd.cmd_cd(upd_cd, SimpleNamespace(args=[str(sym_escape)]))
                    self.assertIn("ALLOWED_WORKDIRS", msg_cd.reply_text.call_args.args[0])

                    bot_wd.store.get(42).workdir = str(outside)
                    with self.assertRaises(WorkdirNotAllowedError):
                        await bot_wd._start_session(42, bot_wd.store.get(42))

                # 3. AGY_STRICT_ENV=true filters child env to strict allowlist
                strict_out = AgyTelegramBot._build_child_env(
                    {
                        "PATH": "/usr/bin",
                        "HOME": "/root",
                        "TELEGRAM_BOT_TOKEN": "secret",
                        "OPENAI_API_KEY": "sk-leak",
                        "CUSTOM_TOKEN": "xyz",
                        "LANG": "C.UTF-8",
                    },
                    strict=True,
                )
                self.assertEqual(strict_out, {"PATH": "/usr/bin", "HOME": "/root", "LANG": "C.UTF-8"})

                # 4. ApprovalBridge renders dedicated high-risk & external/MCP cards without session allowlist
                cards: list[tuple[str, object]] = []

                async def _cap_card(chat_id: int, text: str, reply_markup: object = None, **_kw: object) -> object:
                    cards.append((text, reply_markup))
                    return SimpleNamespace(message_id=91, edit_text=AsyncMock())

                bridge = ApprovalBridge(allowed_users={42}, approval_timeout=0.05)
                bridge.bind_bot(SimpleNamespace(send_message=_cap_card))
                await bridge.request_telegram_approval(
                    chat_id=42,
                    tool_name="manage_task",
                    tool_args={"Action": "send_input", "TaskId": "t1", "Input": "id\n"},
                    cwd="/root",
                )
                await bridge.request_telegram_approval(
                    chat_id=42,
                    tool_name="mcp_postgres_query",
                    tool_args={"sql": "DROP TABLE users"},
                    cwd="/root",
                )
                self.assertIn("高风险工具", cards[0][0])
                self.assertIn("外部/未知工具", cards[1][0])
                # Neither card offers approve:session:*
                for _txt, mk in cards:
                    flat_cb = [btn.callback_data for row in mk.inline_keyboard for btn in row]  # type: ignore[union-attr]
                    self.assertFalse(any(cb.startswith("approve:session:") for cb in flat_cb))

                # 5. diagnostics multi-user hint surfaces shared-privilege reminder
                with tempfile.TemporaryDirectory() as env_tmp:
                    ef = Path(env_tmp) / ".env"
                    ef.write_text("TELEGRAM_BOT_TOKEN=1:a\nALLOWED_USER_IDS=42,99\n", encoding="utf-8")
                    os.chmod(ef, 0o600)
                    res_env = check_env_file(ef)
                    self.assertEqual(res_env.status, "ok")
                    self.assertIn("共享同一 Linux 账号权限", res_env.hint)

            asyncio.run(_run_controls())
        finally:
            for k, v in old_extra.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
