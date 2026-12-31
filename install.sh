#!/usr/bin/env bash
set -euo pipefail

# Antigravity (agy) Telegram Bot — One-click installer & updater
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/passeway/agy-telegram-bot/main/install.sh | bash
#   INSTALL_DIR=/opt/agy-telegram-bot bash install.sh

REPO_URL="${AGY_TG_REPO_URL:-https://github.com/passeway/agy-telegram-bot.git}"
REF="${AGY_TG_REF:-${AGY_TG_BRANCH:-}}"

resolve_install_ref() {
  if [[ -n "${REF}" ]]; then
    printf '%s' "${REF}"
    return 0
  fi
  local latest_tag="" rc=0
  # GitHub's latest endpoint excludes drafts and prereleases, unlike git tags.
  if latest_tag="$(python3 - "${REPO_URL}" <<'PY_RELEASE'
import json, re, sys, urllib.request
repo = sys.argv[1].rstrip('/')
m = re.fullmatch(r'(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?', repo)
if not m:
    sys.exit(3)
url = 'https://api.github.com/repos/' + m.group(1) + '/' + m.group(2) + '/releases/latest'
try:
    req = urllib.request.Request(url, headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'agy-telegram-bot-installer'})
    with urllib.request.urlopen(req, timeout=10) as resp:
        release = json.load(resp)
    tag = release.get('tag_name')
    if release.get('draft') or release.get('prerelease') or not isinstance(tag, str) or not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', tag):
        raise ValueError('latest release is not a stable vMAJOR.MINOR.PATCH tag')
    print(tag, end='')
except Exception as exc:
    print(f'无法获取最新稳定 Release: {exc}；请设置 AGY_TG_REF 指定版本。', file=sys.stderr)
    sys.exit(1)
PY_RELEASE
  )"; then
    printf '%s' "${latest_tag}"
    return 0
  else
    rc=$?
  fi
  if [[ "$rc" -ne 3 ]]; then
    return "$rc"
  fi
  # Non-GitHub repositories have no universal Releases API. Use a stable
  # semantic-version tag, explicitly distinguishing this from a Release.
  latest_tag="$(git ls-remote --tags --refs --sort=-v:refname "${REPO_URL}" 'v*' 2>/dev/null \
    | sed 's|.*refs/tags/||' | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1 || true)"
  if [[ -z "${latest_tag}" ]]; then
    printf '%s\n' '无法确定稳定版本；请设置 AGY_TG_REF 指定版本。' >&2
    return 1
  fi
  printf '%s\n' '[WARN] 非 GitHub 仓库：使用最高稳定版本标签，无法验证是否为 Release。' >&2
  printf '%s' "${latest_tag}"
}

info()  { printf '\033[1;34m[INFO]\033[0m %s\n' "$*"; }
ok()    { printf '\033[1;32m[ OK ]\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33m[WARN]\033[0m %s\n' "$*"; }
err()   { printf '\033[1;31m[ERR ]\033[0m %s\n' "$*" >&2; }

# ---------------- 1. Resolve Target Directory ----------------
SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if [[ -n "${INSTALL_DIR:-}" ]]; then
  TARGET_DIR="${INSTALL_DIR}"
elif [[ -n "${SCRIPT_DIR}" && -f "${SCRIPT_DIR}/bot.py" && -f "${SCRIPT_DIR}/install-service.sh" ]]; then
  TARGET_DIR="${SCRIPT_DIR}"
else
  TARGET_DIR="${HOME}/agy-telegram-bot"
fi

# ---------------- 2. Preflight Dependency Checks ----------------
info "检查基础运行环境..."

if ! command -v git >/dev/null 2>&1; then
  err "未找到 git，请先安装 git（例如: apt-get update && apt-get install -y git）"
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  err "未找到 python3，请先安装 Python 3.10+"
  exit 1
fi

if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  PY_VER="$(python3 --version 2>&1 || true)"
  err "需要 Python 3.10+，当前版本: ${PY_VER}"
  exit 1
fi

