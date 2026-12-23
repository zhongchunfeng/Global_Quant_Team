#!/usr/bin/env bash
set -euo pipefail

# P4 Task 4: 部署 NUC :8704 同源信号执行引擎 (quant-exec.service)
# 安全约束：
# 1. 严禁直接以 root shell 执行本脚本，且 systemd 服务本体强制非 root 专用账号运行。
# 2. 强制校验监听端口绝不与 FRM :8703 冲突。
# 3. 环境文件 /etc/quant-bridge/execution.env 权限严格锁定 600，绝不硬编码密钥。

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
APP_DIR="/opt/quant-exec"
BT_APP_DIR="${APP_DIR}/p3_research_pipeline/backtest_engine"
EXEC_APP_DIR="${APP_DIR}/p4_execution_engine"
ENV_DIR="/etc/quant-bridge"
ENV_FILE="${ENV_DIR}/execution.env"
LOG_DIR="/var/log/quant-exec"
SANDBOX_TMP_DIR="/var/lib/quant-exec/tmp"
SERVICE_FILE="/etc/systemd/system/quant-exec.service"

BIND_HOST="${EXEC_BIND_HOST:-172.17.0.1}"
BIND_PORT="${EXEC_PORT:-8704}"
SERVICE_USER="${EXEC_SERVICE_USER:-quant_exec}"

if [[ "${EUID}" -eq 0 ]]; then
  echo "ERROR: 严禁直接以 root 身份运行此安装脚本，请使用普通运维账号执行（脚本内按需调用 sudo）。" >&2
  exit 1
fi

if [[ "${SERVICE_USER}" == "root" ]]; then
  echo "ERROR: EXEC_SERVICE_USER 严禁设为 root，必须使用最小特权专用账号。" >&2
  exit 1
fi

if [[ ! "${BIND_PORT}" =~ ^[0-9]+$ ]] || [[ "${BIND_PORT}" -lt 1 ]] || [[ "${BIND_PORT}" -gt 65535 ]]; then
  echo "ERROR: 非法 EXEC_PORT=${BIND_PORT}" >&2
  exit 1
fi

if [[ "${BIND_PORT}" -eq 8703 ]]; then
  echo "ERROR: 端口 ${BIND_PORT} 与 P3.6 Global FRM (:8703) 冲突，拒绝安装。" >&2
  exit 1
fi

if command -v ss >/dev/null 2>&1; then
  if ss -tlnH | awk '{print $4}' | grep -Eq "(:|\])${BIND_PORT}$"; then
    echo "WARN: 端口 ${BIND_PORT} 当前已被监听，请确认是否为既有的 quant-exec 实例。" >&2
  fi
fi

echo "[1/5] 校验非 root 专用服务账号 ${SERVICE_USER}..."
if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
  sudo useradd --system --no-create-home --shell /usr/sbin/nologin "${SERVICE_USER}"
fi
# 安全说明：将 quant_exec 加入 docker 组具等效宿主机 root 权限风险（供调用 --network=none 沙箱）。
# 后续环境允许时建议迁移至 rootless Docker 或独立受控沙箱代理，收敛宿主机暴露面。
if getent group docker >/dev/null 2>&1; then
  sudo usermod -aG docker "${SERVICE_USER}"
fi

echo "[2/5] 同步执行引擎与同源回测核心模块至 ${APP_DIR}..."
sudo install -d -m 755 -o root -g root "${APP_DIR}" "${EXEC_APP_DIR}" "${BT_APP_DIR}"
sudo install -d -m 750 -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${LOG_DIR}" "${SANDBOX_TMP_DIR}"
sudo install -d -m 700 -o root -g root "${ENV_DIR}"

for f in eval_latest_signal.py nuc_execution_engine.py; do
  sudo install -m 644 -o root -g root "${SCRIPT_DIR}/${f}" "${EXEC_APP_DIR}/${f}"
