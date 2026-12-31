# Changelog

All notable changes to `agy-telegram-bot` are documented in this file.

## [Unreleased]

### 安全与可靠性
- `approval_hook.py`：递归 `grep_search` 补全对 Bot `.env` 所在目录及 `/proc`（含 `/proc/self` 等子路径）的凭据读取拦截。
- `/cron` 损坏保护闭环：`schedules.json` 不可解析时，`/cron` 面板显式告警而非误报「暂无定时任务」，命令与回调捕获 `RuntimeError` 给出清晰提示。
- `BotStateStore` 同步防覆盖保护：`state.json` 损坏不可解析时拒绝覆盖原文件，保留现场以便恢复。

## [v1.4.4] - 2026-12-31

### 安全与可靠性
- 更新器按 GitHub 最新正式 Release 选版本，查询失败不回退到 `main`；支持安全刷新同名已移动的目标标签。
- 调度存储逐条保留异常记录并在文件不可解析时拒绝覆盖；状态与调度文件使用创建即为 `0600` 的临时文件。
- 定时任务的缓冲回复成功补发后更新对应运行状态，避免旧补发覆盖较新运行。补发队列仍仅保存在内存中。
- 一键安装默认选择 `accept-edits`；首次选择 `auto` 时拒绝将 Bot 安装目录或其上级作为工作目录。现有配置不会被覆盖。
- 安装器通过标准输入传递配置值，避免将 Bot Token 写入进程参数；只读工具目标路径无法识别时要求审批。
- 定时任务按 ID 跟踪排队及执行状态，避免排队转执行期间重复入队；记录失败、取消和待补发结果，不再将执行异常记为成功。
- 暂停或删除定时任务时取消其尚未开始的排队项；已开始的任务不会被中断。

## [v1.4.3] - 2026-12-31

### 内置定时任务
- **`/cron` 定时推送**：新增 `services/scheduler.py`，支持 `07:30` 简写、`@daily` 等别名与标准 5 段 Cron（Vixie 语义：`5/15` 步长、`*/n` 视为通配、日/周按 AND/OR 规则组合），`0600` 原子持久化至 `schedules.json`；添加时拒绝永不触发的表达式（如 2 月 31 日）。
- **防重叠与真实状态**：同一任务运行中或已在队列中时跳过本次触发；忙时如实记录 `queued` / `skipped_busy` / `skipped_running`，不再一律记为 `ok`。

### 安全加固
- **修复「本会话允许改业务代码」放行范围过宽（v1.4.3 开发期引入）**：该会话放行现仅适用于 `write_file` / `edit_file`；`run_command` 不再继承它，避免 `curl … | bash # bot.py` 这类带业务代码文件名的任意命令被自动放行。
- **业务代码命令识别改为基于路径解析**：`command_touches_bot_code_target()` 将命令中的路径按 `cwd` 解析后复用 `classify_protected_file_target()` 判定，只匹配 Bot 安装目录内的文件；在 Bot 目录内运行的任何命令一律需要审批（覆盖 `cd handlers && sed -i …`），不再误伤其他项目中的 `ui/`、`services/` 目录。
- **凭据读取保护**：`read_file` / `view_file` / `grep_search` 等只读工具访问 `.env`、`~/.ssh`、`~/.aws`、`~/.config/gh`、`~/.gemini` 等路径时强制单次审批；新增拦截 `/proc/*/environ`、`/proc/*/mem`，以及以 `$HOME`、`/` 等凭据目录上级为根的递归 `grep_search`。
- **安装脚本默认安装最新发布标签**：`install.sh` 默认解析最新 `v*` 标签（可用 `AGY_TG_REF` 覆盖），依赖锁定为 `python-telegram-bot[socks]==22.8`、`pytest==9.2.0`。

### 工程质量
- 测试不再依赖 root 或宿主机是否安装 `systemctl` / `journalctl`；清理未使用导入（pyflakes 0 告警）。
- 自动化单元测试扩充至 **143 项**。

## [v1.4.2] - 2026-12-30

