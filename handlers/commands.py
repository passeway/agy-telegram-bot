"""Telegram slash command and inline panel callback handlers (`CommandHandlersMixin`)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path
from typing import Any

from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from agy_telemetry import (
    ChatConfig,
    ContextStats,
    _h,
    format_context_report,
    format_memory_report,
    list_recent_sessions,
    read_context_stats,
    read_memory_snapshot,
)
from approval_hook import inspect_hook_health
from services import is_workdir_allowed
from session_runtime import is_valid_conversation_id

from .config_commands import ConfigCommandsMixin

logger = logging.getLogger("agy-telegram-bot")


class CommandHandlersMixin(ConfigCommandsMixin):
    """Slash command and interactive panel callback handlers for AgyTelegramBot."""

    async def cmd_start(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        help_text = (
            "▎<b>Antigravity 控制台</b>\n"
            "<i>常驻会话已就绪 · 支持文字、语音、图片、音视频与文件连续对话（支持引用追问与忙时自动排队）</i>\n\n"
            "▸ <b>会话控制</b>\n"
            "· /compact — 压缩当前上下文（保留记忆）\n"
            "· /learn — 沉淀经验到长期记忆或技能库\n"
            "· /new — 开启新会话（清空上下文）\n"
            "· /stop — 立即中断当前任务\n"
            "· /resume <code>&lt;ID&gt;</code> — 恢复历史会话\n"
            "· /cron — 查看或管理定时推送任务\n"
            "· /restart — 安全重启机器人\n\n"
            "▸ <b>状态与监控</b>\n"
            "· /status — 会话面板\n"
            "· /context — 上下文占用\n"
            "· /memory — 查看长期记忆与技能库\n"
            "· /usage — 账号剩余额度与 AI Credits\n\n"
            "▸ <b>运行配置</b>\n"
            "· /model — 选择模型与推理强度\n"
            "· /effort — 单独切换当前模型推理强度\n"
            "· /agent — 查看或切换自定义 Agent\n"
            "· /mode — 切换权限模式\n"
            "· /sandbox — 开关终端沙箱\n"
            "· /verbose — 开关进度与尾注\n"
            "· /cd <code>&lt;路径&gt;</code> — 切换工作目录\n\n"
            "<i>其他官方斜杠指令（如 /plan、/goal、/grill-me、/boost）可直接发送透传给 agy</i>"
        )
        await update.effective_message.reply_text(help_text, parse_mode=ParseMode.HTML)

    async def cmd_new(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        if await self._reject_if_running(update, chat_id):
            return
        await self._clear_chat_queue(chat_id)
        self._cancel_chat_media_groups(chat_id)
        self.approval_bridge.clear_session_allowlist(chat_id)
        cfg = self.store.get(chat_id)
        cfg.conversation_id = None
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text("✨ 已开启新会话，后台正在预热全新上下文。")

    async def cmd_stop(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cleared_q = await self._clear_chat_queue(chat_id, reason="🛑 已随 /stop 取消排队")
        cleared_media = self._cancel_chat_media_groups(chat_id)
        await self.approval_bridge.cancel_for_chat(chat_id)
        session = self.sessions.get(chat_id)
        if chat_id not in self.running_chats:
            parts: list[str] = []
            if cleared_q:
                parts.append(f"清空 {cleared_q} 条待办排队消息")
            if cleared_media:
                parts.append(f"取消 {cleared_media} 组待处理媒体附件")
            if parts:
                await update.effective_message.reply_text(
                    f"🛑 已{'并'.join(parts)}。"
                )
            else:
                await update.effective_message.reply_text("当前没有正在运行的任务。")
            return
        self.cancelled_chats.add(chat_id)
        if session and session.alive:
            try:
                os.killpg(os.getpgid(session.proc.pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
            except OSError:
                try:
                    session.proc.terminate()
                except OSError:
                    pass

            async def _force_kill_if_stuck() -> None:
                await asyncio.sleep(3)
                if session.alive:
                    try:
                        os.killpg(os.getpgid(session.proc.pid), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except OSError:
                        try:
                            session.proc.kill()
                        except OSError:
                            pass

            asyncio.create_task(_force_kill_if_stuck())
        extra_notes: list[str] = []
        if cleared_q:
            extra_notes.append(f"清空 {cleared_q} 条排队消息")
        if cleared_media:
            extra_notes.append(f"取消 {cleared_media} 组待处理媒体附件")
        q_note = f"（同时{'、'.join(extra_notes)}）" if extra_notes else ""
        await update.effective_message.reply_text(
            f"🛑 已发送中断信号，正在停止当前任务{q_note}..."
        )

    async def _gather_status_telemetry(
        self: Any, cfg: ChatConfig
    ) -> tuple[ContextStats | None, tuple[bool, str] | None]:
        if self.should_enable_approval(cfg):
            req_timeout = int(getattr(self, "approval_timeout", 120))
            return await asyncio.gather(
                asyncio.to_thread(read_context_stats, cfg.conversation_id),
                asyncio.to_thread(inspect_hook_health, required_timeout=req_timeout),
            )
        ctx_stats = await asyncio.to_thread(read_context_stats, cfg.conversation_id)
        return ctx_stats, None

    async def cmd_status(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        ctx_stats, hook_health = await self._gather_status_telemetry(cfg)
        text, markup = self._build_status_card(
            chat_id, ctx_stats=ctx_stats, hook_health=hook_health
        )
        await self._reply_html_card(update, text, reply_markup=markup)

    async def on_status_callback(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权操作", show_alert=True)
            return
        chat = update.effective_chat
        if not chat:
            await query.answer()
            return
        chat_id = chat.id
        action = (query.data or "").split(":", 1)[-1]

        if action == "context":
            cfg = self.store.get(chat_id)
            stats = await asyncio.to_thread(read_context_stats, cfg.conversation_id)
            text = format_context_report(cfg, stats)
            markup = self._context_keyboard()
            await query.answer()
        elif action == "usage":
            await query.answer("正在获取额度...")
            text = await self.fetch_usage_text()
            markup = self._usage_keyboard()
        elif action == "model":
            await query.answer("正在加载模型列表...")
            cfg = self.store.get(chat_id)
            models, err = await self.fetch_available_models(force_refresh=False)
            text, markup = self._build_model_picker(cfg, models, notice=err)
        elif action == "resume":
            cfg = self.store.get(chat_id)
            sessions = await asyncio.to_thread(list_recent_sessions, 8)
            text, markup = self._build_resume_card(chat_id, cfg, sessions=sessions)
            await query.answer()
        elif action == "settings":
            cfg = self.store.get(chat_id)
            text, markup = self._build_settings_card(cfg, chat_id=chat_id)
            await query.answer()
        else:
            cfg = self.store.get(chat_id)
            ctx_stats, hook_health = await self._gather_status_telemetry(cfg)
            text, markup = self._build_status_card(
                chat_id, ctx_stats=ctx_stats, hook_health=hook_health
            )
            await query.answer("已刷新")

        await self._edit_html_card(query, text, reply_markup=markup)

    async def cmd_memory(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        view = (
            "full"
            if (context.args and context.args[0].strip().lower() in ("full", "all", "全文"))
            else "summary"
        )
        snap = await asyncio.to_thread(read_memory_snapshot, cfg.workdir)
        text = format_memory_report(snap, view=view)
        await self._reply_html_card(
            update, text, reply_markup=self._memory_keyboard(view=view)
        )

    async def on_memory_callback(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权操作", show_alert=True)
            return
        chat = update.effective_chat
        if not chat:
            await query.answer()
            return
        cfg = self.store.get(chat.id)
        action = (query.data or "").split(":", 1)[-1]
        view = "full" if action == "full" else "summary"
        snap = await asyncio.to_thread(read_memory_snapshot, cfg.workdir)
        text = format_memory_report(snap, view=view)
        await query.answer("已刷新" if view == "summary" else "已展开全文")
        await self._edit_html_card(
            query, text, reply_markup=self._memory_keyboard(view=view)
        )

    async def cmd_compact(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not cfg.conversation_id:
            await update.effective_message.reply_text("当前是新会话，暂无需要压缩的上下文。")
            return
        extra = " ".join(context.args).strip() if context.args else ""
        prompt = f"/compact {extra}" if extra else "/compact"
        await self.execute_prompt(update, context, prompt)

    async def cmd_context(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        stats = await asyncio.to_thread(read_context_stats, cfg.conversation_id)
        text = format_context_report(cfg, stats)
        await self._reply_html_card(update, text, reply_markup=self._context_keyboard())

    async def on_context_callback(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权操作", show_alert=True)
            return
        chat = update.effective_chat
        if not chat:
            await query.answer()
            return
        chat_id = chat.id
        action = (query.data or "").split(":", 1)[-1]
        cfg = self.store.get(chat_id)

        if action == "compact":
            if not cfg.conversation_id:
                await query.answer("当前是新会话，暂无需要压缩的上下文", show_alert=True)
                return
            if self._is_chat_busy(chat_id):
                await query.answer("⏳ 当前有任务正在运行，请稍候", show_alert=True)
                return
            await query.answer("📦 正在压缩上下文...")
            await self.execute_prompt(update, context, "/compact")
            cfg = self.store.get(chat_id)
            stats = await asyncio.to_thread(read_context_stats, cfg.conversation_id)
            text = format_context_report(cfg, stats)
            await self._edit_html_card(
                query, text, reply_markup=self._context_keyboard()
            )
            return

        stats = await asyncio.to_thread(read_context_stats, cfg.conversation_id)
        text = format_context_report(cfg, stats)
        await query.answer("已刷新")
        await self._edit_html_card(query, text, reply_markup=self._context_keyboard())

    async def cmd_usage(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except TelegramError:
            pass
        text = await self.fetch_usage_text()
        await self._reply_html_card(update, text, reply_markup=self._usage_keyboard())

    async def on_usage_callback(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权限操作", show_alert=True)
            return

        if (query.data or "") == "usage:refresh":
            await query.answer("正在刷新额度...")
            text = await self.fetch_usage_text()
            await self._edit_html_card(query, text, reply_markup=self._usage_keyboard())

    async def cmd_cd(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not context.args:
            await update.effective_message.reply_text(
                f"▎<b>当前工作目录</b>\n\n"
                f"<blockquote><code>{_h(cfg.workdir)}</code></blockquote>\n\n"
                "<i>用法: <code>/cd /path/to/dir</code></i>",
                parse_mode=ParseMode.HTML,
            )
            return
        raw_target = " ".join(context.args).strip()
        if await self._reject_if_running(update, chat_id):
            return
        target = Path(raw_target).expanduser()
        if not target.is_absolute():
            target = (Path(cfg.workdir) / target).resolve()
        else:
            target = target.resolve()
        if not target.is_dir():
            await update.effective_message.reply_text(
                f"❌ 目录不存在: <code>{_h(target)}</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        allowed_roots = getattr(self, "allowed_workdirs", ())
        if allowed_roots and not is_workdir_allowed(target, allowed_roots):
            await update.effective_message.reply_text(
                f"🔒 目录不在允许范围（<code>ALLOWED_WORKDIRS</code>）内: <code>{_h(target)}</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        self.approval_bridge.clear_session_allowlist(chat_id)
        cfg.workdir = str(target)
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"📂 工作目录已切换为: <code>{_h(cfg.workdir)}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_resume(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not context.args:
            sessions = await asyncio.to_thread(list_recent_sessions, 8)
            text, markup = self._build_resume_card(chat_id, cfg, sessions=sessions)
            await self._reply_html_card(update, text, reply_markup=markup)
            return
        target_id = context.args[0].strip()
        if not is_valid_conversation_id(target_id):
            await update.effective_message.reply_text(
                "❌ 无效的会话 ID 格式（仅允许字母、数字、<code>._-</code>，且不能以 <code>-</code> 开头）。",
                parse_mode=ParseMode.HTML,
            )
            return
        if await self._reject_if_running(update, chat_id):
            return
        self.approval_bridge.clear_session_allowlist(chat_id)
        cfg.conversation_id = target_id
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"🔗 已绑定会话 ID: <code>{_h(cfg.conversation_id)}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def on_resume_callback(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query:
            return
        if not self.is_allowed(update):
            await query.answer("无权操作", show_alert=True)
            return
        chat = update.effective_chat
        if not chat:
            await query.answer()
            return
        chat_id = chat.id
        cfg = self.store.get(chat_id)
        data = query.data or ""

        if data == "resume:refresh":
            sessions = await asyncio.to_thread(list_recent_sessions, 8)
            text, markup = self._build_resume_card(chat_id, cfg, sessions=sessions)
            await query.answer("已刷新会话列表")
            await self._edit_html_card(query, text, reply_markup=markup)
            return

        if self._is_chat_busy(chat_id):
            await query.answer("⏳ 当前有任务运行中，请等待完成或先 /stop", show_alert=True)
            return

        if data == "resume:new":
            self.approval_bridge.clear_session_allowlist(chat_id)
            cfg.conversation_id = None
            self.store.save()
            await query.answer("已开启新会话")
            await self._restart_session_bg(chat_id)
        elif data.startswith("resume:set:"):
            target_id = data[len("resume:set:") :].strip()
            if not is_valid_conversation_id(target_id):
                await query.answer("无效的会话 ID", show_alert=True)
                return
            if cfg.conversation_id != target_id:
                self.approval_bridge.clear_session_allowlist(chat_id)
                cfg.conversation_id = target_id
                self.store.save()
                await query.answer(f"已切换到会话 {target_id[:8]}")
                await self._restart_session_bg(chat_id)
            else:
                await query.answer("当前已在该会话")
        elif data.startswith("resume:idx:"):
            try:
                idx = int(data[len("resume:idx:") :])
            except ValueError:
                await query.answer("无效选项，请刷新", show_alert=True)
                return
            cached = self._recent_sessions_cache.get(chat_id, [])
            if not (0 <= idx < len(cached)):
                await query.answer("列表已过期，请刷新", show_alert=True)
                return
            target_id = cached[idx].conversation_id
            if cfg.conversation_id != target_id:
                self.approval_bridge.clear_session_allowlist(chat_id)
                cfg.conversation_id = target_id
                self.store.save()
                await query.answer(f"已切换到会话 {target_id[:8]}")
                await self._restart_session_bg(chat_id)
            else:
                await query.answer("当前已在该会话")
        else:
            await query.answer()
            return

        sessions = await asyncio.to_thread(list_recent_sessions, 8)
        text, markup = self._build_resume_card(chat_id, cfg, sessions=sessions)
        await self._edit_html_card(query, text, reply_markup=markup)
