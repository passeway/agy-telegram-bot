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


class TestStreamParser(unittest.TestCase):
    def test_native_agy_stream_json_events(self) -> None:
        """Test exact NDJSON format emitted by local `agy --output-format stream-json`."""
        state = StreamState()
        lines = [
            "warning: --mode auto is not available for this account; continuing in the default mode.",
            json.dumps({
                "event": "init",
                "conversation_id": "4f49a94a-a8dc-4f98-a7df-93e3b92597fd",
                "init": {"cwd": "/root", "permission_mode": "request-review"},
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "4f49a94a-a8dc-4f98-a7df-93e3b92597fd",
                    "step_index": 0,
                    "state": "DONE",
                    "step_type": "user_input",
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "4f49a94a-a8dc-4f98-a7df-93e3b92597fd",
                    "step_index": 1,
                    "state": "ACTIVE",
                    "step_type": "run_command",
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "4f49a94a-a8dc-4f98-a7df-93e3b92597fd",
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "run_command",
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "4f49a94a-a8dc-4f98-a7df-93e3b92597fd",
                    "step_index": 2,
                    "state": "ACTIVE",
                    "step_type": "agent_response",
                    "text_delta": "Hello",
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "4f49a94a-a8dc-4f98-a7df-93e3b92597fd",
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": " World\n",
                },
            }),
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": "4f49a94a-a8dc-4f98-a7df-93e3b92597fd",
                    "status": "SUCCESS",
                    "response": "Hello World\n",
                },
            }),
        ]
        for line in lines:
            state.feed_line(line)

        self.assertEqual(state.conversation_id, "4f49a94a-a8dc-4f98-a7df-93e3b92597fd")
        self.assertEqual(state.tool_history, ["run_command"])
        self.assertIsNone(state.active_tool)
        self.assertTrue(state.done)
        self.assertEqual(state.final_text(), "Hello World")

    def test_type_based_stream_compat(self) -> None:
        state = StreamState()
        state.feed_line(json.dumps({"type": "init", "session_id": "conv-123"}))
        state.feed_line(json.dumps({"type": "tool_use", "tool_name": "read_file", "tool_id": "t1"}))
        # Tool calls hidden by default, shown when verbose=True
        self.assertEqual(state.progress_preview(verbose=False), "")
        self.assertIn("read_file", state.progress_preview(verbose=True))
        state.feed_line(json.dumps({"type": "tool_result", "tool_id": "t1", "status": "success"}))
        state.feed_line(json.dumps({"type": "assistant", "delta": True, "text": "All good."}))
        self.assertEqual(state.progress_preview(verbose=False), "All good.")
        self.assertIn("read_file", state.progress_preview(verbose=True))
        self.assertIn("All good.", state.progress_preview(verbose=True))
        state.feed_line(json.dumps({"type": "result", "status": "success", "response": "All good."}))

        self.assertEqual(state.conversation_id, "conv-123")
        self.assertEqual(state.tool_history, ["read_file"])
        self.assertEqual(state.final_text(), "All good.")

    def test_non_json_fallback(self) -> None:
        state = StreamState()
        state.feed_line("plain output line")
        self.assertEqual(state.final_text(), "plain output line")