if ! python3 -m venv --help >/dev/null 2>&1; then
  err "缺少 python3-venv 模块，请先安装（Debian/Ubuntu: apt-get install -y python3-venv）"
  exit 1
fi

AGY_FOUND=""
if [[ -x "${HOME}/.local/agy-ipv4-bin/agy" ]]; then
  AGY_FOUND="${HOME}/.local/agy-ipv4-bin/agy"
elif [[ -x "${HOME}/.local/bin/agy" ]]; then
  AGY_FOUND="${HOME}/.local/bin/agy"
elif command -v agy >/dev/null 2>&1; then
  AGY_FOUND="$(command -v agy)"
fi

if [[ -n "${AGY_FOUND}" ]]; then
  AGY_VER="$("${AGY_FOUND}" --version 2>/dev/null | head -n 1 || true)"
  ok "检测到官方 agy CLI: ${AGY_VER:-可用} (${AGY_FOUND})"
else
  warn "暂未检测到官方 agy CLI。"
  warn "请确保已安装并登录官方 agy CLI："
  warn "  curl -fsSL https://antigravity.google/cli/install.sh | bash"
  warn "  agy login"
fi

# ---------------- 3. Clone or Update Repository ----------------
TARGET_REF="$(resolve_install_ref)"
if [[ -d "${TARGET_DIR}/.git" ]]; then
  info "检测到已有仓库: ${TARGET_DIR}"
  if [[ -z "$(git -C "${TARGET_DIR}" status --porcelain 2>/dev/null || true)" ]]; then
    info "同步稳定版本 (${TARGET_REF})..."
    if [[ "${TARGET_REF}" == v* ]]; then
      if git -C "${TARGET_DIR}" fetch --no-tags --depth=1 origin "+refs/tags/${TARGET_REF}:refs/tags/${TARGET_REF}" \
        && git -C "${TARGET_DIR}" checkout -q "tags/${TARGET_REF}"; then
        ok "代码已切换至发布版本 ${TARGET_REF}"
      else
        warn "拉取标签 ${TARGET_REF} 失败，继续使用当前本地代码"
      fi
    elif git -C "${TARGET_DIR}" pull --ff-only origin "${TARGET_REF}"; then
      ok "代码已更新至 ${TARGET_REF}"
    else
      warn "git pull 失败，继续使用当前本地代码"
    fi
  else
    warn "检测到本地未提交改动，跳过自动更新以保护本地修改"
  fi
elif [[ -d "${TARGET_DIR}" && -f "${TARGET_DIR}/bot.py" ]]; then
  info "使用已有项目目录: ${TARGET_DIR}"
else
  info "克隆仓库 (${TARGET_REF}) 到 ${TARGET_DIR}..."
  git clone --depth=1 --branch "${TARGET_REF}" "${REPO_URL}" "${TARGET_DIR}"
  ok "代码拉取完成 (${TARGET_REF})"
fi

# ---------------- 4. Setup Python Virtual Environment ----------------
VENV_DIR="${TARGET_DIR}/.venv"
PYTHON_BIN="${VENV_DIR}/bin/python"
PIP_BIN="${VENV_DIR}/bin/pip"

if [[ ! -x "${PYTHON_BIN}" ]]; then
  info "创建 Python 虚拟环境: ${VENV_DIR}"
  python3 -m venv "${VENV_DIR}"
fi

info "安装/同步 Python 运行依赖..."
"${PIP_BIN}" install -q --upgrade pip
"${PIP_BIN}" install -q -r "${TARGET_DIR}/requirements.txt"
ok "Python 依赖已就绪"

# ---------------- 5. Configure .env (Non-Destructive) ----------------
ENV_FILE="${TARGET_DIR}/.env"
ENV_EXAMPLE="${TARGET_DIR}/.env.example"

read_tty() {
  local prompt="$1"
  local var_name="$2"
  local secret="${3:-0}"
  local val=""
  if [[ ! -r /dev/tty ]]; then
    return 1
  fi
  if [[ "${secret}" = "1" ]]; then
    printf '%s' "${prompt}" >/dev/tty
    IFS= read -r -s val </dev/tty
    printf '\n' >/dev/tty
  else
    printf '%s' "${prompt}" >/dev/tty
    IFS= read -r val </dev/tty
  fi
  printf -v "${var_name}" '%s' "${val}"
  return 0
}

