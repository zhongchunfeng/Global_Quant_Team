#!/usr/bin/env bash
set -euo pipefail

# P3 Task 2: 安装 NUC 确定性回测 & OOS 隔离服务 (quant-backtest.service)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="/opt/quant-backtest"
ENV_DIR="/etc/quant-bridge"
ENV_FILE="${ENV_DIR}/backtest.env"
LOG_DIR="/var/log/quant-backtest"
SERVICE_FILE="/etc/systemd/system/quant-backtest.service"

if [[ $EUID -ne 0 ]]; then
  echo "请使用 sudo 运行: sudo bash $0" >&2
  exit 1
fi

echo "[1/4] 预拉取断网沙箱基础镜像 python:3.12-alpine..."
docker pull python:3.12-alpine

echo "[2/4] 安装回测引擎与沙箱执行器至 ${APP_DIR}..."
install -d -m 755 "$APP_DIR" "$LOG_DIR"
install -d -m 700 "$ENV_DIR"
for f in strategy_sdk.py ast_auditor.py engine_core.py sandbox_runner.py oos_backtest_service.py; do
  install -m 755 "${SCRIPT_DIR}/${f}" "${APP_DIR}/${f}"
done

if [[ ! -f "$ENV_FILE" ]]; then
  echo "[3/4] 生成受控环境配置 ${ENV_FILE}..."
  TOKEN="$(openssl rand -hex 24)"
  cat > "$ENV_FILE" <<EOF
BACKTEST_BIND_HOST=172.17.0.1
BACKTEST_PORT=8702
BACKTEST_AUTH_TOKEN=${TOKEN}
PG_CONTAINER=n8n_postgres
IS_SPLIT_RATIO=0.70
MAX_OOS_EVALS_PER_STRATEGY=3
SANDBOX_IMAGE=python:3.12-alpine
GITEA_URL=http://127.0.0.1:3001
GITEA_REPO=quant_cio/quant-strategies
GITEA_TOKEN=
BACKTEST_LOG_DIR=${LOG_DIR}
EOF
  chmod 600 "$ENV_FILE"
  echo "⚠️  已生成 ${ENV_FILE}（如使用 Gitea 自动拉取代码，请填入 GITEA_TOKEN）。"
else
  echo "[3/4] 保留现有 ${ENV_FILE}（幂等跳过）。"
fi

echo "[4/4] 配置并启动 systemd 服务 quant-backtest..."
cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Quant Deterministic Backtest & OOS Isolation Service
After=docker.service
Requires=docker.service

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=/usr/bin/python3 ${APP_DIR}/oos_backtest_service.py
Restart=always
RestartSec=3
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now quant-backtest
sleep 2
curl -sf http://172.17.0.1:8702/health && echo ""
echo "✅ P3 Task 2 回测与 OOS 隔离服务已在 172.17.0.1:8702 就绪。"