class TestBotHelpers(unittest.TestCase):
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

    def test_state_store_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            defaults = ChatConfig(workdir="/root", mode="accept-edits", sandbox=True)
            store = BotStateStore(state_path, defaults)
            cfg = store.get(10001)
            cfg.conversation_id = "abc-999"
            cfg.workdir = "/tmp"
            cfg.verbose = True
            store.save()

            store2 = BotStateStore(state_path, defaults)
            loaded = store2.get(10001)
            self.assertEqual(loaded.conversation_id, "abc-999")
            self.assertEqual(loaded.workdir, "/tmp")
            self.assertTrue(loaded.verbose)

    def test_load_dotenv_and_cmd_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text('TEST_KEY_AGY="hello_world"\n', encoding="utf-8")
            os.environ.pop("TEST_KEY_AGY", None)
            load_dotenv(env_path)
            self.assertEqual(os.environ.get("TEST_KEY_AGY"), "hello_world")
            os.environ.pop("TEST_KEY_AGY", None)

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()
            cfg = ChatConfig(
                conversation_id="conv-1",
                workdir="/root",
                model="flash",
                mode="accept-edits",
                sandbox=True,
                skip_permissions=False,
            )
            cmd = bot.build_agy_cmd(cfg, extra_dirs=["/tmp/uploads"])
            self.assertIn("--input-format", cmd)
            self.assertIn("--output-format", cmd)
            self.assertIn("stream-json", cmd)
            self.assertIn("-r", cmd)
            self.assertIn("conv-1", cmd)
            self.assertIn("--add-dir", cmd)
            self.assertIn("/tmp/uploads", cmd)
            self.assertIn("--sandbox", cmd)
            self.assertIn("--mode", cmd)
        finally:
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users

    def test_parse_agy_models_output(self) -> None:
        json_out = json.dumps(
            [
                {"slug": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
                {"slug": "gemini-4-carbon-high", "display_name": "Gemini 4 Carbon (High)"},
            ]
        )
        self.assertEqual(
            parse_agy_models_output(json_out),
            [
                ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
                ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
            ],
        )

        table_out = (
            "SLUG                   NAME                    DEFAULT\n"
            "------------------------------------------------------\n"
            "gemini-4-neon-high     Gemini 4 Neon (High)    *\n"
            "gemini-4-neon-low      Gemini 4 Neon (Low)\n"
        )
        self.assertEqual(
            parse_agy_models_output(table_out),
            [
                ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
                ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
            ],
        )

        bullet_out = (
            "Available models:\n"
            "* gemini-4-neon-high - Gemini 4 Neon (High)\n"
            "  Gemini 4 Carbon (High) (gemini-4-carbon-high)\n"
        )
        self.assertEqual(
            parse_agy_models_output(bullet_out),
            [
                ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
                ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
            ],
        )

    def test_parse_env_models(self) -> None:
        self.assertEqual(
            parse_env_models("gemini-4-neon-high=Neon High, gemini-4-carbon-high"),
            [
                ("gemini-4-neon-high", "Neon High"),
                ("gemini-4-carbon-high", "gemini-4-carbon-high"),
            ],
        )

    def test_format_agy_usage_output(self) -> None:
        sample = json.dumps(
            {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon",
                                "buckets": [
                                    {
                                        "window": "weekly",
                                        "remaining_fraction": 0.82,
                                        "reset_time": "2026-12-10T00:51:15Z",
                                    },
                                    {
                                        "window": "5h",
                                        "remaining_fraction": 0.86,
                                        "reset_time": "2026-12-04T18:20:38Z",
                                    },
                                ],
                            },
                            {
                                "name": "Claude and GPT models",
                                "description": "Models within this group: Claude Opus 5.5",
                                "buckets": [
                                    {
                                        "window": "weekly",
                                        "remaining_fraction": 0,
                                        "reset_time": "2026-12-10T15:30:08Z",
                                    },
                                    {
                                        "window": "5h",
                                        "disabled": True,
                                        "remaining_fraction": 1,
                                    },
                                ],
                            },
                        ]
                    },
                },
            }
        )
        fixed_now = datetime(2026, 12, 4, 14, 15, 0, tzinfo=timezone.utc)
        rendered = format_agy_usage_output(sample, now=fixed_now)
        self.assertIn("Gemini Models", rendered)
        self.assertIn("82%", rendered)
        self.assertIn("86%", rendered)
        self.assertIn("Claude and GPT models", rendered)
        self.assertIn("0%", rendered)
        self.assertIn("暂不可用", rendered)
        self.assertIn("4小时5分钟后重置", rendered)

        credits_json = json.dumps(
            {
                "status": "SUCCESS",
                "command": {
                    "name": "credits",
                    "data": {
                        "remaining_credits": 42,
                        "upgrade_uri": "https://antigravity.google/g1-upgrade",
                    },
                },
            }
        )
        cinfo = parse_agy_credits_output(credits_json)
        self.assertTrue(cinfo.logged_in)
        self.assertEqual(cinfo.remaining_credits, 42)
        self.assertEqual(format_credits_value(cinfo.remaining_credits), "42")
        self.assertIn("g1-upgrade", cinfo.upgrade_uri)

        rendered_with_credits = format_agy_usage_output(
            sample,
            now=fixed_now,
            credits_info=cinfo,
        )
        self.assertIn("<b>AI Credits</b>  <code>42</code>", rendered_with_credits)
        self.assertIn("https://antigravity.google/g1-upgrade", rendered_with_credits)

    def test_approval_command_key(self) -> None:
        self.assertEqual(approval_command_key("free -h"), "free")
        self.assertEqual(approval_command_key("/usr/bin/df -h"), "df")
        self.assertEqual(approval_command_key("git status -s"), "git status")
        self.assertEqual(approval_command_key("systemctl status agy-telegram-bot"), "systemctl status")
        self.assertIsNone(approval_command_key("free -h && rm -rf /tmp/x"))
        self.assertIsNone(approval_command_key("df -h | grep /"))
        self.assertIsNone(approval_command_key("bash -c 'free -h'"))
        self.assertIsNone(approval_command_key("python3 -c 'print(1)'"))
        self.assertIsNone(approval_command_key("free -h", bypass_sandbox=True))

    def test_context_stats_and_formatting(self) -> None:
        self.assertEqual(format_tokens(512), "512")
        self.assertEqual(format_tokens(161_224), "161.2K")
        self.assertEqual(format_tokens(1_048_576), "1M")
        self.assertEqual(estimate_context_window("gemini-4-neon-high"), 1_048_576)
        self.assertEqual(estimate_context_window("claude-opus-5-5"), 200_000)

        with tempfile.TemporaryDirectory() as tmp:
            brain_dir = Path(tmp)
            cid = "test-conv-123"
            log_dir = brain_dir / cid / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            transcript = log_dir / "transcript.jsonl"
            transcript.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "USER_INPUT", "content": "hi"}),
                        json.dumps(
                            {
                                "type": "PLANNER_RESPONSE",
                                "model": "gemini-4-neon-high",
                                "input_tokens": 10000,
                                "cache_read_tokens": 0,
                                "output_tokens": 100,
                            }
                        ),
                        json.dumps({"type": "USER_INPUT", "content": "more"}),
                        json.dumps(
                            {
                                "type": "PLANNER_RESPONSE",
                                "model": "gemini-4-neon-high",
                                "input_tokens": 4000,
                                "cache_read_tokens": 156000,
                                "output_tokens": 450,
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            stats = read_context_stats(cid, brain_dir=brain_dir)
            self.assertIsNotNone(stats)
            assert stats is not None
            self.assertEqual(stats.user_turns, 2)
            self.assertEqual(stats.model_calls, 2)
            self.assertEqual(stats.context_tokens, 160000)
            self.assertAlmostEqual(stats.cache_hit_ratio, 156000 / 160000)
            self.assertEqual(stats.last_model, "gemini-4-neon-high")

            cfg = ChatConfig(conversation_id=cid, workdir="/root")
            report = format_context_report(cfg, stats)
            self.assertIn("160.0K / 1M", report)
            self.assertIn("缓存命中 98%", report)
            self.assertIn("gemini-4-neon-high", report)

            st = StreamState()
            st.feed_line(
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "response": "ok",
                            "duration_seconds": 2.34,
                            "usage": {"input_tokens": 4000, "cache_read_tokens": 156000},
                        },
                    }
                )
            )
            self.assertEqual(st.duration_seconds, 2.34)
            footer = format_turn_footer(stats, st)
            self.assertIn("上下文 160.0K/1M", footer)
            self.assertIn("缓存 98%", footer)
            self.assertIn("耗时 2.3s", footer)

            # Append a compaction CHECKPOINT and verify post-compact telemetry
            with transcript.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "CHECKPOINT",
                            "source": "SYSTEM",
                            "input_tokens": 2000,
                            "cache_read_tokens": 160000,
                            "output_tokens": 4200,
                            "content": "# Resuming from a compaction\nSummary...",
                        }
                    )
                    + "\n"
                )
            compact_stats = read_context_stats(cid, brain_dir=brain_dir)
            self.assertIsNotNone(compact_stats)
            assert compact_stats is not None
            self.assertEqual(compact_stats.checkpoints, 1)
            self.assertTrue(compact_stats.compacted_after_last_call)
            self.assertEqual(compact_stats.pre_compact_context_tokens, 160000)
            self.assertEqual(compact_stats.context_tokens, 4200)

            compact_report = format_context_report(cfg, compact_stats)
            self.assertIn("已压缩检查点", compact_report)
            self.assertIn("160.0K", compact_report)
            self.assertIn("~4.2K", compact_report)
            self.assertIn("1</b> 次压缩", compact_report)

            compact_footer = format_turn_footer(compact_stats, st)
            self.assertIn("已压缩 160.0K → ~4.2K", compact_footer)

            # Next turn after compaction updates exact context tokens
            with transcript.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "model": "gemini-4-neon-high",
                            "input_tokens": 14500,
                            "cache_read_tokens": 0,
                            "output_tokens": 320,
                        }
                    )
                    + "\n"
                )
            after_stats = read_context_stats(cid, brain_dir=brain_dir)
            assert after_stats is not None
            self.assertFalse(after_stats.compacted_after_last_call)
            self.assertEqual(after_stats.checkpoints, 1)
            self.assertEqual(after_stats.context_tokens, 14500)

            # StreamState bare /compact checkpoint handling
            compact_stream = StreamState()
            compact_stream.feed_line(
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {"step_type": "checkpoint", "state": "ACTIVE"},
                    }
                )
            )
            self.assertIn("正在压缩", compact_stream.progress_preview(verbose=False))
            compact_stream.feed_line(
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {"step_type": "checkpoint", "state": "DONE"},
                    }
                )
            )
            compact_stream.feed_line(
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": ""}})
            )
            self.assertIn("已压缩", compact_stream.final_text())

    def test_markdown_to_telegram_html(self) -> None:
        sample = (
            "## 总览\n\n"
            "### 重启步骤\n\n"
            "编辑了 [bot.py](file:///path/to/agy-telegram-bot/bot.py#L10) 和 `state.json`。\n\n"
            "```bash\n"
            "systemctl restart agy-telegram-bot\n"
            "echo \"a < b && c > d\"\n"
            "```\n\n"
            "- **第一项**：*斜体*\n"
            "> 引用提示\n"
            "详情见 [官方文档](https://antigravity.google/docs)\n\n"
            "| 命令 | 说明 |\n"
            "| --- | --- |\n"
            "| /status | 查看状态 |\n"
        )
        rendered = markdown_to_telegram_html(sample)
        self.assertIn("▎<b>总览</b>", rendered)
        self.assertIn("▸ <b>重启步骤</b>", rendered)
        self.assertIn("<code>bot.py</code>", rendered)
        self.assertIn("<code>state.json</code>", rendered)
        self.assertIn(
            '<pre><code class="language-bash">systemctl restart agy-telegram-bot\n'
            'echo "a &lt; b &amp;&amp; c &gt; d"</code></pre>',
            rendered,
        )
        self.assertIn("· <b>第一项</b>：<i>斜体</i>", rendered)
        self.assertIn("<blockquote>引用提示</blockquote>", rendered)
        self.assertIn("<blockquote>· <b>/status</b> — 查看状态</blockquote>", rendered)
        self.assertIn('<a href="https://antigravity.google/docs">官方文档</a>', rendered)

    def test_split_markdown_chunks_preserves_fences(self) -> None:
        big_code = "```bash\n" + "\n".join(f"echo line_{i}" for i in range(40)) + "\n```"
        chunks = split_markdown_chunks(big_code, max_len=150)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertTrue(chunk.startswith("```bash\n"))
            self.assertTrue(chunk.endswith("\n```"))
            rendered = markdown_to_telegram_html(chunk)
            self.assertIn('<pre><code class="language-bash">', rendered)
            self.assertIn("</code></pre>", rendered)

    def test_list_recent_sessions_and_resume_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain_dir = Path(tmp)
            for idx, (cid, req) in enumerate(
                [("conv-aaa-1111", "排查 nginx 报错"), ("conv-bbb-2222", "优化 Telegram 卡片")]
            ):
                log_dir = brain_dir / cid / ".system_generated" / "logs"
                log_dir.mkdir(parents=True)
                transcript = log_dir / "transcript.jsonl"
                transcript.write_text(
                    "\n".join(
                        [
                            json.dumps(
                                {
                                    "type": "USER_INPUT",
                                    "content": f"<USER_REQUEST>\n{req}\n</USER_REQUEST>",
                                }
                            ),
                            json.dumps(
                                {
                                    "type": "PLANNER_RESPONSE",
                                    "model": "gemini-4-neon-high",
                                    "input_tokens": 5000,
                                    "cache_read_tokens": 20000,
                                    "output_tokens": 300,
                                }
                            ),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                os.utime(transcript, (1700000000 + idx * 60, 1700000000 + idx * 60))

            sessions = list_recent_sessions(limit=5, brain_dir=brain_dir)
            self.assertEqual(len(sessions), 2)
            self.assertEqual(sessions[0].conversation_id, "conv-bbb-2222")
            self.assertEqual(sessions[0].last_prompt, "优化 Telegram 卡片")
            self.assertEqual(sessions[0].context_tokens, 25000)

            cfg = ChatConfig(conversation_id="conv-bbb-2222")
            report = format_resume_report(cfg, sessions)
            self.assertIn("历史会话列表", report)
            self.assertIn("优化 Telegram 卡片", report)
            self.assertIn("排查 nginx 报错", report)
            self.assertIn("25.0K", report)

    def test_markdown_math_and_globs_not_italicized(self) -> None:
        rendered = markdown_to_telegram_html("计算 2*3 + 4*5 以及 /root/*.py/*.js，但保留 *真正斜体*。")
        self.assertIn("2*3 + 4*5", rendered)
        self.assertIn("/root/*.py/*.js", rendered)
        self.assertIn("<i>真正斜体</i>", rendered)

    def test_readline_safe_handles_oversized_lines(self) -> None:
        async def _check() -> None:
            reader = asyncio.StreamReader(limit=64)
            long_line = (b"x" * 250) + b"\nshort\n"
            reader.feed_data(long_line)
            reader.feed_eof()
            first = await _readline_safe(reader)
            second = await _readline_safe(reader)
            eof = await _readline_safe(reader)
            self.assertEqual(first, b"x" * 250 + b"\n")
            self.assertEqual(second, b"short\n")
            self.assertEqual(eof, b"")

        asyncio.run(_check())

    def test_state_store_corrupt_key_resilience_and_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "not_an_int": {"workdir": "/bad"},
                        "8888": {"workdir": "/good", "verbose": True},
                    }
                ),
                encoding="utf-8",
            )
            store = BotStateStore(state_path, ChatConfig(workdir="/default"))
            self.assertIn(8888, store.chats)
            self.assertEqual(store.get(8888).workdir, "/good")
            self.assertTrue(store.get(8888).verbose)

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()
            self.assertIsNone(bot._preflight_syntax_check())
        finally:
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users

    def test_group_models_by_family_and_effort(self) -> None:
        raw_models = [
            ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
            ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
            ("gemini-4-carbon-xhigh", "Gemini 4 Carbon (Extra High)"),
            ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
            ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
            ("claude-opus-5-5", "Claude Opus 5.5"),
        ]
        families = group_models_by_family(raw_models)
        self.assertEqual(len(families), 3)

        neon = families[0]
        self.assertEqual(neon.name, "Gemini 4 Neon")
        self.assertFalse(neon.uses_effort_flag)
        self.assertEqual([v.tier for v in neon.variants], ["low", "high"])

        carbon = families[1]
        self.assertEqual(carbon.name, "Gemini 4 Carbon")
        self.assertEqual([v.tier for v in carbon.variants], ["medium", "high", "xhigh"])

        opus = families[2]
        self.assertEqual(opus.name, "Claude Opus 5.5")
        self.assertTrue(opus.uses_effort_flag)

        self.assertTrue(has_explicit_effort_suffix("gemini-4-neon-high"))
        self.assertFalse(has_explicit_effort_suffix("claude-opus-5-5"))

    def test_state_lock_file_and_subcommand_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            store = BotStateStore(state_path, ChatConfig(workdir="/root"))
            store.get(12345).model = "gemini-4-neon-high"
            store.save()
            self.assertTrue(state_path.is_file())
            self.assertTrue((Path(tmp) / "state.json.lock").is_file())
            self.assertFalse((Path(tmp) / "state.tmp").exists())

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()
            bot.agy_bin = "/bin/sleep"

            async def _check_timeout() -> tuple[int, str, str]:
                return await bot._run_agy_subcommand("5", [], "timed out", timeout=0.15)

            rc, out, err = asyncio.run(_check_timeout())
            self.assertEqual(rc, -1)
            self.assertEqual(out, "")
            self.assertEqual(err, "timed out")
        finally:
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users

    def test_approval_hook_stdlib_passthrough(self) -> None:
        import subprocess
        import sys

        hook_path = Path(__file__).resolve().parent / "approval_hook.py"
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("AGY_TG_")
        }
        proc = subprocess.run(
            [sys.executable, str(hook_path)],
            input="{}",
            capture_output=True,
            text=True,
            env=clean_env,
            timeout=5,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout.strip()), {"decision": "ask"})

        skip_env = dict(clean_env, AGY_TG_SKIP_PERMS="1")
        proc_skip = subprocess.run(
            [sys.executable, str(hook_path)],
            input="{}",
            capture_output=True,
            text=True,
            env=skip_env,
            timeout=5,
        )
        self.assertEqual(proc_skip.returncode, 0)
        self.assertEqual(json.loads(proc_skip.stdout.strip()), {"decision": "allow"})

    def test_hooks_json_shell_fast_passthrough_and_mode_gate(self) -> None:
        import subprocess
        from bot import AgyTelegramBot
        from session_runtime import ChatConfig

        hooks_path = Path(__file__).resolve().parent / "hooks.json"
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        pre_rules = data["telegram-approval"]["PreToolUse"]
        self.assertEqual(len(pre_rules), 2)
        self.assertEqual(pre_rules[0]["matcher"], "run_command")
        self.assertEqual(pre_rules[1]["matcher"], "write_file|edit_file")
        run_cmd = pre_rules[0]["hooks"][0]["command"]
        edit_cmd = pre_rules[1]["hooks"][0]["command"]
        self.assertIn("AGY_TG_APPROVAL_URL", run_cmd)
        self.assertIn("AGY_TG_APPROVAL_URL", edit_cmd)

        # Outside bot (no AGY_TG_APPROVAL_URL), run_command returns "ask" while
        # write_file|edit_file fallback returns "allow" without failing open.
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("AGY_TG_")
        }
        proc_run = subprocess.run(
            ["/bin/sh", "-c", run_cmd],
            input="{}",
            capture_output=True,
            text=True,
            env=clean_env,
            timeout=5,
        )
        self.assertEqual(proc_run.returncode, 0)
        self.assertEqual(json.loads(proc_run.stdout.strip()), {"decision": "ask"})

        proc_edit = subprocess.run(
            ["/bin/sh", "-c", edit_cmd],
            input="{}",
            capture_output=True,
            text=True,
            env=clean_env,
            timeout=5,
        )
        self.assertEqual(proc_edit.returncode, 0)
        self.assertEqual(json.loads(proc_edit.stdout.strip()), {"decision": "allow"})

        # Mode gate: only accept-edits / auto without skip_permissions enable approval.
        self.assertTrue(
            AgyTelegramBot.should_enable_approval(
                ChatConfig(mode="accept-edits", skip_permissions=False)
            )
        )
        self.assertTrue(
            AgyTelegramBot.should_enable_approval(
                ChatConfig(mode="auto", skip_permissions=False)
            )
        )
        self.assertFalse(
            AgyTelegramBot.should_enable_approval(
                ChatConfig(mode="plan", skip_permissions=False)
            )
        )
        self.assertFalse(
            AgyTelegramBot.should_enable_approval(
                ChatConfig(mode="accept-edits", skip_permissions=True)
            )
        )
        self.assertFalse(
            AgyTelegramBot.should_enable_approval(
                ChatConfig(mode="unknown", skip_permissions=False)
            )
        )

    def test_conversation_id_and_upload_filename_validation(self) -> None:
        self.assertTrue(is_valid_conversation_id("24fd8873-2f37-495f-a8ee-0be84d76b2ac"))
        self.assertTrue(is_valid_conversation_id("conv_01.test"))
        self.assertFalse(is_valid_conversation_id("--dangerously-skip-permissions"))
        self.assertFalse(is_valid_conversation_id("../etc/passwd"))
        self.assertFalse(is_valid_conversation_id("a/b/c"))
        self.assertFalse(is_valid_conversation_id("abc"))
        self.assertFalse(is_valid_conversation_id("bad id with space"))

        self.assertEqual(sanitize_upload_filename("../../etc/passwd"), "passwd")
        self.assertEqual(sanitize_upload_filename("report\n\rbad:name?.pdf"), "report_bad_name_.pdf")
        self.assertEqual(sanitize_upload_filename("", fallback="doc_9"), "doc_9")
        long_name = ("a" * 200) + ".tar.gz"
        cleaned_long = sanitize_upload_filename(long_name)
        self.assertLessEqual(len(cleaned_long), 120)
        self.assertTrue(cleaned_long.endswith(".gz"))

    def test_passthrough_command_normalization(self) -> None:
        self.assertEqual(normalize_passthrough_command("/learn"), ("/learn", None))
        self.assertEqual(
            normalize_passthrough_command("/learn@my_agy_bot 记住优先用中文"),
            ("/learn 记住优先用中文", None),
        )
        self.assertEqual(
            normalize_passthrough_command("/plan 先输出架构方案"),
            ("/plan 先输出架构方案", None),
        )
        prompt, hint = normalize_passthrough_command("/exit")
        self.assertIsNone(prompt)
        self.assertIsNotNone(hint)
        prompt2, hint2 = normalize_passthrough_command("/clear@my_agy_bot")
        self.assertIsNone(prompt2)
        self.assertIn("/new", hint2 or "")
        prompt3, hint3 = normalize_passthrough_command("/logout")
        self.assertIsNone(prompt3)
        self.assertIsNotNone(hint3)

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

                # 3. Second call for same command key auto-approves without prompting again
                res2 = await asyncio.to_thread(
                    _post_approval,
                    url,
                    bridge.token,
                    42,
                    "run_command",
                    {"CommandLine": "free -m"},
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

            hook_script_real = Path(__file__).resolve().parent / "approval_hook.py"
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
