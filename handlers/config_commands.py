"""Model, effort, agent, mode, sandbox, verbose, and settings handlers (`ConfigCommandsMixin`)."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from agy_telemetry import (
    _h,
    group_models_by_family,
    has_explicit_effort_suffix,
)
from services.scheduler import (
    describe_cron_human,
    next_run_time,
    parse_cron_add_args,
)
from session_runtime import (
    is_valid_agent_spec,
    is_valid_model_spec,
)

logger = logging.getLogger("agy-telegram-bot")


class ConfigCommandsMixin:
    """Configuration slash commands and inline settings callbacks for AgyTelegramBot."""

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
            await self._edit_html_card(query, text, reply_markup=markup)
            return

        models, err = await self.fetch_available_models(force_refresh=False)
        families = group_models_by_family(models)

        if data == "model:back":
            await query.answer()
            text, markup = self._build_model_picker(cfg, models, notice=err)
            await self._edit_html_card(query, text, reply_markup=markup)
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
                await self._edit_html_card(query, text, reply_markup=markup)
                return
            await query.answer()
            text, markup = self._build_effort_picker(cfg, families, fam_idx)
            await self._edit_html_card(query, text, reply_markup=markup)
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

        await self._edit_html_card(query, text, reply_markup=markup)

    async def _handle_settings_restart_callback(
        self: Any,
        query: Any,
        chat_id: int,
        val: str,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if val == "ask":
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

        if val != "confirm":
            await query.answer()
            return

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
        elif kind == "restart":
            await self._handle_settings_restart_callback(query, chat_id, val, context)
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

    async def cmd_cron(
        self: Any, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_allowed(update):
            return
        chat_id = update.effective_chat.id
        args = list(context.args or [])
        if not args or args[0].strip().lower() in ("list", "ls"):
            text, markup = self._build_cron_card(chat_id)
            await self._reply_html_card(update, text, reply_markup=markup)
            return

        action = args[0].strip().lower()
        rest = args[1:]

        if action == "add":
            try:
                spec, prompt = parse_cron_add_args(rest)
                job = self.schedule_store.add(chat_id, spec.expr, prompt)
            except (ValueError, RuntimeError) as exc:
                await update.effective_message.reply_text(
                    f"❌ {_h(str(exc))}", parse_mode=ParseMode.HTML
                )
                return
            nxt = next_run_time(spec)
            next_str = nxt.strftime("%m-%d %H:%M") if nxt else "-"
            notice = (
                f"✅ 已添加定时任务 {job.job_id}（{describe_cron_human(job.cron)}，"
                f"下次执行 {next_str}）"
            )
            text, markup = self._build_cron_card(chat_id, notice=notice)
            await self._reply_html_card(update, text, reply_markup=markup)
            return

        if action in ("del", "rm", "delete", "remove"):
            if not rest:
                await update.effective_message.reply_text("用法: /cron del <任务ID>")
                return
            target_id = rest[0].strip()
            try:
                removed = self.schedule_store.remove(chat_id, target_id)
            except RuntimeError as exc:
                await update.effective_message.reply_text(
                    f"❌ {_h(str(exc))}", parse_mode=ParseMode.HTML
                )
                return
            if not removed:
                await update.effective_message.reply_text(
                    f"❌ 未找到定时任务: <code>{_h(target_id)}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            await self._cancel_scheduled_queued(chat_id, target_id)
            text, markup = self._build_cron_card(
                chat_id, notice=f"🗑️ 已删除定时任务 {target_id}"
            )
            await self._reply_html_card(update, text, reply_markup=markup)
            return

        if action in ("on", "off", "enable", "disable", "toggle"):
            if not rest:
                await update.effective_message.reply_text(
                    f"用法: /cron {action} <任务ID>"
                )
                return
            target_id = rest[0].strip()
            desired = (
                True
                if action in ("on", "enable")
                else (False if action in ("off", "disable") else None)
            )
            try:
                job = self.schedule_store.toggle(chat_id, target_id, enabled=desired)
            except RuntimeError as exc:
                await update.effective_message.reply_text(
                    f"❌ {_h(str(exc))}", parse_mode=ParseMode.HTML
                )
                return
            if job is None:
                await update.effective_message.reply_text(
                    f"❌ 未找到定时任务: <code>{_h(target_id)}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            if not job.enabled:
                await self._cancel_scheduled_queued(chat_id, target_id)
            state_txt = "已启用" if job.enabled else "已暂停"
            text, markup = self._build_cron_card(
                chat_id, notice=f"{state_txt}定时任务 {job.job_id}"
            )
            await self._reply_html_card(update, text, reply_markup=markup)
            return

        if action == "run":
            if not rest:
                await update.effective_message.reply_text("用法: /cron run <任务ID>")
                return
            target_id = rest[0].strip()
            job = self.schedule_store.get_for_chat(chat_id, target_id)
            if job is None:
                await update.effective_message.reply_text(
                    f"❌ 未找到定时任务: <code>{_h(target_id)}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            if self._spawn_scheduled_job(job, manual=True) is None:
                await update.effective_message.reply_text(
                    f"⏳ 定时任务 <code>{_h(job.job_id)}</code> 当前正在运行或排队中，请稍候。",
                    parse_mode=ParseMode.HTML,
                )
                return
            await update.effective_message.reply_text(
                f"▶️ 已触发定时任务 <code>{_h(job.job_id)}</code>，执行结果将直接发送至此对话。",
                parse_mode=ParseMode.HTML,
            )
            return

        await update.effective_message.reply_text(
            "用法:\n"
            "· <code>/cron</code> — 查看与管理定时任务\n"
            "· <code>/cron add 07:30 任务内容</code>\n"
            "· <code>/cron del|on|off|run &lt;ID&gt;</code>",
            parse_mode=ParseMode.HTML,
        )

    async def on_cron_callback(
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
        parts = (query.data or "").split(":", 2)
        action = parts[1] if len(parts) >= 2 else ""
        target_id = parts[2] if len(parts) >= 3 else ""

        if action == "refresh":
            await query.answer("已刷新")
            text, markup = self._build_cron_card(chat_id)
            await self._edit_html_card(query, text, reply_markup=markup)
            return
        if action == "toggle":
            try:
                job = self.schedule_store.toggle(chat_id, target_id)
            except RuntimeError as exc:
                await query.answer(f"写入受阻: {exc}"[:190], show_alert=True)
                text, markup = self._build_cron_card(chat_id)
                await self._edit_html_card(query, text, reply_markup=markup)
                return
            if job is not None and not job.enabled:
                await self._cancel_scheduled_queued(chat_id, target_id)
            if job is None:
                await query.answer("任务不存在或已删除", show_alert=True)
            else:
                await query.answer("已启用" if job.enabled else "已暂停")
            text, markup = self._build_cron_card(chat_id)
            await self._edit_html_card(query, text, reply_markup=markup)
            return
        if action == "del":
            try:
                removed = self.schedule_store.remove(chat_id, target_id)
            except RuntimeError as exc:
                await query.answer(f"写入受阻: {exc}"[:190], show_alert=True)
                text, markup = self._build_cron_card(chat_id)
                await self._edit_html_card(query, text, reply_markup=markup)
                return
            if removed:
                await self._cancel_scheduled_queued(chat_id, target_id)
            await query.answer("已删除" if removed else "任务不存在", show_alert=not removed)
            text, markup = self._build_cron_card(chat_id)
            await self._edit_html_card(query, text, reply_markup=markup)
            return
        if action == "run":
            job = self.schedule_store.get_for_chat(chat_id, target_id)
            if job is None:
                await query.answer("任务不存在或已删除", show_alert=True)
                return
            if self._spawn_scheduled_job(job, manual=True) is None:
                await query.answer("⏳ 该任务当前正在运行或排队中", show_alert=True)
                return
            await query.answer("▶️ 已触发执行，结果将直接发回此对话")
            return
        await query.answer()
