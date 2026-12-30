#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${APP_DIR}/.env"
SERVICE_NAME="agy-telegram-bot.service"
RUN_USER="${SUDO_USER:-$(id -un)}"
RUN_HOME="$(getent passwd "${RUN_USER}" | cut -d: -f6 || true)"
if [[ -z "${RUN_HOME}" ]]; then
  RUN_HOME="${HOME}"
fi
PYTHON_BIN="${APP_DIR}/.venv/bin/python"

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "未找到虚拟环境 Python: ${PYTHON_BIN}"
  echo "请先创建虚拟环境并安装依赖："
  echo "  python3 -m venv ${APP_DIR}/.venv"
  echo "  ${APP_DIR}/.venv/bin/pip install -r ${APP_DIR}/requirements.txt"
  exit 1
fi

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "请先创建并填写 ${ENV_FILE}："
  echo "  cp ${APP_DIR}/.env.example ${ENV_FILE}"
  echo "  vim ${ENV_FILE}"
  exit 1
fi

if ! grep -qE "^[[:space:]]*(export[[:space:]]+)?TELEGRAM_BOT_TOKEN=[[:space:]]*[\"']?[^[:space:]#]+" "${ENV_FILE}" \
  || ! grep -qE "^[[:space:]]*(export[[:space:]]+)?ALLOWED_USER_IDS=[[:space:]]*[\"']?[0-9]+" "${ENV_FILE}"; then
  echo "请确认 ${ENV_FILE} 中已填写 TELEGRAM_BOT_TOKEN 和 ALLOWED_USER_IDS。"
  exit 1
fi

chmod 750 "${APP_DIR}"
chmod 600 "${ENV_FILE}"
mkdir -p "${APP_DIR}/uploads"
chmod 700 "${APP_DIR}/uploads"
chown "${RUN_USER}:${RUN_USER}" "${APP_DIR}" "${ENV_FILE}" "${APP_DIR}/uploads" 2>/dev/null || true
chmod -R go-w "${APP_DIR}/.venv" "${APP_DIR}/.git" "${APP_DIR}/__pycache__" "${APP_DIR}/handlers" "${APP_DIR}/services" "${APP_DIR}/telemetry" "${APP_DIR}/ui" "${APP_DIR}/tests" 2>/dev/null || true
chmod 750 "${APP_DIR}/tests" 2>/dev/null || true

# Install lightweight operations CLI wrapper (`agy-tg`) into ~/.local/bin
LOCAL_BIN_DIR="${RUN_HOME}/.local/bin"
mkdir -p "${LOCAL_BIN_DIR}"
chmod +x "${APP_DIR}/agy_tg.py"
cat > "${LOCAL_BIN_DIR}/agy-tg" <<CLI_EOF
#!/usr/bin/env bash
exec "${PYTHON_BIN}" "${APP_DIR}/agy_tg.py" "\$@"
CLI_EOF
chmod 755 "${LOCAL_BIN_DIR}/agy-tg"
chown "${RUN_USER}:${RUN_USER}" "${LOCAL_BIN_DIR}/agy-tg" 2>/dev/null || true

HOOKS_DIR="${RUN_HOME}/.gemini/config"
HOOKS_FILE="${HOOKS_DIR}/hooks.json"
mkdir -p "${HOOKS_DIR}"
"${PYTHON_BIN}" "${APP_DIR}/approval_hook.py" --install "${HOOKS_FILE}"
chown -R "${RUN_USER}:${RUN_USER}" "${RUN_HOME}/.gemini" 2>/dev/null || true

# Non-destructive initialization of self-evolving memory & progressive skills
TEMPLATE_DIR="${APP_DIR}/templates"
if [[ -f "${TEMPLATE_DIR}/rules/memory.md" ]]; then
  RULES_TARGET="${RUN_HOME}/.agents/rules"
  if [[ ! -f "${RULES_TARGET}/memory.md" ]]; then
    mkdir -p "${RULES_TARGET}"
    cp "${TEMPLATE_DIR}/rules/memory.md" "${RULES_TARGET}/memory.md"
    chown -R "${RUN_USER}:${RUN_USER}" "${RUN_HOME}/.agents" 2>/dev/null || true
    echo "已初始化长期记忆模板: ${RULES_TARGET}/memory.md"
  fi
fi

if [[ -d "${TEMPLATE_DIR}/skills" ]]; then
  SKILLS_TARGET="${RUN_HOME}/.agents/skills"
  for skill_src in "${TEMPLATE_DIR}/skills"/*; do
    [[ -d "${skill_src}" && -f "${skill_src}/SKILL.md" ]] || continue
    skill_name="$(basename "${skill_src}")"
    skill_dst="${SKILLS_TARGET}/${skill_name}"
    if [[ ! -f "${skill_dst}/SKILL.md" ]]; then
      mkdir -p "${skill_dst}"
      cp -r "${skill_src}/." "${skill_dst}/"
      chown -R "${RUN_USER}:${RUN_USER}" "${RUN_HOME}/.agents" 2>/dev/null || true
      echo "已初始化按需技能模板: ${skill_dst}/SKILL.md"
    fi
  done
fi

cat > "/etc/systemd/system/${SERVICE_NAME}" <<EOF
[Unit]
Description=Antigravity (agy) Telegram Two-Way Control Bot
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
Environment=HOME=${RUN_HOME}
Environment=PATH=${RUN_HOME}/.local/agy-ipv4-bin:${RUN_HOME}/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
EnvironmentFile=${ENV_FILE}
ExecStart=${PYTHON_BIN} ${APP_DIR}/bot.py

# Lifecycle & crash-loop protection
Restart=on-failure
RestartSec=5
KillMode=control-group
TimeoutStopSec=15

# Resource guardrails (tuned for 2GB VPS: protect host SSH/proxy from runaway child processes)
MemoryHigh=1024M
MemoryMax=1400M
TasksMax=256
LimitNOFILE=65536

# Filesystem hardening (Note: avoid NoNewPrivileges-implying directives so 'agy --sandbox' works)
UMask=0077
PrivateTmp=true
ProtectSystem=full

StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "${SERVICE_NAME}"
systemctl restart "${SERVICE_NAME}"
systemctl status "${SERVICE_NAME}" --no-pager
"${PYTHON_BIN}" "${APP_DIR}/agy_tg.py" doctor || true