### 一键部署、文档重构与卡片体验升级
- **全自动一键安装脚本（`install.sh`）**：支持 `curl | bash` 通过 `/dev/tty` 交互配置或环境变量无交互部署，自动拉取/无损更新代码、创建 `.venv`、保护已有 `.env` 并衔接 `install-service.sh`；全面重构 `README.md`（补充四模式对比矩阵、分组命令/配置表与架构树）。
- **审批卡片全等宽齐边与视觉统一**：统一待审批与已处理卡片为 `▎` + `<blockquote>` + 行内等宽 `<code>`（消除 Telegram Desktop 下 `<pre>` 越界撑破气泡宽度的问题），配合标题后可折行等宽占位符实现任意命令长度与普通回复气泡像素级右边缘齐平，并精简“本会话放行”重复行与保留一键复制。

### 模块化重构与可靠性/网络加固
- **核心模块瘦身与 0 告警测试**：从 `bot.py` 抽离轮次主循环至 `services/turn_runner.py`（`TurnRunnerMixin`），从 `handlers/commands.py` 拆分配置面板至 `handlers/config_commands.py`（`ConfigCommandsMixin`），并将 `ApprovalBridge.request_telegram_approval()` 拆解为 4 个职责单一的辅助方法（全仓模块均 `< 915` 行）；启用 `PTB_TIMEDELTA=1` 彻底清零 `PTBDeprecationWarning`。
- **深度安全与可靠性加固**：`auto + sandbox` 下封堵通过 `run_command` 读写 `.env`/`hooks.json`/`approval_*`/自定义 `AGY_AUDIT_LOG`/启动器/`.ssh`/`.bashrc` 等敏感路径的旁路（且禁止此类命令加入会话白名单）；`ApprovalBridge` 增加按聊天串行发卡、取消前防幽灵卡片、HTML 预算截断、瞬时超时重试与严格 `400` 校验；后台审批巡检阈值动态跟随 `APPROVAL_TIMEOUT_SECONDS + 60s`；修复 `install-service.sh` 非 root 部署 `uploads/` 属主、`safe_reply_md` 连续 429 放大、`resume:set:` 会话 ID 校验与部分分段补发残留旧过渡消息。
- **Telegram 网络超时与热重启容错**：将 `ApplicationBuilder` HTTP / Polling 超时从默认 `5s/1s` 放宽至 `15s/30s/30s/10s`，注册全局 `_on_error` 降噪瞬时 `TimedOut`/`NetworkError` 日志，并确保 `/restart` 初始通知偶发超时时仍照常完成热重载。
- 自动化单元测试扩充至 **134 项（0 告警）**。

## [v1.4.1] - 2026-12-28

### `agy 1.6.4` 适配与审批体验升级
- **审批卡片拦截原因与可配置超时**：新增 `APPROVAL_TIMEOUT_SECONDS`（范围 `30~600`，留空默认 `120`，`approval_hook.py --install` 自动同步 `hooks.json` 超时并在 `agy-tg doctor` / `/status` 校验匹配）；审批卡片统一展示简明拦截原因（受控敏感路径、含 Shell 管道/连接符、`BypassSandbox`、内置高风险或外部 MCP 工具）。
- **对齐官方 `auto` 体验与 Bot 业务代码本会话放行**：在 `auto` 且开启 `--sandbox` 模式下，沙箱内 `run_command` 交还官方 `auto + sandbox` 自动执行（出沙箱 `BypassSandbox`、关闭沙箱、高风险/MCP 工具与敏感路径仍强制审批）；受控文件细分为安全核心/凭据（`critical`，始终单次确认，含软链防降级）与 Bot 业务代码（`bot_code`，首次修改可点「✅ 本会话允许改业务代码」一次放行）。
- **推理强度与自定义 Agent 适配**：`/model` 与 `/effort` 按钮补齐 `xhigh`（极限）与 `none`（关闭思考）对称档位；新增 `/agent [名称|default]` 与 `AGY_AGENT` 配置，支持解析 `agy agents`、内联按钮切换并透传 `--agent`（附参数注入校验）。
- **模板与权限同步**：同步仓库参考模板 `hooks.json` 至 `v1.4` 统一 `"matcher": "*"` fail-closed 契约；收紧 `tests/` 目录权限至 `750` 并在 `install-service.sh` 纳入 `go-w` 保护。

