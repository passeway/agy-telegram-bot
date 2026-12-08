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



class TestBotHandlers(unittest.TestCase):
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

    def test_approval_bridge_http_and_callbacks(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        import urllib.error
        import urllib.request

        from approval_bridge import ApprovalBridge
        from approval_hook import _post_approval

        async def _run() -> None:
            bridge = ApprovalBridge(allowed_users={42}, approval_timeout=5.0)
            sent_prompts: list[tuple[str, Any]] = []

            fake_bot = SimpleNamespace()

            async def _fake_send_message(chat_id: int, text: str, parse_mode: Any = None, reply_markup: Any = None) -> Any:
                msg = SimpleNamespace(edit_text=AsyncMock())
                sent_prompts.append((text, reply_markup))
                return msg

            fake_bot.send_message = _fake_send_message
            bridge.bind_bot(fake_bot)
            url = await bridge.start()
            assert url is not None

            try:
                # 1. Wrong token rejected with 403
                bad_req = urllib.request.Request(
                    url,
                    data=b"{}",
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": "Bearer wrong-token",
                    },
                )
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    await asyncio.to_thread(opener.open, bad_req, timeout=5.0)
                self.assertEqual(ctx.exception.code, 403)

                # 2. Interactive "session" approval via real HTTP + mocked callback tap
                post_task = asyncio.create_task(
                    asyncio.to_thread(
                        _post_approval,
                        url,
                        bridge.token,
                        42,
                        "run_command",
                        {"CommandLine": "free -h"},
                        "/root",
                        "conv-1",
                    )
                )
                for _ in range(50):
                    if sent_prompts:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(len(sent_prompts), 1)
                markup = sent_prompts[0][1]
                session_cb = markup.inline_keyboard[0][1].callback_data
                self.assertTrue(session_cb.startswith("approve:session:"))

                query = SimpleNamespace(
                    data=session_cb,
                    answer=AsyncMock(),
                    edit_message_text=AsyncMock(),
                    edit_message_reply_markup=AsyncMock(),
                )
                upd = SimpleNamespace(
                    callback_query=query,
                    effective_chat=SimpleNamespace(id=42),
                    effective_user=SimpleNamespace(id=42, username="owner"),
                )
                await bridge.handle_callback(upd, lambda u: u.effective_user.id == 42)
                res1 = await post_task
                self.assertEqual(res1["decision"], "allow")
                query.answer.assert_awaited()

                # 3. Second call for exact same normalized command auto-approves without prompting again
                res2 = await asyncio.to_thread(
                    _post_approval,
                    url,
                    bridge.token,
                    42,
                    "run_command",
                    {"CommandLine": "free -h"},
                    "/root",
                    "conv-1",
                )
                self.assertEqual(res2["decision"], "allow")
                self.assertEqual(len(sent_prompts), 1)

                # 4. Interactive "deny" button
                deny_task = asyncio.create_task(
                    asyncio.to_thread(
                        _post_approval,
                        url,
                        bridge.token,
                        42,
                        "run_command",
                        {"CommandLine": "rm -rf /tmp/demo"},
                        "/root",
                        "conv-1",
                    )
                )
                for _ in range(50):
                    if len(sent_prompts) >= 2:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(len(sent_prompts), 2)
                deny_cb = sent_prompts[1][1].inline_keyboard[1][0].callback_data
                self.assertTrue(deny_cb.startswith("approve:deny:"))
                deny_query = SimpleNamespace(
                    data=deny_cb,
                    answer=AsyncMock(),
                    edit_message_text=AsyncMock(),
                    edit_message_reply_markup=AsyncMock(),
                )
                deny_upd = SimpleNamespace(
                    callback_query=deny_query,
                    effective_chat=SimpleNamespace(id=42),
                    effective_user=SimpleNamespace(id=42, username="owner"),
                )
                await bridge.handle_callback(deny_upd, lambda u: u.effective_user.id == 42)
                res3 = await deny_task
                self.assertEqual(res3["decision"], "deny")

                # 5. Stale cleanup removes expired entries
                from session_runtime import PendingApproval

                stale_fut: asyncio.Future[dict[str, str]] = (
                    asyncio.get_running_loop().create_future()
                )
                bridge.pending_approvals["stale1"] = PendingApproval(
                    request_id="stale1",
                    chat_id=42,
                    command="sleep 10",
                    cwd="/root",
                    bypass_sandbox=False,
                    allow_key="sleep",
                    future=stale_fut,
                    created_at=0.0,
                )
                self.assertEqual(bridge.cleanup_stale(max_age_secs=1.0), 1)
                self.assertTrue(stale_fut.done())
                self.assertEqual(stale_fut.result()["decision"], "deny")
            finally:
                await bridge.stop()

        asyncio.run(_run())

    def test_mock_telegram_handlers_auth_resume_and_passthrough(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()
            bot.execute_prompt = AsyncMock()  # type: ignore[method-assign]

            async def _run() -> None:
                # 1. Unauthorized user blocked silently
                unauth_msg = SimpleNamespace(text="/learn", reply_text=AsyncMock())
                unauth_upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=999, username="intruder"),
                    effective_chat=SimpleNamespace(id=999),
                    effective_message=unauth_msg,
                )
                await bot.on_passthrough_command(unauth_upd, SimpleNamespace(args=[]))
                unauth_msg.reply_text.assert_not_awaited()
                bot.execute_prompt.assert_not_awaited()

                # 2. Invalid /resume ID rejected
                bad_msg = SimpleNamespace(reply_text=AsyncMock())
                bad_upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42),
                    effective_message=bad_msg,
                )
                await bot.cmd_resume(
                    bad_upd, SimpleNamespace(args=["--dangerously-skip-permissions"])
                )
                bad_msg.reply_text.assert_awaited_once()
                self.assertIn("无效的会话 ID", bad_msg.reply_text.call_args.args[0])

                # 3. Blocked TUI command (/exit) returns friendly hint without execute_prompt
                exit_msg = SimpleNamespace(text="/exit", reply_text=AsyncMock())
                exit_upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42),
                    effective_message=exit_msg,
                )
                await bot.on_passthrough_command(exit_upd, SimpleNamespace(args=[]))
                exit_msg.reply_text.assert_awaited_once()
                self.assertIn("/new", exit_msg.reply_text.call_args.args[0])
                bot.execute_prompt.assert_not_awaited()

                # 4. Valid official slash command (/learn@mybot ...) forwarded cleanly
                learn_msg = SimpleNamespace(
                    text="/learn@mybot 记住这个规范", reply_text=AsyncMock()
                )
                learn_upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42),
                    effective_message=learn_msg,
                )
                await bot.on_passthrough_command(learn_upd, SimpleNamespace(args=[]))
                bot.execute_prompt.assert_awaited_once()
                self.assertEqual(
                    bot.execute_prompt.call_args.args[2], "/learn 记住这个规范"
                )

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

    def test_memory_snapshot_and_report_formatting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            empty_snap = read_memory_snapshot(workdir=home, home_dir=home)
            self.assertEqual(len(empty_snap.rules), 0)
            self.assertEqual(len(empty_snap.skills), 0)
            self.assertIn("暂未检测到", format_memory_report(empty_snap))

            rules_dir = home / ".agents" / "rules"
            rules_dir.mkdir(parents=True)
            (rules_dir / "memory.md").write_text(
                "---\n"
                "trigger: always_on\n"
                "description: test rule\n"
                "---\n\n"
                "# 长期记忆\n\n"
                "## 1. 沟通偏好\n- 中文精简\n\n"
                "## 2. 避坑铁律\n- 严禁内部重启\n",
                encoding="utf-8",
            )
            skill_dir = home / ".agents" / "skills" / "demo-ops"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                "---\n"
                "name: demo-ops\n"
                "description: >-\n"
                "  Runbook for demo service operations.\n"
                "---\n\n"
                "# Demo Ops\n",
                encoding="utf-8",
            )

            snap = read_memory_snapshot(workdir=home, home_dir=home)
            self.assertEqual(len(snap.rules), 1)
            self.assertEqual(snap.rules[0].name, "memory.md")
            self.assertEqual(snap.rules[0].headings, ["1. 沟通偏好", "2. 避坑铁律"])
            self.assertEqual(len(snap.skills), 1)
            self.assertEqual(snap.skills[0].name, "demo-ops")
            self.assertIn("Runbook for demo service", snap.skills[0].description)

            summary_html = format_memory_report(snap, view="summary")
            self.assertIn("长期记忆与技能库", summary_html)
            self.assertIn("1. 沟通偏好", summary_html)
            self.assertIn("demo-ops", summary_html)

            full_html = format_memory_report(snap, view="full")
            self.assertIn("长期记忆全文", full_html)
            self.assertIn("严禁内部重启", full_html)
            self.assertNotIn("trigger: always_on", full_html)

            # Heavy HTML-special-char rule body stays within 4096 limit with closed tags
            (rules_dir / "heavy.md").write_text(
                "## HTML Escape Stress\n" + ("<tag attr='1'>a && b > c</tag>\n" * 200),
                encoding="utf-8",
            )
            heavy_snap = read_memory_snapshot(workdir=home, home_dir=home)
            heavy_html = format_memory_report(heavy_snap, view="full")
            self.assertLessEqual(len(heavy_html), 4096)
            self.assertEqual(heavy_html.count("<pre><code>"), heavy_html.count("</code></pre>"))

    def test_hot_restart_dotenv_override_and_model_validation(self) -> None:
        self.assertTrue(is_valid_model_spec("gemini-4-neon-high"))
        self.assertTrue(is_valid_model_spec("provider/model:latest"))
        self.assertFalse(is_valid_model_spec("--dangerously-skip-permissions"))
        self.assertFalse(is_valid_model_spec("-h"))
        self.assertFalse(is_valid_model_spec("Gemini 4 Carbon"))
        self.assertFalse(is_valid_model_spec("../bad"))

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("TEST_HOT_RELOAD_VAR=updated_value\n", encoding="utf-8")
            os.environ["TEST_HOT_RELOAD_VAR"] = "stale_value"
            try:
                load_dotenv(env_path, override=False)
                self.assertEqual(os.environ["TEST_HOT_RELOAD_VAR"], "stale_value")
                load_dotenv(env_path, override=True)
                self.assertEqual(os.environ["TEST_HOT_RELOAD_VAR"], "updated_value")
            finally:
                os.environ.pop("TEST_HOT_RELOAD_VAR", None)

    def test_html_card_fallback_and_cmd_model_validation(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from telegram.error import BadRequest

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()
            bot._restart_session_bg = AsyncMock()  # type: ignore[method-assign]

            async def _run() -> None:
                # 1. Invalid /model flag rejected without persisting
                msg_bad = SimpleNamespace(reply_text=AsyncMock())
                upd_bad = SimpleNamespace(
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42),
                    effective_message=msg_bad,
                )
                await bot.cmd_model(upd_bad, SimpleNamespace(args=["--help"]))
                self.assertIn("无效的模型标识", msg_bad.reply_text.call_args.args[0])
                bot._restart_session_bg.assert_not_awaited()

                # 2. _reply_html_card falls back to plain text on BadRequest
                calls: list[dict[str, Any]] = []

                async def _flaky_reply(text: str, **kwargs: Any) -> str:
                    calls.append({"text": text, **kwargs})
                    if kwargs.get("parse_mode"):
                        raise BadRequest("Can't parse entities")
                    return "ok"

                upd_card = SimpleNamespace(
                    effective_message=SimpleNamespace(reply_text=_flaky_reply)
                )
                res = await bot._reply_html_card(upd_card, "▎<b>标题</b>\n正文 &amp; 内容")
                self.assertEqual(res, "ok")
                self.assertEqual(len(calls), 2)
                self.assertNotIn("<b>", calls[1]["text"])
                self.assertIn("正文 & 内容", calls[1]["text"])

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

    def test_warm_session_idle_retry_vs_midturn_crash_protection(self) -> None:
        from collections import deque
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()

            async def _fake_wait() -> int:
                return -9

            def _make_session(rc: int = -9) -> Any:
                return SimpleNamespace(
                    alive=False,
                    stderr_lines=deque(["Killed (OOM)"]),
                    proc=SimpleNamespace(returncode=rc, wait=_fake_wait),
                )

            async def _run() -> None:
                with tempfile.TemporaryDirectory() as tmp:
                    bot.store = BotStateStore(Path(tmp) / "state.json", ChatConfig(workdir=tmp))
                    bot._close_session = AsyncMock()  # type: ignore[method-assign]
                    bot.send_final_reply = AsyncMock()  # type: ignore[method-assign]

                    fake_ctx = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))
                    upd = SimpleNamespace(
                        effective_user=SimpleNamespace(id=42, username="owner"),
                        effective_chat=SimpleNamespace(id=42),
                        effective_message=SimpleNamespace(reply_text=AsyncMock()),
                    )

                    # Case A: Idle warm session EOF (zero turn activity) -> restarts once
                    s1, s2 = _make_session(0), _make_session(0)
                    bot._get_or_start_session = AsyncMock(return_value=(s1, True))  # type: ignore[method-assign]
                    bot._start_session = AsyncMock(return_value=s2)  # type: ignore[method-assign]

                    ok_state = StreamState(final_result="恢复成功", done=True)
                    bot._run_turn = AsyncMock(  # type: ignore[method-assign]
                        side_effect=[(StreamState(), True), (ok_state, False)]
                    )
                    await bot.execute_prompt(upd, fake_ctx, "你好")
                    bot._start_session.assert_awaited_once()
                    self.assertEqual(bot.send_final_reply.call_args.args[2], "恢复成功")

                    # Case B: Mid-turn crash after tool execution -> must NOT re-run prompt
                    bot._start_session.reset_mock()
                    bot.send_final_reply.reset_mock()
                    mid_state = StreamState(
                        assistant_chunks=["已完成半步修改"],
                        tool_history=["edit_file"],
                        done=False,
                    )
                    bot._get_or_start_session = AsyncMock(  # type: ignore[method-assign]
                        return_value=(_make_session(-9), True)
                    )
                    bot._run_turn = AsyncMock(return_value=(mid_state, True))  # type: ignore[method-assign]
                    await bot.execute_prompt(upd, fake_ctx, "修改配置")
                    bot._start_session.assert_not_awaited()
                    sent_text = bot.send_final_reply.call_args.args[2]
                    self.assertIn("已完成半步修改", sent_text)
                    self.assertIn("执行中途意外退出", sent_text)
                    self.assertIn("code=-9", sent_text)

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

    def test_on_media_busy_precheck_and_album_aggregation(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        import bot as bot_mod

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        old_upload_dir = bot_mod.UPLOAD_DIR
        old_debounce = bot_mod.MEDIA_GROUP_DEBOUNCE_SECS
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            with tempfile.TemporaryDirectory() as tmp:
                bot_mod.UPLOAD_DIR = Path(tmp) / "uploads"
                bot_mod.MEDIA_GROUP_DEBOUNCE_SECS = 0.05
                bot = AgyTelegramBot()
                bot.execute_prompt = AsyncMock()  # type: ignore[method-assign]

                async def _run() -> None:
                    # 1. Busy chat with full queue rejects BEFORE downloading file
                    from bot import _QueuedTurn, MAX_QUEUED_PROMPTS

                    get_file_mock = AsyncMock()
                    busy_msg = SimpleNamespace(
                        message_id=101,
                        media_group_id=None,
                        document=SimpleNamespace(
                            file_size=1024, file_name="a.txt", get_file=get_file_mock
                        ),
                        photo=None,
                        caption="看下",
                        reply_text=AsyncMock(),
                    )
                    busy_upd = SimpleNamespace(
                        effective_user=SimpleNamespace(id=42, username="owner"),
                        effective_chat=SimpleNamespace(id=42),
                        effective_message=busy_msg,
                    )
                    bot.running_chats.add(42)
                    for q_i in range(MAX_QUEUED_PROMPTS):
                        bot.pending_queues[42].append(
                            _QueuedTurn(f"q{q_i}", busy_upd, SimpleNamespace(), "x", "x")
                        )
                    try:
                        await bot.on_media(busy_upd, SimpleNamespace())
                    finally:
                        bot.running_chats.discard(42)
                        bot.pending_queues[42].clear()
                    get_file_mock.assert_not_awaited()
                    busy_msg.reply_text.assert_awaited_once()

                    # 2. Media group batches 2 photos into 1 execute_prompt call
                    async def _fake_get_file() -> Any:
                        async def _dl(custom_path: str) -> None:
                            Path(custom_path).write_bytes(b"img")

                        return SimpleNamespace(download_to_drive=_dl)

                    for mid, cap in [(201, "对比这两张截图"), (202, "")]:
                        p_msg = SimpleNamespace(
                            message_id=mid,
                            media_group_id="album-99",
                            document=None,
                            photo=[SimpleNamespace(get_file=_fake_get_file)],
                            caption=cap,
                            reply_text=AsyncMock(),
                        )
                        p_upd = SimpleNamespace(
                            effective_user=SimpleNamespace(id=42, username="owner"),
                            effective_chat=SimpleNamespace(id=42),
                            effective_message=p_msg,
                        )
                        await bot.on_media(p_upd, SimpleNamespace())

                    await asyncio.sleep(0.12)
                    bot.execute_prompt.assert_awaited_once()
                    merged_prompt = bot.execute_prompt.call_args.args[2]
                    self.assertIn("批量发送了 2 个文件", merged_prompt)
                    self.assertIn("201.jpg", merged_prompt)
                    self.assertIn("202.jpg", merged_prompt)
                    self.assertIn("对比这两张截图", merged_prompt)

                asyncio.run(_run())
        finally:
            bot_mod.UPLOAD_DIR = old_upload_dir
            bot_mod.MEDIA_GROUP_DEBOUNCE_SECS = old_debounce
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users

    def test_empty_turn_permission_denial_transcript_fallback(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        import agy_telemetry

        raw_denial = (
            'permission check failed for unsandboxed "git -C /repo push origin main": '
            "user denied permission to run command:\n"
            "git -C /repo push origin main\n"
            "Do not attempt to circumvent this denial by rephrasing the command."
        )
        old_brain = agy_telemetry.AGY_BRAIN_DIR
        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                brain_dir = Path(tmp) / "brain"
                agy_telemetry.AGY_BRAIN_DIR = brain_dir
                cid = "conv-perm-deny-1"
                log_dir = brain_dir / cid / ".system_generated" / "logs"
                log_dir.mkdir(parents=True)
                transcript = log_dir / "transcript.jsonl"
                transcript.write_text(
                    "\n".join(
                        [
                            json.dumps({"type": "USER_INPUT", "content": "push tag"}),
                            json.dumps(
                                {
                                    "type": "PLANNER_RESPONSE",
                                    "status": "DONE",
                                    "model": "gemini-4-carbon-high",
                                    "input_tokens": 1000,
                                    "output_tokens": 50,
                                }
                            ),
                            json.dumps(
                                {
                                    "type": "GENERIC",
                                    "status": "ERROR",
                                    "error": raw_denial,
                                }
                            ),
                            # Sibling parallel tool result in same batch should not erase error
                            json.dumps({"type": "GENERIC", "status": "DONE", "content": "ok"}),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )

                stats = read_context_stats(cid, brain_dir=brain_dir)
                assert stats is not None
                self.assertIn("permission check failed", stats.last_turn_error)

                st = StreamState(conversation_id=cid, saw_step_error=True, done=True)
                fallback = format_empty_turn_fallback(stats, st)
                assert fallback is not None
                self.assertIn("权限策略拦截", fallback)
                self.assertIn("```bash\ngit -C /repo push origin main\n```", fallback)
                self.assertNotIn("Do not attempt to circumvent", fallback)

                # Verify execute_prompt replaces (无输出) with the extracted block
                os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
                os.environ["ALLOWED_USER_IDS"] = "42"
                bot = AgyTelegramBot()
                bot.store = BotStateStore(
                    Path(tmp) / "state.json",
                    ChatConfig(conversation_id=cid, workdir=tmp),
                )
                bot.store.get(42).conversation_id = cid
                bot._get_or_start_session = AsyncMock(  # type: ignore[method-assign]
                    return_value=(SimpleNamespace(alive=True), True)
                )
                bot._run_turn = AsyncMock(return_value=(st, False))  # type: ignore[method-assign]
                bot.send_final_reply = AsyncMock()  # type: ignore[method-assign]

                async def _run() -> None:
                    upd = SimpleNamespace(
                        effective_user=SimpleNamespace(id=42, username="owner"),
                        effective_chat=SimpleNamespace(id=42),
                        effective_message=SimpleNamespace(reply_text=AsyncMock()),
                    )
                    ctx = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))
                    await bot.execute_prompt(upd, ctx, "v1.1.0")

                asyncio.run(_run())
                sent = bot.send_final_reply.call_args.args[2]
                self.assertNotEqual(sent, "(无输出)")
                self.assertIn("git -C /repo push origin main", sent)

                # Also appends interception block when turn had preliminary progress text
                st_partial = StreamState(
                    conversation_id=cid,
                    final_result="正在同步更新到 GitHub Release...",
                    saw_step_error=True,
                    done=True,
                )
                bot._run_turn = AsyncMock(return_value=(st_partial, False))  # type: ignore[method-assign]
                bot.send_final_reply.reset_mock()
                asyncio.run(_run())
                sent_partial = bot.send_final_reply.call_args.args[2]
                self.assertIn("正在同步更新到 GitHub Release...", sent_partial)
                self.assertIn("git -C /repo push origin main", sent_partial)

                # Verify subsequent recovery PLANNER_RESPONSE clears last_turn_error
                with transcript.open("a", encoding="utf-8") as fh:
                    fh.write(
                        json.dumps(
                            {
                                "type": "PLANNER_RESPONSE",
                                "status": "DONE",
                                "input_tokens": 1100,
                                "output_tokens": 40,
                                "content": "Recovered",
                            }
                        )
                        + "\n"
                    )
                recovered_stats = read_context_stats(cid, brain_dir=brain_dir)
                assert recovered_stats is not None
                self.assertEqual(recovered_stats.last_turn_error, "")
        finally:
            agy_telemetry.AGY_BRAIN_DIR = old_brain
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
