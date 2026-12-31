"""Local loopback HTTP approval bridge for Antigravity PreToolUse hooks."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError

from agy_telemetry import (
    _clip_for_html_pre,
    _h,
    approval_command_key,
    explain_command_approval_reason,
)
from approval_hook import (
    READONLY_FILE_TOOLS,
    _is_truthy_arg,
    classify_protected_file_target,
    command_touches_bot_code_target,
    command_touches_critical_target,
    extract_file_target_path,
    extract_read_target_path,
    is_known_tool,
)
from audit_log import ApprovalAuditLog
from services.redelivery import _retry_after_seconds
from session_runtime import PendingApproval

logger = logging.getLogger("agy-telegram-bot")

BOT_CODE_SESSION_ALLOW_KEY = "edit:bot-code"
# Breakable invisible Braille-blank spacer appended after the card title so every
# Telegram approval bubble stretches to the client's full max width without polluting <pre>.
_CARD_WIDTH_SPACER = "\u2800\u200b" * 42


class ApprovalBridge:
    """Loopback 127.0.0.1:0 HTTP server bridging `approval_hook.py` to Telegram buttons."""

    def __init__(
        self,
        allowed_users: set[int],
        approval_timeout: float = 120.0,
        audit_log_path: Path | None = None,
        require_file_approval: bool = False,
    ) -> None:
        self.allowed_users = allowed_users
        self.approval_timeout = approval_timeout
        self.require_file_approval = require_file_approval
        self.token: str = secrets.token_hex(24)
        self.server: asyncio.AbstractServer | None = None
        self.url: str | None = None
        self.pending_approvals: dict[str, PendingApproval] = {}
        self.session_allowed_cmds: dict[int, set[str]] = defaultdict(set)
        self.last_prompt_message_id: dict[int, int] = {}
        self._send_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._bot: Any = None
        self.audit_log: ApprovalAuditLog | None = (
            ApprovalAuditLog(audit_log_path) if audit_log_path is not None else None
        )

    def _record_audit(
        self,
        *,
        chat_id: int,
        decision: str,
        action: str,
        tool_name: str,
        target: str,
        cwd: str = "",
        bypass_sandbox: bool = False,
        allow_key: str | None = None,
        request_id: str | None = None,
        actor_id: int | None = None,
        reason: str = "",
    ) -> None:
        if self.audit_log is None:
            return
        self.audit_log.record(
            chat_id=chat_id,
            decision=decision,
            action=action,
            tool_name=tool_name,
            target=target,
            cwd=cwd,
            bypass_sandbox=bypass_sandbox,
            allow_key=allow_key,
            request_id=request_id,
            actor_id=actor_id,
            reason=reason,
        )

    def bind_bot(self, bot: Any) -> None:
        self._bot = bot

    def get_last_message_id(self, chat_id: int) -> int | None:
        return self.last_prompt_message_id.get(chat_id)

    def has_pending_for_chat(self, chat_id: int) -> bool:
        return any(
            p.chat_id == chat_id and not p.future.done()
            for p in self.pending_approvals.values()
        )

    def clear_session_allowlist(self, chat_id: int) -> None:
        self.session_allowed_cmds.pop(chat_id, None)

    def get_session_allowlist(self, chat_id: int) -> list[str]:
        return sorted(self.session_allowed_cmds.get(chat_id, set()))

    def inject_env(self, env: dict[str, str], chat_id: int, enabled: bool) -> None:
        if enabled and self.url:
            env["AGY_TG_APPROVAL_URL"] = self.url
            env["AGY_TG_APPROVAL_TOKEN"] = self.token
            env["AGY_TG_CHAT_ID"] = str(chat_id)
            env["AGY_TG_APPROVAL_TIMEOUT"] = str(int(self.approval_timeout))
        else:
            env.pop("AGY_TG_APPROVAL_URL", None)
            env.pop("AGY_TG_APPROVAL_TOKEN", None)
            env.pop("AGY_TG_CHAT_ID", None)
            env.pop("AGY_TG_APPROVAL_TIMEOUT", None)

    async def start(self) -> str | None:
        self.server = await asyncio.start_server(
            self._handle_http, "127.0.0.1", 0
        )
        sockets = self.server.sockets or []
        if sockets:
            port = sockets[0].getsockname()[1]
            self.url = f"http://127.0.0.1:{port}/approve"
            logger.info("Telegram approval bridge listening on %s", self.url)
        return self.url

    async def stop(self) -> None:
        for req_id in list(self.pending_approvals.keys()):
            pending = self.pending_approvals.pop(req_id, None)
            if pending and not pending.future.done():
                self._record_audit(
                    chat_id=pending.chat_id,
                    decision="deny",
                    action="shutdown",
                    tool_name=pending.tool_name,
                    target=pending.command,
                    cwd=pending.cwd,
                    bypass_sandbox=pending.bypass_sandbox,
                    allow_key=pending.allow_key,
                    request_id=pending.request_id,
                    reason="Bot shutting down.",
                )
                pending.future.set_result(
                    {"decision": "deny", "reason": "Bot shutting down."}
                )
        if self.server is not None:
            self.server.close()
            try:
                await self.server.wait_closed()
            except Exception:
                pass
            self.server = None
            self.url = None

    def cleanup_stale(self, max_age_secs: float = 300.0) -> int:
        now = time.monotonic()
        stale_keys = [
            req_id
            for req_id, pending in list(self.pending_approvals.items())
            if (now - pending.created_at) > max_age_secs
        ]
        cleaned = 0
        for req_id in stale_keys:
            pending = self.pending_approvals.pop(req_id, None)
            if pending and not pending.future.done():
                self._record_audit(
                    chat_id=pending.chat_id,
                    decision="deny",
                    action="stale",
                    tool_name=pending.tool_name,
                    target=pending.command,
                    cwd=pending.cwd,
                    bypass_sandbox=pending.bypass_sandbox,
                    allow_key=pending.allow_key,
                    request_id=pending.request_id,
                    reason="Stale approval cleaned up.",
                )
                pending.future.set_result(
                    {"decision": "deny", "reason": "Stale approval cleaned up."}
                )
                cleaned += 1
        return cleaned

    @staticmethod
    def _render_resolved_card(
        header: str,
        *,
        cwd: str,
        flag_reason: str,
        command: str,
        extra_note: str = "",
    ) -> str:
        """Render a uniform-width structured HTML card for resolved/cancelled/timed-out approvals."""
        meta_parts: list[str] = []
        if cwd:
            meta_parts.append(f"目录  <code>{_h(cwd)}</code>")
        if flag_reason:
            meta_parts.append(f"原因  <i>{_h(flag_reason)}</i>")
        elif extra_note:
            meta_parts.append(f"<i>{_h(extra_note)}</i>")
        meta_lines: list[str] = []
        if meta_parts:
            meta_lines.append("  ·  ".join(meta_parts))
        if extra_note and flag_reason:
            meta_lines.append(f"<i>{_h(extra_note)}</i>")
        clipped_html = _clip_for_html_pre(command[:1500], 2800)
        lines = [f"▎<b>{_h(header)}</b>{_CARD_WIDTH_SPACER}"]
        if meta_lines:
            lines.append("<blockquote>" + "\n".join(meta_lines) + "</blockquote>")
        lines.append(f"\n<code>{clipped_html}</code>")
        return "\n".join(lines)

    async def cancel_for_chat(
        self, chat_id: int, reason: str = "任务已取消，授权请求作废"
    ) -> None:
        for req_id, pending in list(self.pending_approvals.items()):
            if pending.chat_id != chat_id:
                continue
            self.pending_approvals.pop(req_id, None)
            if not pending.future.done():
                self._record_audit(
                    chat_id=pending.chat_id,
                    decision="deny",
                    action="cancelled",
                    tool_name=pending.tool_name,
                    target=pending.command,
                    cwd=pending.cwd,
                    bypass_sandbox=pending.bypass_sandbox,
                    allow_key=pending.allow_key,
                    request_id=pending.request_id,
                    reason=reason,
                )
                pending.future.set_result({"decision": "deny", "reason": reason})
            if pending.message is not None:
                try:
                    await pending.message.edit_text(
                        self._render_resolved_card(
                            "🛑 已取消 · 请求作废",
                            cwd=pending.cwd,
                            flag_reason=pending.flag_reason,
                            command=pending.command,
                            extra_note=reason,
                        ),
                        parse_mode=ParseMode.HTML,
                        reply_markup=None,
                    )
                except TelegramError:
                    pass

    @staticmethod
    async def _send_http_json(
        writer: asyncio.StreamWriter,
        status: int,
        status_text: str,
        payload: dict[str, Any],
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = (
            f"HTTP/1.1 {status} {status_text}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(headers + body)
        await writer.drain()

    async def _handle_http(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_head = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), timeout=10.0
            )
        except Exception:
            writer.close()
            return

        try:
            header_lines = raw_head.decode("latin-1").split("\r\n")
            req_parts = header_lines[0].split(" ")
            if len(req_parts) < 2:
                await self._send_http_json(
                    writer, 400, "Bad Request", {"decision": "deny"}
                )
                return
            method, path = req_parts[0].upper(), req_parts[1]
            headers: dict[str, str] = {}
            for hline in header_lines[1:]:
                if ":" in hline:
                    k, v = hline.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            auth = headers.get("authorization", "")
            expected = f"Bearer {self.token}"
            if (
                method != "POST"
                or path != "/approve"
                or not secrets.compare_digest(auth, expected)
            ):
                await self._send_http_json(
                    writer, 403, "Forbidden", {"decision": "deny"}
                )
                return

            try:
                content_len = int(headers.get("content-length", "0") or "0")
            except ValueError:
                await self._send_http_json(
                    writer, 400, "Bad Request", {"decision": "deny"}
                )
                return
            if content_len <= 0 or content_len > 1024 * 1024:
                await self._send_http_json(
                    writer, 400, "Bad Request", {"decision": "deny"}
                )
                return

            raw_body = await asyncio.wait_for(
                reader.readexactly(content_len), timeout=10.0
            )
            try:
                data = json.loads(raw_body.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                await self._send_http_json(
                    writer, 400, "Bad Request", {"decision": "deny"}
                )
                return
            if not isinstance(data, dict):
                await self._send_http_json(
                    writer, 400, "Bad Request", {"decision": "deny"}
                )
                return
            try:
                chat_id = int(data.get("chat_id", 0))
            except (TypeError, ValueError):
                await self._send_http_json(
                    writer, 400, "Bad Request", {"decision": "deny"}
                )
                return
            if chat_id not in self.allowed_users:
                await self._send_http_json(
                    writer, 403, "Forbidden", {"decision": "deny"}
                )
                return

            raw_path_env = data.get("path_env")
            decision = await self.request_telegram_approval(
                chat_id=chat_id,
                tool_name=str(data.get("tool_name") or "run_command"),
                tool_args=(
                    data.get("tool_args")
                    if isinstance(data.get("tool_args"), dict)
                    else {}
                ),
                cwd=str(data.get("cwd") or ""),
                path_env=raw_path_env if isinstance(raw_path_env, str) else None,
            )
            await self._send_http_json(writer, 200, "OK", decision)
        except Exception as exc:
            logger.exception("Approval bridge HTTP handler error: %s", exc)
            try:
                await self._send_http_json(
                    writer,
                    500,
                    "Internal Server Error",
                    {"decision": "deny", "reason": f"Approval bridge error: {exc}"},
                )
            except Exception:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    def _classify_approval_request(
        self,
        *,
        chat_id: int,
        tool_name: str,
        tool_args: dict[str, Any],
        cwd: str,
        path_env: str | None,
    ) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        """Classify a tool approval request into card/policy metadata or an immediate deny."""
        if tool_name in ("write_file", "edit_file"):
            target_path = extract_file_target_path(tool_args)
            if not target_path:
                reason = "Unable to identify target file path for approval; denied fail-closed."
                self._record_audit(
                    chat_id=chat_id,
                    decision="deny",
                    action="missing_target_path",
                    tool_name=tool_name,
                    target=f"[{tool_name}] <unknown-path>",
                    cwd=cwd,
                    bypass_sandbox=False,
                    reason=reason,
                )
                return None, {"decision": "deny", "reason": reason}
            summary = f"{tool_name} 修改受控或需审批文件"
            bypass_sandbox = False
            display_cmd = f"[{tool_name}] {target_path}"
            card_title = "▎<b>请求授权修改文件</b>"
            protection_tier = classify_protected_file_target(tool_args, cwd)
            if protection_tier == "critical":
                allow_key = None
                flag_reason = "命中受控敏感/安全核心路径（仅限单次授权）"
            elif protection_tier == "bot_code":
                allow_key = (
                    None
                    if self.require_file_approval
                    else BOT_CODE_SESSION_ALLOW_KEY
                )
                flag_reason = (
                    "命中 Bot 业务代码目录（已开启全文件审批，仅限单次授权）"
                    if self.require_file_approval
                    else "命中 Bot 业务代码目录（可按本会话批量放行）"
                )
            else:
                allow_key = None
                flag_reason = "已开启全文件修改审批 (AGY_REQUIRE_FILE_APPROVAL)"
        elif tool_name == "run_command":
            command = str(
                tool_args.get("CommandLine")
                or tool_args.get("command")
                or tool_args.get("commandLine")
                or tool_args.get("cmd")
                or ""
            ).strip()
            summary = str(tool_args.get("toolSummary") or "").strip()
            bypass_sandbox = _is_truthy_arg(
                tool_args.get("BypassSandbox")
                if "BypassSandbox" in tool_args
                else tool_args.get("bypassSandbox")
            )
            display_cmd = command or json.dumps(tool_args, ensure_ascii=False)[:400]
            touches_critical = command_touches_critical_target(command)
            touches_bot_code = (
                not touches_critical and command_touches_bot_code_target(command)
            )
            if touches_critical:
                allow_key = None
            elif touches_bot_code:
                allow_key = (
                    None
                    if (bypass_sandbox or self.require_file_approval)
                    else BOT_CODE_SESSION_ALLOW_KEY
                )
            else:
                allow_key = approval_command_key(
                    command,
                    bypass_sandbox=bypass_sandbox,
                    path_env=path_env,
                )
            card_title = "▎<b>请求授权执行命令</b>"
            if touches_critical:
                flag_reason = "命令涉及受控敏感/安全核心路径，仅限单次授权"
            elif touches_bot_code:
                flag_reason = (
                    "命令涉及 Bot 业务代码且请求出沙箱/全文件审批，仅限单次授权"
                    if (bypass_sandbox or self.require_file_approval)
                    else "命令涉及 Bot 业务代码文件（可按本会话批量放行）"
                )
            else:
                flag_reason = explain_command_approval_reason(
                    command,
                    bypass_sandbox=bypass_sandbox,
                    allow_key=allow_key,
                )
        elif tool_name in READONLY_FILE_TOOLS:
            read_target = extract_read_target_path(tool_args) or json.dumps(
                tool_args, ensure_ascii=False
            )[:400]
            summary = f"{tool_name} 访问受控敏感凭据路径"
            bypass_sandbox = False
            allow_key = None
            display_cmd = f"[{tool_name}] {read_target}"
            card_title = "▎<b>请求授权读取敏感凭据</b>"
            flag_reason = "命中敏感凭据/密钥路径（防提示注入外泄，仅限单次授权）"
        else:
            bypass_sandbox = False
            allow_key = None
            serialized = json.dumps(tool_args, ensure_ascii=False)
            display_cmd = f"[{tool_name}] {serialized}"
            if is_known_tool(tool_name):
                summary = f"内置高风险工具调用: {tool_name}"
                card_title = "▎<b>请求授权调用高风险工具</b>"
                flag_reason = f"内置高风险/后台控制工具 ({tool_name})，仅限单次授权"
            else:
                summary = f"⚠️ 外部/未知工具（MCP 或新工具）: {tool_name}"
                card_title = "▎<b>请求授权调用外部/未知工具</b>"
                flag_reason = f"外部 MCP 或未知工具 ({tool_name})，仅限单次授权"

        return (
            {
                "display_cmd": display_cmd,
                "summary": summary,
                "bypass_sandbox": bypass_sandbox,
                "allow_key": allow_key,
                "card_title": card_title,
                "flag_reason": flag_reason,
            },
            None,
        )

    def _build_pending_card(
        self,
        *,
        request_id: str,
        card_title: str,
        cwd: str,
        flag_reason: str,
        summary: str,
        bypass_sandbox: bool,
        display_cmd: str,
        allow_key: str | None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Render the HTML body and inline buttons for an active approval request."""
        meta_lines: list[str] = []
        if cwd and flag_reason:
            meta_lines.append(
                f"目录  <code>{_h(cwd)}</code>  ·  原因  <i>{_h(flag_reason)}</i>"
            )
        elif cwd:
            meta_lines.append(f"目录  <code>{_h(cwd)}</code>")
        elif flag_reason:
            meta_lines.append(f"原因  <i>{_h(flag_reason)}</i>")
        if summary:
            meta_lines.append(f"说明  <i>{_h(summary)}</i>")
        if bypass_sandbox:
            meta_lines.append("⚠️ <b>请求在沙箱外运行 (BypassSandbox)</b>")

        lines = [f"{card_title}{_CARD_WIDTH_SPACER}"]
        if meta_lines:
            lines.append("<blockquote>" + "\n".join(meta_lines) + "</blockquote>")
        clipped_html = _clip_for_html_pre(display_cmd[:1500], 2800)
        lines.append(f"\n<code>{clipped_html}</code>")
        if len(display_cmd) > 1500:
            lines.append(
                f"\n⚠️ <b>命令过长已截断</b><i>（仅展示前 1500 / {len(display_cmd)} 字符，请谨慎授权）</i>"
            )
        lines.append(f"\n<i>{int(self.approval_timeout)} 秒内未操作将自动拒绝</i>")

        row1 = [
            InlineKeyboardButton("✅ 允许本次", callback_data=f"approve:once:{request_id}")
        ]
        if allow_key:
            if allow_key == BOT_CODE_SESSION_ALLOW_KEY:
                label = "✅ 本会话允许改业务代码"
            else:
                label = f"✅ 本会话允许 {allow_key}"
                if len(label) > 32:
                    label = label[:29] + "..."
            row1.append(
                InlineKeyboardButton(
                    label, callback_data=f"approve:session:{request_id}"
                )
            )
        rows = [
            row1,
            [InlineKeyboardButton("❌ 拒绝", callback_data=f"approve:deny:{request_id}")],
        ]
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def _send_prompt_card(
        self,
        *,
        chat_id: int,
        html_body: str,
        markup: InlineKeyboardMarkup,
        future: asyncio.Future[dict[str, str]],
        cwd: str,
        flag_reason: str,
        display_cmd: str,
    ) -> Any:
        """Send an approval prompt card serialized per chat with retry and plain-text fallback."""
        async with self._send_locks[chat_id]:
            for attempt in range(2):
                if future.done():
                    return None
                try:
                    return await self._bot.send_message(
                        chat_id=chat_id,
                        text=html_body,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                    )
                except RetryAfter as exc:
                    if attempt == 0:
                        await asyncio.sleep(
                            min(_retry_after_seconds(exc) + 0.5, 10.0)
                        )
                        continue
                    raise
                except BadRequest:
                    if future.done():
                        return None
                    plain_lines = [
                        "请求授权操作",
                        f"目录: {cwd}" if cwd else "",
                        f"原因: {flag_reason}" if flag_reason else "",
                        display_cmd[:1500],
                        f"{int(self.approval_timeout)} 秒内未操作将自动拒绝",
                    ]
                    return await self._bot.send_message(
                        chat_id=chat_id,
                        text="\n".join(ln for ln in plain_lines if ln),
                        reply_markup=markup,
                    )
                except TelegramError:
                    if attempt == 0:
                        await asyncio.sleep(0.8)
                        continue
                    raise
        raise TelegramError("Approval prompt delivery exhausted retries.")

    async def _await_approval_decision(
        self,
        *,
        pending: PendingApproval,
        future: asyncio.Future[dict[str, str]],
    ) -> dict[str, str]:
        """Await user callback decision, handling timeout and cancellation cleanly."""
        try:
            return await asyncio.wait_for(future, timeout=self.approval_timeout)
        except asyncio.TimeoutError:
            self.pending_approvals.pop(pending.request_id, None)
            if pending.message is not None:
                try:
                    await pending.message.edit_text(
                        self._render_resolved_card(
                            "⏱️ 已超时 · 自动拒绝",
                            cwd=pending.cwd,
                            flag_reason=pending.flag_reason,
                            command=pending.command,
                        ),
                        parse_mode=ParseMode.HTML,
                        reply_markup=None,
                    )
                except TelegramError:
                    pass
            reason = "Telegram approval timed out."
            self._record_audit(
                chat_id=pending.chat_id,
                decision="deny",
                action="timeout",
                tool_name=pending.tool_name,
                target=pending.command,
                cwd=pending.cwd,
                bypass_sandbox=pending.bypass_sandbox,
                allow_key=pending.allow_key,
                request_id=pending.request_id,
                reason=reason,
            )
            return {"decision": "deny", "reason": reason}
        except asyncio.CancelledError:
            self.pending_approvals.pop(pending.request_id, None)
            reason = "Approval request cancelled."
            self._record_audit(
                chat_id=pending.chat_id,
                decision="deny",
                action="cancelled",
                tool_name=pending.tool_name,
                target=pending.command,
                cwd=pending.cwd,
                bypass_sandbox=pending.bypass_sandbox,
                allow_key=pending.allow_key,
                request_id=pending.request_id,
                reason=reason,
            )
            return {"decision": "deny", "reason": reason}

    async def request_telegram_approval(
        self,
        chat_id: int,
        tool_name: str,
        tool_args: dict[str, Any],
        cwd: str,
        path_env: str | None = None,
    ) -> dict[str, str]:
        meta, early_deny = self._classify_approval_request(
            chat_id=chat_id,
            tool_name=tool_name,
            tool_args=tool_args,
            cwd=cwd,
            path_env=path_env,
        )
        if early_deny is not None or meta is None:
            return early_deny or {"decision": "deny", "reason": "Denied."}

        display_cmd: str = meta["display_cmd"]
        summary: str = meta["summary"]
        bypass_sandbox: bool = meta["bypass_sandbox"]
        allow_key: str | None = meta["allow_key"]
        card_title: str = meta["card_title"]
        flag_reason: str = meta["flag_reason"]

        if allow_key and allow_key in self.session_allowed_cmds.get(chat_id, set()):
            logger.info(
                "Auto-approved session-allowed command (%s) for chat=%s",
                allow_key,
                chat_id,
            )
            reason = f"Session-allowed command ({allow_key}) in Telegram."
            self._record_audit(
                chat_id=chat_id,
                decision="allow",
                action="session_auto",
                tool_name=tool_name,
                target=display_cmd,
                cwd=cwd,
                bypass_sandbox=bypass_sandbox,
                allow_key=allow_key,
                reason=reason,
            )
            return {"decision": "allow", "reason": reason}

        if self._bot is None:
            reason = "Telegram bot application is not ready."
            self._record_audit(
                chat_id=chat_id,
                decision="deny",
                action="error",
                tool_name=tool_name,
                target=display_cmd,
                cwd=cwd,
                bypass_sandbox=bypass_sandbox,
                allow_key=allow_key,
                reason=reason,
            )
            return {"decision": "deny", "reason": reason}

        request_id = secrets.token_hex(6)
        future: asyncio.Future[dict[str, str]] = (
            asyncio.get_running_loop().create_future()
        )
        pending = PendingApproval(
            request_id=request_id,
            chat_id=chat_id,
            command=display_cmd,
            cwd=cwd,
            bypass_sandbox=bypass_sandbox,
            allow_key=allow_key,
            future=future,
            created_at=time.monotonic(),
            tool_name=tool_name,
            flag_reason=flag_reason,
        )
        self.pending_approvals[request_id] = pending

        html_body, markup = self._build_pending_card(
            request_id=request_id,
            card_title=card_title,
            cwd=cwd,
            flag_reason=flag_reason,
            summary=summary,
            bypass_sandbox=bypass_sandbox,
            display_cmd=display_cmd,
            allow_key=allow_key,
        )

        try:
            pending.message = await self._send_prompt_card(
                chat_id=chat_id,
                html_body=html_body,
                markup=markup,
                future=future,
                cwd=cwd,
                flag_reason=flag_reason,
                display_cmd=display_cmd,
            )
            if pending.message is None and future.done():
                return future.result()
            mid = getattr(pending.message, "message_id", None)
            if isinstance(mid, int):
                self.last_prompt_message_id[chat_id] = mid
            if future.done() and pending.message is not None:
                cancel_reason = (
                    future.result().get("reason")
                    if not future.cancelled() and isinstance(future.result(), dict)
                    else "任务已取消，授权请求作废"
                ) or "任务已取消，授权请求作废"
                try:
                    await pending.message.edit_text(
                        self._render_resolved_card(
                            "🛑 已取消 · 请求作废",
                            cwd=cwd,
                            flag_reason=flag_reason,
                            command=display_cmd,
                            extra_note=cancel_reason,
                        ),
                        parse_mode=ParseMode.HTML,
                        reply_markup=None,
                    )
                except TelegramError:
                    pass
                return future.result()
        except TelegramError as exc:
            self.pending_approvals.pop(request_id, None)
            logger.warning("Failed to send Telegram approval prompt: %s", exc)
            reason = f"Failed to send Telegram prompt: {exc}"
            self._record_audit(
                chat_id=chat_id,
                decision="deny",
                action="error",
                tool_name=tool_name,
                target=display_cmd,
                cwd=cwd,
                bypass_sandbox=bypass_sandbox,
                allow_key=allow_key,
                request_id=request_id,
                reason=reason,
            )
            return {"decision": "deny", "reason": reason}

        return await self._await_approval_decision(pending=pending, future=future)

    async def handle_callback(
        self, update: Update, is_allowed: Callable[[Update], bool]
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not is_allowed(update):
            await query.answer("无权操作", show_alert=True)
            return

        parts = (query.data or "").split(":", 2)
        if len(parts) != 3 or parts[0] != "approve":
            await query.answer()
            return
        action, request_id = parts[1], parts[2]

        pending = self.pending_approvals.pop(request_id, None)
        if not pending or pending.future.done():
            await query.answer("该授权请求已过期或已处理", show_alert=True)
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except TelegramError:
                pass
            return

        chat = update.effective_chat
        if not chat or chat.id != pending.chat_id:
            self.pending_approvals[request_id] = pending
            await query.answer("会话不匹配", show_alert=True)
            return

        extra_note = ""
        if action == "once":
            logger.info(
                "Approval callback triggered: action=once, request_id=%s, chat_id=%s",
                request_id,
                pending.chat_id,
            )
            decision = {
                "decision": "allow",
                "reason": "Approved once by user in Telegram.",
            }
            toast = "已授权本次执行"
            header = "✅ 已授权 · 本次执行"
        elif action == "session":
            if pending.allow_key == BOT_CODE_SESSION_ALLOW_KEY:
                self.session_allowed_cmds[pending.chat_id].add(pending.allow_key)
                header = "✅ 已授权 · 本会话放行"
                toast = "本会话已放行改 Bot 业务代码"
            elif pending.allow_key:
                self.session_allowed_cmds[pending.chat_id].add(pending.allow_key)
                short_key = (
                    pending.allow_key[:18] + "…"
                    if len(pending.allow_key) > 19
                    else pending.allow_key
                )
                header = f"✅ 已授权 · 本会话放行 {short_key}"
                toast = f"本会话已放行 {pending.allow_key}"
            else:
                header = "✅ 已授权 · 本次执行"
                toast = "已授权本次执行"
            decision = {
                "decision": "allow",
                "reason": f"Approved for session ({pending.allow_key or 'once'}) by user in Telegram.",
            }
        else:
            decision = {
                "decision": "deny",
                "reason": "Denied by user in Telegram.",
            }
            toast = "已拒绝执行"
            header = "❌ 已拒绝 · 本次操作"

        actor = update.effective_user
        actor_id = actor.id if actor else None
        audit_action = action if action in ("once", "session") else "deny"
        self._record_audit(
            chat_id=pending.chat_id,
            decision=decision["decision"],
            action=audit_action,
            tool_name=pending.tool_name,
            target=pending.command,
            cwd=pending.cwd,
            bypass_sandbox=pending.bypass_sandbox,
            allow_key=pending.allow_key,
            request_id=pending.request_id,
            actor_id=actor_id,
            reason=decision["reason"],
        )
        pending.future.set_result(decision)
        await query.answer(toast)

        resolved_html = self._render_resolved_card(
            header,
            cwd=pending.cwd,
            flag_reason=pending.flag_reason,
            command=pending.command,
            extra_note=extra_note,
        )
        try:
            await query.edit_message_text(
                resolved_html,
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                logger.debug("Approval edit ignored: %s", exc)
        except TelegramError as exc:
            logger.debug("Approval edit error: %s", exc)