### 架构精简与补发可靠性修复
- **分段防重复补发与限流恢复**：将未送达回复补发抽离至 `services/redelivery.py`（`RedeliveryMixin`），为 `_send_direct_md` 增加 `RetryAfter`（兼容 `timedelta`）重试，并引入 `PartialReplyDeliveryError` 仅将剩余未发出的分段重新入队，杜绝长消息中途失败导致前段重复发送；`/restart` 前自动尝试快速冲洗未送达缓冲。
- **声明式热重启安全冻结**：抽离 `services/security_policy.py`，将全部 10 项热重启防降级/防提权规则收敛为单一声明式配置表，显著精简 `bot.py` 并降低遗漏风险。
- 自动化单元测试扩充至 **131 项**。

## [v1.4.0] - 2026-12-08

### 安全基线加固（方案 A+）
- **全工具 `*` PreToolUse Hook 闭环**：`approval_hook.py` 将 `hooks.json` 规则升级为统一 fail-closed 的 `"matcher": "*"` 全覆盖；内置只读工具及 `manage_task(list/status)`、`manage_subagents(list)` 自动放行，`run_command`、`manage_task(send_input/kill)`、`schedule`、`run_workflow`、`invoke_subagent`/`swarm`、外部 MCP 及未知工具统一纳管审批（`ApprovalBridge` 渲染高风险/外部工具专用卡片并禁止加入会话白名单）。
- **敏感路径与文件审批统一收紧**：`is_protected_file_target()` 扩容保护 `~/.ssh/`、`~/.bashrc`/`~/.profile`/`~/.zshrc`、`~/.gitconfig`、`~/.aws/`、`~/.kube/`、`~/.gnupg/`、`~/.config/gh/`、`~/.config/systemd/`、`/etc/cron*`、`/etc/sudoers*` 等持久化与凭据路径（含软链逃逸拦截）；`approval_hook.py` 与 `approval_bridge.py` 共用 `extract_file_target_path()`，缺失或不可识别目标路径与残缺 `AGY_TG_*` 审批环境一律 fail-closed 拒绝。
- **私聊隐私与沙箱关闭锁定**：`is_allowed()` 强制仅限白名单本人私聊（`chat.type == "private"` 且 `chat.id == user.id`），命令菜单收敛至 `BotCommandScopeAllPrivateChats()`；新增 `ALLOW_SANDBOX_OFF=false` 默认锁死并冻结热重启，开启后关闭沙箱仍须 Telegram 二次按钮确认。
- **按需严格安全开关与防注入边界**：新增 `ALLOWED_WORKDIRS`（限制 `/cd` 与会话目录并防软链越界）、`AGY_STRICT_ENV`（子进程最小环境变量白名单）、`AGY_REQUIRE_FILE_APPROVAL`（全文件修改审批）、`AGY_DENY_UNKNOWN_TOOLS`（直接拒绝未知/MCP 工具），全部纳入热重启防降级冻结；为上传附件补充不可信数据边界提示，`agy-tg doctor` 检测到多用户白名单时输出共享 Linux 权限提示。

### 可靠性与并发状态机加固
- **流式错误与超长结束事件防护**：`StreamState.final_text()` 在部分输出后发生错误或收到带正文 `FAILED` 结果时保留已有内容并明确附报错；`_readline_safe()` 溢出时以 O(1) 内存保留首尾 4 KiB 预览识别 `result`/`error` 结束事件，彻底避免 `TURN_IDLE_TIMEOUT_MINUTES=0` 下超长结束事件导致永久挂起。
- **非阻塞补发与并发串行化**：流式进度发送与 `/compact` 过渡提示改为尽力而为，不再因偶发 `TelegramError` 误杀健康会话；最终回复送达失败时暂存至按聊天隔离的补发队列（先出队再发送防满缓冲误删、按聊天锁串行化、新任务前后台非阻塞触发补发），绝不重跑 `agy`。
- **`/compact` 严谨证据核对**：区分 `checkpoint` 成功与失败状态（带正文时亦保留失败提示），`read_context_stats()` 过滤非成功 `CHECKPOINT` 记录，执行前后比对 `checkpoints` 计数并区分未知基准（`None`）与 `0`，杜绝无证据误报「已压缩」。
- **交互与竞态修复**：工作目录不存在时直接拒绝启动而非静默回退家目录；`/stop` 与 `/new` 同步取消待合并媒体组与在途单文件下载；待办队列引入 `notice_done` 确认协调（未通知成功绝不执行）；审批卡片发送中被取消时立即清除残留按钮；统一 `.env` 解析单一来源（支持行内 `#` 注释），兼容 PTB `RetryAfter` `timedelta` 并为 `safe_reply_md()` 增加瞬时网络重试。
- 自动化单元测试扩充至 **123 项**。

