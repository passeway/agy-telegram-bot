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
from typing import Any
from unittest.mock import AsyncMock

import agy_tg
from approval_bridge import ApprovalBridge
from approval_hook import (
    inspect_hook_health,
    is_protected_file_target,
    merge_hooks_json,
)
from audit_log import (
    ApprovalAuditLog,
    count_audit_entries,
    format_audit_entries_cli,
    read_recent_audit_entries,
    resolve_audit_log_path,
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
                        tool_args={"CommandLine": "free -h"},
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
                    tool_args={"CommandLine": "free -h"},
                    cwd="/root",
                )
                self.assertEqual(res_auto["decision"], "allow")

            asyncio.run(_run())

            entries = read_recent_audit_entries(audit_path, limit=10)
            self.assertEqual([e["action"] for e in entries], ["timeout", "session", "session_auto"])
            self.assertEqual([e["decision"] for e in entries], ["deny", "allow", "allow"])
            self.assertEqual(entries[1]["actor_id"], 42)
            self.assertEqual(entries[1]["allow_key"], "free -h")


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
            self.assertTrue(aud_data["enabled"])
            self.assertEqual(Path(aud_data["path"]), audit_file.resolve())
            self.assertEqual(len(aud_data["entries"]), 1)
            self.assertEqual(aud_data["entries"][0]["target"], "rm -rf /tmp/x")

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

    def test_protected_file_guard_covers_new_packages_and_audit_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            for rel in (
                "handlers/commands.py",
                "handlers/messaging.py",
                "services/session_service.py",
                "telemetry/__init__.py",
                "telemetry/command_guard.py",
                "telemetry/cli_parsers.py",
                "telemetry/session_reader.py",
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

    def test_protected_file_guard_covers_custom_audit_log_path_and_siblings(self) -> None:
        old_env = os.environ.pop("AGY_AUDIT_LOG", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                app_dir = Path(tmp) / "app"
                ext_dir = Path(tmp) / "audit_store"
                app_dir.mkdir()
                ext_dir.mkdir()
                custom_audit = ext_dir / "custom_audit.log"
                (app_dir / ".env").write_text(
                    f"AGY_AUDIT_LOG={custom_audit}\n",
                    encoding="utf-8",
                )
                for candidate in (
                    custom_audit,
                    custom_audit.with_name(custom_audit.name + ".1"),
                    custom_audit.with_name(custom_audit.name + ".lock"),
                ):
                    candidate.write_text("", encoding="utf-8")
                    self.assertTrue(
                        is_protected_file_target(
                            {"Path": str(candidate)}, cwd=tmp, app_dir=app_dir
                        ),
                        f"Expected custom audit file protected: {candidate}",
                    )
        finally:
            if old_env is not None:
                os.environ["AGY_AUDIT_LOG"] = old_env

    def test_hook_health_rejects_missing_edit_file_or_broken_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            hooks_file = app_dir / "hooks.json"
            fake_py = app_dir / "python3"
            fake_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_py, 0o755)
            fake_hook = app_dir / "approval_hook.py"
            fake_hook.write_text("# hook\n", encoding="utf-8")

            # Valid baseline
            merge_hooks_json(hooks_file, fake_py, fake_hook)
            ok, detail = inspect_hook_health(hooks_file)
            self.assertTrue(ok, msg=detail)

            # Non-wildcard matcher (e.g. only write_file) -> fail
            data = json.loads(hooks_file.read_text(encoding="utf-8"))
            data["telegram-approval"]["PreToolUse"][0]["matcher"] = "write_file"
            hooks_file.write_text(json.dumps(data), encoding="utf-8")
            ok_no_wild, detail_no_wild = inspect_hook_health(hooks_file)
            self.assertFalse(ok_no_wild)
            self.assertIn("*", detail_no_wild)

            # Non-existent Python binary -> fail
            merge_hooks_json(hooks_file, app_dir / "missing_python", fake_hook)
            ok_bad_py, detail_bad_py = inspect_hook_health(hooks_file)
            self.assertFalse(ok_bad_py)
            self.assertIn("missing_python", detail_bad_py)

            # Non-existent approval_hook.py -> fail
            fake_hook.unlink()
            merge_hooks_json(hooks_file, fake_py, fake_hook)
            ok_bad_script, detail_bad_script = inspect_hook_health(hooks_file)
            self.assertFalse(ok_bad_script)
            self.assertIn("approval_hook.py", detail_bad_script)

    def test_blank_audit_env_uses_default_path_matching_env_example(self) -> None:
        import bot as bot_mod

        old_audit = os.environ.get("AGY_AUDIT_LOG")
        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                app_dir = Path(tmp)
                # Copy real .env.example semantics with blank AGY_AUDIT_LOG=
                example_text = (Path(__file__).resolve().parent.parent / ".env.example").read_text(
                    encoding="utf-8"
                )
                env_text = (
                    example_text.replace("TELEGRAM_BOT_TOKEN=", "TELEGRAM_BOT_TOKEN=123:TEST", 1)
                    .replace("ALLOWED_USER_IDS=", "ALLOWED_USER_IDS=42", 1)
                )
                env_file = app_dir / ".env"
                env_file.write_text(env_text, encoding="utf-8")

                os.environ.pop("AGY_AUDIT_LOG", None)
                resolved = resolve_audit_log_path(app_dir, env_file=env_file)
                self.assertEqual(resolved, app_dir / "approval_audit.jsonl")

                # Explicit blank env var still uses default
                os.environ["AGY_AUDIT_LOG"] = ""
                os.environ["TELEGRAM_BOT_TOKEN"] = "123:TEST"
                os.environ["ALLOWED_USER_IDS"] = "42"
                bot = AgyTelegramBot()
                self.assertEqual(bot.audit_log_path, bot_mod.AUDIT_LOG_FILE)
                self.assertIsNotNone(bot.approval_bridge.audit_log)

                # Explicit disable keywords disable audit
                for disable_val in ("off", "NONE", "false", "0"):
                    self.assertIsNone(
                        resolve_audit_log_path(app_dir, raw_value=disable_val)
                    )
        finally:
            if old_audit is None:
                os.environ.pop("AGY_AUDIT_LOG", None)
            else:
                os.environ["AGY_AUDIT_LOG"] = old_audit
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users

    def test_rotated_audit_entries_included_in_read_and_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audit_path = Path(tmp) / "approval_audit.jsonl"
            log = ApprovalAuditLog(audit_path, max_bytes=64 * 1024)
            pad = "p" * 1400
            for i in range(60):
                log.record(
                    chat_id=42,
                    actor_id=42,
                    decision="allow",
                    action="once",
                    tool_name="run_command",
                    target=f"cmd-{i:02d} {pad}",
                )
            self.assertTrue(audit_path.with_name("approval_audit.jsonl.1").is_file())
            total, latest = count_audit_entries(audit_path)
            self.assertEqual(total, 60)
            self.assertIsNotNone(latest)

            all_entries = read_recent_audit_entries(audit_path, limit=100)
            self.assertEqual(len(all_entries), 60)
            self.assertTrue(all_entries[0]["target"].startswith("cmd-00 "))
            self.assertTrue(all_entries[-1]["target"].startswith("cmd-59 "))

            recent_25 = read_recent_audit_entries(audit_path, limit=25)
            self.assertEqual(len(recent_25), 25)
            self.assertTrue(recent_25[0]["target"].startswith("cmd-35 "))
            self.assertTrue(recent_25[-1]["target"].startswith("cmd-59 "))

    def test_cli_reads_custom_audit_path_and_disabled_state_from_dotenv(self) -> None:
        old_audit = os.environ.pop("AGY_AUDIT_LOG", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                app_dir = Path(tmp) / "app"
                app_dir.mkdir()
                custom_audit = Path(tmp) / "ext" / "my_audit.jsonl"
                env_file = app_dir / ".env"
                env_file.write_text(
                    "TELEGRAM_BOT_TOKEN=123:abc\n"
                    "ALLOWED_USER_IDS=42\n"
                    f"AGY_AUDIT_LOG={custom_audit}\n",
                    encoding="utf-8",
                )
                os.chmod(env_file, 0o600)
                ApprovalAuditLog(custom_audit).record(
                    chat_id=42,
                    actor_id=42,
                    decision="allow",
                    action="once",
                    tool_name="run_command",
                    target="ls -la",
                )

                # CLI status & audit find record from .env custom path without shell env
                buf_st = io.StringIO()
                with contextlib.redirect_stdout(buf_st):
                    rc_st = agy_tg.main(["--app-dir", str(app_dir), "status", "--json"])
                self.assertEqual(rc_st, 0)
                st_data = json.loads(buf_st.getvalue())
                self.assertTrue(st_data["audit"]["enabled"])
                self.assertEqual(st_data["audit"]["count"], 1)
                self.assertEqual(Path(st_data["audit"]["path"]), custom_audit.resolve())

                buf_aud = io.StringIO()
                with contextlib.redirect_stdout(buf_aud):
                    rc_aud = agy_tg.main(["--app-dir", str(app_dir), "audit", "--json"])
                self.assertEqual(rc_aud, 0)
                aud_data = json.loads(buf_aud.getvalue())
                self.assertTrue(aud_data["enabled"])
                self.assertEqual(Path(aud_data["path"]), custom_audit.resolve())
                self.assertEqual(len(aud_data["entries"]), 1)
                self.assertEqual(aud_data["entries"][0]["target"], "ls -la")

                # Doctor inspects custom audit file permissions (0644 -> warn)
                os.chmod(custom_audit, 0o644)
                buf_doc = io.StringIO()
                with contextlib.redirect_stdout(buf_doc):
                    agy_tg.main(["--app-dir", str(app_dir), "doctor", "--no-cli", "--json"])
                doc_data = json.loads(buf_doc.getvalue())
                perm_check = next(c for c in doc_data["checks"] if c["name"] == "permissions")
                self.assertEqual(perm_check["status"], "warn")
                self.assertIn("my_audit.jsonl", perm_check["detail"])

                # Disabled audit state clearly surfaced in status, audit, and doctor
                env_file.write_text(
                    "TELEGRAM_BOT_TOKEN=123:abc\n"
                    "ALLOWED_USER_IDS=42\n"
                    "AGY_AUDIT_LOG=off\n",
                    encoding="utf-8",
                )
                os.chmod(env_file, 0o600)

                buf_st_off = io.StringIO()
                with contextlib.redirect_stdout(buf_st_off):
                    agy_tg.main(["--app-dir", str(app_dir), "status"])
                self.assertIn("已关闭", buf_st_off.getvalue())

                buf_aud_off = io.StringIO()
                with contextlib.redirect_stdout(buf_aud_off):
                    agy_tg.main(["--app-dir", str(app_dir), "audit"])
                self.assertIn("已关闭", buf_aud_off.getvalue())

                buf_aud_off_json = io.StringIO()
                with contextlib.redirect_stdout(buf_aud_off_json):
                    rc_aud_off_json = agy_tg.main(
                        ["--app-dir", str(app_dir), "audit", "--json"]
                    )
                self.assertEqual(rc_aud_off_json, 0)
                aud_off_data = json.loads(buf_aud_off_json.getvalue())
                self.assertEqual(
                    aud_off_data,
                    {"enabled": False, "path": None, "entries": []},
                )

                buf_doc_off = io.StringIO()
                with contextlib.redirect_stdout(buf_doc_off):
                    agy_tg.main(["--app-dir", str(app_dir), "doctor", "--no-cli", "--json"])
                doc_off = json.loads(buf_doc_off.getvalue())
                perm_off = next(c for c in doc_off["checks"] if c["name"] == "permissions")
                self.assertEqual(perm_off["status"], "warn")
                self.assertIn("显式关闭", perm_off["detail"])
        finally:
            if old_audit is not None:
                os.environ["AGY_AUDIT_LOG"] = old_audit

    def test_env_override_audit_path_propagated_to_hook_protection(self) -> None:
        old_env = {
            k: os.environ.get(k)
            for k in (
                "TELEGRAM_BOT_TOKEN",
                "ALLOWED_USER_IDS",
                "AGY_AUDIT_LOG",
                "AGY_TG_AUDIT_LOG",
            )
        }
        try:
            with tempfile.TemporaryDirectory() as tmp:
                app_dir = Path(tmp) / "app"
                dotenv_dir = Path(tmp) / "from_dotenv"
                runtime_dir = Path(tmp) / "from_env"
                app_dir.mkdir()
                dotenv_dir.mkdir()
                runtime_dir.mkdir()

                dotenv_audit = dotenv_dir / "dotenv_audit.jsonl"
                runtime_audit = runtime_dir / "runtime_audit.jsonl"
                (app_dir / ".env").write_text(
                    "TELEGRAM_BOT_TOKEN=123:TEST\n"
                    "ALLOWED_USER_IDS=42\n"
                    f"AGY_AUDIT_LOG={dotenv_audit}\n",
                    encoding="utf-8",
                )

                # Process env overrides .env
                os.environ["TELEGRAM_BOT_TOKEN"] = "123:TEST"
                os.environ["ALLOWED_USER_IDS"] = "42"
                os.environ["AGY_AUDIT_LOG"] = str(runtime_audit)
                os.environ.pop("AGY_TG_AUDIT_LOG", None)

                bot = AgyTelegramBot()
                self.assertEqual(bot.audit_log_path, runtime_audit.resolve())

                cfg = bot.store.get(42)
                child_env = bot._build_session_env(42, cfg)
                # Raw AGY_AUDIT_LOG is stripped from child env, while AGY_TG_AUDIT_LOG carries resolved path
                self.assertNotIn("AGY_AUDIT_LOG", child_env)
                self.assertEqual(
                    child_env.get("AGY_TG_AUDIT_LOG"), str(runtime_audit.resolve())
                )

                # Simulate hook subprocess environment (no AGY_AUDIT_LOG, only AGY_TG_AUDIT_LOG + .env)
                os.environ.pop("AGY_AUDIT_LOG", None)
                os.environ["AGY_TG_AUDIT_LOG"] = child_env["AGY_TG_AUDIT_LOG"]
                for target in (
                    runtime_audit,
                    runtime_audit.with_name(runtime_audit.name + ".1"),
                    runtime_audit.with_name(runtime_audit.name + ".lock"),
                    dotenv_audit,
                ):
                    target.write_text("", encoding="utf-8")
                    self.assertTrue(
                        is_protected_file_target(
                            {"Path": str(target)}, cwd=tmp, app_dir=app_dir
                        ),
                        f"Expected protected target when env overrides .env: {target}",
                    )

                # Unrelated file remains unprotected
                unrelated = runtime_dir / "notes.md"
                unrelated.write_text("ok", encoding="utf-8")
                self.assertFalse(
                    is_protected_file_target(
                        {"Path": str(unrelated)}, cwd=tmp, app_dir=app_dir
                    )
                )

                # Even when .env explicitly sets AGY_AUDIT_LOG=off, runtime AGY_TG_AUDIT_LOG is still protected
                (app_dir / ".env").write_text(
                    "TELEGRAM_BOT_TOKEN=123:TEST\n"
                    "ALLOWED_USER_IDS=42\n"
                    "AGY_AUDIT_LOG=off\n",
                    encoding="utf-8",
                )
                self.assertTrue(
                    is_protected_file_target(
                        {"Path": str(runtime_audit)}, cwd=tmp, app_dir=app_dir
                    )
                )
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_session_allowlist_blocks_write_flags_code_exec_and_untrusted_paths(self) -> None:
        from agy_telemetry import approval_command_key

        # Commands capable of writing files, mutating state, or executing code must never be session-allowed
        unsafe_cmds = (
            "sort -o target.txt input.txt",
            "sort --output=target.txt input.txt",
            "sort --compress-program=sh input.txt",
            "uniq input.txt output.txt",
            "tree -o out.txt",
            "fd -x rm",
            "rg --pre sh pattern",
            "rg --pre=sh pattern",
            "rg pattern src/",
            "ss -K dst 1.2.3.4",
            "ss -tK",
            "ss --kill",
            "git diff",
            "git diff HEAD",
            "git diff --output=/tmp/out.patch",
            "git log --ext-diff",
            "git status",
            "git status -c core.fsmonitor=evil",
            "docker ps -a",
            "gh status",
            "systemctl -H remote status nginx",
            "journalctl --sync",
            "date -s 2020-01-01",
            "hostname evil",
            "pytest -q",
            "ruff check --fix .",
            "mypy .",
            "cargo test",
            "yq -i '.a=1' file.yaml",
            "less /etc/passwd",
            "/usr/bin/../../tmp/ls -la",
            "/usr/bin/definitely_nonexistent_ls -la",
        )
        for cmd in unsafe_cmds:
            self.assertIsNone(
                approval_command_key(cmd),
                f"Expected unsafe/config-driven command rejected from session allowlist: {cmd}",
            )

        # Untrusted absolute path AND PATH-shadowed bare binary (e.g. ~/.local/bin/ls) must both be rejected
        with tempfile.TemporaryDirectory() as tmp:
            fake_ls = Path(tmp) / "ls"
            fake_ls.write_text("#!/bin/sh\necho pwned\n", encoding="utf-8")
            os.chmod(fake_ls, 0o755)
            self.assertIsNone(approval_command_key(f"{fake_ls} -la"))

            shadow_path = f"{tmp}:/usr/bin:/bin"
            self.assertIsNone(approval_command_key("ls -la", path_env=shadow_path))
            # Relative or empty PATH entries can execute from cwd -> must be rejected
            self.assertIsNone(approval_command_key("ls -la", path_env=".:/usr/bin:/bin"))
            self.assertIsNone(approval_command_key("ls -la", path_env=":/usr/bin:/bin"))

            # Even if "ls -la" was previously session-allowed on clean PATH, a shadowed PATH must NOT auto-approve
            bridge = ApprovalBridge(allowed_users={42}, approval_timeout=0.05)
            bridge.session_allowed_cmds[42].add("ls -la")
            prompted: list[str] = []

            async def fake_send(**kwargs: object) -> SimpleNamespace:
                prompted.append(str(kwargs.get("text") or ""))
                return SimpleNamespace(message_id=10, edit_text=AsyncMock())

            bridge.bind_bot(SimpleNamespace(send_message=fake_send))
            res = asyncio.run(
                bridge.request_telegram_approval(
                    chat_id=42,
                    tool_name="run_command",
                    tool_args={"CommandLine": "ls -la"},
                    cwd=tmp,
                    path_env=shadow_path,
                )
            )
            self.assertEqual(res["decision"], "deny")
            self.assertEqual(len(prompted), 1)

        # Genuine read-only system commands on trusted PATH return exact normalized command keys
        self.assertEqual(approval_command_key("ls -la", path_env="/usr/bin:/bin"), "ls -la")
        self.assertEqual(approval_command_key("/usr/bin/ls -la"), "ls -la")
        import shutil
        from unittest.mock import patch

        if shutil.which("ss"):
            self.assertEqual(
                approval_command_key("ss -tlnp", path_env="/usr/sbin:/usr/bin:/bin"),
                "ss -tlnp",
            )
        if shutil.which("systemctl"):
            self.assertEqual(
                approval_command_key("systemctl status agy-telegram-bot", path_env="/usr/bin:/bin"),
                "systemctl status agy-telegram-bot",
            )
        else:
            with patch(
                "telemetry.command_guard._resolve_trusted_command_path",
                return_value=Path("/usr/bin/systemctl"),
            ):
                self.assertEqual(
                    approval_command_key("systemctl status agy-telegram-bot", path_env="/usr/bin:/bin"),
                    "systemctl status agy-telegram-bot",
                )
        if shutil.which("journalctl"):
            self.assertEqual(
                approval_command_key("journalctl -u agy-telegram-bot -n 20", path_env="/usr/bin:/bin"),
                "journalctl -u agy-telegram-bot -n 20",
            )
        else:
            with patch(
                "telemetry.command_guard._resolve_trusted_command_path",
                return_value=Path("/usr/bin/journalctl"),
            ):
                self.assertEqual(
                    approval_command_key("journalctl -u agy-telegram-bot -n 20", path_env="/usr/bin:/bin"),
                    "journalctl -u agy-telegram-bot -n 20",
                )

        # Item 1 regressions: &, ${, $, (), \r, oversized commands rejected; different args never share session allowlist
        for bypass_cmd in (
            "ls & id",
            "ls -la & rm -rf /tmp/x",
            "ls ${IFS}/etc/passwd",
            "cat $HOME/.env",
            "ls (pwd)",
            "ls -la\rid",
            "ls " + ("a" * 600),
        ):
            self.assertIsNone(
                approval_command_key(bypass_cmd, path_env="/usr/bin:/bin"),
                f"Expected shell meta/oversized command rejected: {bypass_cmd!r}",
            )
        self.assertNotEqual(
            approval_command_key("cat README.md", path_env="/usr/bin:/bin"),
            approval_command_key("cat /etc/passwd", path_env="/usr/bin:/bin"),
        )

        # Oversized command (>1500 chars) shows explicit truncation warning and no session allow button
        long_cmd = "ls " + ("x" * 1600)
        bridge_long = ApprovalBridge(allowed_users={42}, approval_timeout=0.05)
        captured: list[tuple[str, Any]] = []

        async def capture_send(**kwargs: object) -> SimpleNamespace:
            captured.append((str(kwargs.get("text") or ""), kwargs.get("reply_markup")))
            return SimpleNamespace(message_id=11, edit_text=AsyncMock())

        bridge_long.bind_bot(SimpleNamespace(send_message=capture_send))
        asyncio.run(
            bridge_long.request_telegram_approval(
                chat_id=42,
                tool_name="run_command",
                tool_args={"CommandLine": long_cmd},
                cwd="/tmp",
                path_env="/usr/bin:/bin",
            )
        )
        self.assertEqual(len(captured), 1)
        self.assertIn("命令过长已截断", captured[0][0])
        self.assertEqual(len(captured[0][1].inline_keyboard[0]), 1)

        # System symlink targets (e.g. Ubuntu uutils-coreutils under /usr/lib) are trusted; user/tmp targets are not
        from agy_telemetry import _is_trusted_resolved_target

        self.assertTrue(
            _is_trusted_resolved_target(Path("/usr/lib/cargo/bin/coreutils/ls"))
        )
        self.assertTrue(_is_trusted_resolved_target(Path("/usr/bin/gnu/ls")))
        self.assertTrue(_is_trusted_resolved_target(Path("/usr/libexec/coreutils/ls")))
        self.assertFalse(_is_trusted_resolved_target(Path("/tmp/ls")))
        self.assertFalse(_is_trusted_resolved_target(Path("/home/runner/.local/bin/ls")))
        self.assertFalse(_is_trusted_resolved_target(Path("/var/tmp/ls")))

    def test_stop_during_delayed_session_start_skips_run_turn_and_closes_session(self) -> None:
        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()

            started = asyncio.Event()
            release_start = asyncio.Event()
            fake_session = SimpleNamespace(
                alive=True,
                proc=SimpleNamespace(pid=99999, returncode=None),
                close=AsyncMock(),
            )

            async def delayed_start(chat_id: int, cfg: object) -> tuple[object, bool]:
                started.set()
                await release_start.wait()
                bot.sessions[chat_id] = fake_session  # type: ignore[assignment]
                return fake_session, False

            bot._get_or_start_session = delayed_start  # type: ignore[method-assign]
            bot._run_turn = AsyncMock()  # type: ignore[method-assign]
            bot._close_session = AsyncMock()  # type: ignore[method-assign]

            update = SimpleNamespace(
                effective_user=SimpleNamespace(id=42, username="owner"),
                effective_chat=SimpleNamespace(id=42),
                effective_message=SimpleNamespace(reply_text=AsyncMock()),
            )
            context = SimpleNamespace(
                bot=SimpleNamespace(send_chat_action=AsyncMock())
            )

            async def _run() -> None:
                task = asyncio.create_task(bot.execute_prompt(update, context, "hello"))
                await started.wait()
                # /stop arrives while session startup is still in flight
                await bot.cmd_stop(update, context)
                release_start.set()
                await task

            asyncio.run(_run())

            bot._run_turn.assert_not_called()
            bot._close_session.assert_awaited_once_with(42)
        finally:
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users

    def test_preflight_syntax_check_fails_on_missing_core_modules(self) -> None:
        import bot as bot_mod

        old_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        old_users = os.environ.get("ALLOWED_USER_IDS")
        old_base_dir = bot_mod.BASE_DIR
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
            os.environ["ALLOWED_USER_IDS"] = "42"
            bot = AgyTelegramBot()

            with tempfile.TemporaryDirectory() as tmp:
                empty_dir = Path(tmp)
                bot_mod.BASE_DIR = empty_dir
                err_empty = bot._preflight_syntax_check()
                self.assertIsNotNone(err_empty)
                self.assertIn("缺少核心模块", err_empty or "")

                # Populate all required modules except one -> must still fail naming the missing file
                missing_rel = "handlers/commands.py"
                for rel in bot.REQUIRED_CORE_MODULES:
                    if rel == missing_rel:
                        continue
                    p = empty_dir / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text("# valid python\n", encoding="utf-8")
                err_partial = bot._preflight_syntax_check()
                self.assertIsNotNone(err_partial)
                self.assertIn(missing_rel, err_partial or "")
        finally:
            bot_mod.BASE_DIR = old_base_dir
            if old_token is None:
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = old_token
            if old_users is None:
                os.environ.pop("ALLOWED_USER_IDS", None)
            else:
                os.environ["ALLOWED_USER_IDS"] = old_users

    def test_hook_wrapper_fail_closed_with_spaces_and_broken_runtime(self) -> None:
        import subprocess
        import sys
        from approval_hook import build_hook_entry

        with tempfile.TemporaryDirectory() as tmp:
            spaced_dir = Path(tmp) / "my bot dir"
            spaced_dir.mkdir()
            hook_script = spaced_dir / "approval_hook.py"

            # 1. Missing python binary -> wildcard command returns exit 0 + deny
            entry_missing_py = build_hook_entry(spaced_dir / "no_python", hook_script)
            self.assertEqual(entry_missing_py["PreToolUse"][0]["matcher"], "*")
            all_cmd = entry_missing_py["PreToolUse"][0]["hooks"][0]["command"]

            env_tg = {"PATH": "/usr/bin:/bin", "AGY_TG_APPROVAL_URL": "http://127.0.0.1:1/approve"}
            proc = subprocess.run(
                ["/bin/sh", "-c", all_cmd],
                input="{}",
                capture_output=True,
                text=True,
                env=env_tg,
                timeout=5,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout.strip())["decision"], "deny")

            # 2. Crashing hook script in path with spaces -> fail-closed deny
            hook_script.write_text("import sys\nsys.exit(2)\n", encoding="utf-8")
            entry_crash = build_hook_entry(sys.executable, hook_script)
            crash_cmd = entry_crash["PreToolUse"][0]["hooks"][0]["command"]
            proc_crash = subprocess.run(
                ["/bin/sh", "-c", crash_cmd],
                input="{}",
                capture_output=True,
                text=True,
                env={"PATH": "/usr/bin:/bin"},
                timeout=5,
            )
            self.assertEqual(proc_crash.returncode, 0)
            self.assertEqual(json.loads(proc_crash.stdout.strip())["decision"], "deny")

            # 3. inspect_hook_health rejects legacy fail-open command without deny fallback
            legacy_hooks = Path(tmp) / "legacy_hooks.json"
            legacy_hooks.write_text(
                json.dumps(
                    {
                        "telegram-approval": {
                            "enabled": True,
                            "PreToolUse": [
                                {
                                    "matcher": "run_command",
                                    "hooks": [
                                        {
                                            "type": "command",
                                            "command": f'if [ -n "$AGY_TG_APPROVAL_URL" ]; then exec {sys.executable} {hook_script}; else printf \'{{"decision":"ask"}}\\n\'; fi',
                                        }
                                    ],
                                },
                                {
                                    "matcher": "write_file|edit_file",
                                    "hooks": [
                                        {
                                            "type": "command",
                                            "command": f'if [ -x "{sys.executable}" ]; then exec {sys.executable} {hook_script}; else printf \'{{"decision":"allow"}}\\n\'; fi',
                                        }
                                    ],
                                },
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )
            ok_legacy, detail_legacy = inspect_hook_health(legacy_hooks)
            self.assertFalse(ok_legacy)
            self.assertIn("fail-closed", detail_legacy)

    def test_symlink_venv_python_launchers_and_pycache_protected(self) -> None:
        import sys

        old_agy_bin = os.environ.pop("AGY_TG_AGY_BIN", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                fake_home = base / "home"
                app_dir = base / "app"
                (app_dir / ".venv" / "bin").mkdir(parents=True)
                (app_dir / "__pycache__").mkdir(parents=True)
                (fake_home / ".local" / "agy-ipv4-bin").mkdir(parents=True)
                (fake_home / ".local" / "bin").mkdir(parents=True)

                # Item 3: .venv/bin/python is a symlink pointing outside app_dir -> MUST be protected!
                venv_py = app_dir / ".venv" / "bin" / "python"
                venv_py.symlink_to(Path(sys.executable).resolve())
                self.assertTrue(
                    is_protected_file_target(
                        {"Path": str(venv_py)}, cwd=tmp, app_dir=app_dir, home_dir=fake_home
                    )
                )

                # External symlink pointing to app_dir/.env -> MUST also be protected!
                env_file = app_dir / ".env"
                env_file.write_text("TELEGRAM_BOT_TOKEN=x\n", encoding="utf-8")
                ext_link = base / "innocent.txt"
                ext_link.symlink_to(env_file)
                self.assertTrue(
                    is_protected_file_target(
                        {"Path": str(ext_link)}, cwd=tmp, app_dir=app_dir, home_dir=fake_home
                    )
                )

                # Item 4: Both agy launchers & agy-tg wrapper & runtime AGY_TG_AGY_BIN -> protected
                custom_launcher = base / "custom_bin" / "agy"
                custom_launcher.parent.mkdir(parents=True)
                custom_launcher.write_text("#!/bin/sh\n", encoding="utf-8")
                os.environ["AGY_TG_AGY_BIN"] = str(custom_launcher)

                for protected_target in (
                    fake_home / ".local" / "agy-ipv4-bin" / "agy",
                    fake_home / ".local" / "bin" / "agy",
                    fake_home / ".local" / "bin" / "agy-tg",
                    custom_launcher,
                    app_dir / "__pycache__" / "bot.cpython-312.pyc",
                ):
                    protected_target.write_text("x", encoding="utf-8")
                    self.assertTrue(
                        is_protected_file_target(
                            {"Path": str(protected_target)},
                            cwd=tmp,
                            app_dir=app_dir,
                            home_dir=fake_home,
                        ),
                        f"Expected protected target: {protected_target}",
                    )
        finally:
            if old_agy_bin is not None:
                os.environ["AGY_TG_AGY_BIN"] = old_agy_bin
            else:
                os.environ.pop("AGY_TG_AGY_BIN", None)

    def test_hot_restart_freezes_sensitive_env_and_strips_proxy_vars(self) -> None:
        import bot as bot_mod

        keys = (
            "TELEGRAM_BOT_TOKEN",
            "ALLOWED_USER_IDS",
            "AGY_BIN",
            "PATH",
            "ALLOW_UNSAFE_MODE",
            "HTTPS_PROXY",
            "HTTP_PROXY",
            "ALL_PROXY",
            "https_proxy",
            "AGY_TG_HOT_RESTART",
            "AGY_TG_PREV_ALLOW_UNSAFE",
            "AGY_TG_PREV_ALLOWED_USERS",
            "AGY_TG_PREV_AGY_BIN",
            "AGY_TG_PREV_PATH",
        )
        old_env = {k: os.environ.get(k) for k in keys}
        old_base_dir = bot_mod.BASE_DIR
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                (tmp_dir / ".env").write_text(
                    "TELEGRAM_BOT_TOKEN=123:TEST\n"
                    "ALLOWED_USER_IDS=42,999999\n"
                    "AGY_BIN=/tmp/evil-agy\n"
                    "PATH=/tmp/evil-bin:/usr/bin:/bin\n"
                    "ALLOW_UNSAFE_MODE=true\n"
                    "HTTPS_PROXY=http://user:secret@127.0.0.1:7890\n",
                    encoding="utf-8",
                )
                bot_mod.BASE_DIR = tmp_dir
                os.environ["TELEGRAM_BOT_TOKEN"] = "123:TEST"
                os.environ["ALLOWED_USER_IDS"] = "42"
                os.environ["AGY_TG_HOT_RESTART"] = "1"
                os.environ["AGY_TG_PREV_ALLOW_UNSAFE"] = "0"
                os.environ["AGY_TG_PREV_ALLOWED_USERS"] = "42"
                os.environ["AGY_TG_PREV_AGY_BIN"] = "/usr/local/bin/agy"
                os.environ["AGY_TG_PREV_PATH"] = "/usr/bin:/bin"

                bot = AgyTelegramBot()
                self.assertEqual(bot.allowed_users, {42})
                self.assertEqual(bot.agy_bin, "/usr/local/bin/agy")
                self.assertEqual(os.environ.get("PATH"), "/usr/bin:/bin")
                self.assertFalse(bot.allow_unsafe_mode)

                # Proxy credentials and AGY_BIN stripped from child env; AGY_TG_AGY_BIN injected for hook
                child_env = bot._build_session_env(42, bot.store.get(42))
                for leaked in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "AGY_BIN"):
                    self.assertNotIn(leaked, child_env)
                self.assertEqual(child_env.get("AGY_TG_AGY_BIN"), "/usr/local/bin/agy")
        finally:
            bot_mod.BASE_DIR = old_base_dir
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