set_env_kv() {
  local file="$1"
  local key="$2"
  local value="$3"
  printf '%s' "$value" | "${PYTHON_BIN}" -c '
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
key = sys.argv[2]
val = sys.stdin.read().replace("\r", "").replace("\n", "")
lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
out = []
replaced = False
for line in lines:
    stripped = line.strip()
    if stripped and not stripped.startswith("#") and "=" in stripped:
        k = stripped.split("=", 1)[0].strip()
        if k == key:
            out.append(f"{key}={val}")
            replaced = True
            continue
    out.append(line)
if not replaced:
    out.append(f"{key}={val}")
env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
' "$file" "$key"
}

has_required_env() {
  [[ -f "${ENV_FILE}" ]] \
    && grep -qE "^[[:space:]]*(export[[:space:]]+)?TELEGRAM_BOT_TOKEN=[[:space:]]*[\"']?[^[:space:]#]+" "${ENV_FILE}" \
    && grep -qE "^[[:space:]]*(export[[:space:]]+)?ALLOWED_USER_IDS=[[:space:]]*[\"']?[0-9]+" "${ENV_FILE}"
}

if has_required_env; then
  ok "检测到已有有效配置文件: ${ENV_FILE}（保留原配置不覆盖）"
  chmod 600 "${ENV_FILE}"
else
  if [[ ! -f "${ENV_FILE}" ]]; then
    cp "${ENV_EXAMPLE}" "${ENV_FILE}"
    chmod 600 "${ENV_FILE}"
  fi

  BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
  OWNER_IDS="${ALLOWED_USER_IDS:-}"
  WORKDIR_VAL="${AGY_WORKDIR:-}"
  MODE_VAL="${AGY_MODE:-}"
  PROXY_VAL="${TELEGRAM_PROXY:-}"

  if [[ -z "${BOT_TOKEN}" || -z "${OWNER_IDS}" ]]; then
    if [[ -r /dev/tty ]]; then
      printf '\n' >/dev/tty
      info "开始初始化 ${ENV_FILE}（按回车可使用括号内默认值）"
      while [[ -z "${BOT_TOKEN}" ]]; do
        read_tty "1) Telegram Bot Token（从 @BotFather 获取，输入不回显）: " BOT_TOKEN 1 || break
        if [[ -n "${BOT_TOKEN}" && "${BOT_TOKEN}" != *:* ]]; then
          warn "Token 格式看起来无效（通常包含冒号 ':'），请重新输入"
          BOT_TOKEN=""
        fi
      done
      while [[ -z "${OWNER_IDS}" ]]; do
        read_tty "2) 你的 Telegram 数字 User ID（从 @userinfobot 获取）: " OWNER_IDS 0 || break
        OWNER_IDS="${OWNER_IDS// /}"
        if [[ -n "${OWNER_IDS}" && ! "${OWNER_IDS}" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
          warn "User ID 须为纯数字（多个用英文逗号分隔），请重新输入"
          OWNER_IDS=""
        fi
      done
      if [[ -z "${WORKDIR_VAL}" ]]; then
        read_tty "3) 默认工作目录 [回车默认 ${HOME}]: " WORKDIR_VAL 0 || true
      fi
      if [[ -z "${MODE_VAL}" ]]; then
        read_tty "4) 默认权限模式 [1=accept-edits(推荐，每条命令审批) / 2=auto(沙箱内自动放行)，默认 1]: " MODE_CHOICE 0 || true
        case "${MODE_CHOICE:-1}" in
          2|auto)         MODE_VAL="auto" ;;
          plan)           MODE_VAL="plan" ;;
          *)              MODE_VAL="accept-edits" ;;
        esac
      fi
      if [[ -z "${PROXY_VAL}" ]]; then
        read_tty "5) Telegram 代理地址（如 http://127.0.0.1:7890，直连直接回车留空）: " PROXY_VAL 0 || true
      fi
    fi
  fi

  if [[ -z "${BOT_TOKEN}" || -z "${OWNER_IDS}" ]]; then
    err "缺少必填项 TELEGRAM_BOT_TOKEN 或 ALLOWED_USER_IDS。"
    err "请编辑 ${ENV_FILE} 填好后重新运行: sudo bash ${TARGET_DIR}/install-service.sh"
    exit 1
  fi

  if [[ "${MODE_VAL,,}" == "auto" ]]; then
    # The auto shell guard is lexical, not a security boundary. Never start it
    # with a workdir that includes the bot installation by default.
    if ! python3 -c '