## [v1.3.2] - 2026-12-08

### 安全加固
- **精确会话放行键与完整 shell 元字符拦截**：`approval_command_key()` 拦截 `&`、`$`（含 `${`/`$(`/`$VAR`）、`()`、`\r`、`\n` 及超 512 字符命令，并将放行键升级为规范化精确命令（不再折叠为裸二进制名）；`/cd` 切换目录自动清空本会话放行列表；超 1500 字符命令在审批卡片明确提示截断。
- **钩子包装彻底 fail-closed**：`approval_hook.py` 与 `hooks.json` 路径统一单引号包裹，删除 `edit_cmd` 解释器缺失即 `allow` 的兜底分支；解释器/脚本缺失或异常退出一律输出 `{"decision":"deny"}` 且退出码 `0`；`inspect_hook_health()` 对缺少 fail-closed 兜底的旧版钩子主动告警。
- **双路径防软链绕过与启动器/`__pycache__` 保护**：`is_protected_file_target()` 同时校验词法路径与 `resolve()` 路径，彻底封死 `.venv/bin/python` 软链绕过；将 `~/.local/agy-ipv4-bin/agy`、`~/.local/bin/agy`、`~/.local/bin/agy-tg`、运行时 `AGY_TG_AGY_BIN` 及项目 `__pycache__` 纳入受控写保护。
- **热重启安全基线冻结与代理凭据剥离**：`/restart` 冻结 `ALLOWED_USER_IDS`、`AGY_BIN`、`PATH`、`ALLOW_UNSAFE_MODE` 与 `REQUIRE_APPROVAL_HOOK`；`_build_child_env()` 剥离 `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`（含小写）及 `AGY_BIN`。

### 可靠性加固
- **最终回复防静默丢失**：`safe_edit()` 返回成功状态，最终回复首段编辑支持限流重试，若仍失败自动改发新消息并清理旧过渡消息，避免 429 限流或网络错误导致最终回复丢失。
- **超长输出行显式处理与恢复**：`_readline_safe()` 超过 8 MiB 时干净排空至换行/EOF 并抛出 `StreamLineTooLongError`，不再将残缺 JSON 喂给解析器，后续事件正常恢复并在最终回复末尾提示跳过条数。
- **可选单轮静默超时与严格钩子门控**：新增 `TURN_IDLE_TIMEOUT_MINUTES`（默认 `0` 不限时，等待 Telegram 审批期间不计时）与 `REQUIRE_APPROVAL_HOOK`（默认 `false` 保持可选，开启后钩子异常阻断启动）。
- 自动化单元测试扩充至 **108 项**。

## [v1.3.1] - 2026-12-07

### 安全与配置加固
- **「本会话允许」严格只读化与 `PATH` 实体校验**：撤出可写文件、可执行代码及受外部/仓库配置驱动的工具（`sort`、`uniq`、`tree`、`fd`、`pytest`、`ruff`、`mypy`、`cargo`、`git`、`rg`、`docker`、`gh` 等一律强制单次审批）；所有白名单命令按子进程真实 `PATH`（经 `approval_hook.py` 透传 `path_env`）验证首个命中可执行文件位于 `root` 属主系统只读路径（堵死 `/tmp/ls`、`~/.local/bin/ls` 阴影劫持与相对 `PATH` 绕过，并兼容 Ubuntu `/usr/lib` 系统软链）。
- **钩子健康检查与自定义审计保护补全**：`inspect_hook_health()` 分别校验 `run_command` / `write_file` / `edit_file` 及命令内 Python/脚本真实存在性；运行时将实际 `AGY_TG_AUDIT_LOG` 透传给钩子，与 `.env` 路径取并集保护（含 `.1` 备份与 `.lock` 锁文件），并将 `telemetry/` 子包纳入受控写保护。
- **审计配置单一来源与轮转读取闭环**：修复 `.env.example` 中 `AGY_AUDIT_LOG=` 留空误关审计的问题（留空走默认路径，仅 `off`/`none`/`false`/`0` 关闭）；`agy-tg` CLI 自动加载 `.env`，`audit --json` 统一返回 `{"enabled", "path", "entries"}` 区分禁用态与空记录；`read_recent_audit_entries()` 与 `count_audit_entries()` 自动合并 `.1` 轮转备份历史。

