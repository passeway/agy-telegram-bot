# Antigravity (`agy`) Telegram 双向控制机器人

> **v1.4.1** · 把官方 Google Antigravity CLI（`agy`）的完整终端体验搬进个人 Telegram 对话框。

通过 Telegram 远程与本机官方 Antigravity CLI（`agy`）进行常驻多轮对话，支持一键切换模型与推理强度、实时查看上下文占用与账号剩余额度、`/compact` 保留记忆压缩、Markdown 代码块一键复制、以及终端命令 Telegram 按钮授权。

## 核心特性

- **常驻免冷启动会话**：通过 `agy --input-format stream-json --output-format stream-json` 保持长连接，响应迅速。
- **结构化交互卡片**：`/status`、`/context`、`/usage`、`/model`、`/mode` 均采用 Telegram HTML 卡片 + 内联按钮，可在单张卡片内互相切换。
- **上下文监控与一键压缩**：`/context` 实时读取会话 Token 占用、缓存命中率与轮次，支持 `/compact`（或卡片按钮）保留核心记忆压缩上下文；`/usage` 查看账号剩余额度与重置倒计时。
- **Markdown 原生渲染**：普通回复自动转换为 Telegram HTML，代码块带语言标签与一键复制按钮，表格自动转为移动端友好清单。
- **Telegram 命令授权弹窗**：配合 Antigravity 官方 `PreToolUse` 钩子（`hooks.json` + `approval_hook.py`），在 `accept-edits` 模式下执行终端命令前弹窗供你点击「允许本次 / 本会话允许 / 拒绝」。
- **白名单安全隔离**：强制校验 `ALLOWED_USER_IDS`，仅允许本人控制。

## 快速部署

### 1. 前置条件
在目标 Linux 服务器上安装并登录官方 `agy` CLI：

```bash
agy --version
agy models
```

### 2. 拉取代码并安装 Python 依赖

```bash
git clone https://github.com/passeway/agy-telegram-bot.git
cd agy-telegram-bot
python3 -m venv .venv
.venv/bin/pip install -U pip -r requirements.txt
```

### 3. 配置 `.env`

```bash
cp .env.example .env
vim .env
```

必填项：
- `TELEGRAM_BOT_TOKEN`：在 Telegram 找 `@BotFather` 创建（**每台服务器必须使用独立 Token**）
- `ALLOWED_USER_IDS`：在 Telegram 找 `@userinfobot` 获取你的数字 ID（仅限本人使用）

可选项：
- `AGY_WORKDIR`：默认工作目录（留空默认当前用户家目录；目录不存在时拒绝启动）
- `ALLOWED_WORKDIRS`：允许 `/cd` 与会话运行的工作目录白名单（逗号分隔，留空不限制）
- `AGY_BIN`：`agy` 可执行文件路径（留空自动查找）
- `AGY_MODELS`：自定义 `/model` 按钮列表（留空则自动执行 `agy models` 获取）
- `AGY_AGENT`：默认自定义 Agent 名称（留空使用 `agy` 默认 Agent，运行时可用 `/agent` 切换）
- `APPROVAL_TIMEOUT_SECONDS`：Telegram 审批按钮等待超时秒数（范围 `30~600`，留空默认 `120`；调大后请重跑 `approval_hook.py --install`）
- `ALLOW_SANDBOX_OFF`：是否允许在 Telegram 内关闭终端沙箱（默认 `false` 锁定；设为 `true` 时关闭需二次确认）
- `ALLOW_UNSAFE_MODE`：是否允许在 Telegram 内开启 `unsafe` 免确认模式（默认 `false` 锁定）
- `AGY_REQUIRE_FILE_APPROVAL`：是否要求所有 `write_file`/`edit_file` 修改均经过审批（默认 `false` 仅拦受控敏感路径）
- `AGY_DENY_UNKNOWN_TOOLS`：是否直接拒绝未知工具与外部 MCP 工具（默认 `false` 走 Telegram 审批卡片）
- `AGY_STRICT_ENV`：是否为 `agy` 子进程启用最小环境变量白名单（默认 `false` 仅脱敏 Bot 秘钥、代理与 `AGY_TG_*`）
- `SESSION_IDLE_MINUTES`：常驻 `agy` 子进程空闲自动休眠释放内存的分钟数（默认 `60`）
- `TURN_IDLE_TIMEOUT_MINUTES`：单轮无输出静默超时分钟数（默认 `0` 不限时，等待审批按钮时不计时）
- `REQUIRE_APPROVAL_HOOK`：严格钩子启动模式（默认 `false` 可选；设为 `true` 时钩子异常阻止启动）
- `AGY_AUDIT_LOG`：审批审计日志路径（默认项目根目录 `approval_audit.jsonl`，设为 `off` 可关闭）
- `TELEGRAM_PROXY`：访问 Telegram API 的 HTTP/SOCKS5 代理地址