import sys
from pathlib import Path
workdir = Path(sys.argv[1]).expanduser().resolve()
app = Path(sys.argv[2]).expanduser().resolve()
if not workdir.is_dir() or workdir == app or workdir in app.parents:
    sys.exit(1)
' "${WORKDIR_VAL:-${HOME}}" "${TARGET_DIR}"; then
      err "auto 模式需要一个已存在、且不包含 Bot 安装目录的 AGY_WORKDIR。"
      err "请选择独立工作目录，或使用 AGY_MODE=accept-edits。"
      exit 1
    fi
  fi

  set_env_kv "${ENV_FILE}" "TELEGRAM_BOT_TOKEN" "${BOT_TOKEN}"
  set_env_kv "${ENV_FILE}" "ALLOWED_USER_IDS" "${OWNER_IDS}"
  [[ -n "${WORKDIR_VAL}" ]] && set_env_kv "${ENV_FILE}" "AGY_WORKDIR" "${WORKDIR_VAL}"
  [[ -n "${MODE_VAL}" ]] && set_env_kv "${ENV_FILE}" "AGY_MODE" "${MODE_VAL}"
  [[ -n "${PROXY_VAL}" ]] && set_env_kv "${ENV_FILE}" "TELEGRAM_PROXY" "${PROXY_VAL}"
  chmod 600 "${ENV_FILE}"
  ok "已生成并限制配置文件权限: ${ENV_FILE} (0600；未加密)"
fi

# ---------------- 6. Register systemd Service, Hooks & CLI ----------------
if [[ "${AGY_TG_SKIP_SERVICE:-0}" = "1" ]]; then
  ok "AGY_TG_SKIP_SERVICE=1：跳过 systemd 服务注册。"
  exit 0
fi

if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
  info "配置钩子、记忆模板、agy-tg 命令并启动 systemd 服务..."
  if [[ "${EUID}" -eq 0 ]]; then
    bash "${TARGET_DIR}/install-service.sh"
  elif command -v sudo >/dev/null 2>&1; then
    sudo bash "${TARGET_DIR}/install-service.sh"
  else
    err "需要 root 或 sudo 权限来注册 systemd 服务，请以 root 运行: bash ${TARGET_DIR}/install-service.sh"
    exit 1
  fi
  printf '\n'
  ok "安装完成！打开你的 Telegram 机器人发送 /status 开始使用。"
else
  warn "当前环境未运行 systemd（如 Docker 容器），改为初始化钩子与运维命令..."
  chmod 750 "${TARGET_DIR}"
  mkdir -p "${TARGET_DIR}/uploads"
  chmod 700 "${TARGET_DIR}/uploads"
  "${PYTHON_BIN}" "${TARGET_DIR}/approval_hook.py" --install "${HOME}/.gemini/config/hooks.json"
  mkdir -p "${HOME}/.local/bin"
  cat > "${HOME}/.local/bin/agy-tg" <<CLI_EOF
#!/usr/bin/env bash
exec "${PYTHON_BIN}" "${TARGET_DIR}/agy_tg.py" "\$@"
CLI_EOF
  chmod 755 "${HOME}/.local/bin/agy-tg"
  ok "初始化完成！前台启动命令: ${PYTHON_BIN} ${TARGET_DIR}/bot.py"
fi
