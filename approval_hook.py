"""Antigravity CLI PreToolUse hook that delegates command approval to agy-telegram-bot."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

VALID_DECISIONS = frozenset({"auto_approve", "allow", "deny", "ask", "force_ask"})


def emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _post_approval(
    approval_url: str,
    approval_token: str,
    chat_id: int,
    tool_name: str,
    tool_args: dict[str, Any],
    cwd: str,
    conversation_id: str,
) -> dict[str, Any]:
    """Send approval request to the bot's local loopback callback server (stdlib-only)."""
    body = json.dumps(
        {
            "chat_id": chat_id,
            "tool_name": tool_name,
            "tool_args": tool_args,
            "cwd": cwd,
            "conversation_id": conversation_id,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(
        approval_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {approval_token}",
        },
    )
    # Bypass HTTP_PROXY/HTTPS_PROXY when talking to 127.0.0.1
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=125.0) as resp:
        raw_resp = resp.read().decode("utf-8", errors="replace")

    parsed = json.loads(raw_resp)
    if isinstance(parsed, dict) and parsed.get("decision") in VALID_DECISIONS:
        out: dict[str, Any] = {"decision": parsed["decision"]}
        if isinstance(parsed.get("reason"), str) and parsed["reason"].strip():
            out["reason"] = parsed["reason"].strip()
        return out
    raise ValueError(f"Invalid approval response: {parsed}")


def main() -> int:
    approval_url = os.environ.get("AGY_TG_APPROVAL_URL", "").strip()
    approval_token = os.environ.get("AGY_TG_APPROVAL_TOKEN", "").strip()
    raw_chat_id = os.environ.get("AGY_TG_CHAT_ID", "").strip()

    # Outside agy-telegram-bot (or in unsafe/plan mode), delegate to normal agy policy.
    if not approval_url or not approval_token or not raw_chat_id:
        emit({"decision": "allow"})
        return 0

    try:
        chat_id = int(raw_chat_id)
    except ValueError:
        emit({"decision": "allow"})
        return 0

    raw_stdin = sys.stdin.read()
    try:
        hook_input = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except json.JSONDecodeError:
        hook_input = {}

    tool_call = hook_input.get("toolCall")
    if not isinstance(tool_call, dict):
        tool_call = {}

    tool_name = str(tool_call.get("name") or "run_command")
    tool_args_raw = tool_call.get("args")
    tool_args: dict[str, Any] = tool_args_raw if isinstance(tool_args_raw, dict) else {}
    cwd = str(hook_input.get("cwd") or "")
    conversation_id = str(hook_input.get("conversationId") or "")

    try:
        result = _post_approval(
            approval_url=approval_url,
            approval_token=approval_token,
            chat_id=chat_id,
            tool_name=tool_name,
            tool_args=tool_args,
            cwd=cwd,
            conversation_id=conversation_id,
        )
        emit(result)
        return 0
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        sys.stderr.write(f"telegram approval hook error: {exc}\n")

    emit(
        {
            "decision": "deny",
            "reason": "Telegram approval request failed or timed out.",
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
