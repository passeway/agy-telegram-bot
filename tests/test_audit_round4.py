"""Regression coverage for release selection and durable scheduler state."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
from collections import defaultdict, deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telegram.error import TelegramError
import bot as bot_mod
from bot import AgyTelegramBot
from services.redelivery import DeliveryReceipt, PartialReplyDeliveryError, RedeliveryMixin
from services.scheduler import ScheduleStore
from session_runtime import BotStateStore
from agy_telemetry import ChatConfig

ROOT = Path(__file__).resolve().parent.parent


def test_malformed_and_unauthorized_schedules_are_preserved(tmp_path):
    path = tmp_path / 'schedules.json'
    def item(job_id, created, chat=42):
        return {'job_id': job_id, 'chat_id': chat, 'cron': '0 7 * * *', 'prompt': 'test', 'created_at': created}
    bad = item('bad', 'invalid')
    inaccessible = item('other', 2, chat=99)
    path.write_text(json.dumps([item('a', 1), bad, item('c', 3), inaccessible]))
    store = ScheduleStore(path, {42})
    assert set(store.jobs) == {'a', 'c'}
    store.save()
    saved = json.loads(path.read_text())
    assert bad in saved and inaccessible in saved
    assert {x['job_id'] for x in saved} == {'a', 'bad', 'c', 'other'}
    assert set(ScheduleStore(path, {42, 99}).jobs) == {'a', 'c', 'other'}


@pytest.mark.parametrize('data', ['{broken', '{}'])
def test_corrupt_schedule_file_is_not_overwritten(tmp_path, data):
    path = tmp_path / 'schedules.json'
    path.write_text(data)
    store = ScheduleStore(path, {42})
    with pytest.raises(RuntimeError):
        store.save()
    assert path.read_text() == data
    with pytest.raises(RuntimeError):
        store.add(42, '0 7 * * *', 'must not be added')
    assert not store.jobs and path.read_text() == data


@pytest.mark.parametrize('kind', ['schedules', 'state'])
def test_private_temporary_file_from_creation(tmp_path, kind):
    path = tmp_path / (kind + '.json')
    store = ScheduleStore(path) if kind == 'schedules' else BotStateStore(path, ChatConfig())
    seen = []
    real_fsync = os.fsync
    def fsync(fd):
        seen.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return real_fsync(fd)
    old = os.umask(0o022)
    try:
        with patch('os.fsync', side_effect=fsync):
            store.save()
    finally:
        os.umask(old)
    assert seen == [0o600]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob('.*.tmp'))


def make_bot():
    with patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': '123456:TEST', 'ALLOWED_USER_IDS': '42', 'AGY_WORKDIR': '/tmp'}), patch.object(bot_mod, 'load_dotenv'):
        b = AgyTelegramBot()
    b._bot_app = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    return b


def test_scheduled_reply_status_recovers_but_not_over_newer_run():
    async def run():
        b = make_bot()
        job = b.schedule_store.add(42, '* * * * *', 'test')
        state = SimpleNamespace(final_text=lambda: 'result', is_error=False, saw_step_error=False, oversized_terminal=False, final_result='result')
        b._typing_loop = AsyncMock()
        b._get_or_start_session = AsyncMock(return_value=(object(), False))
        b._run_turn = AsyncMock(return_value=(state, False))
        b._apply_overflow_and_footer = AsyncMock(return_value='result')
        b.send_final_reply = AsyncMock(side_effect=TelegramError('temporary'))
        task = b._spawn_scheduled_job(job)
        assert task is not None
        await task
        assert job.last_status == 'delivery_pending'
        for t in list(b._redelivery_tasks.values()): t.cancel()
        assert await b._deliver_undelivered_for_chat(42, b._bot_app.bot) == 1
        assert job.last_status == 'ok'

        # A previous delayed reply must not overwrite a later execution's state.
        receipt = DeliveryReceipt()
        b._scheduled_transition(job.job_id, 'delivery_pending')
        b._pending_schedule_receipts[job.job_id] = receipt
        receipt.attach(lambda: b._scheduled_delivery_sent(job, receipt))
        b._scheduled_transition(job.job_id, 'error')
        receipt.mark_delivered()
        assert job.last_status == 'error'
        # A new task reserved but not started must not have its active marker cleared.
        b._scheduled_transition(job.job_id, 'delivery_pending')
        receipt = DeliveryReceipt()
        b._pending_schedule_receipts[job.job_id] = receipt
        b._active_scheduled_job_ids.add(job.job_id)
        b._scheduled_delivery_sent(job, receipt)
        assert job.last_status == 'ok' and job.job_id in b._active_scheduled_job_ids
        # A reply can be delivered while the completion transition is still being attached.
        b._scheduled_transition(job.job_id, 'delivery_pending')
        early = DeliveryReceipt()
        early.mark_delivered()
        b._pending_schedule_receipts[job.job_id] = early
        early.attach(lambda: b._scheduled_delivery_sent(job, early))
        assert job.last_status == 'ok'
    asyncio.run(run())


def test_partial_redelivery_retains_receipt():
    async def run():
        class Receiver(RedeliveryMixin): pass
        r = Receiver()
        r._redelivery_locks = defaultdict(asyncio.Lock)
        r._undelivered_replies = defaultdict(lambda: deque(maxlen=5))
        r._bot_app = None
        r._shutting_down = True
        receipt = DeliveryReceipt(); called = []
        receipt.attach(lambda: called.append(True))
        r._record_undelivered_reply(42, 'long result', receipt=receipt)
        r._send_direct_md = AsyncMock(side_effect=[PartialReplyDeliveryError('failed', remaining_text='remaining'), None])
        bot = SimpleNamespace(send_message=AsyncMock())
        assert await r._deliver_undelivered_for_chat(42, bot) == 0
        assert not called
        assert await r._deliver_undelivered_for_chat(42, bot) == 1
        assert called == [True]
    asyncio.run(run())


def test_release_selection_uses_github_latest_api_and_fails_closed(tmp_path):
    script = (ROOT / 'install.sh').read_text()
    resolver = script.split('resolve_install_ref() {', 1)[1].split('\ninfo() ', 1)[0]
    command = 'resolve_install_ref() {' + resolver + '\nresolve_install_ref'
    site = tmp_path / 'sitecustomize.py'
    site.write_text('''import io, os, urllib.request\ndef mock(req, timeout):\n    if os.getenv("FAIL_API"):\n        raise OSError("offline")\n    assert req.full_url == "https://api.github.com/repos/passeway/agy-telegram-bot/releases/latest"\n    return io.BytesIO(b'{"tag_name":"v1.4.3","draft":false,"prerelease":false}')\nurllib.request.urlopen = mock\n''')
    env = dict(os.environ, REF='', REPO_URL='https://github.com/passeway/agy-telegram-bot.git', PYTHONPATH=str(tmp_path))
    result = subprocess.run(['bash', '-c', command], env=env, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0 and result.stdout == 'v1.4.3', result.stderr
    failed = subprocess.run(['bash', '-c', command], env=dict(env, FAIL_API='1'), capture_output=True, text=True, timeout=5)
    assert failed.returncode != 0 and not failed.stdout and 'AGY_TG_REF' in failed.stderr
    override = subprocess.run(['bash', '-c', command], env=dict(env, REF='v2.0.0-beta', FAIL_API='1'), capture_output=True, text=True, timeout=5)
    assert override.returncode == 0 and override.stdout == 'v2.0.0-beta'


def test_fetch_updates_only_requested_tag():
    script = (ROOT / 'install.sh').read_text()
    assert 'fetch --no-tags --depth=1 origin "+refs/tags/${TARGET_REF}:refs/tags/${TARGET_REF}"' in script


def test_moved_tag_fetch_and_non_github_stable_selection(tmp_path):
    remote = tmp_path / 'remote.git'
    work = tmp_path / 'source'
    checkout = tmp_path / 'installed'
    def git(*args):
        return subprocess.run(['git', *map(str, args)], check=True, capture_output=True, text=True)
    git('init', '--bare', remote)
    git('init', '-b', 'main', work)
    git('-C', work, 'config', 'user.name', 'Local test')
    git('-C', work, 'config', 'user.email', 'test@example.com')
    git('-C', work, 'commit', '--allow-empty', '-m', 'old')
    git('-C', work, 'tag', '-a', 'v1.4.3', '-m', 'old')
    git('-C', work, 'remote', 'add', 'origin', remote)
    git('-C', work, 'push', 'origin', 'main', 'v1.4.3')
    remote_url = remote.as_uri()
    git('clone', '--depth=1', '--branch', 'v1.4.3', remote_url, checkout)
    old_commit = git('-C', checkout, 'rev-parse', 'HEAD').stdout.strip()
    git('-C', work, 'commit', '--allow-empty', '-m', 'new')
    git('-C', work, 'tag', '-f', '-a', 'v1.4.3', '-m', 'new')
    git('-C', work, 'tag', 'v2.0.0-beta')
    git('-C', work, 'push', '--force', 'origin', 'main', 'v1.4.3', 'v2.0.0-beta')
    expected = git('-C', work, 'rev-parse', 'HEAD').stdout.strip()
    assert old_commit != expected
    script = (ROOT / 'install.sh').read_text()
    fetch_line = next(line.strip().removeprefix('if ').removesuffix(' \\') for line in script.splitlines() if 'fetch --no-tags --depth=1 origin' in line)
    result = subprocess.run(['bash', '-c', fetch_line], env=dict(os.environ, TARGET_DIR=str(checkout), TARGET_REF='v1.4.3'), capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    git('-C', checkout, 'checkout', '-q', 'tags/v1.4.3')
    assert git('-C', checkout, 'rev-parse', 'HEAD').stdout.strip() == expected
    assert git('-C', checkout, 'tag', '--list', 'v2.0.0-beta').stdout.strip() == ''

    resolver = script.split('resolve_install_ref() {', 1)[1].split('\ninfo() ', 1)[0]
    selected = subprocess.run(['bash', '-c', 'set -o pipefail\nresolve_install_ref() {' + resolver + '\nresolve_install_ref'], env=dict(os.environ, REF='', REPO_URL=remote_url), capture_output=True, text=True, timeout=10)
    assert selected.returncode == 0 and selected.stdout == 'v1.4.3', selected.stderr


def test_grep_search_gates_bot_app_env_and_proc_subpaths(tmp_path):
    from approval_hook import is_sensitive_credential_read

    fake_home = tmp_path / 'home'
    fake_home.mkdir()
    app_dir = fake_home / 'botapp'
    (app_dir / 'handlers').mkdir(parents=True)
    other_dir = fake_home / 'other_project'
    other_dir.mkdir()

    # Recursive grep over Bot app dir (holds .env) or /proc (and any /proc/<pid>) MUST be gated
    for risky_target in (str(app_dir), '/proc', '/proc/self', '/proc/1', '/'):
        assert is_sensitive_credential_read(
            {'SearchPath': risky_target},
            cwd=str(fake_home),
            app_dir=app_dir,
            home_dir=fake_home,
            tool_name='grep_search',
        ), risky_target

    # Non-recursive list_dir on app_dir or grep_search inside handlers/ or unrelated project stays allowed
    assert not is_sensitive_credential_read(
        {'DirectoryPath': str(app_dir)},
        cwd=str(fake_home),
        app_dir=app_dir,
        home_dir=fake_home,
        tool_name='list_dir',
    )
    assert not is_sensitive_credential_read(
        {'SearchPath': str(app_dir / 'handlers')},
        cwd=str(fake_home),
        app_dir=app_dir,
        home_dir=fake_home,
        tool_name='grep_search',
    )
    assert not is_sensitive_credential_read(
        {'SearchPath': str(other_dir)},
        cwd=str(fake_home),
        app_dir=app_dir,
        home_dir=fake_home,
        tool_name='grep_search',
    )


def test_corrupt_schedules_surfaces_error_in_cron_card_and_handlers(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    import bot as bot_mod
    from bot import AgyTelegramBot

    sched_path = tmp_path / 'schedules.json'
    sched_path.write_text('{corrupt-json', encoding='utf-8')
    monkeypatch.setattr(bot_mod, 'SCHEDULES_FILE', sched_path)
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '123456:TEST')
    monkeypatch.setenv('ALLOWED_USER_IDS', '42')
    monkeypatch.setenv('AGY_WORKDIR', str(tmp_path))

    with patch.object(bot_mod, 'load_dotenv'):
        bot = AgyTelegramBot()

    card_text, _ = bot._build_cron_card(42)
    assert '定时任务文件解析失败' in card_text
    assert '暂无定时任务' not in card_text

    async def _run():
        reply_mock = AsyncMock()
        upd = SimpleNamespace(
            effective_user=SimpleNamespace(id=42, username='owner'),
            effective_chat=SimpleNamespace(id=42, type='private'),
            effective_message=SimpleNamespace(reply_text=reply_mock),
        )
        await bot.cmd_cron(upd, SimpleNamespace(args=['add', '07:30', '测试']))
        reply_mock.assert_awaited_once()
        assert 'Cannot overwrite unreadable schedule file' in reply_mock.await_args.args[0]

        # Even if a job were injected in memory, toggle/del callbacks catch RuntimeError cleanly
        from services.scheduler import ScheduledJob
        bot.schedule_store.jobs['deadbeef'] = ScheduledJob(
            job_id='deadbeef', chat_id=42, cron='30 7 * * *', prompt='x'
        )
        q_toggle = SimpleNamespace(
            data='cron:toggle:deadbeef',
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        await bot.on_cron_callback(
            SimpleNamespace(
                callback_query=q_toggle,
                effective_user=SimpleNamespace(id=42, username='owner'),
                effective_chat=SimpleNamespace(id=42, type='private'),
            ),
            SimpleNamespace(),
        )
        assert '写入受阻' in q_toggle.answer.await_args.args[0]
        assert sched_path.read_text(encoding='utf-8') == '{corrupt-json'

    asyncio.run(_run())


def test_corrupt_state_file_never_overwritten_on_get_or_save(tmp_path):
    from agy_telemetry import ChatConfig
    from session_runtime import BotStateStore

    state_path = tmp_path / 'state.json'
    state_path.write_text('{corrupt-state', encoding='utf-8')
    defaults = ChatConfig(conversation_id=None, workdir=str(tmp_path))
    store = BotStateStore(state_path, defaults)
    assert store._load_error is not None
    cfg = store.get(42)
    assert cfg.workdir == str(tmp_path)
    cfg.model = 'gemini-4-neon-high'
    store.save()
    assert state_path.read_text(encoding='utf-8') == '{corrupt-state'
