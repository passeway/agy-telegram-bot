# Antigravity (`agy`) Telegram Controller

> **v1.4.3** · 将官方 **Google Antigravity CLI (`agy`)** 的完整终端工作流搬进个人 Telegram 私聊窗口。

[![Version](https://img.shields.io/badge/version-v1.4.3-blue.svg)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-3.10%2B-brightgreen.svg)](requirements.txt)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

专为个人 Linux VPS 打造的官方 `agy` 双向控制机器人：零公网入站端口、常驻免冷启动对话、移动端结构化 HTML 卡片、对齐官方 `auto + sandbox` 手感的分级按钮审批，以及面向 2 GB 小内存主机的资源护栏与审计体系。

---

## 核心特性

- **常驻双向流会话**：基于官方 `agy --input-format stream-json --output-format stream-json` 长连接与后台预热，支持空闲自动休眠释内存与下次无感唤醒续接。
- **对齐官方 `auto + sandbox` 的分级审批**：通过官方 `PreToolUse` 全工具（`*`）fail-closed 钩子联动 Telegram 按钮；`auto + sandbox` 下沙箱内普通命令直通官方沙箱自动跑，出沙箱（`BypassSandbox`）、高风险/MCP 工具与安全核心文件强制单次确认，Bot 业务代码支持首次弹窗「本会话允许改业务代码」，卡片清晰展示拦截原因与可配超时。
- **移动端原生体验**：`/status`、`/context`、`/usage`、`/model`、`/effort`、`/agent`、`/mode`、`/resume`、`/memory` 全部采用统一 HTML 卡片 + 对称内联按钮；Markdown 自动转结构化 HTML，短代码块不腰斩、支持一键复制。
- **完整多模态与并发排队**：直通文字、语音、图片、多图相册、音视频与文件（自动附加不可信附件安全边界提示），支持左滑/划词引用追问、忙时自动排队（上限 3 条）与分段防重复补发。
- **上下文、额度与长期记忆全链路**：实时追踪 Token 占用、缓存命中率、`/compact` 严谨检查点压缩、5 小时/每周额度与 AI Credits，内置本地只读 `/memory` 与官方 `/learn` 记忆沉淀模板。
- **轻量运维与强安全基线**：内置 `agy-tg` 运维 CLI（`doctor` / `status` / `logs` / `audit`）、`0600` 轮转审计日志、仅限白名单私聊、热重启安全策略冻结与 2 GB VPS `systemd` 内存护栏。

---

## 快速开始

### 前置条件

在目标 Linux 服务器上先安装并登录官方 `agy` CLI：

```bash
curl -fsSL https://antigravity.google/cli/install.sh | bash
agy login
agy --version
```

### 一键安装 / 无损升级（推荐）

执行下面一条命令，脚本会自动完成：**环境检查 → 拉取/更新代码 → 创建 `.venv` 并装依赖 → 交互式引导填写 `.env` → 合并 `hooks.json` → 初始化长期记忆模板 → 注册并启动 `systemd` 服务 → 执行 `agy-tg doctor` 自检**。

```bash
curl -fsSL https://raw.githubusercontent.com/passeway/agy-telegram-bot/main/install.sh | bash
```

> **提示**：
> - 重复运行同一条命令即可**一键无损升级**（已有 `.env` 与 `state.json` 不会被覆盖）。
> - 默认查询 GitHub 最新正式 Release；查询失败时停止，或通过 `AGY_TG_REF=v1.4.3` 显式指定版本。非 GitHub 仓库回退到最高稳定版本标签，不能验证其是否为 Release。已有标签被重定向时，更新器仅刷新目标标签。
> - 首次配置选择 `auto` 时，安装器要求工作目录已存在且不包含 Bot 安装目录。此检查只针对首次配置，不会修改已有配置，也不能阻止以后通过 `/cd` 切换目录；建议同时配置最小范围的 `ALLOWED_WORKDIRS`。
> - 支持通过环境变量非交互安装或自定义安装路径：
>   ```bash
>   curl -fsSL https://raw.githubusercontent.com/passeway/agy-telegram-bot/main/install.sh | \
>     INSTALL_DIR=/opt/agy-telegram-bot \
>     TELEGRAM_BOT_TOKEN="123456:your-bot-token" \
>     ALLOWED_USER_IDS="123456789" \
>     AGY_MODE="accept-edits" \
>     bash
>   ```

<details>
<summary><b>手动分步安装（适合定制环境）</b></summary>

```bash
# 1. 拉取代码并安装依赖
git clone https://github.com/passeway/agy-telegram-bot.git
cd agy-telegram-bot
python3 -m venv .venv
.venv/bin/pip install -U pip -r requirements.txt

# 2. 创建并填写配置（必填 TELEGRAM_BOT_TOKEN 与 ALLOWED_USER_IDS）
cp .env.example .env
chmod 600 .env
vim .env

# 3. 注册 systemd 服务、PreToolUse 钩子、agy-tg 命令与记忆模板
sudo bash install-service.sh
```

> 若仅需单独安装/修复官方 `PreToolUse` 钩子（无损保留已有其他自定义钩子）：
> ```bash
> .venv/bin/python approval_hook.py --install ~/.gemini/config/hooks.json
> ```

</details>

---

## 权限模式与安全模型

### 四种运行模式对比

| 模式 | 普通工作区改文件 | 沙箱内 `run_command` | 出沙箱 (`BypassSandbox`) / 高危 & MCP 工具 | 安全核心与凭据文件 | 适用场景 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`auto`** | 自动放行 | 沙箱开启时交给官方自动跑 | Telegram 按钮单次确认 | Telegram 按钮单次确认 | 受信任的开发任务；需单独隔离工作目录 |
| **`accept-edits`（推荐默认）** | 自动放行 | 每条命令走 Telegram 按钮 | Telegram 按钮单次确认 | Telegram 按钮单次确认 | 高敏感环境，逐条审查每条终端命令 |
| **`plan`** | 只读规划 | 只读规划 | 只读规划 | 只读规划 | 纯方案讨论、代码审计，零写入风险 |
| **`unsafe`** | 自动放行 | 自动放行 | 自动放行 | 自动放行 | 默认**服务端锁定**（需 `.env` 显式开启 `ALLOW_UNSAFE_MODE=true`） |

### 多层安全基线

- **仅限本人私聊**：强制校验 `ALLOWED_USER_IDS` 且限定私聊（`chat.type == "private"` 且 `chat.id == user.id`），自动忽略任何群组与频道消息。
- **全工具 `*` 钩子（含凭据读保护）**：`approval_hook.py` 覆盖全部工具；`read_file` / `view_file` / `grep_search` 等只读工具直接访问已识别的密钥路径或目标路径无法识别时要求审批。此规则不能证明阻断所有凭据外泄，例如递归搜索项目时可能读取项目内的密钥文件；在 SSH 终端直接运行 `agy` 时自动退回原生 `"ask"`。
- **受控文件双层保护（防软链逃逸）**：
  - **安全核心 / 凭据（`critical`）**：`.env`、`hooks.json`、`approval_hook.py`、`approval_bridge.py`、`audit_log.py`、`services/security_policy.py`、`telemetry/command_guard.py`、`*.service`、`state.json`、`schedules.json`、`approval_audit.jsonl*`、启动器、`~/.gemini/`、`~/.ssh/`、`~/.bashrc`、`~/.aws/`、`~/.kube/`、`~/.config/gh/`、`/etc/cron*` 等，**始终强制逐次单次确认**（双路径词法 + `resolve()` 校验，堵死软链降级绕过）。
  - **Bot 业务代码（`bot_code`）**：`bot.py`、`handlers/`、`ui/`、`services/`、`telemetry/` 等，通过 `write_file` / `edit_file` 首次修改时弹窗确认，支持点一次「**✅ 本会话允许改业务代码**」免去后续重复弹窗（`/new`、`/cd`、`/resume` 或 `/mode` 可随时收回）；该会话放行**仅适用于文件编辑工具**。`run_command` 只要在 Bot 安装目录内运行或引用其中的业务代码路径，一律逐次单次确认（纯只读精确命令除外），不会被会话放行覆盖。
- **理性安全边界说明**：`auto + --sandbox` 依赖 OS 级沙箱断网与路径护栏防止误操作，但正则本身无法防住针对 Shell 的恶意字符串混淆或脚本拼接（如 `cat .e''nv`、`python3 -c`、`b''ot.py`）；**请勿把 `AGY_WORKDIR` / `ALLOWED_WORKDIRS` 设为 Bot 安装目录或其上级目录后再开启 `auto`**；**若频繁处理高风险外部不可信网页/附件并要求对抗级防护，请切换至 `accept-edits` 模式**（所有 `run_command` 一律走 Telegram 人工审批）。
- **无沙箱不裸奔**：默认锁定 `ALLOW_SANDBOX_OFF=false`；即便在 `auto` 模式下，如果沙箱被关闭，也会自动退回逐条审批 `run_command`。
- **热重启防降级冻结**：在 Telegram 内执行 `/restart` 时，10 项安全基线配置（`PATH`、`ALLOWED_USER_IDS`、`AGY_BIN`、`ALLOWED_WORKDIRS`、`ALLOW_UNSAFE_MODE`、`ALLOW_SANDBOX_OFF`、`REQUIRE_APPROVAL_HOOK`、`AGY_REQUIRE_FILE_APPROVAL`、`AGY_DENY_UNKNOWN_TOOLS`、`AGY_STRICT_ENV`）全部受声明式单向冻结保护，无法通过热重启提权或降级。
- **强烈建议开启 Telegram 两步验证（2FA）**：为你的 Telegram 账号开启两步验证密码与客户端锁屏密码。

---

## Telegram 命令速查

### 对话与上下文

| 命令 | 说明 |
| :--- | :--- |
| 直接发文字 / 语音 / 图片 / 音视频 / 文件 | 与 `agy` 连续对话；支持多图相册合并、左滑/划词引用追问与忙时排队（最多 3 条） |
| `/new` | 开启新会话（清空当前上下文与本会话已放行列表） |
| `/stop` | 立即中断正在执行的任务，并清空排队消息与在途附件下载 |
| `/compact [重点说明]` | 压缩当前上下文为检查点摘要（保留核心记忆，自动核验检查点增长） |
| `/resume [会话ID]` | 弹出最近历史会话卡片一键切换，或手动指定会话 ID |
| `/memory [full]` | 纯本地只读查看长期记忆规则与按需技能库（支持展开全文） |
| `/learn [说明]` | 透传官方 `/learn` 指令，沉淀本次经验到 `~/.agents/` |
| `/plan` `/goal` `/grill-me` `/boost` 等 | 未被 Bot 占用的官方斜杠指令自动透传给 `agy` 原生执行 |

### 监控与运维面板

| 命令 | 说明 |
| :--- | :--- |
| `/status` | 打开综合会话仪表盘（3×2 按钮一键直达上下文、额度、模型、历史、权限开关） |
| `/context` | 查看 Token 占用、缓存命中率与累计消耗（内置一键压缩按钮） |
| `/usage` | 并发查询 5 小时 / 每周额度、重置倒计时与 AI Credits 余额 |
| `/cron [add\|del\|on\|off\|run ...]` | 管理内置定时推送任务（支持 `07:30` 简写与标准 5 段 Cron，内置防重叠与一键试跑；暂停或删除会取消该任务尚未开始的排队项，不中断已开始的任务） |
| `/restart [force]` | 执行全模块语法预检、冲洗未送达回复并安全热重启机器人 |
| `/help` | 显示可用命令速查 |

### 模型、角色与运行配置

| 命令 | 说明 |
| :--- | :--- |
| `/model [模型名\|default]` | 两步式卡片：先选模型系列，再选推理强度（也支持手动指定） |
| `/effort [low\|medium\|high\|xhigh\|max\|none\|default]` | 单独切换当前模型推理强度（完整适配 `agy 1.6.4` 档位） |
| `/agent [名称\|default]` | 查看本机 `agy agents` 并切换当前会话 `--agent` 角色 |
| `/mode [auto\|accept-edits\|plan]` | 打开权限与运行开关卡片（含本会话放行项管理与清空） |
| `/sandbox [on\|off]` | 开关 `--sandbox` 终端沙箱（关闭需服务端开启 `ALLOW_SANDBOX_OFF=true` 并二次确认） |
| `/verbose [on\|off]` | 开关工具调用实时进度与回复末尾上下文/耗时尾注 |
| `/cd <路径>` | 切换当前会话工作目录（切换后自动清空本会话已放行命令） |

---

## 配置项参考（`.env`）

完整注释模板见 [.env.example](.env.example)。

| 分组 | 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| **必填** | `TELEGRAM_BOT_TOKEN` | — | `@BotFather` 申请的 Bot Token（每台主机独立） |
| **必填** | `ALLOWED_USER_IDS` | — | 允许使用的数字 Telegram User ID（单人自用填 1 个） |
| **会话与模型** | `AGY_WORKDIR` | `$HOME` | 默认工作目录（目录不存在时拒绝启动） |
| | `AGY_BIN` | 自动探测 | `agy` 路径（优先 `~/.local/agy-ipv4-bin/agy`） |
| | `AGY_MODE` | `accept-edits` | 默认模式：`auto` / `accept-edits` / `plan`（一键脚本默认推荐 `accept-edits`） |
| | `AGY_MODEL` / `AGY_EFFORT` / `AGY_AGENT` | 留空 | 默认模型、推理强度与自定义 Agent |
| | `AGY_MODELS` | 留空 | 自定义 `/model` 列表（`slug` 或 `slug=显示名`，逗号分隔） |
| | `AGY_VERBOSE` | `false` | 默认是否开启工具进度与尾注 |
| | `SESSION_IDLE_MINUTES` | `60` | 常驻子进程空闲自动休眠释放内存的分钟数（`0` 不休眠） |
| | `UPLOAD_RETENTION_DAYS` | `14` | `uploads/` 临时附件自动清理天数（`0` 不清理） |
| **安全护栏** | `ALLOWED_WORKDIRS` | 留空 | 限制 `/cd` 与会话目录白名单（逗号分隔，防软链越界） |
| | `AGY_SANDBOX` / `ALLOW_SANDBOX_OFF` | `true` / `false` | 默认开启终端沙箱，锁定 Telegram 内关闭入口 |
| | `ALLOW_UNSAFE_MODE` | `false` | 是否允许在 Telegram 内切至 `unsafe` 全自动模式 |
| | `REQUIRE_APPROVAL_HOOK` | `false` | 为 `true` 时若启动自检发现 `hooks.json` 异常则拒绝启动 |
| | `AGY_REQUIRE_FILE_APPROVAL` | `false` | 为 `true` 时所有文件修改均需逐次审批 |
| | `AGY_DENY_UNKNOWN_TOOLS` | `false` | 为 `true` 时直接拒绝未知与外部 MCP 工具 |
| | `AGY_STRICT_ENV` | `false` | 为 `true` 时子进程仅保留最小环境变量白名单 |
| **超时与运维** | `APPROVAL_TIMEOUT_SECONDS` | `120` | 审批按钮等待超时秒数（`30~600`；调大后需重跑 `--install`） |
| | `TURN_IDLE_TIMEOUT_MINUTES` | `0` | 单轮无输出静默超时分钟数（`0` 不限时，等审批时不计时） |
| | `AGY_TIMEOUT` | `0` | 透传给 `agy --print-timeout` 的单轮超时 |
| | `AGY_AUDIT_LOG` | `approval_audit.jsonl` | 审批审计日志路径（设为 `off` 可关闭） |
| | `TELEGRAM_PROXY` | 留空 | Telegram API 代理（如 `http://127.0.0.1:7890` 或 `socks5://...`） |

---

## 运维命令（`agy-tg` CLI）

安装脚本会自动将轻量运维工具安装至 `~/.local/bin/agy-tg`：

```bash
agy-tg doctor           # 一键自检 .env、权限、hooks.json（含超时匹配）、agy CLI 与工作区
agy-tg status           # 查看 systemd 服务状态、内存占用、活跃会话与审批审计统计
agy-tg logs -n 50       # 查看最近 50 行服务日志（加 -f 实时跟踪）
agy-tg audit -n 20      # 查看最近审批记录（支持 --decision allow|deny 与 --json）
```

### 常见排障

- **调大 `APPROVAL_TIMEOUT_SECONDS` 后 `doctor` 报钩子超时告警**：运行 `.venv/bin/python approval_hook.py --install` 同步 `hooks.json` 超时，再在 Telegram 发送 `/restart`。
- **更新代码后生效**：直接给机器人发送 `/restart` 即可完成语法预检与热重载；若修改了受热重启冻结的安全项（如 `ALLOWED_USER_IDS`、`ALLOW_UNSAFE_MODE`），需在 SSH 执行 `systemctl restart agy-telegram-bot`。
- **升级官方 `agy` CLI**：在 SSH 执行 `agy update`，再发 `/restart` 让常驻会话切换到新版 `agy`。

---

## 架构与项目结构

```text
agy-telegram-bot/
├── install.sh                    # 全自动一键安装与无损升级脚本
├── install-service.sh            # systemd 服务、钩子、agy-tg 与模板部署脚本
├── bot.py                        # 核心装配、热重启与路由注册
├── handlers/
│   ├── commands.py               # 会话/状态/记忆/额度/目录/恢复命令与回调
│   ├── config_commands.py        # 模型/推理强度/Agent/权限/沙箱/设置面板命令与回调
│   └── messaging.py              # 安全收发、排队、引用追问与媒体组聚合
├── services/
│   ├── session_service.py        # 常驻 agy 会话管理、预热、空闲休眠与子命令遥测
│   ├── turn_runner.py            # 轮次执行主循环、流式进度更新、压缩与结果收尾
│   ├── scheduler.py              # 内置 Cron 定时任务调度与 0600 原子持久化
│   ├── redelivery.py             # 分段防重复补发与 RetryAfter 限流恢复
│   └── security_policy.py        # 声明式安全策略与热重启单向冻结
├── telemetry/
│   ├── command_guard.py          # 只读命令白名单、PATH 校验与审批原因说明
│   ├── cli_parsers.py            # agy models / agents / usage / credits 解析与格式化
│   └── session_reader.py         # 本地 transcript 上下文统计、历史会话与 /memory 读取
├── ui/cards.py                   # Telegram HTML 仪表盘、选择器与开关卡片构建
├── approval_bridge.py            # 回环 127.0.0.1:0 审批 HTTP 服务与 Telegram 按钮回调
├── approval_hook.py              # 零第三方依赖 PreToolUse 钩子（* 全覆盖 + 分层文件保护）
├── audit_log.py                  # 0600 权限 + 文件锁 + 2 MiB 轮转 JSONL 审计日志
├── diagnostics.py & agy_tg.py    # 统一启动/运维健康自检与 agy-tg CLI
├── session_runtime.py            # 原子状态存储 (.lock)、常驻进程与输入校验
├── stream_parser.py              # agy stream-json NDJSON 事件流状态机
├── tg_markdown.py                # Markdown → 结构化 Telegram HTML 与短代码块不腰斩分段
├── templates/                    # 脱敏长期记忆与按需技能库初始化模板
└── tests/                        # 运行时隔离的模块化单元测试套件（134 项）
```

### 运行单元测试

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest tests -q
```

---

## 合规与开源协议

- **官方原生调用**：本项目仅通过调用未修改的官方 `agy` CLI 与官方 `PreToolUse` 钩子提供个人远程交互界面，不读取或提取 `~/.gemini/` 凭据、不绕过官方运行时、不做对外共享或模型代理。请务必仅将 `ALLOWED_USER_IDS` 设为本人 ID 自用，遵守 Google Antigravity 服务条款。
- **开源协议**：基于 [MIT License](LICENSE) 开源；完整变更记录见 [CHANGELOG.md](CHANGELOG.md)。