### 4. 启用 Telegram 命令与安全受控文件授权弹窗（可选，推荐）

直接运行内置安装参数，自动生成当前项目的真实路径并无损合并写入 `~/.gemini/config/hooks.json`（保留你已有的其他自定义钩子）：

```bash
.venv/bin/python approval_hook.py --install ~/.gemini/config/hooks.json
```

> 说明：官方 `agy` 钩子注册在 `~/.gemini/config/hooks.json` 以在 `/cd` 切换任意目录时生效。钩子采用统一 fail-closed 的 `"matcher": "*"` 全工具覆盖：在 `accept-edits` 模式下每条终端命令均走按钮审批；在 `auto` 且开启 `--sandbox` 模式下，沙箱内普通命令交还官方沙箱自动执行，而 `BypassSandbox`、后台/高风险与外部 MCP 工具、以及受控安全核心路径（`.env`、`hooks.json`、`approval_*`、`security_policy.py`、`~/.gemini/`、`~/.ssh/`、Shell 启动脚本与启动器）始终逐次确认；Bot 业务代码支持首次弹窗一键「本会话允许改业务代码」。在 SSH 终端直用 `agy` 时自动走终端原生 `"ask"` 确认。

### 5. 注册 systemd 开机自启服务（自动初始化钩子与记忆模板）

```bash
sudo bash install-service.sh
```

> 安装脚本会自动完成：权限收紧、生成 `~/.gemini/config/hooks.json`、从 `templates/` 非覆盖初始化 `~/.agents/rules/memory.md` 长期记忆与 `~/.agents/skills/` 按需技能库（若本机已存在则保留原文件不覆盖），并注册启动 `systemd` 服务。

常用运维命令（安装脚本会自动将 `agy-tg` 安装至 `~/.local/bin/agy-tg`）：

```bash
agy-tg doctor           # 一键自检配置、权限、hooks.json、工作区与 agy CLI
agy-tg status           # 查看 systemd 服务状态、活跃会话与审批审计统计
agy-tg logs -n 50       # 查看最近 50 行服务日志（加 -f 实时跟踪）
agy-tg audit -n 20      # 查看最近命令/受控文件审批审计记录（支持 --decision allow|deny）
```

## 支持的 Telegram 命令

| 命令 | 说明 |
| :--- | :--- |
| 直接发文字 / 语音 / 图片 / 音视频 / 文件 | 与 `agy` 连续对话，支持左滑引用追问、多图相册合并与忙时自动排队 |
| `/status` | 打开会话仪表盘（支持一键跳转上下文、额度、模型、权限开关） |
| `/context` | 查看当前会话上下文占用、缓存命中率与累计消耗（内置一键压缩按钮） |
| `/compact [可选重点说明]` | 压缩当前会话上下文（生成检查点摘要，保留核心工作记忆并释放空间） |
| `/memory [full]` | 纯本地只读查看当前长期记忆规则与按需技能库（支持展开全文） |
| `/learn [可选说明]` | 透传官方 `/learn` 指令，将本次经验沉淀到长期记忆或按需技能库 |
| `/plan` / `/goal` / `/grill-me` / `/boost` 等 | 未被 Bot 占用的官方斜杠指令自动透传给 `agy` 原生执行 |
| `/usage` | 查看账号剩余额度、AI Credits 余额与重置时间 |
| `/model [模型名\|default]` | 两步式选择：先选模型系列，再选推理强度（也支持手动指定） |
| `/effort [low\|medium\|high\|xhigh\|max\|none\|default]` | 直接切换当前模型的推理强度（适配 `agy 1.6.4` 全档位） |
| `/agent [名称\|default]` | 查看本机可用 Agent 并切换当前会话的 `--agent` 角色 |
| `/mode [auto\|accept-edits\|plan]` | 打开权限与运行开关面板，或手动切换权限模式（`unsafe` 默认在服务端锁定） |
| `/sandbox [on\|off]` | 开关 `--sandbox` 终端沙箱 |
| `/verbose [on\|off]` | 开关工具调用进度显示与回复末尾上下文/耗时尾注 |
| `/cd <路径>` | 切换当前会话的工作目录 |
| `/new` | 开启新会话（清空上下文与本会话已放行命令记录） |
| `/stop` | 立即中断正在执行的任务 |
| `/resume [会话ID]` | 弹出最近历史会话按钮列表一键切换，或手动指定会话 ID |
| `/restart` | 安全语法预检后在会话内一键重启机器人并加载最新代码 |
| `/help` | 查看命令帮助 |

