"""Unit tests for built-in cron scheduler (`services/scheduler.py`) and `/cron` command handlers."""

from __future__ import annotations

import asyncio
import os
import stat
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot as bot_mod
from bot import AgyTelegramBot
from services.scheduler import (
    ScheduleStore,
    cron_matches,
    describe_cron_human,
    next_run_time,
    normalize_cron_expr,
    parse_cron_add_args,
    parse_cron_expr,
)


class TestCronParserAndStore(unittest.TestCase):
    def test_cron_parser_shorthand_and_matching(self) -> None:
        self.assertEqual(normalize_cron_expr("07:30"), "30 7 * * *")
        self.assertEqual(normalize_cron_expr("7:05"), "5 7 * * *")
        self.assertEqual(normalize_cron_expr("@daily"), "0 0 * * *")
        self.assertEqual(normalize_cron_expr("*/15 9-17 * * 1-5"), "*/15 9-17 * * 1-5")

        spec = parse_cron_expr("07:30")
        self.assertTrue(cron_matches(spec, datetime(2026, 12, 31, 7, 30)))
        self.assertFalse(cron_matches(spec, datetime(2026, 12, 31, 7, 31)))
        self.assertFalse(cron_matches(spec, datetime(2026, 12, 31, 8, 30)))
        self.assertEqual(describe_cron_human(spec.expr), "每天 07:30")

        # Next run strictly after 07:30 is tomorrow 07:30
        nxt = next_run_time(spec, after=datetime(2026, 12, 30, 21, 35))
        self.assertEqual(nxt, datetime(2026, 12, 31, 7, 30))
        nxt_same = next_run_time(spec, after=datetime(2026, 12, 31, 7, 30))
        self.assertEqual(nxt_same, datetime(2027, 1, 1, 7, 30))

        # Sunday as both 0 and 7 (2026-12-27 is Sunday)
        sun_spec = parse_cron_expr("0 8 * * 7")
        self.assertTrue(cron_matches(sun_spec, datetime(2026, 12, 27, 8, 0)))
        self.assertFalse(cron_matches(sun_spec, datetime(2026, 12, 28, 8, 0)))

        # Invalid expressions fail cleanly
        for bad in ("25:00", "07:60", "* * *", "60 7 * * *", "*/0 * * * *"):
            with self.assertRaises(ValueError, msg=bad):
                parse_cron_expr(bad)

    def test_parse_cron_add_args_formats(self) -> None:
        spec1, prompt1 = parse_cron_add_args(["07:30", "查看", "常熟天气"])
        self.assertEqual(spec1.expr, "30 7 * * *")
        self.assertEqual(prompt1, "查看 常熟天气")

        spec2, prompt2 = parse_cron_add_args(["30", "7", "*", "*", "1-5", "工作日早报"])
        self.assertEqual(spec2.expr, "30 7 * * 1-5")
        self.assertEqual(prompt2, "工作日早报")

        with self.assertRaises(ValueError):
            parse_cron_add_args(["07:30"])

    def test_schedule_store_atomic_persistence_and_user_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schedules.json"
            store = ScheduleStore(path, allowed_users={42})
            job = store.add(42, "07:30", "查看常熟天气")
            self.assertTrue(path.is_file())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

            # Reloading with different allowed_users drops unauthorized chat_ids fail-closed
            reloaded_ok = ScheduleStore(path, allowed_users={42})
            self.assertEqual(len(reloaded_ok.list_for_chat(42)), 1)
            self.assertEqual(reloaded_ok.list_for_chat(42)[0].job_id, job.job_id)

            reloaded_blocked = ScheduleStore(path, allowed_users={999})
            self.assertEqual(len(reloaded_blocked.jobs), 0)

            # Toggle & remove enforce chat ownership
            self.assertIsNone(reloaded_ok.toggle(999, job.job_id))
            toggled = reloaded_ok.toggle(42, job.job_id)
            self.assertIsNotNone(toggled)
            assert toggled is not None
            self.assertFalse(toggled.enabled)
            self.assertFalse(reloaded_ok.remove(999, job.job_id))
            self.assertTrue(reloaded_ok.remove(42, job.job_id))
            self.assertEqual(len(reloaded_ok.list_for_chat(42)), 0)


class TestSchedulerBotIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._old_env = os.environ.copy()
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST_TOKEN"
        os.environ["ALLOWED_USER_IDS"] = "42"
        os.environ["AGY_WORKDIR"] = "/tmp"

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)

    def test_cron_command_callbacks_and_deduplicated_tick_execution(self) -> None:
        async def _run() -> None:
            with patch.object(bot_mod, "load_dotenv"):
                bot = AgyTelegramBot()

            sent_messages: list[str] = []

            async def _fake_send_message(chat_id: int, text: str, **_kw: object) -> object:
                sent_messages.append(text)
                return SimpleNamespace(message_id=900 + len(sent_messages))

            bot._bot_app = SimpleNamespace(bot=SimpleNamespace(send_message=_fake_send_message))
            ran_prompts: list[tuple[int, str]] = []

            async def _fake_execute_prompt(update: object, context: object, prompt: str) -> None:
                ran_prompts.append((update.effective_chat.id, prompt))  # type: ignore[attr-defined]
                await update.effective_message.reply_text("常熟今日多云 7~11℃")  # type: ignore[attr-defined]
                update._schedule_managed = True  # type: ignore[attr-defined]
                bot._scheduled_transition(update.scheduled_job_id, "ok")  # type: ignore[attr-defined]

            bot.execute_prompt = _fake_execute_prompt  # type: ignore[method-assign]

            # 1. /cron add 07:30 ...
            reply_mock = AsyncMock()
            upd = SimpleNamespace(
                effective_user=SimpleNamespace(id=42, username="owner"),
                effective_chat=SimpleNamespace(id=42, type="private"),
                effective_message=SimpleNamespace(reply_text=reply_mock),
            )
            await bot.cmd_cron(upd, SimpleNamespace(args=["add", "07:30", "查看今天常熟的天气"]))
            jobs = bot.schedule_store.list_for_chat(42)
            self.assertEqual(len(jobs), 1)
            job = jobs[0]
            self.assertEqual(job.cron, "30 7 * * *")
            self.assertIn("每天 07:30", reply_mock.await_args.args[0])

            # 2. Scheduler tick fires at 07:30 and deduplicates within the same minute
            due_dt = datetime(2026, 12, 31, 7, 30, 5)
            triggered_1 = await bot._tick_scheduler(now=due_dt)
            triggered_2 = await bot._tick_scheduler(now=datetime(2026, 12, 31, 7, 30, 40))
            self.assertEqual(triggered_1, 1)
            self.assertEqual(triggered_2, 0)
            if bot._scheduled_job_tasks:
                await asyncio.gather(*list(bot._scheduled_job_tasks))
            self.assertEqual(len(ran_prompts), 1)
            self.assertEqual(ran_prompts[0][0], 42)
            self.assertIn("查看今天常熟的天气", ran_prompts[0][1])
            self.assertEqual(sent_messages, ["常熟今日多云 7~11℃"])

            # 3. Inline callback toggle pauses job -> does not trigger next day
            q_toggle = SimpleNamespace(
                data=f"cron:toggle:{job.job_id}",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            await bot.on_cron_callback(
                SimpleNamespace(
                    callback_query=q_toggle,
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42, type="private"),
                ),
                SimpleNamespace(),
            )
            self.assertFalse(bot.schedule_store.get_for_chat(42, job.job_id).enabled)  # type: ignore[union-attr]
            triggered_paused = await bot._tick_scheduler(now=datetime(2027, 1, 1, 7, 30, 5))
            self.assertEqual(triggered_paused, 0)

            # 4. Inline callback manual run still executes cleanly
            q_run = SimpleNamespace(
                data=f"cron:run:{job.job_id}",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            await bot.on_cron_callback(
                SimpleNamespace(
                    callback_query=q_run,
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42, type="private"),
                ),
                SimpleNamespace(),
            )
            if bot._scheduled_job_tasks:
                await asyncio.gather(*list(bot._scheduled_job_tasks))
            self.assertEqual(len(ran_prompts), 2)

            # 5. Inline callback delete removes job
            q_del = SimpleNamespace(
                data=f"cron:del:{job.job_id}",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            await bot.on_cron_callback(
                SimpleNamespace(
                    callback_query=q_del,
                    effective_user=SimpleNamespace(id=42, username="owner"),
                    effective_chat=SimpleNamespace(id=42, type="private"),
                ),
                SimpleNamespace(),
            )
            self.assertEqual(bot.schedule_store.list_for_chat(42), [])

        asyncio.run(_run())

    def test_schedules_file_is_critical_protected_in_hook(self) -> None:
        from approval_hook import (
            classify_protected_file_target,
            command_touches_critical_target,
        )

        app_dir = Path(bot_mod.BASE_DIR)
        for fname in ("schedules.json", "schedules.tmp", "schedules.json.lock"):
            self.assertEqual(
                classify_protected_file_target(
                    {"Path": str(app_dir / fname)}, cwd="/root", app_dir=app_dir
                ),
                "critical",
                msg=fname,
            )
            self.assertTrue(
                command_touches_critical_target(f"cat /root/agy-telegram-bot/{fname}"),
                msg=fname,
            )

    def test_cron_edge_cases_step_wildcard_unreachable_and_overlap_guard(self) -> None:
        # 1. `5/15` expands to 5, 20, 35, 50 (not just {5})
        spec_step = parse_cron_expr("5/15 * * * *")
        self.assertEqual(spec_step.minutes, frozenset({5, 20, 35, 50}))

        # 2. `*/2` is treated as wildcard so `0 9 */2 * 1` means odd-day Mondays (AND, not OR)
        spec_dom_step = parse_cron_expr("0 9 */2 * 1")
        self.assertTrue(spec_dom_step.dom_wildcard)
        self.assertFalse(spec_dom_step.dow_wildcard)
        # 2026-12-28 is Monday (day 28 = even -> should NOT match */2)
        self.assertFalse(cron_matches(spec_dom_step, datetime(2026, 12, 28, 9, 0)))
        # 2026-12-21 is Monday (day 21 = odd -> matches both */2 and Monday)
        self.assertTrue(cron_matches(spec_dom_step, datetime(2026, 12, 21, 9, 0)))
        # 2026-12-23 is Wednesday (day 23 = odd -> NOT Monday -> should NOT match)
        self.assertFalse(cron_matches(spec_dom_step, datetime(2026, 12, 23, 9, 0)))

        # 3. Impossible date (Feb 31) rejected on add; leap day Feb 29 accepted
        with tempfile.TemporaryDirectory() as tmp:
            store = ScheduleStore(Path(tmp) / "schedules.json", allowed_users={42})
            with self.assertRaises(ValueError):
                store.add(42, "0 0 31 2 *", "不可能的日期")
            leap_job = store.add(42, "0 0 29 2 *", "闰年任务")
            self.assertEqual(leap_job.cron, "0 0 29 2 *")

        # 4. Accurate last_status when busy/queue-full and overlap guard prevents stacking
        async def _run() -> None:
            with patch.object(bot_mod, "load_dotenv"):
                bot = AgyTelegramBot()
            bot._bot_app = SimpleNamespace(
                bot=SimpleNamespace(send_message=AsyncMock())
            )
            job = bot.schedule_store.add(42, "* * * * *", "每分钟巡检")

            # 4a. Queue full -> skipped_busy (NOT "ok"), execute_prompt NOT called
            bot.running_chats.add(42)
            for idx in range(3):
                bot.pending_queues[42].append(
                    SimpleNamespace(prompt=f"user-{idx}", retired=False)
                )
            bot.execute_prompt = AsyncMock()  # type: ignore[method-assign]
            await bot._run_scheduled_job(job, manual=False)
            self.assertEqual(job.last_status, "skipped_busy")
            bot.execute_prompt.assert_not_awaited()

            # 4b. Busy with room in queue -> records "queued" (NOT "ok"), and next minute skips overlap!
            bot.pending_queues[42].clear()

            async def _fake_enqueue(update: object, context: object, prompt: str) -> None:
                update._schedule_managed = True  # type: ignore[attr-defined]
                bot.pending_queues[42].append(SimpleNamespace(prompt=prompt, retired=False, scheduled_job_id=job.job_id))
                bot._scheduled_transition(job.job_id, "queued")

            bot.execute_prompt = _fake_enqueue  # type: ignore[method-assign]
            await bot._run_scheduled_job(job, manual=False)
            self.assertEqual(job.last_status, "queued")
            self.assertEqual(len(bot.pending_queues[42]), 1)

            # Next minute tick sees same job still queued -> skips overlap instead of stacking!
            triggered = await bot._tick_scheduler(now=datetime(2026, 12, 31, 8, 1, 5))
            self.assertEqual(triggered, 0)
            self.assertEqual(job.last_status, "skipped_running")
            self.assertEqual(len(bot.pending_queues[42]), 1)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
