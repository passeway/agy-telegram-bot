"""Core turn execution loop, stream reading, and result formatting (`TurnRunnerMixin`)."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from agy_telemetry import (
    ChatConfig,
    ContextStats,
    format_empty_turn_fallback,
    format_tokens,
    format_turn_footer,
    read_context_stats as _default_read_context_stats,
)
from services.redelivery import DeliveryReceipt, PartialReplyDeliveryError, _PARTIAL_REDELIVERY_HEADER
from services.session_service import WorkdirNotAllowedError, WorkdirNotFoundError
from session_runtime import (
    PersistentSession,
    StreamLineTooLongError,
    _readline_safe as _default_readline_safe,
)
from stream_parser import StreamState

if TYPE_CHECKING:
    from handlers.messaging import _QueuedTurn

logger = logging.getLogger("agy-telegram-bot")


def _get_readline_safe() -> Any:
    """Honor monkeypatches on `bot._readline_safe` while keeping module decoupling."""
    bot_mod = sys.modules.get("bot")
    if bot_mod is not None:
        fn = getattr(bot_mod, "_readline_safe", None)
        if callable(fn):
            return fn
    return _default_readline_safe


def _get_read_context_stats() -> Any:
    """Honor monkeypatches on `bot.read_context_stats` while keeping module decoupling."""
    bot_mod = sys.modules.get("bot")
    if bot_mod is not None:
        fn = getattr(bot_mod, "read_context_stats", None)
        if callable(fn):
            return fn
    return _default_read_context_stats


class TurnRunnerMixin:
    """Core persistent-session turn loop, queue draining, and result post-processing."""

    async def _run_turn(
        self: Any,
        update: Update,
        chat_id: int,
        cfg: ChatConfig,
        prompt: str,
        session: PersistentSession,
        status_msg_box: list[Any],
    ) -> tuple[StreamState, bool]:
        """Run one turn on a persistent session. Returns (state, ended_with_eof)."""
        state = StreamState(conversation_id=cfg.conversation_id)
        last_edit_ts = 0.0
        last_preview = ""
        turn_start = time.monotonic()

        await session.send_turn(prompt)
        assert session.proc.stdout is not None
        last_activity_ts = time.monotonic()
        readline_fn = _get_readline_safe()

        async def _next_stream_line() -> bytes:
            nonlocal last_activity_ts
            if self.turn_idle_timeout <= 0:
                return await readline_fn(session.proc.stdout, raise_on_overflow=True)
            read_task = asyncio.create_task(
                readline_fn(session.proc.stdout, raise_on_overflow=True)
            )
            try:
                while True:
                    if self.approval_bridge.has_pending_for_chat(chat_id):
                        last_activity_ts = time.monotonic()
                    elapsed = time.monotonic() - last_activity_ts
                    remaining = self.turn_idle_timeout - elapsed
                    if remaining <= 0:
                        raise asyncio.TimeoutError(
                            f"No output from agy session for {self.turn_idle_timeout:.0f}s"
                        )
                    step = min(remaining, 30.0)
                    done, _ = await asyncio.wait({read_task}, timeout=step)
                    if read_task in done:
                        return read_task.result()
            finally:
                if not read_task.done():
                    read_task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await read_task

        while True:
            try:
                raw_line = await _next_stream_line()
            except StreamLineTooLongError as exc:
                last_activity_ts = time.monotonic()
                state.oversized_events += 1
                if exc.is_terminal_event:
                    logger.warning(
                        "Oversized terminal stream event (%s, %d bytes > %d limit) for chat=%s; ending turn.",
                        exc.event_kind,
                        exc.bytes_read,
                        exc.limit_bytes,
                        chat_id,
                    )
                    state.oversized_terminal = True
                    if exc.has_error_hint:
                        state.is_error = True
                    state.active_tool = None
                    state.checkpoint_active = False
                    state.done = True
                    session.touch()
                    state.duration_seconds = time.monotonic() - turn_start
                    return state, False
                if not exc.is_known_non_terminal_event:
                    logger.warning(
                        "Unclassified oversized stream event (%d bytes > %d limit) for chat=%s; aborting turn to avoid hang.",
                        exc.bytes_read,
                        exc.limit_bytes,
                        chat_id,
                    )
                    state.oversized_terminal = True
                    state.active_tool = None
                    state.checkpoint_active = False
                    state.duration_seconds = time.monotonic() - turn_start
                    return state, False
                logger.warning(
                    "Skipped oversized %s stream event (%d bytes > %d limit) for chat=%s",
                    exc.event_kind,
                    exc.bytes_read,
                    exc.limit_bytes,
                    chat_id,
                )
                continue
            if not raw_line:
                return state, True
            last_activity_ts = time.monotonic()
            line = raw_line.decode("utf-8", errors="replace")
            changed = state.feed_line(line)

            if state.conversation_id and state.conversation_id != cfg.conversation_id:
                cfg.conversation_id = state.conversation_id
                self.store.save()

            if state.done:
                session.touch()
                state.duration_seconds = time.monotonic() - turn_start
                return state, False

            now = time.monotonic()
            if changed and (now - last_edit_ts) >= 1.5:
                preview = state.progress_preview(verbose=cfg.verbose)
                if preview and preview != last_preview:
                    try:
                        if status_msg_box[0] is None:
                            if not self.approval_bridge.has_pending_for_chat(chat_id):
                                status_msg_box[0] = await self.safe_reply_md(
                                    update, preview
                                )
                                last_preview = preview
                                last_edit_ts = now
                        elif (
                            not self.approval_bridge.has_pending_for_chat(chat_id)
                            and self._is_above_approval_card(chat_id, status_msg_box[0])
                        ):
                            old_msg = status_msg_box[0]
                            new_msg = await self.safe_reply_md(update, preview)
                            status_msg_box[0] = new_msg
                            await self._retire_old_status_msg(old_msg)
                            last_preview = preview
                            last_edit_ts = now
                        else:
                            await self.safe_edit(status_msg_box[0], preview)
                            last_preview = preview
                            last_edit_ts = now
                    except TelegramError as exc:
                        logger.warning(
                            "Progress update failed for chat=%s (%s); continuing agy turn.",
                            chat_id,
                            exc,
                        )
                        last_edit_ts = now

    async def execute_prompt(
        self: Any,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        prompt: str,
    ) -> None:
        chat_id = update.effective_chat.id
        scheduled_id = getattr(update, "scheduled_job_id", "")
        if scheduled_id:
            update._schedule_managed = True
        if chat_id in self.running_chats:
            await self._enqueue_busy_prompt(chat_id, update, context, prompt)
            return

        lock = self.chat_locks[chat_id]
        self.running_chats.add(chat_id)
        self.cancelled_chats.discard(chat_id)
        try:
            async with lock:
                if chat_id in self.cancelled_chats or self._shutting_down:
                    if scheduled_id:
                        update._schedule_finished = True
                        self._scheduled_transition(scheduled_id, "cancelled")
                    await self._clear_chat_queue(chat_id)
                    return
                cur_update, cur_context, cur_prompt = update, context, prompt
                while True:
                    self.running_chats.add(chat_id)
                    current_job_id = getattr(cur_update, "scheduled_job_id", "")
                    if current_job_id:
                        self._scheduled_transition(current_job_id, "running")
                    try:
                        was_cancelled = await self._run_single_prompt(
                            chat_id, cur_update, cur_context, cur_prompt
                        )
                    except BaseException as exc:
                        if current_job_id:
                            cur_update._schedule_finished = True
                            self._scheduled_transition(
                                current_job_id,
                                "error" if isinstance(exc, Exception) else "cancelled",
                            )
                        raise
                    if current_job_id:
                        outcome = (
                            "cancelled"
                            if was_cancelled or chat_id in self.cancelled_chats or self._shutting_down
                            else getattr(cur_update, "_schedule_outcome", "error")
                        )
                        cur_update._schedule_finished = True
                        self._scheduled_transition(current_job_id, outcome)
                        receipt = getattr(cur_update, "_scheduled_delivery_receipt", None)
                        if outcome == "delivery_pending" and receipt is not None:
                            job = self.schedule_store.jobs.get(current_job_id)
                            if job is not None:
                                pending = getattr(self, "_pending_schedule_receipts", None)
                                if pending is None:
                                    pending = self._pending_schedule_receipts = {}
                                pending[current_job_id] = receipt
                                receipt.attach(
                                    lambda job=job, receipt=receipt: self._scheduled_delivery_sent(job, receipt)
                                )
                    if (
                        was_cancelled
                        or chat_id in self.cancelled_chats
                        or self._shutting_down
                    ):
                        await self._clear_chat_queue(chat_id)
                        break
                    next_item: _QueuedTurn | None = None
                    while True:
                        q = self.pending_queues.get(chat_id)
                        if not q:
                            break
                        candidate = q[0]
                        if (
                            candidate.notice_done is not None
                            and not candidate.notice_done.is_set()
                        ):
                            await candidate.notice_done.wait()
                            if chat_id in self.cancelled_chats or self._shutting_down:
                                await self._clear_chat_queue(chat_id)
                                next_item = None
                                break
                            continue
                        q.popleft()
                        if candidate.retired or not candidate.accepted:
                            continue
                        next_item = candidate
                        break
                    if next_item is None:
                        if chat_id in self.cancelled_chats or self._shutting_down:
                            await self._clear_chat_queue(chat_id)
                        else:
                            self.running_chats.discard(chat_id)
                        break
                    next_item.retired = True
                    next_item.retire_fallback = None
                    if getattr(next_item, "scheduled_job_id", ""):
                        self._scheduled_transition(next_item.scheduled_job_id, "running")
                    try:
                        await self._retire_queue_notice(next_item.notice_msg)
                    except BaseException as exc:
                        if getattr(next_item, "scheduled_job_id", ""):
                            next_item.update._schedule_finished = True
                            self._scheduled_transition(
                                next_item.scheduled_job_id,
                                "error" if isinstance(exc, Exception) else "cancelled",
                            )
                        raise
                    if chat_id in self.cancelled_chats or self._shutting_down:
                        if getattr(next_item, "scheduled_job_id", ""):
                            next_item.update._schedule_finished = True
                            self._scheduled_transition(next_item.scheduled_job_id, "cancelled")
                        await self._clear_chat_queue(chat_id)
                        break
                    cur_update = next_item.update
                    cur_context = next_item.context
                    cur_prompt = next_item.prompt
        finally:
            self.running_chats.discard(chat_id)
            self.cancelled_chats.discard(chat_id)

    async def _format_eof_result(
        self: Any, chat_id: int, session: PersistentSession, state: StreamState
    ) -> str:
        """Close crashed/exited session and build an informative user-facing error or partial notice."""
        with suppress(asyncio.TimeoutError, Exception):
            await asyncio.wait_for(session.proc.wait(), timeout=1.0)
        err_tail = "\n".join(list(session.stderr_lines)[-20:]).strip()
        rc = session.proc.returncode
        await self._close_session(chat_id)
        final_text = state.final_text()
        if final_text == "(无输出)":
            tool_note = (
                f"\n已执行工具: {', '.join(state.tool_history[-5:])}"
                if state.tool_history
                else ""
            )
            return (
                f"❌ agy 会话意外退出 (code={rc}):{tool_note}\n"
                f"{err_tail or '(无 stderr 输出)'}"
            )
        if not state.done:
            err_note = f"\n```\n{err_tail[-600:]}\n```" if err_tail else ""
            return (
                f"{final_text}\n\n"
                f"⚠️ **注意：agy 会话在执行中途意外退出** (`code={rc}`)，"
                f"为避免重复副作用未自动重跑。{err_note}"
            )
        return final_text

    @staticmethod
    async def _format_compact_result(
        cfg: ChatConfig,
        state: StreamState,
        pre_compact_checkpoints: int | None,
        ctx_stats: ContextStats | None,
    ) -> tuple[str, ContextStats | None]:
        """Verify strict checkpoint evidence for `/compact` when stream returned no body text."""
        if state.checkpoint_failed:
            return (
                "⚠️ **上下文压缩未完成**\n\n"
                "> 压缩检查点步骤异常失败，上下文可能未被压缩；请发送 /context 核对或稍后重试。",
                ctx_stats,
            )
        read_stats = _get_read_context_stats()
        if ctx_stats is None:
            ctx_stats = await asyncio.to_thread(read_stats, cfg.conversation_id)
        new_transcript_checkpoint = bool(
            pre_compact_checkpoints is not None
            and ctx_stats is not None
            and ctx_stats.compacted_after_last_call
            and ctx_stats.checkpoints > pre_compact_checkpoints
        )
        if (
            new_transcript_checkpoint
            and ctx_stats is not None
            and ctx_stats.pre_compact_context_tokens > 0
        ):
            return (
                "✅ **会话上下文已压缩**\n\n"
                f"> 上下文已从 `{format_tokens(ctx_stats.pre_compact_context_tokens)}` "
                f"压缩至摘要 `~{format_tokens(ctx_stats.context_tokens)}`，核心工作记忆已保留。",
                ctx_stats,
            )
        if state.checkpoint_succeeded or new_transcript_checkpoint:
            return (
                "✅ **会话上下文已压缩**\n\n"
                "> 历史对话已归纳为检查点摘要，核心工作记忆已保留。",
                ctx_stats,
            )
        return (
            "⚠️ **压缩结果未能确认**\n\n"
            "> 本轮未收到压缩输出，也未检测到新的检查点记录；请发送 /context 核对当前上下文占用。",
            ctx_stats,
        )

    async def _apply_overflow_and_footer(
        self: Any,
        chat_id: int,
        cfg: ChatConfig,
        state: StreamState,
        hit_eof: bool,
        ctx_stats: ContextStats | None,
        final_text: str,
    ) -> str:
        """Append oversized-event notices and optional verbose context/latency footer."""
        if state.oversized_events > 0:
            if state.oversized_terminal and not state.done:
                await self._close_session(chat_id)
                overflow_note = (
                    "⚠️ **提示**：本轮遇到无法识别类型的超长流输出事件（超过 8 MiB），"
                    "为避免永久等待已中止本轮并重置会话，结果可能不完整。"
                )
            elif state.oversized_terminal:
                overflow_note = (
                    "⚠️ **提示**：本轮结束事件超出单行大小上限（8 MiB）已被截断，"
                    "最终结果可能不完整。"
                )
            else:
                overflow_note = (
                    f"⚠️ **提示**：本轮有 {state.oversized_events} 条流输出事件超出单行大小上限（8 MiB）"
                    "已被跳过，可能缺失部分明细。"
                )
            final_text = (
                overflow_note
                if final_text == "(无输出)"
                else f"{final_text}\n\n{overflow_note}"
            )

        if cfg.verbose and not hit_eof and not state.is_error:
            if ctx_stats is None:
                read_stats = _get_read_context_stats()
                ctx_stats = await asyncio.to_thread(read_stats, cfg.conversation_id)
            footer = format_turn_footer(ctx_stats, state, fallback_model=cfg.model)
            if footer:
                final_text = final_text + footer

        return final_text

    async def _run_single_prompt(
        self: Any,
        chat_id: int,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        prompt: str,
    ) -> bool:
        """Execute one locked prompt turn. Returns True if cancelled by /stop."""
        cfg = self.store.get(chat_id)
        stop_typing = asyncio.Event()
        typing_task = asyncio.create_task(
            self._typing_loop(context.bot, chat_id, stop_typing)
        )
        self.running_chats.add(chat_id)
        status_msg_box: list[Any] = [None]
        is_compact = prompt.lstrip().startswith("/compact")
        was_cancelled = False
        scheduled = bool(getattr(update, "scheduled_job_id", ""))
        if scheduled:
            update._schedule_outcome = "error"
        read_stats = _get_read_context_stats()

        try:
            if self._undelivered_replies.get(chat_id):
                self._schedule_redelivery(chat_id, bot=context.bot, immediate=True)

            async def _abort_if_cancelled() -> bool:
                if chat_id in self.cancelled_chats or self._shutting_down:
                    await self._close_session(chat_id)
                    if status_msg_box[0] is not None:
                        with suppress(TelegramError):
                            await self.send_final_reply(
                                update, status_msg_box[0], "🛑 任务已中断。"
                            )
                    return True
                return False

            pre_compact_checkpoints: int | None = None
            if is_compact:
                if cfg.conversation_id:
                    pre_stats = await asyncio.to_thread(read_stats, cfg.conversation_id)
                    if pre_stats is not None:
                        pre_compact_checkpoints = pre_stats.checkpoints
                try:
                    status_msg_box[0] = await self.safe_reply_md(
                        update, "📦 正在压缩会话上下文，保留核心记忆..."
                    )
                except TelegramError as exc:
                    logger.warning(
                        "Initial /compact status reply failed for chat=%s (%s); continuing.",
                        chat_id,
                        exc,
                    )
            if await _abort_if_cancelled():
                was_cancelled = True
                return True

            session, reused = await self._get_or_start_session(chat_id, cfg)
            if await _abort_if_cancelled():
                was_cancelled = True
                return True

            try:
                state, hit_eof = await self._run_turn(
                    update, chat_id, cfg, prompt, session, status_msg_box
                )
            except (BrokenPipeError, ConnectionResetError):
                hit_eof = True
                state = StreamState(conversation_id=cfg.conversation_id)

            if (
                hit_eof
                and reused
                and chat_id not in self.cancelled_chats
                and not self._shutting_down
                and not state.has_turn_activity
            ):
                logger.warning(
                    "Idle warm agy session for chat=%s exited before turn activity; restarting once.",
                    chat_id,
                )
                await self._close_session(chat_id)
                if await _abort_if_cancelled():
                    was_cancelled = True
                    return True
                session = await self._start_session(chat_id, cfg)
                if await _abort_if_cancelled():
                    was_cancelled = True
                    return True
                state, hit_eof = await self._run_turn(
                    update, chat_id, cfg, prompt, session, status_msg_box
                )

            if await _abort_if_cancelled():
                was_cancelled = True
                return True

            if hit_eof:
                final_text = await self._format_eof_result(chat_id, session, state)
            else:
                final_text = state.final_text()

            ctx_stats: ContextStats | None = None
            if (
                not hit_eof
                and not is_compact
                and (not state.final_result or state.saw_step_error)
                and cfg.conversation_id
            ):
                ctx_stats = await asyncio.to_thread(read_stats, cfg.conversation_id)
                fallback_note = format_empty_turn_fallback(ctx_stats, state)
                if fallback_note:
                    final_text = (
                        fallback_note
                        if final_text == "(无输出)"
                        else f"{final_text}\n\n{fallback_note}"
                    )

            if (
                is_compact
                and not hit_eof
                and not state.is_error
                and not state.final_result
                and not state.assistant_chunks
            ):
                final_text, ctx_stats = await self._format_compact_result(
                    cfg, state, pre_compact_checkpoints, ctx_stats
                )

            final_text = await self._apply_overflow_and_footer(
                chat_id, cfg, state, hit_eof, ctx_stats, final_text
            )

            delivery_pending = False
            try:
                await self.send_final_reply(update, status_msg_box[0], final_text)
            except PartialReplyDeliveryError as exc:
                delivery_pending = True
                receipt = DeliveryReceipt() if scheduled else None
                if scheduled:
                    update._scheduled_delivery_receipt = receipt
                logger.error(
                    "Partial final reply delivery for chat=%s (%s); buffering remaining chunks only.",
                    chat_id,
                    exc,
                )
                self._record_undelivered_reply(
                    chat_id,
                    f"{_PARTIAL_REDELIVERY_HEADER}{exc.remaining_text}",
                    bot=context.bot, receipt=receipt,
                )
            except TelegramError as exc:
                delivery_pending = True
                receipt = DeliveryReceipt() if scheduled else None
                if scheduled:
                    update._scheduled_delivery_receipt = receipt
                logger.error(
                    "Failed to deliver final reply for chat=%s after completed turn: %s; buffering for redelivery.",
                    chat_id,
                    exc,
                )
                self._record_undelivered_reply(chat_id, final_text, bot=context.bot, receipt=receipt)
            if scheduled:
                if hit_eof or state.is_error or state.saw_step_error or state.oversized_terminal:
                    update._schedule_outcome = "error"
                else:
                    update._schedule_outcome = "delivery_pending" if delivery_pending else "ok"
            return False

        except WorkdirNotAllowedError as exc:
            with suppress(TelegramError):
                await self.send_final_reply(
                    update,
                    status_msg_box[0],
                    f"🔒 **当前工作目录不在允许范围内**\n\n> 目录 `{exc.workdir}` 超出 `ALLOWED_WORKDIRS` 限制，已拒绝启动会话；请先发送 `/cd <允许目录>`。",
                )
            return False
        except WorkdirNotFoundError as exc:
            with suppress(TelegramError):
                await self.send_final_reply(
                    update,
                    status_msg_box[0],
                    f"❌ **当前工作目录不存在**\n\n> 目录 `{exc.workdir}` 已被删除或不可访问，为避免误操作其他位置已拒绝启动会话；请先发送 `/cd <有效目录>` 切换后再试。",
                )
            return False
        except asyncio.TimeoutError:
            mins = self.turn_idle_timeout / 60.0
            logger.warning(
                "Turn idle timeout reached (%.1f min) for chat=%s; closing stalled session.",
                mins,
                chat_id,
            )
            await self._close_session(chat_id, force=True)
            timeout_label = (
                f"{int(mins)} 分钟"
                if mins >= 1.0 and mins.is_integer()
                else f"{self.turn_idle_timeout:.0f} 秒"
            )
            with suppress(TelegramError):
                await self.send_final_reply(
                    update,
                    status_msg_box[0],
                    f"⏱️ **本轮任务已超时中止**\n\n> 连续 {timeout_label} 未收到 `agy` 输出，已自动终止卡死会话并释放队列；可直接重发任务或调整 `TURN_IDLE_TIMEOUT_MINUTES`。",
                )
            return False
        except FileNotFoundError:
            with suppress(TelegramError):
                await self.send_final_reply(
                    update,
                    status_msg_box[0],
                    f"❌ 找不到 agy 可执行文件: {self.agy_bin}\n请检查 .env 中的 AGY_BIN 配置。",
                )
            return False
        except Exception as exc:
            logger.exception("Error while running agy")
            await self._close_session(chat_id)
            with suppress(TelegramError):
                await self.send_final_reply(
                    update, status_msg_box[0], f"❌ 执行失败: {exc}"
                )
            return False
        finally:
            stop_typing.set()
            typing_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await typing_task
            _ = was_cancelled
