"""Regression tests for scheduled-turn lifecycle and installation safeguards."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot as bot_mod
from approval_hook import is_safe_readonly_tool
from bot import AgyTelegramBot

ROOT = Path(__file__).resolve().parent.parent


def make_bot():
    with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123456:TEST", "ALLOWED_USER_IDS": "42", "AGY_WORKDIR": "/tmp"}), patch.object(bot_mod, "load_dotenv"):
        bot = AgyTelegramBot()
    bot._bot_app = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    bot._reply_html_card = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock()))
    return bot


def user_update():
    return SimpleNamespace(effective_chat=SimpleNamespace(id=42, type="private"), effective_user=SimpleNamespace(id=42), effective_message=SimpleNamespace(reply_text=AsyncMock()))


def test_schedule_stays_inflight_after_dequeue_until_finished():
    async def run():
        bot = make_bot()
        job = bot.schedule_store.add(42, "* * * * *", "long task")
        user_started, release_user, schedule_started, release_schedule = (asyncio.Event() for _ in range(4))
        async def run_turn(chat, update, context, prompt):
            if getattr(update, "scheduled_job_id", ""):
                schedule_started.set()
                await release_schedule.wait()
                update._schedule_outcome = "ok"
            else:
                user_started.set()
                await release_user.wait()
            return False
        bot._run_single_prompt = run_turn
        user_task = asyncio.create_task(bot.execute_prompt(user_update(), SimpleNamespace(bot=bot._bot_app.bot), "user work"))
        await asyncio.wait_for(user_started.wait(), 2)
        queued = bot._spawn_scheduled_job(job)
        assert queued is not None
        await queued
        assert job.last_status == "queued"
        release_user.set()
        await asyncio.wait_for(schedule_started.wait(), 2)
        assert job.last_status == "running"
        assert not bot.pending_queues[42]
        assert bot._is_scheduled_job_inflight(job)
        assert await bot._tick_scheduler(datetime(2026, 12, 31, 8, 1)) == 0
        assert not bot.pending_queues[42]
        release_schedule.set()
        await user_task
        assert job.last_status == "ok"
        assert not bot._is_scheduled_job_inflight(job)
    asyncio.run(run())


def test_schedule_errors_are_not_reported_as_ok():
    async def run():
        bot = make_bot()
        job = bot.schedule_store.add(42, "* * * * *", "broken")
        bot._typing_loop = AsyncMock()
        bot._get_or_start_session = AsyncMock(side_effect=FileNotFoundError("missing agy"))
        bot.send_final_reply = AsyncMock()
        task = bot._spawn_scheduled_job(job)
        assert task is not None
        await task
        assert job.last_status == "error"
        assert not bot._is_scheduled_job_inflight(job)
        bot._get_or_start_session = AsyncMock(side_effect=asyncio.TimeoutError())
        bot._close_session = AsyncMock()
        bot.turn_idle_timeout = 60.0
        task = bot._spawn_scheduled_job(job)
        assert task is not None
        await task
        assert job.last_status == "error"
    asyncio.run(run())


def test_pause_and_delete_cancel_only_the_matching_queued_job():
    async def run():
        bot = make_bot()
        first = bot.schedule_store.add(42, "* * * * *", "same prompt")
        second = bot.schedule_store.add(42, "* * * * *", "same prompt")
        bot.running_chats.add(42)
        for job in (first, second):
            task = bot._spawn_scheduled_job(job)
            assert task is not None
            await task
        assert len(bot.pending_queues[42]) == 2
        update = user_update()
        await bot.cmd_cron(update, SimpleNamespace(args=["off", first.job_id]))
        assert first.last_status == "cancelled"
        assert not bot._is_scheduled_job_inflight(first)
        assert [x.scheduled_job_id for x in bot.pending_queues[42]] == [second.job_id]
        await bot.cmd_cron(update, SimpleNamespace(args=["del", second.job_id]))
        assert not bot.pending_queues[42]
        assert not bot._is_scheduled_job_inflight(second)
        assert bot.schedule_store.get_for_chat(42, second.job_id) is None
    asyncio.run(run())


def test_read_tool_missing_or_unrecognized_target_needs_approval():
    for tool in ("read_file", "view_file", "grep_search", "list_dir"):
        assert not is_safe_readonly_tool(tool, {}, cwd="/tmp")
        assert not is_safe_readonly_tool(tool, {"UnrecognizedPath": "/tmp/secret"}, cwd="/tmp")
    assert is_safe_readonly_tool("read_file", {"Path": "/tmp/readme.txt"}, cwd="/tmp")
    assert is_safe_readonly_tool("search_web", {}, cwd="/tmp")


def test_installer_secret_is_not_passed_in_process_arguments(tmp_path):
    script = (ROOT / "install.sh").read_text(encoding="utf-8")
    func = "set_env_kv() {" + script.split("set_env_kv() {", 1)[1].split("\n}\n\nhas_required_env()", 1)[0] + "\n}\n"
    wrapper = tmp_path / "python-wrapper"
    wrapper.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS_LOG"\nexec "$PYTHON_REAL" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    target, args_log = tmp_path / ".env", tmp_path / "args"
    secret = "123456:TEST_TOKEN_NOT_REAL"
    env = dict(os.environ, PYTHON_BIN=str(wrapper), PYTHON_REAL=sys.executable, ARGS_LOG=str(args_log), TEST_TOKEN=secret, TARGET=str(target))
    result = subprocess.run(["bash", "-c", func + 'set_env_kv "$TARGET" TELEGRAM_BOT_TOKEN "$TEST_TOKEN"'], env=env, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert secret not in args_log.read_text(encoding="utf-8")
    assert target.read_text(encoding="utf-8") == f"TELEGRAM_BOT_TOKEN={secret}\n"


def test_auto_install_rejects_home_parent_of_bot(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "bot.py").write_text("# stub\n")
    (app / "install-service.sh").write_text("#!/bin/sh\nexit 0\n")
    (app / "requirements.txt").write_text("")
    (app / ".env.example").write_text((ROOT / ".env.example").read_text())
    bindir = app / ".venv" / "bin"
    bindir.mkdir(parents=True)
    (bindir / "python").symlink_to(sys.executable)
    pip = bindir / "pip"
    pip.write_text("#!/bin/sh\nexit 0\n")
    pip.chmod(0o755)
    env = dict(os.environ, HOME=str(tmp_path), INSTALL_DIR=str(app), AGY_TG_SKIP_SERVICE="1", TELEGRAM_BOT_TOKEN="123456:TEST", ALLOWED_USER_IDS="42", AGY_MODE="auto", AGY_WORKDIR=str(tmp_path), AGY_TG_REPO_URL=str(tmp_path / "no-repo"), AGY_TG_REF="main")
    result = subprocess.run(["bash", str(ROOT / "install.sh")], env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert "AGY_WORKDIR" in result.stderr
    assert "123456:TEST" not in (app / ".env").read_text()


def test_paused_or_deleted_before_spawn_task_runs_is_not_executed():
    async def run():
        bot = make_bot()
        bot.execute_prompt = AsyncMock()
        job = bot.schedule_store.add(42, "* * * * *", "later")
        task = bot._spawn_scheduled_job(job)
        assert task is not None
        bot.schedule_store.toggle(42, job.job_id, enabled=False)
        await task
        assert job.last_status == "cancelled"
        bot.execute_prompt.assert_not_awaited()
        job2 = bot.schedule_store.add(42, "* * * * *", "deleted")
        task2 = bot._spawn_scheduled_job(job2)
        assert task2 is not None
        bot.schedule_store.remove(42, job2.job_id)
        await task2
        bot.execute_prompt.assert_not_awaited()
        assert not bot._is_scheduled_job_inflight(job2)
    asyncio.run(run())


def test_queued_execution_failure_replaces_queued_status():
    async def run():
        bot = make_bot()
        job = bot.schedule_store.add(42, "* * * * *", "broken later")
        started, release = asyncio.Event(), asyncio.Event()
        original = bot._run_single_prompt
        bot._typing_loop = AsyncMock()
        bot._get_or_start_session = AsyncMock(side_effect=FileNotFoundError("missing"))
        bot.send_final_reply = AsyncMock()
        async def run_turn(chat, update, context, prompt):
            if not getattr(update, "scheduled_job_id", ""):
                started.set()
                await release.wait()
                return False
            return await original(chat, update, context, prompt)
        bot._run_single_prompt = run_turn
        task = asyncio.create_task(bot.execute_prompt(user_update(), SimpleNamespace(bot=bot._bot_app.bot), "busy"))
        await asyncio.wait_for(started.wait(), 2)
        scheduled = bot._spawn_scheduled_job(job)
        assert scheduled is not None
        await scheduled
        assert job.last_status == "queued"
        release.set()
        await task
        assert job.last_status == "error"
        assert not bot._is_scheduled_job_inflight(job)
    asyncio.run(run())


def test_later_queue_error_does_not_overwrite_a_completed_scheduled_turn():
    async def run():
        bot = make_bot()
        job = bot.schedule_store.add(42, "* * * * *", "first invocation")
        async def runner(update, context, prompt):
            update._schedule_managed = True
            bot._scheduled_transition(job.job_id, "ok")
            update._schedule_finished = True
            # A newer invocation has already acquired the same job ID.
            bot._active_scheduled_job_ids.add(job.job_id)
            raise RuntimeError("failure while draining a later queue item")
        bot.execute_prompt = runner
        await bot._run_scheduled_job(job)
        assert job.last_status == "ok"
        assert bot._is_scheduled_job_inflight(job)
    asyncio.run(run())


def test_scheduled_turn_unexpected_exception_is_error_not_cancelled():
    async def run():
        bot = make_bot()
        job = bot.schedule_store.add(42, "* * * * *", "unexpected error")
        bot._run_single_prompt = AsyncMock(side_effect=ValueError("oops"))
        task = bot._spawn_scheduled_job(job)
        assert task is not None
        await task
        assert job.last_status == "error"
        assert not bot._is_scheduled_job_inflight(job)
    asyncio.run(run())
