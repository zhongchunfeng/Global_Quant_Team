#!/usr/bin/env bash
set -euo pipefail

# P2 Task 2: 在 NUC 宿主机安装并启动 quant-bridge-relay (systemd)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="/opt/quant-bridge"
ENV_DIR="/etc/quant-bridge"
ENV_FILE="${ENV_DIR}/relay.env"
LOG_DIR="/var/log/quant-bridge-relay"
SERVICE_FILE="/etc/systemd/system/quant-bridge-relay.service"

if [[ $EUID -ne 0 ]]; then
  echo "请使用 sudo 运行此脚本: sudo bash $0" >&2
  exit 1
fi

echo "[1/4] 安装只读签名中继脚本至 ${APP_DIR}..."
install -d -m 755 "$APP_DIR" "$LOG_DIR"
install -d -m 700 "$ENV_DIR"
install -m 755 "${SCRIPT_DIR}/nuc_bridge_relay.py" "${APP_DIR}/nuc_bridge_relay.py"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "[2/4] 初始化受控环境变量文件 ${ENV_FILE}..."
  LOCAL_TOKEN="$(openssl rand -hex 24)"
  cat > "$ENV_FILE" <<EOF
RELAY_BIND_HOST=172.17.0.1
RELAY_PORT=8701
HK_BRIDGE_URL=http://100.84.210.46:8700
RELAY_LOG_DIR=${LOG_DIR}
RELAY_AUTH_TOKEN=${LOCAL_TOKEN}
BRIDGE_HMAC_SECRET=REPLACE_WITH_YOUR_64_HEX_SECRET
EOF
  chmod 600 "$ENV_FILE"
  echo "⚠️  已生成随机 RELAY_AUTH_TOKEN 并创建 ${ENV_FILE}。"
  echo "⚠️  请先执行: sudo nano ${ENV_FILE} 填入真实的 BRIDGE_HMAC_SECRET后再启动服务！"
  NEED_EDIT=1
else
  echo "[2/4] 保留现有 ${ENV_FILE}（幂等跳过）。"
  NEED_EDIT=0
fi

echo "[3/4] 写入 systemd 服务单元 ${SERVICE_FILE}..."
cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Quant Bridge HMAC Signing Relay (NUC -> HK Tailscale)
After=network-online.target tailscaled.service docker.service
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=${ENV_FILE}
ExecStart=/usr/bin/python3 ${APP_DIR}/nuc_bridge_relay.py
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable quant-bridge-relay

if [[ "$NEED_EDIT" -eq 0 ]] && ! grep -q "REPLACE_WITH_YOUR_64_HEX_SECRET" "$ENV_FILE"; then
  echo "[4/4] 启动并验证 quant-bridge-relay..."
  systemctl restart quant-bridge-relay
  sleep 2
  systemctl --no-pager --full status quant-bridge-relay | head -n 15
  curl -sf http://172.17.0.1:8701/health && echo ""
  echo "✅ Task 2 完成：quant-bridge-relay 已在 172.17.0.1:8701 运行。"
else
  echo "[4/4] 尚未填入 BRIDGE_HMAC_SECRET，暂未启动。"
  echo "请编辑 ${ENV_FILE} 后执行: sudo systemctl restart quant-bridge-relay"
fi