### 可靠性与体验优化
- **启动期 `/stop` 竞态与严格重启预检**：会话延迟启动返回后、发送 prompt 前复检取消状态并关闭新启会话；`_preflight_syntax_check()` 遇到任一必需核心模块缺失直接中止热重启。
- **短代码块不腰斩分段**：`tg_markdown.py` 的 `split_markdown_chunks()` 优先在完整短代码块之前切分消息，保持移动端一键复制整段命令的完整性，超长代码块仍维持围栏平衡切分。
- **深度模块化与测试套件规整**：将 `agy_telemetry.py`（1,514 行）拆为 `telemetry/`（`command_guard.py`、`cli_parsers.py`、`session_reader.py`，保留 `agy_telemetry.py` 兼容门面）；将测试拆入 `tests/` 5 个模块化文件并新增 `conftest.py` 彻底隔离运行时文件，全仓库单文件均控制在 1,000 行以内，自动化单元测试扩充至 **100 项**。

## [v1.3.0] - 2026-12-07

### 架构模块化重构
- **渐进式拆分 `bot.py`（3,050 行 → 850 行）**：按职责拆分为 `handlers/`（`commands.py`、`messaging.py`）、`services/`（`session_service.py`）与 `ui/`（`cards.py`），保持 `AgyTelegramBot` 接口与现有测试 100% 兼容，单文件均控制在 1,000 行以内。
- **热重启预检与受控文件保护同步升级**：`_preflight_syntax_check()` 全量覆盖拆分子包与新增模块；`approval_hook.py` 将 `handlers/`、`services/`、`ui/`、`audit_log.py`、`diagnostics.py`、`agy_tg.py` 及 `approval_audit.jsonl*` 纳入写保护范围。

### 轻量运维 CLI 与安全审计
- **新增 `agy-tg` 轻量运维 CLI（`agy_tg.py`）**：纯标准库实现 `agy-tg doctor`、`agy-tg status`、`agy-tg logs`、`agy-tg audit`（支持 `--json` 输出）；`install-service.sh` 自动安装至 `~/.local/bin/agy-tg` 并在部署末尾运行自检。
- **结构化审批审计日志（`audit_log.py`）**：`ApprovalBridge` 全量审批决策（`once` / `session` / `session_auto` / `deny` / `timeout` / `cancelled` / `stale` / `shutdown` / `error`）自动落盘 `approval_audit.jsonl`（`0600` 权限、带文件锁与 2 MiB 自动轮转，支持 `AGY_AUDIT_LOG` 自定义或关闭）。
- **统一启动与运维自检（`diagnostics.py`）**：覆盖 `.env` 配置与权限、`state.json` 解析与权限、`hooks.json` 健康状态、`agy` CLI 版本可用性、工作区目录及敏感运行路径权限；启动日志自动输出汇总，存在异常时在 `/status` 卡片精简告警。
- 新增 `test_ops_and_audit.py`，自动化单元测试扩充至 **88 项**。

## [v1.2.0] - 2026-12-06

