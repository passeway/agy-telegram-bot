"""Telegram HTML card and inline keyboard builders (`CardsMixin`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from agy_telemetry import (
    EFFORT_FLAG_OPTIONS,
    ChatConfig,
    ContextStats,
    ModelFamily,
    SessionSummary,
    _context_usage_icon,
    _format_quota_bar,
    _h,
    estimate_context_window,
    format_resume_report,
    format_tokens,
    group_models_by_family,
    has_explicit_effort_suffix,
    list_recent_sessions,
    read_context_stats,
)
from approval_hook import inspect_hook_health
from diagnostics import format_non_hook_warnings_for_status
from services.scheduler import (
    describe_cron_human,
    next_run_time,
    parse_cron_expr,
)

_UNSET = object()


class CardsMixin:
    """Pure/read-only Telegram card and keyboard rendering methods for AgyTelegramBot."""

    def _build_status_card(
        self: Any,
        chat_id: int,
        ctx_stats: ContextStats | None | object = _UNSET,
        hook_health: tuple[bool, str] | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        cfg = self.store.get(chat_id)
        session = self.sessions.get(chat_id)
        prewarm_task = self._prewarm_tasks.get(chat_id)
        q_len = len(self.pending_queues.get(chat_id) or ())
        if chat_id in self.running_chats:
            run_state = f"🔵 处理中（排队 {q_len} 条）" if q_len else "🔵 处理中"
        elif session and session.alive:
            run_state = "🟢 在线 · 已就绪"
        elif prewarm_task and not prewarm_task.done():
            run_state = "🟡 预热中..."
        else:
            run_state = "🟢 在线 · 按需唤醒"

        mode_desc = "unsafe" if cfg.skip_permissions else cfg.mode
        resolved_stats = (
            read_context_stats(cfg.conversation_id)
            if ctx_stats is _UNSET
            else ctx_stats
        )
        assert resolved_stats is None or isinstance(resolved_stats, ContextStats)
        ctx_stats = resolved_stats
        if cfg.model:
            eff_tag = (
                f" · <code>{_h(cfg.effort)}</code>"
                if (cfg.effort and not has_explicit_effort_suffix(cfg.model))
                else ""
            )
            model_html = f"<b>{_h(cfg.model)}</b>{eff_tag}"
        elif ctx_stats and ctx_stats.last_model:
            eff_tag = f" · <code>{_h(cfg.effort)}</code>" if cfg.effort else ""
            model_html = f"<b>{_h(ctx_stats.last_model)}</b> <i>(默认)</i>{eff_tag}"
        else:
            eff_tag = f" · <code>{_h(cfg.effort)}</code>" if cfg.effort else ""
            model_html = f"<i>(默认)</i>{eff_tag}"

        if ctx_stats and (ctx_stats.model_calls > 0 or ctx_stats.checkpoints > 0):
            active_model = ctx_stats.last_model or cfg.model
            max_tokens = estimate_context_window(active_model)
            used = ctx_stats.context_tokens
            ratio = (used / max_tokens) if max_tokens > 0 else 0.0
            bar = _format_quota_bar(ratio)
            icon = _context_usage_icon(ratio)
            if ctx_stats.compacted_after_last_call:
                pre_note = (
                    f"（原 {format_tokens(ctx_stats.pre_compact_context_tokens)}）"
                    if ctx_stats.pre_compact_context_tokens > 0
                    else ""
                )
                ctx_section = (
                    "▸ <b>上下文占用</b>\n"
                    f"{icon} <code>{bar}</code>  <b>~{format_tokens(used)} / {format_tokens(max_tokens)}</b>\n"
                    f"· 📦 已压缩检查点{pre_note}  ·  对话 <b>{ctx_stats.user_turns}</b> 轮"
                )
            else:
                cache_pct = round(ctx_stats.cache_hit_ratio * 100)
                ctx_section = (
                    "▸ <b>上下文占用</b>\n"
                    f"{icon} <code>{bar}</code>  <b>{format_tokens(used)} / {format_tokens(max_tokens)}</b>\n"
                    f"· 缓存命中 <b>{cache_pct}%</b> ({format_tokens(ctx_stats.last_cache_read_tokens)})  ·  "
                    f"对话 <b>{ctx_stats.user_turns}</b> 轮"
                )
        else:
            ctx_section = (
                "▸ <b>上下文占用</b>\n"
                "🟢 <code>▱▱▱▱▱▱▱▱▱▱ 0%</code>  <i>(新会话)</i>"
            )

        conv_short = _h(cfg.conversation_id) if cfg.conversation_id else "<i>(新会话)</i>"
        conv_display = f"<code>{conv_short}</code>" if cfg.conversation_id else conv_short
        sandbox_badge = "开启" if cfg.sandbox else "关闭"
        verbose_badge = "开启" if cfg.verbose else "关闭"
        hook_warn_line = ""
        if self.should_enable_approval(cfg):
            req_timeout = int(getattr(self, "approval_timeout", 120))
            hook_ok, hook_detail = (
                hook_health
                if hook_health is not None
                else inspect_hook_health(required_timeout=req_timeout)
            )
            if not hook_ok:
                hook_warn_line = f"\n· ⚠️ 钩子 <i>{_h(hook_detail)}</i>"

        diag_warn_line = ""
        startup_checks = getattr(self, "_startup_checks", None) or []
        diag_summary = format_non_hook_warnings_for_status(startup_checks)
        if diag_summary:
            diag_warn_line = f"\n· ⚠️ 自检 <i>{_h(diag_summary)}</i>"

        agent_line = f"\n角色  <code>{_h(cfg.agent)}</code>" if cfg.agent else ""
        text = (
            "▎<b>Antigravity 会话面板</b>\n\n"
            f"<blockquote>{run_state}\n"
            f"模型  {model_html}{agent_line}\n"
            f"目录  <code>{_h(cfg.workdir)}</code></blockquote>\n\n"
            f"{ctx_section}\n\n"
            "▸ <b>运行配置</b>\n"
            f"· 权限 <code>{_h(mode_desc)}</code>  ·  沙箱 <code>{sandbox_badge}</code>  ·  进度 <code>{verbose_badge}</code>\n"
            f"· 会话 {conv_display}{hook_warn_line}{diag_warn_line}"
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 刷新状态", callback_data="status:refresh"),
                    InlineKeyboardButton("🗂️ 上下文档", callback_data="status:context"),
                ],
                [
                    InlineKeyboardButton("📈 账号额度", callback_data="status:usage"),
                    InlineKeyboardButton("🤖 切换模型", callback_data="status:model"),
                ],
                [
                    InlineKeyboardButton("📜 历史会话", callback_data="status:resume"),
                    InlineKeyboardButton("⚙️ 权限开关", callback_data="status:settings"),
                ],
            ]
        )
        return text, markup

    def _memory_keyboard(self, view: str = "summary") -> InlineKeyboardMarkup:
        if view == "full":
            row1 = [
                InlineKeyboardButton("📋 返回摘要", callback_data="memory:summary"),
                InlineKeyboardButton("🔄 刷新记忆", callback_data="memory:full"),
            ]
        else:
            row1 = [
                InlineKeyboardButton("📖 查看全文", callback_data="memory:full"),
                InlineKeyboardButton("🔄 刷新记忆", callback_data="memory:summary"),
            ]
        return InlineKeyboardMarkup(
            [
                row1,
                [InlineKeyboardButton("📊 状态面板", callback_data="status:refresh")],
            ]
        )

    def _context_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 刷新上下文", callback_data="context:refresh"),
                    InlineKeyboardButton("📦 压缩上下文", callback_data="context:compact"),
                ],
                [
                    InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
                ],
            ]
        )

    def _usage_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 刷新额度", callback_data="usage:refresh"),
                    InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
                ]
            ]
        )

    def _build_model_picker(
        self: Any,
        cfg: ChatConfig,
        models: list[tuple[str, str]],
        notice: str | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        families = group_models_by_family(models)
        current_label = ""
        for slug, label in models:
            if slug == cfg.model and label != slug:
                current_label = label
                break

        eff_note = (
            f" · 强度 <code>{_h(cfg.effort)}</code>"
            if (cfg.effort and not has_explicit_effort_suffix(cfg.model))
            else ""
        )
        if not cfg.model:
            cur_block = f"当前模型  <b>默认</b> <i>(跟随 agy 配置)</i>{eff_note}"
        elif current_label:
            cur_block = (
                f"当前模型  <b>{_h(current_label)}</b>{eff_note}\n"
                f"<code>{_h(cfg.model)}</code>"
            )
        else:
            cur_block = f"当前模型  <code>{_h(cfg.model)}</code>{eff_note}"

        lines = ["▎<b>选择模型</b>", "", f"<blockquote>{cur_block}</blockquote>"]
        if families:
            lines.append("\n<i>第一步：先选择模型系列，下一步再选择推理强度</i>")
        else:
            lines.append(
                "\n<i>暂未获取到可选模型，可点击下方刷新或发送 <code>/model &lt;模型名&gt;</code> 手动指定</i>"
            )
        if notice:
            lines.append(f"\n⚠️ <i>{_h(notice)}</i>")
        text = "\n".join(lines)

        default_mark = "✅ " if (not cfg.model and not cfg.effort) else ""
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    f"{default_mark}默认 (跟随 agy 配置)",
                    callback_data="model:default",
                )
            ]
        ]

        for f_idx, fam in enumerate(families[:30]):
            active_var = next((v for v in fam.variants if v.slug == cfg.model), None)
            if active_var is not None:
                if fam.uses_effort_flag:
                    tier_str = f" · {cfg.effort.capitalize()}" if cfg.effort else ""
                else:
                    tier_str = (
                        f" · {active_var.tier_short}"
                        if active_var.tier != "standard"
                        else ""
                    )
                btn_label = f"✅ {fam.name}{tier_str}  ▸"
            else:
                btn_label = f"{fam.name}  ▸"
            if len(btn_label) > 56:
                btn_label = btn_label[:53] + "..."
            rows.append(
                [InlineKeyboardButton(btn_label, callback_data=f"model:fam:{f_idx}")]
            )

        footer_row: list[InlineKeyboardButton] = []
        if not self.env_models:
            footer_row.append(
                InlineKeyboardButton("🔄 刷新列表", callback_data="model:refresh")
            )
        footer_row.append(
            InlineKeyboardButton("📊 状态面板", callback_data="status:refresh")
        )
        rows.append(footer_row)

        return text, InlineKeyboardMarkup(rows)

    def _build_effort_picker(
        self,
        cfg: ChatConfig,
        families: list[ModelFamily],
        fam_idx: int,
    ) -> tuple[str, InlineKeyboardMarkup]:
        fam = families[fam_idx]
        lines = [
            "▎<b>选择推理强度</b>",
            "",
            f"<blockquote>模型系列  <b>{_h(fam.name)}</b></blockquote>",
            "\n<i>第二步：选择思考深度（越高推理越深入，耗时略增）</i>",
        ]
        text = "\n".join(lines)

        rows: list[list[InlineKeyboardButton]] = []
        if fam.uses_effort_flag:
            slug = fam.variants[0].slug
            def_mark = "✅ " if (cfg.model == slug and not cfg.effort) else ""
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{def_mark}默认强度",
                        callback_data=f"model:eff:{fam_idx}:default",
                    )
                ]
            )
            pair: list[InlineKeyboardButton] = []
            for tier_val, _, tier_disp in EFFORT_FLAG_OPTIONS[1:]:
                mark = "✅ " if (cfg.model == slug and cfg.effort == tier_val) else ""
                pair.append(
                    InlineKeyboardButton(
                        f"{mark}{tier_disp}",
                        callback_data=f"model:eff:{fam_idx}:{tier_val}",
                    )
                )
                if len(pair) == 2:
                    rows.append(pair)
                    pair = []
            if pair:
                rows.append(pair)
        else:
            pair = []
            for v_idx, var in enumerate(fam.variants):
                mark = "✅ " if cfg.model == var.slug else ""
                pair.append(
                    InlineKeyboardButton(
                        f"{mark}{var.tier_display}",
                        callback_data=f"model:pick:{fam_idx}:{v_idx}",
                    )
                )
                if len(pair) == 2:
                    rows.append(pair)
                    pair = []
            if pair:
                rows.append(pair)

        rows.append(
            [
                InlineKeyboardButton("⬅️ 返回模型列表", callback_data="model:back"),
                InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    def _build_default_effort_picker(
        self, cfg: ChatConfig
    ) -> tuple[str, InlineKeyboardMarkup]:
        cur = cfg.effort or "默认"
        text = (
            "▎<b>切换推理强度</b>\n\n"
            f"<blockquote>当前模型  <b>默认</b>\n当前强度  <code>{_h(cur)}</code></blockquote>\n\n"
            "<i>选择默认模型的思考深度（或发 /model 先选模型系列）：</i>"
        )
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    f"{'✅ ' if not cfg.effort else ''}默认强度",
                    callback_data="model:geff:default",
                )
            ]
        ]
        pair: list[InlineKeyboardButton] = []
        for tier_val, _, tier_disp in EFFORT_FLAG_OPTIONS[1:]:
            mark = "✅ " if cfg.effort == tier_val else ""
            pair.append(
                InlineKeyboardButton(
                    f"{mark}{tier_disp}",
                    callback_data=f"model:geff:{tier_val}",
                )
            )
            if len(pair) == 2:
                rows.append(pair)
                pair = []
        if pair:
            rows.append(pair)
        rows.append(
            [
                InlineKeyboardButton("🤖 选择模型", callback_data="model:back"),
                InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    def _build_agent_picker(
        self: Any,
        cfg: ChatConfig,
        agents: list[tuple[str, str]],
        notice: str | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        cur_block = (
            f"当前 Agent  <code>{_h(cfg.agent)}</code>"
            if cfg.agent
            else "当前 Agent  <b>默认</b> <i>(未指定 --agent)</i>"
        )
        lines = ["▎<b>选择 Agent</b>", "", f"<blockquote>{cur_block}</blockquote>"]
        if agents:
            lines.append("\n▸ <b>本机可用 Agent</b>")
            for idx, (name, desc) in enumerate(agents[:20], start=1):
                mark = "✅ " if cfg.agent == name else ""
                desc_part = f" — <i>{_h(desc[:60])}</i>" if desc else ""
                lines.append(f"{idx}. {mark}<code>{_h(name)}</code>{desc_part}")
        else:
            lines.append(
                "\n<i>当前未检测到自定义 Agent，可点击刷新或发送 <code>/agent &lt;名称&gt;</code> 手动指定</i>"
            )
        if notice:
            lines.append(f"\n⚠️ <i>{_h(notice)}</i>")
        text = "\n".join(lines)

        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    f"{'✅ ' if not cfg.agent else ''}默认 Agent",
                    callback_data="agent:default",
                )
            ]
        ]
        pair: list[InlineKeyboardButton] = []
        for idx, (name, _desc) in enumerate(agents[:20]):
            mark = "✅ " if cfg.agent == name else ""
            label = f"{mark}{name}"
            if len(label) > 28:
                label = label[:25] + "..."
            cb = f"agent:set:{name}"
            if len(cb.encode("utf-8")) > 64:
                cb = f"agent:idx:{idx}"
            pair.append(InlineKeyboardButton(label, callback_data=cb))
            if len(pair) == 2:
                rows.append(pair)
                pair = []
        if pair:
            rows.append(pair)

        rows.append(
            [
                InlineKeyboardButton("🔄 刷新列表", callback_data="agent:refresh"),
                InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    def _build_settings_card(
        self: Any, cfg: ChatConfig, chat_id: int | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        cur_mode = "unsafe" if cfg.skip_permissions else cfg.mode
        sandbox_str = "开启" if cfg.sandbox else "关闭"
        verbose_str = "开启" if cfg.verbose else "关闭"
        allowed_cmds = (
            self.approval_bridge.get_session_allowlist(chat_id)
            if chat_id is not None
            else []
        )
        allow_summary = (
            f"\n会话放行  <code>{len(allowed_cmds)} 项</code>"
            if chat_id is not None
            else ""
        )
        if allowed_cmds:
            def _fmt_allow(k: str) -> str:
                return "改 Bot 业务代码" if k == "edit:bot-code" else k

            shown = ", ".join(f"<code>{_h(_fmt_allow(k))}</code>" for k in allowed_cmds[:12])
            more = (
                f" <i>等共 {len(allowed_cmds)} 项</i>"
                if len(allowed_cmds) > 12
                else ""
            )
            allow_block = f"\n\n▸ <b>本会话已放行项</b>\n· {shown}{more}"
        else:
            allow_block = ""

        unsafe_desc = (
            "全自动免确认执行"
            if self.allow_unsafe_mode
            else "已在服务端锁定（需在 .env 开启 ALLOW_UNSAFE_MODE=true）"
        )
        text = (
            "▎<b>权限与运行开关</b>\n\n"
            f"<blockquote>权限模式  <code>{_h(cur_mode)}</code>\n"
            f"终端沙箱  <code>{sandbox_str}</code>\n"
            f"详细进度  <code>{verbose_str}</code>{allow_summary}</blockquote>\n\n"
            "▸ <b>模式说明</b>\n"
            "· <code>accept-edits</code> — 改文件自动放行，每条命令走按钮授权\n"
            "· <code>auto</code> — 沙箱内命令自动放行，出沙箱与敏感操作走按钮授权\n"
            "· <code>plan</code> — 只读规划，不修改任何文件\n"
            f"· <code>unsafe</code> — {unsafe_desc}{allow_block}"
        )

        def _m_btn(name: str) -> InlineKeyboardButton:
            if name == "unsafe" and not self.allow_unsafe_mode:
                return InlineKeyboardButton("🔒 unsafe", callback_data="cfg:mode:unsafe")
            mark = "✅ " if cur_mode == name else ""
            return InlineKeyboardButton(f"{mark}{name}", callback_data=f"cfg:mode:{name}")

        rows: list[list[InlineKeyboardButton]] = [
            [_m_btn("accept-edits"), _m_btn("auto")],
            [_m_btn("plan"), _m_btn("unsafe")],
            [
                InlineKeyboardButton(
                    f"🛡️ 沙箱: {'开' if cfg.sandbox else '关'}",
                    callback_data="cfg:toggle:sandbox",
                ),
                InlineKeyboardButton(
                    f"📋 详细进度: {'开' if cfg.verbose else '关'}",
                    callback_data="cfg:toggle:verbose",
                ),
            ],
        ]
        if allowed_cmds:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🧹 清空已放行命令 ({len(allowed_cmds)})",
                        callback_data="cfg:allowlist:clear",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
                InlineKeyboardButton("🔄 重启机器人", callback_data="cfg:restart:ask"),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    def _build_resume_card(
        self: Any,
        chat_id: int,
        cfg: ChatConfig,
        sessions: list[SessionSummary] | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        if sessions is None:
            sessions = list_recent_sessions(limit=8)
        self._recent_sessions_cache[chat_id] = sessions
        text = format_resume_report(cfg, sessions)
        cur_id = cfg.conversation_id or ""

        rows: list[list[InlineKeyboardButton]] = []
        for idx, item in enumerate(sessions):
            mark = "✅ " if item.conversation_id == cur_id else ""
            dt_str = (
                datetime.fromtimestamp(item.updated_ts).astimezone().strftime("%m-%d %H:%M")
            )
            topic = item.last_prompt or item.first_prompt or item.conversation_id[:8]
            if len(topic) > 18:
                topic = topic[:17] + "…"
            btn_label = f"{mark}{idx + 1}. {topic} · {dt_str}"
            cb = f"resume:set:{item.conversation_id}"
            if len(cb.encode("utf-8")) > 64:
                cb = f"resume:idx:{idx}"
            rows.append([InlineKeyboardButton(btn_label, callback_data=cb)])

        rows.append(
            [
                InlineKeyboardButton("🔄 刷新", callback_data="resume:refresh"),
                InlineKeyboardButton("✨ 新会话", callback_data="resume:new"),
                InlineKeyboardButton("📊 面板", callback_data="status:refresh"),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    @staticmethod
    def _build_restarting_card() -> str:
        return (
            "▎<b>Antigravity 正在重启</b>\n\n"
            "<blockquote>🔄 语法预检已通过，正在重载代码...\n"
            "<i>稍后将原地更新状态并自动预热会话</i></blockquote>"
        )

    def _build_restarted_card(
        self: Any, chat_id: int, elapsed_secs: float
    ) -> tuple[str, InlineKeyboardMarkup]:
        cfg = self.store.get(chat_id)
        model_disp = f"<b>{_h(cfg.model)}</b>" if cfg.model else "<i>(默认)</i>"
        if cfg.effort and not has_explicit_effort_suffix(cfg.model):
            model_disp += f" · <code>{_h(cfg.effort)}</code>"
        if cfg.conversation_id:
            conv_disp = f"<code>{_h(cfg.conversation_id[:8])}…</code> <i>(已续接 · 预热中)</i>"
        else:
            conv_disp = "<i>(新会话 · 预热中)</i>"
        text = (
            "▎<b>Antigravity 已重启就绪</b>\n\n"
            f"<blockquote>🟢 在线 · 已加载最新代码（耗时 {elapsed_secs:.1f}s）\n"
            f"模型  {model_disp}\n"
            f"目录  <code>{_h(cfg.workdir)}</code>\n"
            f"会话  {conv_disp}</blockquote>"
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
                    InlineKeyboardButton("🗂️ 上下文档", callback_data="status:context"),
                ]
            ]
        )
        return text, markup

    def _build_cron_card(
        self: Any, chat_id: int, *, notice: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        jobs = self.schedule_store.list_for_chat(chat_id)
        now = datetime.now()
        tz_name = now.astimezone().tzname() or "本地时区"
        lines = ["▎<b>定时推送任务</b>"]
        load_err = getattr(self.schedule_store, "_load_error", None)
        if load_err:
            lines.append(
                f"\n<blockquote>⚠️ <b>定时任务文件解析失败</b>：<code>{_h(load_err)}</code>\n"
                "<i>为防止清空原配置，写入操作已暂停；请检查或修复 schedules.json 后重启。</i></blockquote>"
            )
        if notice:
            lines.append(f"\n<blockquote>{_h(notice)}</blockquote>")
        if not jobs and not load_err:
            lines.append(
                f"\n<blockquote>暂无定时任务（服务器时区 <code>{_h(tz_name)}</code>）</blockquote>\n"
                "<i>用法示例：</i>\n"
                "· <code>/cron add 07:30 查看今天常熟的天气</code>\n"
                "· <code>/cron add 30 7 * * 1-5 汇总服务器状态</code>"
            )
        elif jobs:
            lines.append(
                f"\n<blockquote>共 <b>{len(jobs)}</b> 项任务 · 服务器时区 <code>{_h(tz_name)}</code></blockquote>"
            )
            for idx, job in enumerate(jobs, start=1):
                icon = "🟢" if job.enabled else "⏸️"
                human = describe_cron_human(job.cron)
                next_str = "已暂停"
                if job.enabled:
                    try:
                        nxt = next_run_time(parse_cron_expr(job.cron), after=now)
                        if nxt is not None:
                            next_str = nxt.strftime("%m-%d %H:%M")
                    except ValueError:
                        next_str = "-"
                preview = " ".join(job.prompt.split())
                if len(preview) > 42:
                    preview = preview[:41] + "…"
                lines.append(
                    f"\n<b>{idx}.</b> {icon} <b>{_h(human)}</b> "
                    f"<code>{_h(job.cron)}</code> · <code>{_h(job.job_id)}</code>\n"
                    f"· 下次 <code>{_h(next_str)}</code> · {_h(preview)}"
                )
            lines.append(
                "\n<i>新增: <code>/cron add 07:30 任务内容</code></i>"
            )

        rows: list[list[InlineKeyboardButton]] = []
        for idx, job in enumerate(jobs[:8], start=1):
            toggle_lbl = f"⏸️ 暂停 #{idx}" if job.enabled else f"▶️ 启用 #{idx}"
            rows.append(
                [
                    InlineKeyboardButton(
                        toggle_lbl, callback_data=f"cron:toggle:{job.job_id}"
                    ),
                    InlineKeyboardButton(
                        f"▶️ 立即 #{idx}", callback_data=f"cron:run:{job.job_id}"
                    ),
                    InlineKeyboardButton(
                        f"🗑️ 删除 #{idx}", callback_data=f"cron:del:{job.job_id}"
                    ),
                ]
            )
        rows.append(
            [
                InlineKeyboardButton("🔄 刷新列表", callback_data="cron:refresh"),
                InlineKeyboardButton("📊 状态面板", callback_data="status:refresh"),
            ]
        )
        return "\n".join(lines), InlineKeyboardMarkup(rows)
