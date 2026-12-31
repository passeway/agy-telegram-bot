"""Undelivered final reply recovery and chunk-safe direct Telegram redelivery (`RedeliveryMixin`)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError

from tg_markdown import markdown_to_telegram_html, split_markdown_chunks

logger = logging.getLogger("agy-telegram-bot")

_REDELIVERY_HEADER = "📬 **补发此前未送达的回复**\n\n"
_PARTIAL_REDELIVERY_HEADER = "📬 **补发剩余未送达内容**\n\n"


def _retry_after_seconds(exc: RetryAfter) -> float:
    """Extract RetryAfter delay in seconds, compatible with both int/float and timedelta."""
    raw = getattr(exc, "_retry_after", None)
    if raw is None:
        raw = getattr(exc, "retry_after", 1.0)
    if hasattr(raw, "total_seconds"):
        return max(0.0, float(raw.total_seconds()))
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 1.0


class PartialReplyDeliveryError(TelegramError):
    """Raised when multi-chunk delivery succeeded partially and remaining chunks must be retried."""

    def __init__(self, message: str, *, remaining_text: str) -> None:
        super().__init__(message)
        self.remaining_text = remaining_text


class DeliveryReceipt:
    """Link all chunks of one buffered reply to its scheduled execution."""

    def __init__(self) -> None:
        self.delivered = False
        self._callback: Any = None

    def attach(self, callback: Any) -> None:
        self._callback = callback
        if self.delivered:
            self._notify()

    def mark_delivered(self) -> None:
        self.delivered = True
        self._notify()

    def _notify(self) -> None:
        if self._callback is None:
            return
        callback, self._callback = self._callback, None
        try:
            callback()
        except Exception:
            logger.exception("Failed to update scheduled delivery status")


class _TrackedReply(str):
    def __new__(cls, text: str, receipt: DeliveryReceipt) -> "_TrackedReply":
        value = super().__new__(cls, text)
        value.receipt = receipt
        return value


class RedeliveryMixin:
    """Chunk-safe, rate-limit-aware recovery queue for undelivered Telegram replies."""

    async def _send_direct_chunk(self, bot: Any, chat_id: int, chunk: str) -> None:
        rendered = markdown_to_telegram_html(chunk)
        if rendered and len(rendered) <= 4096:
            for attempt in range(2):
                try:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=rendered,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                    return
                except RetryAfter as exc:
                    if attempt == 0:
                        await asyncio.sleep(min(_retry_after_seconds(exc) + 0.5, 12.0))
                        continue
                    raise
                except BadRequest:
                    break
        for attempt in range(2):
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=chunk[:4090],
                    disable_web_page_preview=True,
                )
                return
            except RetryAfter as exc:
                if attempt == 0:
                    await asyncio.sleep(min(_retry_after_seconds(exc) + 0.5, 12.0))
                    continue
                raise

    async def _send_direct_md(self, bot: Any, chat_id: int, text: str) -> None:
        """Send markdown text directly via bot.send_message with RetryAfter and partial-chunk tracking."""
        chunks = split_markdown_chunks(text)
        for idx, chunk in enumerate(chunks):
            try:
                await self._send_direct_chunk(bot, chat_id, chunk)
            except TelegramError as exc:
                if idx > 0:
                    remaining = "\n".join(chunks[idx:])
                    raise PartialReplyDeliveryError(
                        str(exc), remaining_text=remaining
                    ) from exc
                raise

    async def _deliver_undelivered_for_chat(
        self: Any, chat_id: int, bot: Any | None = None
    ) -> int:
        """Attempt to deliver buffered final replies for chat_id without re-running agy."""
        lock = self._redelivery_locks[chat_id]
        async with lock:
            q = self._undelivered_replies.get(chat_id)
            if not q:
                return 0
            tg_bot = bot or (self._bot_app.bot if self._bot_app is not None else None)
            if tg_bot is None or not callable(getattr(tg_bot, "send_message", None)):
                return 0
            delivered = 0
            while q:
                text = q.popleft()
                if text.startswith((_REDELIVERY_HEADER, _PARTIAL_REDELIVERY_HEADER)):
                    payload = text
                else:
                    payload = f"{_REDELIVERY_HEADER}{text}"
                try:
                    await self._send_direct_md(tg_bot, chat_id, payload)
                except PartialReplyDeliveryError as exc:
                    remainder = f"{_PARTIAL_REDELIVERY_HEADER}{exc.remaining_text}"
                    if isinstance(text, _TrackedReply):
                        remainder = _TrackedReply(remainder, text.receipt)
                    if q.maxlen is None or len(q) < q.maxlen:
                        q.appendleft(remainder)
                    logger.debug(
                        "Deferred redelivery partially sent for chat=%s; queued remaining chunks: %s",
                        chat_id,
                        exc,
                    )
                    break
                except TelegramError as exc:
                    if q.maxlen is None or len(q) < q.maxlen:
                        q.appendleft(text)
                    logger.debug(
                        "Deferred redelivery still failing for chat=%s: %s", chat_id, exc
                    )
                    break
                except BaseException:
                    if q.maxlen is None or len(q) < q.maxlen:
                        q.appendleft(text)
                    raise
                delivered += 1
                if isinstance(text, _TrackedReply):
                    text.receipt.mark_delivered()
            if not q:
                self._undelivered_replies.pop(chat_id, None)
            return delivered

    async def _flush_all_undelivered_replies(self: Any) -> int:
        total = 0
        for chat_id in list(self._undelivered_replies.keys()):
            total += await self._deliver_undelivered_for_chat(chat_id)
        return total

    def _schedule_redelivery(
        self: Any, chat_id: int, bot: Any | None = None, *, immediate: bool = False
    ) -> None:
        if self._shutting_down or not self._undelivered_replies.get(chat_id):
            return
        existing = self._redelivery_tasks.get(chat_id)
        if existing and not existing.done():
            if not immediate or self._redelivery_locks[chat_id].locked():
                return
            existing.cancel()

        delays = (0.0, 5.0, 15.0, 30.0) if immediate else (5.0, 15.0, 30.0)

        async def _retry_loop() -> None:
            try:
                for delay in delays:
                    if delay > 0:
                        await asyncio.sleep(delay)
                    if self._shutting_down or not self._undelivered_replies.get(chat_id):
                        return
                    try:
                        await self._deliver_undelivered_for_chat(chat_id, bot=bot)
                    except Exception as exc:
                        logger.warning(
                            "Background redelivery error for chat=%s: %s", chat_id, exc
                        )
                        return
                    if not self._undelivered_replies.get(chat_id):
                        return
            except asyncio.CancelledError:
                return

        try:
            task = asyncio.create_task(_retry_loop())
        except RuntimeError:
            return
        self._redelivery_tasks[chat_id] = task

        def _cleanup(done_task: asyncio.Task[None]) -> None:
            if self._redelivery_tasks.get(chat_id) is done_task:
                self._redelivery_tasks.pop(chat_id, None)

        task.add_done_callback(_cleanup)

    def _record_undelivered_reply(
        self: Any, chat_id: int, text: str, bot: Any | None = None,
        *, receipt: DeliveryReceipt | None = None,
    ) -> None:
        if not text:
            return
        self._undelivered_replies[chat_id].append(
            _TrackedReply(text, receipt) if receipt is not None else text
        )
        self._schedule_redelivery(chat_id, bot=bot, immediate=False)
