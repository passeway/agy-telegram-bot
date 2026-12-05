# Changelog

All notable changes to `agy-telegram-bot` are documented in this file.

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