done
for f in strategy_sdk.py ast_auditor.py engine_core.py; do
  sudo install -m 644 -o root -g root "${REPO_ROOT}/p3_research_pipeline/backtest_engine/${f}" "${BT_APP_DIR}/${f}"
done

echo "[3/5] 初始化受控环境变量文件 ${ENV_FILE}（权限 600）..."
if ! sudo test -f "${ENV_FILE}"; then
  EXEC_TOKEN="$(openssl rand -hex 24)"
  TMP_ENV="$(mktemp)"
  trap 'rm -f "${TMP_ENV}"' EXIT
  cat > "${TMP_ENV}" <<EOF
EXEC_BIND_HOST=${BIND_HOST}
EXEC_PORT=${BIND_PORT}
EXEC_AUTH_TOKEN=${EXEC_TOKEN}
# 请在安全介质/Vault 中注入以下独立凭证，严禁复用只读 BRIDGE_HMAC_SECRET
BRIDGE_EXEC_HMAC_SECRET=
HK_BRIDGE_URL=http://100.84.210.46:8700
NUC_RELAY_URL=http://172.17.0.1:8701
RELAY_AUTH_TOKEN=
FRM_RISK_GATE_URL=http://172.17.0.1:8703/api/v1/quant-team/risk-gate
FRM_QUANT_SERVICE_TOKEN=
GITEA_URL=http://127.0.0.1:3001
GITEA_REPO=quant_cio/quant-strategies
GITEA_TOKEN=
PG_CONTAINER=n8n_postgres
PG_USER=quant_app
SANDBOX_IMAGE=python:3.12-alpine
SANDBOX_TMP_BASE=${SANDBOX_TMP_DIR}
FEISHU_WEBHOOK_URL=
LOG_LEVEL=INFO
EOF
  # 归属 root:root 且 600：由 systemd PID 1 加载 EnvironmentFile 后再降权到非 root 服务用户，防止进程被控直读磁盘密钥
  sudo install -m 600 -o root -g root "${TMP_ENV}" "${ENV_FILE}"
  rm -f "${TMP_ENV}"
  trap - EXIT
  echo "WARN: 已生成 ${ENV_FILE}，请手动填入 BRIDGE_EXEC_HMAC_SECRET 等独立密钥后重启服务。"
else
  sudo chown root:root "${ENV_FILE}"
  sudo chmod 600 "${ENV_FILE}"
  echo "INFO: 保留既有 ${ENV_FILE} 并收紧属主 root:root 与权限 600。"
fi

echo "[4/5] 写入非 root systemd 服务单元 ${SERVICE_FILE}..."
TMP_UNIT="$(mktemp)"
trap 'rm -f "${TMP_UNIT}"' EXIT
cat > "${TMP_UNIT}" <<EOF
[Unit]
Description=Quant P4 NUC Execution Engine (:8704)
After=network-online.target docker.service
Wants=network-online.target
Requires=docker.service

[Service]
Type=simple
User=${SERVICE_USER}
Group=${SERVICE_USER}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=/usr/bin/python3 ${EXEC_APP_DIR}/nuc_execution_engine.py
Restart=always
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
# 严禁开启 PrivateTmp=true，否则宿主机 dockerd 无法绑定挂载沙箱临时目录 ${SANDBOX_TMP_DIR}
ReadWritePaths=${LOG_DIR} ${SANDBOX_TMP_DIR}
StandardOutput=append:${LOG_DIR}/engine.log
StandardError=append:${LOG_DIR}/engine.err.log

[Install]
WantedBy=multi-user.target
EOF
sudo install -m 644 -o root -g root "${TMP_UNIT}" "${SERVICE_FILE}"
rm -f "${TMP_UNIT}"
trap - EXIT

echo "[5/5] 重载 systemd 并校验服务配置..."
sudo systemctl daemon-reload
sudo systemctl enable quant-exec
echo "INFO: 如已完成 ${ENV_FILE} 密钥注入，请执行: sudo systemctl restart quant-exec && curl -sf http://${BIND_HOST}:${BIND_PORT}/health"
