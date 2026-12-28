"""Telegram slash command and inline panel callback handlers (`CommandHandlersMixin`)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from contextlib import suppress
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from agy_telemetry import (
    ChatConfig,
    ContextStats,
    _h,
    format_context_report,
    format_memory_report,
    group_models_by_family,
    has_explicit_effort_suffix,
    list_recent_sessions,
    read_context_stats,
    read_memory_snapshot,
)
from approval_hook import inspect_hook_health
from services import is_workdir_allowed
from session_runtime import (
    is_valid_agent_spec,
    is_valid_conversation_id,
    is_valid_model_spec,
)

logger = logging.getLogger("agy-telegram-bot")


class CommandHandlersMixin:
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

            async def _force_kill_if_stuck() -> None:
                await asyncio.sleep(3)
                if session.alive:
                    try:
                        os.killpg(os.getpgid(session.proc.pid), signal.SIGKILL)
                    except ProcessLookupError:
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

    async def cmd_model(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not context.args:
            loading_msg = None
            if not self.env_models and not self._cached_models:
                loading_msg = await update.effective_message.reply_text(
                    "⏳ 正在获取可用模型列表..."
                )
            models, err = await self.fetch_available_models(force_refresh=False)
            text, markup = self._build_model_picker(cfg, models, notice=err)
            if loading_msg is not None:
                try:
                    await loading_msg.edit_text(
                        text, parse_mode=ParseMode.HTML, reply_markup=markup
                    )
                except TelegramError:
                    await update.effective_message.reply_text(
                        text, parse_mode=ParseMode.HTML, reply_markup=markup
                    )
            else:
                await update.effective_message.reply_text(
                    text, parse_mode=ParseMode.HTML, reply_markup=markup
                )
            return
        val = " ".join(context.args).strip()
        is_reset = val.lower() in ("default", "reset", "none")
        if not is_reset and not is_valid_model_spec(val):
            await update.effective_message.reply_text(
                "❌ 无效的模型标识格式（不支持空格或以 <code>-</code> 开头，请发送 <code>/model</code> 使用按钮选择）。",
                parse_mode=ParseMode.HTML,
            )
            return
        if await self._reject_if_running(update, chat_id):
            return
        cfg.model = "" if is_reset else val
        if not cfg.model or has_explicit_effort_suffix(cfg.model):
            cfg.effort = ""
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"🤖 模型已设置为: <code>{_h(cfg.model or '(默认)')}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_effort(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        models, _ = await self.fetch_available_models(force_refresh=False)
        families = group_models_by_family(models)

        active_fam_idx = -1
        for idx, fam in enumerate(families):
            if any(v.slug == cfg.model for v in fam.variants):
                active_fam_idx = idx
                break

        if not context.args:
            if active_fam_idx >= 0:
                text, markup = self._build_effort_picker(cfg, families, active_fam_idx)
            else:
                text, markup = self._build_default_effort_picker(cfg)
            await update.effective_message.reply_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup
            )
            return

        val = context.args[0].strip().lower()
        valid = ("default", "reset", "none", "minimal", "low", "medium", "high", "xhigh", "max")
        if val not in valid:
            await update.effective_message.reply_text(
                "❌ 无效推理强度。可选: <code>low, medium, high, xhigh, max, none, default</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        if await self._reject_if_running(update, chat_id):
            return

        if active_fam_idx >= 0 and not families[active_fam_idx].uses_effort_flag:
            fam = families[active_fam_idx]
            target_tier = "standard" if val in ("default", "reset") else val
            matched = next((v for v in fam.variants if v.tier == target_tier), None)
            if matched is None:
                avail = ", ".join(v.tier for v in fam.variants)
                await update.effective_message.reply_text(
                    f"❌ 当前模型系列不支持 <code>{_h(val)}</code>，可选: <code>{_h(avail)}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            cfg.model = matched.slug
            cfg.effort = ""
            desc = matched.label
        else:
            cfg.effort = "" if val in ("default", "reset") else val
            desc = cfg.effort or "(默认)"

        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"⚡ 推理强度已更新: <code>{_h(desc)}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_agent(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not context.args:
            agents, err = await self.fetch_available_agents(force_refresh=False)
            self._recent_agents_cache[chat_id] = agents
            text, markup = self._build_agent_picker(cfg, agents, notice=err)
            await self._reply_html_card(update, text, reply_markup=markup)
            return
        val = " ".join(context.args).strip()
        is_reset = val.lower() in ("default", "reset", "none")
        if not is_reset and not is_valid_agent_spec(val):
            await update.effective_message.reply_text(
                "❌ 无效的 Agent 名称格式（仅允许字母、数字、<code>._:/-</code>，且不能以 <code>-</code> 开头）。",
                parse_mode=ParseMode.HTML,
            )
            return
        if await self._reject_if_running(update, chat_id):
            return
        cfg.agent = "" if is_reset else val
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"🧩 Agent 已切换为: <code>{_h(cfg.agent or '(默认)')}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def on_agent_callback(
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

        if data == "agent:refresh":
            await query.answer("正在刷新 Agent 列表...")
            agents, err = await self.fetch_available_agents(force_refresh=True)
            self._recent_agents_cache[chat_id] = agents
            text, markup = self._build_agent_picker(cfg, agents, notice=err)
            await self._edit_html_card(query, text, reply_markup=markup)
            return

        if self._is_chat_busy(chat_id):
            await query.answer("⏳ 当前有任务运行中，请等待完成或先 /stop", show_alert=True)
            return

        agents, err = await self.fetch_available_agents(force_refresh=False)
        self._recent_agents_cache[chat_id] = agents
        changed = False
        if data == "agent:default":
            changed = bool(cfg.agent)
            cfg.agent = ""
            toast = "已恢复默认 Agent"
        elif data.startswith("agent:set:"):
            target = data[len("agent:set:") :].strip()
            if not is_valid_agent_spec(target):
                await query.answer("无效的 Agent 名称", show_alert=True)
                return
            changed = cfg.agent != target
            cfg.agent = target
            toast = f"已切换为 {target}"
        elif data.startswith("agent:idx:"):
            try:
                idx = int(data[len("agent:idx:") :])
                target = self._recent_agents_cache.get(chat_id, [])[idx][0]
            except (IndexError, ValueError):
                await query.answer("列表已过期，请刷新", show_alert=True)
                return
            changed = cfg.agent != target
            cfg.agent = target
            toast = f"已切换为 {target}"
        else:
            await query.answer()
            return

        if changed:
            self.store.save()
            await self._restart_session_bg(chat_id)
        await query.answer(toast)
        text, markup = self._build_agent_picker(cfg, agents, notice=err)
        await self._edit_html_card(query, text, reply_markup=markup)

    async def on_model_callback(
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

        if data == "model:refresh":
            await query.answer("正在刷新模型列表...")
            models, err = await self.fetch_available_models(force_refresh=True)
            text, markup = self._build_model_picker(cfg, models, notice=err)
            try:
                await query.edit_message_text(
                    text, parse_mode=ParseMode.HTML, reply_markup=markup
                )
            except BadRequest as exc:
                if "Message is not modified" not in str(exc):
                    logger.debug("Model refresh edit ignored: %s", exc)
            return

        models, err = await self.fetch_available_models(force_refresh=False)
        families = group_models_by_family(models)

        if data == "model:back":
            await query.answer()
            text, markup = self._build_model_picker(cfg, models, notice=err)
            try:
                await query.edit_message_text(
                    text, parse_mode=ParseMode.HTML, reply_markup=markup
                )
            except BadRequest as exc:
                if "Message is not modified" not in str(exc):
                    logger.debug("Model back edit ignored: %s", exc)
            return

        if data.startswith("model:fam:"):
            try:
                fam_idx = int(data[len("model:fam:") :])
            except ValueError:
                await query.answer("无效模型系列，请刷新", show_alert=True)
                return
            if not (0 <= fam_idx < len(families)):
                await query.answer("模型列表已更新，请重新选择", show_alert=True)
                text, markup = self._build_model_picker(cfg, models, notice=err)
                with suppress(TelegramError):
                    await query.edit_message_text(
                        text, parse_mode=ParseMode.HTML, reply_markup=markup
                    )
                return
            await query.answer()
            text, markup = self._build_effort_picker(cfg, families, fam_idx)
            try:
                await query.edit_message_text(
                    text, parse_mode=ParseMode.HTML, reply_markup=markup
                )
            except BadRequest as exc:
                if "Message is not modified" not in str(exc):
                    logger.debug("Effort step edit ignored: %s", exc)
            return

        if chat_id in self.running_chats:
            await query.answer("⏳ 当前有任务正在运行，请等待完成或先 /stop", show_alert=True)
            return

        render_step2_fam: int | None = None
        render_default_eff = False

        if data == "model:default":
            changed = bool(cfg.model or cfg.effort)
            cfg.model = ""
            cfg.effort = ""
            toast = "已恢复默认模型"
        elif data.startswith("model:pick:"):
            parts = data.split(":")
            try:
                fam_idx, var_idx = int(parts[2]), int(parts[3])
                var = families[fam_idx].variants[var_idx]
            except (IndexError, ValueError):
                await query.answer("列表已过期，请重新选择", show_alert=True)
                return
            changed = (cfg.model != var.slug) or bool(cfg.effort)
            cfg.model = var.slug
            cfg.effort = ""
            toast = f"已切换为 {var.label}"
            render_step2_fam = fam_idx
        elif data.startswith("model:eff:"):
            parts = data.split(":", 3)
            try:
                fam_idx = int(parts[2])
                eff_val = "" if parts[3] == "default" else parts[3]
                fam = families[fam_idx]
                slug = fam.variants[0].slug
            except (IndexError, ValueError):
                await query.answer("列表已过期，请重新选择", show_alert=True)
                return
            changed = (cfg.model != slug) or (cfg.effort != eff_val)
            cfg.model = slug
            cfg.effort = eff_val
            toast = f"已切换为 {fam.name}" + (f" ({eff_val})" if eff_val else "")
            render_step2_fam = fam_idx
        elif data.startswith("model:geff:"):
            raw_eff = data[len("model:geff:") :]
            eff_val = "" if raw_eff == "default" else raw_eff
            changed = cfg.effort != eff_val
            cfg.effort = eff_val
            toast = f"推理强度: {eff_val or '默认'}"
            render_default_eff = True
        elif data.startswith("model:set:"):
            new_model = data[len("model:set:") :].strip()
            if not is_valid_model_spec(new_model):
                await query.answer("无效的模型标识", show_alert=True)
                return
            changed = cfg.model != new_model
            cfg.model = new_model
            if has_explicit_effort_suffix(new_model):
                cfg.effort = ""
            toast = f"已切换为 {new_model}"
        else:
            await query.answer()
            return

        if changed:
            self.store.save()

        await query.answer(toast)

        if changed:
            await self._restart_session_bg(chat_id)

        if render_step2_fam is not None and 0 <= render_step2_fam < len(families):
            text, markup = self._build_effort_picker(cfg, families, render_step2_fam)
        elif render_default_eff:
            text, markup = self._build_default_effort_picker(cfg)
        else:
            text, markup = self._build_model_picker(cfg, models, notice=err)

        try:
            await query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                logger.debug("Model select edit ignored: %s", exc)

    async def on_settings_callback(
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
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            await query.answer()
            return

        kind, val = parts[1], parts[2]
        need_restart_session = False

        if kind == "mode":
            if chat_id in self.running_chats:
                await query.answer("⏳ 当前有任务运行中，请等待完成或先 /stop", show_alert=True)
                return
            if val not in ("auto", "accept-edits", "plan", "unsafe"):
                await query.answer("无效模式", show_alert=True)
                return
            if val == "unsafe" and not self.allow_unsafe_mode:
                await query.answer(
                    "🔒 unsafe 模式已在服务端禁用，需在服务器 .env 设置 ALLOW_UNSAFE_MODE=true",
                    show_alert=True,
                )
                return
            cur_mode = "unsafe" if cfg.skip_permissions else cfg.mode
            if cur_mode != val:
                if val == "unsafe":
                    cfg.skip_permissions = True
                else:
                    cfg.skip_permissions = False
                    cfg.mode = val
                self.store.save()
                need_restart_session = True
            toast = f"权限模式: {val}"
        elif kind == "toggle" and val == "sandbox":
            if chat_id in self.running_chats:
                await query.answer("⏳ 当前有任务运行中，请等待完成或先 /stop", show_alert=True)
                return
            if cfg.sandbox:
                if not getattr(self, "allow_sandbox_off", False):
                    await query.answer(
                        "🔒 关闭终端沙箱已在服务端禁用，需在服务器 .env 设置 ALLOW_SANDBOX_OFF=true",
                        show_alert=True,
                    )
                    return
                await query.answer()
                confirm_markup = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "⚠️ 确认关闭", callback_data="cfg:sandbox:confirm_off"
                            ),
                            InlineKeyboardButton("❌ 取消", callback_data="status:settings"),
                        ]
                    ]
                )
                try:
                    await query.edit_message_text(
                        "▎<b>确认关闭终端沙箱</b>\n\n"
                        "<blockquote>关闭后命令将直接运行在宿主环境中（仍受审批钩子保护，但失去沙箱隔离），确认关闭？</blockquote>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=confirm_markup,
                    )
                except TelegramError:
                    pass
                return
            cfg.sandbox = True
            self.store.save()
            need_restart_session = True
            toast = "终端沙箱已开启"
        elif kind == "sandbox" and val == "confirm_off":
            if chat_id in self.running_chats:
                await query.answer("⏳ 当前有任务运行中，请等待完成或先 /stop", show_alert=True)
                return
            if not getattr(self, "allow_sandbox_off", False):
                await query.answer(
                    "🔒 关闭终端沙箱已在服务端禁用，需在服务器 .env 设置 ALLOW_SANDBOX_OFF=true",
                    show_alert=True,
                )
                return
            if cfg.sandbox:
                cfg.sandbox = False
                self.store.save()
                need_restart_session = True
            toast = "终端沙箱已关闭"
        elif kind == "toggle" and val == "verbose":
            cfg.verbose = not cfg.verbose
            self.store.save()
            toast = f"详细进度已{'开启' if cfg.verbose else '关闭'}"
        elif kind == "allowlist" and val == "clear":
            self.approval_bridge.clear_session_allowlist(chat_id)
            toast = "已清空本会话放行命令"
        elif kind == "restart" and val == "ask":
            await query.answer()
            confirm_markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ 确认重启", callback_data="cfg:restart:confirm"),
                        InlineKeyboardButton("❌ 取消", callback_data="status:settings"),
                    ]
                ]
            )
            try:
                await query.edit_message_text(
                    "▎<b>确认重启机器人</b>\n\n"
                    "<blockquote>重启前会自动检查代码语法，完成后原地更新通知并在后台预热会话。</blockquote>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=confirm_markup,
                )
            except TelegramError:
                pass
            return
        elif kind == "restart" and val == "confirm":
            if self.running_chats:
                await query.answer("⏳ 当前有任务运行中，请先等待完成或 /stop", show_alert=True)
                return
            syntax_err = self._preflight_syntax_check()
            if syntax_err:
                await query.answer("语法检查未通过，已中止重启", show_alert=True)
                try:
                    await query.edit_message_text(
                        "▎<b>重启已中止（代码语法错误）</b>\n\n"
                        f"<pre><code>{_h(syntax_err)}</code></pre>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(
                            [[InlineKeyboardButton("⚙️ 返回设置", callback_data="status:settings")]]
                        ),
                    )
                except TelegramError:
                    pass
                return
            await query.answer("正在重启...")
            if getattr(self, "_undelivered_replies", None):
                with suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(
                        self._flush_all_undelivered_replies(), timeout=3.0
                    )
            msg_id = query.message.message_id if query.message else None
            try:
                await query.edit_message_text(
                    self._build_restarting_card(),
                    parse_mode=ParseMode.HTML,
                    reply_markup=None,
                )
            except TelegramError:
                pass
            self._begin_restart(chat_id, msg_id, context.application)
            return
        else:
            await query.answer()
            return

        await query.answer(toast)
        if need_restart_session:
            await self._restart_session_bg(chat_id)

        text, markup = self._build_settings_card(cfg, chat_id=chat_id)
        await self._edit_html_card(query, text, reply_markup=markup)

    async def cmd_mode(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        valid = ("auto", "accept-edits", "plan", "unsafe")
        if not context.args:
            text, markup = self._build_settings_card(cfg, chat_id=chat_id)
            await self._reply_html_card(update, text, reply_markup=markup)
            return
        val = context.args[0].strip().lower()
        if val not in valid:
            await update.effective_message.reply_text(
                f"❌ 无效模式。可选: <code>{', '.join(valid)}</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        if val == "unsafe" and not self.allow_unsafe_mode:
            await update.effective_message.reply_text(
                "🔒 <code>unsafe</code> 全自动免确认模式默认已在服务端锁定。\n"
                "确需启用请在服务器 <code>.env</code> 中设置 <code>ALLOW_UNSAFE_MODE=true</code> 后发送 /restart。",
                parse_mode=ParseMode.HTML,
            )
            return
        if await self._reject_if_running(update, chat_id):
            return
        if val == "unsafe":
            cfg.skip_permissions = True
        else:
            cfg.skip_permissions = False
            cfg.mode = val
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"🔐 权限模式已切换为: <code>{_h(val)}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_sandbox(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not context.args:
            text, markup = self._build_settings_card(cfg, chat_id=chat_id)
            await self._reply_html_card(update, text, reply_markup=markup)
            return
        val = context.args[0].strip().lower()
        if val in ("on", "true", "1"):
            new_sb = True
        elif val in ("off", "false", "0"):
            new_sb = False
        else:
            await update.effective_message.reply_text("用法: /sandbox on 或 /sandbox off")
            return
        if not new_sb and not getattr(self, "allow_sandbox_off", False):
            await update.effective_message.reply_text(
                "🔒 关闭终端沙箱已在服务端锁定。\n"
                "确需关闭请在服务器 <code>.env</code> 中设置 <code>ALLOW_SANDBOX_OFF=true</code> 后发送 /restart。",
                parse_mode=ParseMode.HTML,
            )
            return
        if await self._reject_if_running(update, chat_id):
            return
        if not new_sb and cfg.sandbox:
            confirm_markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "⚠️ 确认关闭", callback_data="cfg:sandbox:confirm_off"
                        ),
                        InlineKeyboardButton("❌ 取消", callback_data="status:settings"),
                    ]
                ]
            )
            await self._reply_html_card(
                update,
                "▎<b>确认关闭终端沙箱</b>\n\n"
                "<blockquote>关闭后命令将直接运行在宿主环境中（仍受审批钩子保护，但失去沙箱隔离），确认关闭？</blockquote>",
                reply_markup=confirm_markup,
            )
            return
        cfg.sandbox = new_sb
        self.store.save()
        await self._restart_session_bg(chat_id)
        await update.effective_message.reply_text(
            f"🛡️ 终端沙箱已{'开启' if cfg.sandbox else '关闭'}。"
        )

    async def cmd_verbose(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        cfg = self.store.get(chat_id)
        if not context.args:
            text, markup = self._build_settings_card(cfg, chat_id=chat_id)
            await self._reply_html_card(update, text, reply_markup=markup)
            return
        val = context.args[0].strip().lower()
        if val in ("on", "true", "1"):
            cfg.verbose = True
        elif val in ("off", "false", "0"):
            cfg.verbose = False
        else:
            await update.effective_message.reply_text("用法: /verbose on 或 /verbose off")
            return
        self.store.save()
        if cfg.verbose:
            await update.effective_message.reply_text(
                "📋 已开启详细进度显示（执行中显示工具状态，回复末尾显示上下文与耗时）。"
            )
        else:
            await update.effective_message.reply_text(
                "📋 已关闭详细进度显示（仅显示回复正文）。"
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