### 新增功能与体验优化
- **回复自动沉底至审批卡片下方**：触发命令授权弹窗时，点击按钮前保持界面稳定不跳屏；授权完成后流式进度与最终回复自动沉底至最新审批卡片正下方并清理顶部旧过渡气泡。
- **左滑引用追问透传**：支持识别 Telegram `reply_to_message` 与局部划词引用（`quote`），自动将引用上下文拼入本轮提问。
- **语音与音视频消息直通**：新增接收 `VOICE`、`AUDIO`、`VIDEO`、`VIDEO_NOTE` 消息，直接交由 `agy` 原生多模态能力听取语音口述指令或分析音视频文件。
- **忙时自动排队（上限 3 条）**：任务运行中发来的文字或媒体消息自动进入当前会话 FIFO 待办队列（附带「❌ 取消排队」按钮），上一轮结束后无缝自动接续执行；`/stop` 同步清理待办队列。
- **常驻会话空闲自动休眠**：新增 `SESSION_IDLE_MINUTES`（默认 60 分钟），闲置超时后自动回收常驻子进程释放内存，保留 `conversation_id` 供下次发消息时无感唤醒续接。
- **会话已放行命令管理与遥测缓存**：`/mode` 权限卡片新增展示本会话已放行命令列表及「🧹 清空已放行命令」按钮；`transcript.jsonl` 统计与历史会话扫描新增 `(mtime_ns, size)` 内存缓存，卡片切换实现零重复磁盘解析。

### 安全与工程规范加固
- **子进程敏感环境变量剥离**：`_build_child_env()` 在拉起常驻会话与短命令前统一剥离 `TELEGRAM_BOT_TOKEN`、`ALLOWED_USER_IDS`、`TELEGRAM_PROXY`、`ALLOW_UNSAFE_MODE` 等机器人私有变量，防止子进程泄露凭据。
- **全量受控文件写保护与热重启防提权**：`PreToolUse` 钩子拆分为 `run_command` 与 `write_file|edit_file` 双规则（保留 SSH 终端 `accept-edits` 普通改文件免确认体验），普通项目文件免弹窗放行，对 `.env`、`hooks.json`、`.service`、机器人全量运行模块/同目录 `.py`、`.venv/` 及 `state.json` 的修改强制触发确认；禁止通过 `/restart` 热提权 `ALLOW_UNSAFE_MODE`。
- **排队状态与预热锁解耦及状态校验**：修复后台预热/空闲回收持有 `chat_locks` 期间发消息误入待办队列悬空的问题，消除排队轮次切换的状态空窗；`hooks.json` 合并写入强制 `0600` 权限，`/status` 钩子自检移入后台线程，`state.json` 加载增加参数格式校验，`load_dotenv` 支持剥离行尾注释与 `export` 前缀。
- **官方钩子返回值对齐与无损合并自检**：对齐官方 `hooks.md` 契约，Telegram 授权通过返回标准 `"allow"`，非 Telegram 终端命令默认返回 `"ask"`；新增 `approval_hook.py --install` 无损合并已有 `hooks.json`，并在启动日志与 `/status` 面板增加钩子健康状态自检。
- **「本会话允许」严格只读白名单制**：`approval_command_key()` 由黑名单模式升级为显式只读/诊断命令白名单（`SAFE_SESSION_BINARIES` + `SAFE_SESSION_SUBCOMMANDS`），`rm`、`dd`、`chmod`、`kill`、`curl`、`ssh` 及相对路径脚本一律仅允许单次授权。
- **服务端 `unsafe` 模式硬锁**：新增 `ALLOW_UNSAFE_MODE=false` 默认锁定策略，禁止在 Telegram 内直接开启 `unsafe` 免确认模式（需在服务器 `.env` 显式解锁），并补充 Telegram 2FA 安全指引。
- **依赖版本锁定与 GitHub Actions CI**：`requirements.txt` 限定 `python-telegram-bot[socks]>=21.0,<23.0`，将 `pytest` 拆分至 `requirements-dev.txt`，并新增 `.github/workflows/ci.yml` 自动执行脚本校验、字节码编译与全量单测。
- 自动化单元测试扩充至 **82 项**。

## [v1.1.0] - 2026-12-06

### 新增功能
- **本地记忆与技能面板（`/memory`）**：支持纯本地只读查看常驻记忆规则（`~/.agents/rules/*.md`、`GEMINI.md`、`AGENTS.md`）与按需技能库（`SKILL.md`），支持一键展开规则全文与刷新。
- **多图相册与批量附件合并**：发送 Telegram 相册（Media Group）时自动等待全部附件落盘并合并为单次提问分析，文件命名附带 `message_id` 防同秒重名覆盖。
- **钩子 Shell 层零开销短路**：`hooks.json` 与 `install-service.sh` 新增 `AGY_TG_APPROVAL_URL` 环境变量门控，终端直用 `agy` 时无需启动 Python 进程直接放行；配合 `should_enable_approval()` 仅在 `accept-edits` / `auto` 模式启用弹窗审批。

