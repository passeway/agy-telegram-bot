"""Parser for `agy --output-format stream-json` NDJSON output."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


def _extract_text_from_content(content: Any) -> str:
    """Extract concatenated text from string or list-of-blocks content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                item_type = item.get("type")
                if item_type in (None, "text", "output_text"):
                    text = item.get("text") or item.get("content")
                    if isinstance(text, str):
                        parts.append(text)
        return "".join(parts)
    if isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str):
            return text
    return ""


def _extract_tool_names_from_content(content: Any) -> list[str]:
    names: list[str] = []
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") in ("tool_use", "tool_call"):
                name = item.get("name") or item.get("tool_name")
                if isinstance(name, str) and name:
                    names.append(name)
    return names


@dataclass
class StreamState:
    conversation_id: str | None = None
    assistant_chunks: list[str] = field(default_factory=list)
    final_result: str | None = None
    active_tool: str | None = None
    tool_history: list[str] = field(default_factory=list)
    raw_lines: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    duration_seconds: float | None = None
    error_message: str | None = None
    is_error: bool = False
    saw_checkpoint: bool = False
    checkpoint_active: bool = False
    checkpoint_succeeded: bool = False
    checkpoint_failed: bool = False
    saw_step_error: bool = False
    oversized_events: int = 0
    oversized_terminal: bool = False
    done: bool = False

    @property
    def has_turn_activity(self) -> bool:
        """Return True if this turn already produced output, tool calls, checkpoints, or errors."""
        return bool(
            self.assistant_chunks
            or self.oversized_events
            or self.final_result
            or self.tool_history
            or self.saw_checkpoint
            or self.saw_step_error
            or self.is_error
        )

    def _capture_conversation_id(self, obj: dict[str, Any]) -> None:
        for key in ("conversation_id", "conversationId", "session_id", "sessionId"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                self.conversation_id = val.strip()

    def _record_tool(self, tool_name: str, active: bool) -> bool:
        changed = False
        if tool_name and (not self.tool_history or self.tool_history[-1] != tool_name):
            self.tool_history.append(tool_name)
            changed = True
        new_active = tool_name if active else None
        if self.active_tool != new_active:
            self.active_tool = new_active
            changed = True
        return changed

    def _feed_agy_event(self, ev_name: str, event: dict[str, Any]) -> bool:
        """Handle native Antigravity CLI stream-json events (`{"event": ...}`)."""
        changed = False

        if ev_name == "init":
            if isinstance(event.get("init"), dict):
                self._capture_conversation_id(event["init"])
            return changed

        if ev_name == "step_update":
            step = event.get("step_update")
            if not isinstance(step, dict):
                return changed
            self._capture_conversation_id(step)

            step_type = str(step.get("step_type") or "").lower()
            step_state = str(step.get("state") or "").upper()
            text_delta = step.get("text_delta")
            text_full = step.get("text")

            if step_type in ("agent_response", "planner_response", "response"):
                if isinstance(text_delta, str) and text_delta:
                    self.assistant_chunks.append(text_delta)
                    self.active_tool = None
                    self.saw_step_error = False
                    changed = True
                elif isinstance(text_full, str) and text_full:
                    joined = "".join(self.assistant_chunks)
                    if text_full != joined:
                        self.assistant_chunks = [text_full]
                        self.active_tool = None
                        self.saw_step_error = False
                        changed = True
                return changed

            if step_type == "checkpoint":
                self.saw_checkpoint = True
                if step_state in ("ERROR", "CANCELLED", "CANCELED"):
                    self.checkpoint_failed = True
                    self.checkpoint_succeeded = False
                    self.saw_step_error = True
                    if self.checkpoint_active:
                        self.checkpoint_active = False
                        changed = True
                    err = step.get("error") or step.get("message")
                    if isinstance(err, str) and err.strip():
                        self.error_message = err.strip()
                        self.is_error = True
                        changed = True
                    return changed
                if step_state in ("DONE", "COMPLETED", "SUCCESS"):
                    self.checkpoint_succeeded = True
                    self.checkpoint_failed = False
                    if self.checkpoint_active:
                        self.checkpoint_active = False
                        changed = True
                    return changed
                self.checkpoint_failed = False
                if not self.checkpoint_active:
                    self.checkpoint_active = True
                    changed = True
                return changed

            if step_type and step_type not in (
                "user_input",
                "system",
                "system_message",
                "ephemeral_message",
                "thinking",
            ):
                tool_label = (
                    step.get("tool_name")
                    or step.get("tool")
                    or step_type
                )
                if isinstance(tool_label, str) and tool_label:
                    is_active = step_state not in ("DONE", "ERROR", "CANCELLED", "CANCELED")
                    if self._record_tool(tool_label, active=is_active):
                        changed = True

            if step_state in ("ERROR", "CANCELLED", "CANCELED"):
                self.saw_step_error = True
                err = step.get("error") or step.get("message")
                if isinstance(err, str) and err.strip():
                    self.error_message = err.strip()
                    self.is_error = True
                    changed = True
            return changed

        if ev_name == "result":
            res = event.get("result")
            payload = res if isinstance(res, dict) else event
            self._capture_conversation_id(payload)

            status = str(payload.get("status") or "").upper()
            if payload.get("is_error") or status in ("ERROR", "FAILED", "CANCELLED", "CANCELED"):
                self.is_error = True
            elif payload.get("is_error") is False or status in ("SUCCESS", "OK", "COMPLETED"):
                self.is_error = False
                self.error_message = None

            for key in ("response", "result", "text", "output"):
                val = payload.get(key)
                if isinstance(val, str) and val.strip():
                    self.final_result = val
                    changed = True
                    break

            if self.final_result is None and isinstance(payload.get("command"), dict):
                cmd_obj = payload["command"]
                for key in ("message", "summary", "response", "text"):
                    val = cmd_obj.get(key)
                    if isinstance(val, str) and val.strip():
                        self.final_result = val.strip()
                        changed = True
                        break

            err = payload.get("error") or payload.get("message")
            if isinstance(err, str) and err.strip() and self.is_error:
                self.error_message = err.strip()
                changed = True

            dur = payload.get("duration_seconds")
            if isinstance(dur, (int, float)):
                self.duration_seconds = float(dur)

            usage_obj = payload.get("usage")
            if isinstance(usage_obj, dict):
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "thinking_tokens",
                    "cache_read_tokens",
                    "total_tokens",
                ):
                    val = usage_obj.get(key)
                    if isinstance(val, (int, float)):
                        self.usage[key] = int(val)

            self.active_tool = None
            self.checkpoint_active = False
            self.done = True
            return changed

        if ev_name == "error":
            err_obj = event.get("error")
            if isinstance(err_obj, dict):
                msg = err_obj.get("message") or json.dumps(err_obj, ensure_ascii=False)
            else:
                msg = err_obj or event.get("message") or json.dumps(event, ensure_ascii=False)
            self.error_message = str(msg)
            self.is_error = True
            self.active_tool = None
            self.checkpoint_active = False
            self.done = True
            return True

        return changed

    def feed_line(self, line: str) -> bool:
        """Feed one stdout line. Returns True if user-visible state changed."""
        stripped = line.strip()
        if not stripped:
            return False

        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            # Ignore CLI startup warning lines in raw fallback unless nothing else arrives
            self.raw_lines.append(stripped)
            return False

        if not isinstance(event, dict):
            self.raw_lines.append(stripped)
            return False

        self._capture_conversation_id(event)

        # Native agy stream-json schema: {"event": "init" | "step_update" | "result" | "error", ...}
        if isinstance(event.get("event"), str):
            return self._feed_agy_event(event["event"].lower(), event)

        # Secondary compatibility for {"type": ...} NDJSON schemas
        changed = False
        ev_type = str(event.get("type") or "").lower()

        if ev_type == "init":
            return changed

        if ev_type in ("tool_use", "tool_call"):
            tool_obj = event.get("tool")
            name = (
                event.get("tool_name")
                or event.get("name")
                or (tool_obj.get("name") if isinstance(tool_obj, dict) else None)
            )
            if isinstance(name, str) and name:
                changed = self._record_tool(name, active=True)
            return changed

        if ev_type in ("tool_result", "tool_response"):
            if self.active_tool is not None:
                self.active_tool = None
                changed = True
            return changed

        if ev_type in ("assistant", "message", "text", "content_block_delta"):
            role = event.get("role")
            if role and role != "assistant":
                return changed

            payload = event.get("message") if isinstance(event.get("message"), dict) else event
            content = payload.get("content")
            tool_names = _extract_tool_names_from_content(content)
            for name in tool_names:
                if self._record_tool(name, active=True):
                    changed = True

            text = ""
            if isinstance(payload.get("delta"), dict):
                text = _extract_text_from_content(payload["delta"])
            elif isinstance(payload.get("delta"), str):
                text = payload["delta"]
            elif content is not None:
                text = _extract_text_from_content(content)
            elif isinstance(payload.get("text"), str):
                text = payload["text"]

            if text:
                is_delta = bool(event.get("delta") is True or ev_type == "content_block_delta")
                if is_delta:
                    self.assistant_chunks.append(text)
                else:
                    joined = "".join(self.assistant_chunks)
                    if not joined or text != joined:
                        if joined and not joined.endswith("\n") and not text.startswith("\n"):
                            self.assistant_chunks.append("\n")
                        self.assistant_chunks.append(text)
                self.active_tool = None
                changed = True
            return changed

        if ev_type == "result":
            return self._feed_agy_event("result", event)

        if ev_type == "error":
            return self._feed_agy_event("error", event)

        # Single-object JSON fallback
        for key in ("response", "result"):
            val = event.get(key)
            if isinstance(val, str) and val.strip():
                self.final_result = val
                return True

        return changed

    def progress_preview(self, max_chars: int = 3000, verbose: bool = False) -> str:
        """Build a live progress string for Telegram streaming."""
        text = (self.final_result or "".join(self.assistant_chunks)).strip()
        if not verbose:
            if not text:
                return "📦 正在压缩会话上下文..." if self.checkpoint_active else ""
            if len(text) > max_chars:
                text = "…\n" + text[-max_chars:]
            return text

        lines: list[str] = []
        if self.checkpoint_active:
            lines.append("📦 正在压缩会话上下文...")
        elif self.active_tool:
            lines.append(f"🔧 正在调用工具: {self.active_tool}")
        elif self.tool_history:
            lines.append(
                f"⚙️ 已调用工具 ({len(self.tool_history)}): {', '.join(self.tool_history[-3:])}"
            )
        else:
            lines.append("⏳ 思考中...")

        if text:
            if len(text) > max_chars:
                text = "…\n" + text[-max_chars:]
            lines.append("")
            lines.append(text)

        return "\n".join(lines)

    def final_text(self) -> str:
        """Return the best available final response text."""
        body = ""
        if self.final_result and self.final_result.strip():
            body = self.final_result.strip()
        else:
            joined = "".join(self.assistant_chunks).strip()
            if joined:
                body = joined

        if self.is_error:
            err_detail = (self.error_message or "").strip()
            err_line = (
                f"❌ 错误: {err_detail}"
                if err_detail
                else "❌ 执行失败（任务未正常完成）"
            )
            if body and body != err_detail:
                return f"{body}\n\n{err_line}"
            return err_line

        if self.checkpoint_failed:
            fail_line = "⚠️ 上下文压缩未完成（检查点步骤失败）。"
            if body:
                return f"{body}\n\n{fail_line}"
            return fail_line

        if body:
            return body
        if self.error_message:
            return f"❌ 错误: {self.error_message}"
        if self.checkpoint_succeeded or (
            self.saw_checkpoint and not self.done and not self.checkpoint_active
        ):
            return "✅ 会话上下文已压缩，核心记忆已保留。"
        if self.raw_lines:
            return "\n".join(self.raw_lines).strip()
        return "(无输出)"
