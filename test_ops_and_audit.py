"""Unit tests for approval audit logging, startup diagnostics, agy-tg CLI, and modular security guards."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import agy_tg
from approval_bridge import ApprovalBridge
from approval_hook import is_protected_file_target, merge_hooks_json
from audit_log import (
    ApprovalAuditLog,
    count_audit_entries,
    format_audit_entries_cli,
    read_recent_audit_entries,
)
from bot import AgyTelegramBot
from diagnostics import (
    CheckResult,
    check_agy_cli,
    check_env_file,
    check_state_file,
    format_diagnostics_cli,
    format_non_hook_warnings_for_status,
    run_startup_diagnostics,
    summarize_diagnostics,
)


class TestApprovalAuditLog(unittest.TestCase):
    def test_append_permissions_filter_and_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audit_path = Path(tmp) / "approval_audit.jsonl"
            log = ApprovalAuditLog(audit_path, max_bytes=64 * 1024)

            log.record(
                chat_id=1001,
                actor_id=1001,
                request_id="req1",
                tool_name="run_command",
                target="git status",
                cwd="/root",
                bypass_sandbox=False,
                allow_key="git status",
                decision="allow",
                action="once",
                reason="Approved once",
            )
            log.record(
                chat_id=1001,
                actor_id=1001,
                request_id="req2",
                tool_name="write_file",
                target="[write_file] /root/agy-telegram-bot/.env",
                cwd="/root/agy-telegram-bot",
                bypass_sandbox=False,
                allow_key=None,
                decision="deny",
                action="deny",
                reason="Denied by user",
            )

            mode = stat.S_IMODE(audit_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            total, latest = count_audit_entries(audit_path)
            self.assertEqual(total, 2)
            self.assertIsNotNone(latest)

            denied = read_recent_audit_entries(audit_path, limit=10, decision_filter="deny")
            self.assertEqual(len(denied), 1)
            self.assertEqual(denied[0]["tool"], "write_file")
            self.assertEqual(denied[0]["action"], "deny")

            rendered = format_audit_entries_cli(denied)
            self.assertIn("DENY", rendered)
            self.assertIn("write_file", rendered)

            # Trigger size rotation (> 64 KiB)
            big_target = "x" * 1400
            for i in range(60):
                log.record(
                    chat_id=1001,
                    decision="allow",
                    action="once",
                    tool_name="run_command",
                    target=f"echo {i} {big_target}",
                )
            backup = audit_path.with_name("approval_audit.jsonl.1")
            self.assertTrue(backup.is_file())
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

    def test_approval_bridge_records_audit_for_once_session_auto_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audit_path = Path(tmp) / "approval_audit.jsonl"
            bridge = ApprovalBridge(
                allowed_users={42},
                approval_timeout=0.05,
                audit_log_path=audit_path,
            )
            sent_messages: list[dict[str, object]] = []

            async def fake_send_message(**kwargs: object) -> SimpleNamespace:
                sent_messages.append(kwargs)
                return SimpleNamespace(message_id=500 + len(sent_messages), edit_text=AsyncMock())

            bridge.bind_bot(SimpleNamespace(send_message=fake_send_message))

            async def _run() -> None:
                # 1. Timeout -> deny + action=timeout
                res_timeout = await bridge.request_telegram_approval(
                    chat_id=42,
                    tool_name="run_command",
                    tool_args={"CommandLine": "rm -rf /tmp/demo"},
                    cwd="/tmp",
                )
                self.assertEqual(res_timeout["decision"], "deny")

                # 2. Session allow via button callback -> allow + action=session
                bridge.approval_timeout = 5.0
                task = asyncio.create_task(
                    bridge.request_telegram_approval(
                        chat_id=42,
                        tool_name="run_command",
                        tool_args={"CommandLine": "git status"},
                        cwd="/root",
                    )
                )
                await asyncio.sleep(0.02)
                req_id = next(iter(bridge.pending_approvals.keys()))
                query = SimpleNamespace(
                    data=f"approve:session:{req_id}",
                    answer=AsyncMock(),
                    edit_message_text=AsyncMock(),
                    edit_message_reply_markup=AsyncMock(),
                )
                upd = SimpleNamespace(
                    callback_query=query,
                    effective_chat=SimpleNamespace(id=42),
                    effective_user=SimpleNamespace(id=42),
                )
                await bridge.handle_callback(upd, lambda _u: True)
                res_session = await task
                self.assertEqual(res_session["decision"], "allow")

                # 3. Auto-approved by session allowlist -> allow + action=session_auto
                res_auto = await bridge.request_telegram_approval(
                    chat_id=42,
                    tool_name="run_command",
                    tool_args={"CommandLine": "git status"},
                    cwd="/root",
                )
                self.assertEqual(res_auto["decision"], "allow")

            asyncio.run(_run())

            entries = read_recent_audit_entries(audit_path, limit=10)
            self.assertEqual([e["action"] for e in entries], ["timeout", "session", "session_auto"])
            self.assertEqual([e["decision"] for e in entries], ["deny", "allow", "allow"])
            self.assertEqual(entries[1]["actor_id"], 42)
            self.assertEqual(entries[1]["allow_key"], "git status")


class TestDiagnosticsAndCLI(unittest.TestCase):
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

    def test_env_state_and_cli_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            env_file = app_dir / ".env"
            state_file = app_dir / "state.json"
            hooks_file = app_dir / "hooks.json"

            # Missing env -> fail
            res_missing = check_env_file(env_file)
            self.assertEqual(res_missing.status, "fail")

            # Wide permissions -> warn
            env_file.write_text(
                "TELEGRAM_BOT_TOKEN=123:abc\nALLOWED_USER_IDS=42\n",
                encoding="utf-8",
            )
            os.chmod(env_file, 0o644)
            res_warn = check_env_file(env_file)
            self.assertEqual(res_warn.status, "warn")

            # Tightened 0600 -> ok
            os.chmod(env_file, 0o600)
            res_ok = check_env_file(env_file)
            self.assertEqual(res_ok.status, "ok")

            # Corrupt state.json -> fail
            state_file.write_text("{bad json", encoding="utf-8")
            self.assertEqual(check_state_file(state_file).status, "fail")

            # Valid 0600 state.json -> ok
            state_file.write_text(json.dumps({"42": {"mode": "accept-edits"}}), encoding="utf-8")
            os.chmod(state_file, 0o600)
            self.assertEqual(check_state_file(state_file).status, "ok")

            # Fake executable agy script
            fake_agy = app_dir / "fake-agy"
            fake_agy.write_text("#!/bin/sh\necho '1.9.9'\n", encoding="utf-8")
            os.chmod(fake_agy, 0o755)
            cli_res = check_agy_cli(str(fake_agy))
            self.assertEqual(cli_res.status, "ok")
            self.assertIn("1.9.9", cli_res.detail)

            # Valid hooks.json
            fake_py = app_dir / ".venv" / "bin" / "python"
            fake_py.parent.mkdir(parents=True, exist_ok=True)
            fake_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_py, 0o755)
            fake_hook = app_dir / "approval_hook.py"
            fake_hook.write_text("# hook\n", encoding="utf-8")
            merge_hooks_json(hooks_file, fake_py, fake_hook)
            checks = run_startup_diagnostics(
                app_dir,
                agy_bin=str(fake_agy),
                hooks_path=hooks_file,
                state_file=state_file,
                env_file=env_file,
                workdir=str(app_dir),
            )
            ok, warn, fail = summarize_diagnostics(checks)
            self.assertEqual((warn, fail), (0, 0))
            self.assertGreaterEqual(ok, 5)
            self.assertEqual(format_non_hook_warnings_for_status(checks), "")
            self.assertIn("汇总:", format_diagnostics_cli(checks))

    def test_agy_tg_cli_doctor_status_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            env_file = app_dir / ".env"
            env_file.write_text(
                "TELEGRAM_BOT_TOKEN=123:abc\nALLOWED_USER_IDS=42\n",
                encoding="utf-8",
            )
            os.chmod(env_file, 0o600)
            state_file = app_dir / "state.json"
            state_file.write_text(
                json.dumps({"42": {"workdir": str(app_dir), "mode": "accept-edits", "sandbox": True}}),
                encoding="utf-8",
            )
            os.chmod(state_file, 0o600)
            audit_file = app_dir / "approval_audit.jsonl"
            ApprovalAuditLog(audit_file).record(
                chat_id=42,
                actor_id=42,
                decision="deny",
                action="deny",
                tool_name="run_command",
                target="rm -rf /tmp/x",
            )

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_doc = agy_tg.main(["--app-dir", str(app_dir), "doctor", "--no-cli", "--json"])
            self.assertEqual(rc_doc, 0)
            doc_data = json.loads(buf.getvalue())
            self.assertEqual(doc_data["summary"]["fail"], 0)

            buf_st = io.StringIO()
            with contextlib.redirect_stdout(buf_st):
                rc_st = agy_tg.main(["--app-dir", str(app_dir), "status", "--json"])
            self.assertEqual(rc_st, 0)
            st_data = json.loads(buf_st.getvalue())
            self.assertEqual(st_data["audit"]["count"], 1)
            self.assertEqual(len(st_data["sessions"]), 1)

            buf_aud = io.StringIO()
            with contextlib.redirect_stdout(buf_aud):
                rc_aud = agy_tg.main(
                    ["--app-dir", str(app_dir), "audit", "--decision", "deny", "--json"]
                )
            self.assertEqual(rc_aud, 0)
            aud_data = json.loads(buf_aud.getvalue())
            self.assertEqual(len(aud_data), 1)
            self.assertEqual(aud_data[0]["target"], "rm -rf /tmp/x")

    def test_status_card_shows_non_hook_diagnostic_warning_and_keeps_buttons(self) -> None:
        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()
            bot._startup_checks = [
                CheckResult(name="hooks", status="warn", detail="hook missing"),
                CheckResult(name="env", status="warn", detail="权限过宽（644）"),
            ]
            text, markup = bot._build_status_card(
                42, ctx_stats=None, hook_health=(True, "ok")
            )
            self.assertIn("⚠️ 自检", text)
            self.assertIn("env: 权限过宽（644）", text)
            # 3x2 grid buttons remain untouched
            self.assertEqual(len(markup.inline_keyboard), 3)
            self.assertEqual(
                [b.text for row in markup.inline_keyboard for b in row],
                [
                    "🔄 刷新状态",
                    "🗂️ 上下文档",
                    "📈 账号额度",
                    "🤖 切换模型",
                    "📜 历史会话",
                    "⚙️ 权限开关",
                ],
            )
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


class TestModularProtectedFiles(unittest.TestCase):
    def test_protected_file_guard_covers_new_packages_and_audit_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            for rel in (
                "handlers/commands.py",
                "handlers/messaging.py",
                "services/session_service.py",
                "ui/cards.py",
                "audit_log.py",
                "diagnostics.py",
                "agy_tg.py",
                "approval_audit.jsonl",
                "approval_audit.jsonl.1",
            ):
                p = app_dir / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("", encoding="utf-8")
                self.assertTrue(
                    is_protected_file_target({"Path": str(p)}, cwd=tmp, app_dir=app_dir),
                    f"Expected protected target: {rel}",
                )

            normal_file = app_dir / "docs" / "notes.md"
            normal_file.parent.mkdir(parents=True, exist_ok=True)
            normal_file.write_text("hello", encoding="utf-8")
            self.assertFalse(
                is_protected_file_target({"Path": str(normal_file)}, cwd=tmp, app_dir=app_dir)
            )


if __name__ == "__main__":
    unittest.main()