## 运行单元测试

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest tests -q
```

## 项目结构

- `bot.py`：核心配置装配、轮次执行主循环、热重启与路由注册
- `handlers/`：`commands.py`（斜杠命令与面板回调）、`messaging.py`（消息安全收发、排队、引用与媒体组聚合）
- `services/`：`session_service.py`（常驻会话生命周期、预热、空闲休眠与 `agy` 子命令遥测）、`redelivery.py`（分段防重复补发与限流重试）、`security_policy.py`（声明式安全策略与热重启冻结）
- `telemetry/`：`command_guard.py`（严格只读命令白名单与 `PATH` 校验）、`cli_parsers.py`（`agy` CLI 输出解析与格式化）、`session_reader.py`（本地上下文、历史会话与记忆/技能读取），`agy_telemetry.py` 保留兼容导出门面
- `ui/`：`cards.py`（Telegram HTML 仪表盘、模型/强度选择器、权限与历史会话卡片构建）
- `approval_bridge.py` & `audit_log.py`：本机回环审批 HTTP 服务（`127.0.0.1:0`）、会话放行、按钮授权回调与 `0600` JSONL 审批审计日志
- `diagnostics.py` & `agy_tg.py`：统一启动/运维健康自检与 `agy-tg` 轻量运维 CLI（`doctor` / `status` / `logs` / `audit`）
- `session_runtime.py`：原子状态存储（`.lock`）、常驻会话进程管理、上传文件名净化与参数校验
- `stream_parser.py`：`agy --output-format stream-json` 事件流解析
- `tg_markdown.py`：Markdown → 结构化 Telegram HTML 转换与短代码块不腰斩安全分段
- `approval_hook.py` & `hooks.json`：Antigravity `PreToolUse` 命令与受控文件授权钩子
- `tests/` & `conftest.py`：隔离运行时文件的模块化单元测试套件（131 项）
- `templates/`：跨机开箱可用的脱敏长期记忆（`rules/memory.md`）与按需技能模板（`skills/*/SKILL.md`）

## 安全与合规说明

- **开启 Telegram 两步验证（2FA）**：由于白名单 Telegram 账号可直接控制本机 `agy` 会话与审批命令，请务必为你的 Telegram 账号开启「两步验证密码（Two-Step Verification）」与客户端锁屏密码。
- **服务端 `unsafe` 硬锁**：默认关闭 Telegram 内切换 `unsafe` 全自动免确认模式的入口（`ALLOW_UNSAFE_MODE=false`），同时「本会话允许」按钮严格限制在经子进程 `PATH` 与 `root` 系统只读目录验证的纯只读系统命令白名单内；写操作、外连及受外部/仓库配置驱动的工具（如 `git`、`rg`、`pytest`、`sort`、`rm`、`curl`、`ssh` 等）始终要求单次显式确认。
- **官方原生合规调用**：本项目仅通过调用未修改的官方 `agy` CLI 与官方 `PreToolUse` 钩子提供个人远程交互界面，不提取凭据、不绕过官方运行时、不做对外共享或模型代理。请务必仅将 `ALLOWED_USER_IDS` 设为本人 ID 自用，遵守 Google Antigravity 服务条款。

## 开源协议

基于 [MIT License](LICENSE) 开源；版本变更记录见 [CHANGELOG.md](CHANGELOG.md)。