### 安全与稳定性加固
- **命令审批键收紧**：修复 `git -C ...`、`systemctl --no-pager ...` 等带前置参数的命令退化为裸二进制白名单键的问题；扩充版本化解释器（`python3.x`、`node*` 等）与命令包装器（`timeout`、`nohup`、`find` 等）逐次审批拦截，新增 `gh` 子命令粒度识别。
- **暖会话崩溃防重入与空响应兜底诊断**：区分「空闲常驻连接断管」与「轮次执行中途崩溃 / OOM」，仅在零进展时静默重连重发；当 `agy` 因高危命令策略拦截或步骤异常直接返回空文本时，自动回读 `transcript.jsonl` 提取被拦截命令与报错详情替代 `(无输出)`。
- **HTML 卡片转义预算与降级兜底**：按转义后字符长度二分截断 `<pre><code>` 内容，消除 `text[:4090]` 硬切破坏闭合标签的问题，并为全部状态卡片补充 `BadRequest` 纯文本自动降级。
- **热重启 `.env` 配置刷新与参数校验**：`/restart`（`os.execv`）支持自动重载 `.env` 修改项；为 `/model` 增加模型标识格式校验；`on_media` 前置忙碌态拦截；`transcript.jsonl` 与记忆目录扫描移入 `asyncio.to_thread` 避免阻塞事件循环；收紧上传目录与运行子目录权限。
- 自动化单元测试扩充至 **74 项**。

## [v1.0.0] - 2026-12-05

首个稳定发行版，将官方 Google Antigravity CLI（`agy`）的日常高频交互完整搬进个人 Telegram 对话框。

### 核心功能
- **常驻双向流会话**：基于官方 `agy --input-format stream-json --output-format stream-json` 保持长连接并支持后台自动预热（`asyncio.Semaphore(3)` 限流），支持文字、图片与文件上传分析（内置 20 MB 上限拦截、文件名净化与每 24 小时过期清理）。
- **结构化交互卡片**：`/status`、`/context`、`/usage`、`/model`、`/mode`、`/resume`、`/restart` 全面采用统一 Telegram HTML 卡片 + 对称内联按钮，支持单卡片内无缝跳转。
- **两步式模型与推理强度切换**：`/model` 与 `/effort` 复刻官方 TUI 交互（先选模型系列 → 再选推理强度）。
- **上下文监控与原生压缩**：`/context` 实时读取会话 Token 占用、缓存命中率与累计消耗；原生接入 `/compact` 检查点压缩与卡片一键压缩按钮，精确校准 `CHECKPOINT` 统计。
- **账号额度与 AI Credits**：`/usage` 并发拉取官方 `agy usage --json` 与 `agy -p /credits --output-format json`，实时展示 5 小时/每周额度、重置倒计时与 AI Credits 余额。
- **Telegram 命令执行授权桥**：独立模块 `approval_bridge.py` 监听本机回环随机端口 `127.0.0.1:0`（Bearer Token 恒定时间校验），配合纯标准库零依赖的官方 `PreToolUse` 钩子 `approval_hook.py`，提供「允许本次 / 本会话允许 / 拒绝」一键审批与过期自动清理。
- **官方斜杠指令透传与自进化记忆模板**：未占用官方指令（如 `/learn`、`/plan`、`/goal`、`/grill-me`、`/boost`）自动透传给 `agy`；内置脱敏 `templates/`，运行 `install-service.sh` 自动无覆盖初始化 `~/.agents/rules/memory.md` 与按需技能库。

### 安全与运维
- 强制 `ALLOWED_USER_IDS` 白名单隔离、零公网入站端口、独立 `.lock` 文件锁原子持久化 `state.json`。
- 原生 `asyncio.create_subprocess_exec` + `os.killpg` 进程组强杀回收，杜绝超时孤儿进程。
- 内置 7 模块语法预检与 `/restart` 安全热重启；提供 `install-service.sh` 一键部署脚本与 2G 小机友好 `systemd` 护栏。
- 64 项自动化单元测试（含端到端回环 HTTP 审批与 Mock Telegram 回调测试）。
