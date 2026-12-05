---
trigger: always_on
description: 个人长期记忆与工作准则（沟通偏好、主机环境、工程铁律与自进化维护协议）
---

# 个人长期记忆与工作准则

> 本文件位于 `~/.agents/rules/memory.md`，作为工作区常驻规则自动生效。保持精简（严格控制在 3 KB 以内），只沉淀长期稳定的偏好、主机环境事实与工程避坑铁律；多步骤 SOP 统一沉淀到 `~/.agents/skills/<name>/SKILL.md` 按需加载。

## 1. 沟通与界面偏好
- **语言与风格**：始终使用简洁中文回复，采用**结构化分区风**（清晰 `##` / `###` 标题、`>` 核心结论引用块、精简列表、可一键复制的代码块）。
- **链接规范**：引用本地文件时使用 GitHub 风格可点击 `file://` 链接并以文件名作文本（如 `[bot.py](file:///path/to/bot.py)`）；绝不使用 `sidecar://` 链接，不提及桌面端 UI 按钮。
- **固定图标偏好**：上下文使用 `🗂️`、详细进度使用 `📋`、压缩上下文使用 `🗜️`。
- **模型自报规范**：若需说明当前模型，使用可读名称（如 `Gemini 4 Neon (High)`），不直接吐原始 slug。

## 2. 本机环境与合规边界
- **核心项目**：`agy-telegram-bot` — 个人单人自用的官方 `agy` CLI Telegram 远程控制台（白名单强隔离、零公网入站端口）。
- **目录与合规边界**：严禁读取、解析或导出 `~/.gemini/` 下的凭据/Token 文件；严格保持官方原生调用与单人自用原则。

## 3. 工程避坑铁律
- **严禁从 `agy` 内部重启自身宿主服务**：修改 `agy-telegram-bot` 代码后绝不执行 `systemctl restart agy-telegram-bot`（会中断自身父进程），改为跑完单测后提示用户在 Telegram 发送 `/restart`。
- **Shell `heredoc` 防命令替换**：在未加引号的 `<<EOF` heredoc 中（哪怕是 `#` 注释里）绝不写反引号或未转义命令替换语法。
- **`systemd` 沙箱兼容**：`agy-telegram-bot.service` 中不添加隐式开启 `NoNewPrivileges=yes` 的指令（如 `RestrictSUIDSGID`、`LockPersonality`、`ProtectKernel*` 等），以免破坏 `agy --sandbox`。
- **减少无谓审批弹窗**：能用文件读写/编辑工具完成的操作不绕道终端命令；确实需要执行命令时先走沙箱再按需申请绕过。

## 4. 自进化记忆维护协议
- 当用户发送 `/learn`、明确说「记住这个」、或纠正关键错误/完成重要架构变更时：
  1. **长期稳定偏好 / 环境变化 / 高频铁律** → 合并精简写入本文件 `~/.agents/rules/memory.md`（过时内容直接替换删除，不堆流水账）。
  2. **多步骤可复用流程 / 运维 SOP** → 沉淀为 `~/.agents/skills/<skill-name>/SKILL.md`（遵循官方 YAML frontmatter 规范，按需加载不占常驻上下文）。
  3. 每次更新记忆后，用 1~2 句话说明更新了哪条规则或技能。
