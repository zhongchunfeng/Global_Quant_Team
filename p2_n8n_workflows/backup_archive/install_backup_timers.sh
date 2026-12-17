#!/usr/bin/env bash
set -euo pipefail

# 安装 NUC 4TB 每日备份 + 群晖 NAS 每周归档脚本与 systemd 定时器（幂等）
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="/opt/quant-backup"
ENV_DIR="/etc/quant-bridge"
ENV_FILE="${ENV_DIR}/backup.env"
LOG_DIR="/var/log/quant-backup"

if [[ $EUID -ne 0 ]]; then
  echo "请使用 sudo 运行: sudo bash $0" >&2
  exit 1
fi

install -d -m 755 "$APP_DIR" "$LOG_DIR"
install -d -m 700 "$ENV_DIR"
install -m 755 "${SCRIPT_DIR}/daily_backup_4tb.sh" "${APP_DIR}/daily_backup_4tb.sh"
install -m 755 "${SCRIPT_DIR}/weekly_archive_nas.sh" "${APP_DIR}/weekly_archive_nas.sh"

if [[ ! -f "$ENV_FILE" ]]; then
  cat > "$ENV_FILE" <<'EOF'
# NUC 4TB 挂载点与群晖 NAS 实际配置
ARCHIVE_4TB_MOUNT=/mnt/toshiba
ARCHIVE_4TB_DIR=/mnt/toshiba/quant_archive
PG_CONTAINER=n8n_postgres
GITEA_DATA_DIR=/home/spooner/docker/n8n/gitea_data
RETENTION_DAYS=14
LOG_DIR=/var/log/quant-backup

# 群晖 NAS 单向推送配置（配好群晖 SSH 免密登录后取消注释）
# NAS_SSH_TARGET=quant_backup@192.168.124.13
# NAS_SSH_PORT=22
# NAS_SSH_KEY=/root/.ssh/id_ed25519_nas
# NAS_DEST_DIR=/volume1/QuantArchive
EOF
  chmod 600 "$ENV_FILE"
  echo "⚠️  已创建配置文件 ${ENV_FILE}（已预设 /mnt/toshiba 与 192.168.124.13），配好群晖 SSH 后请取消 NAS 行注释！"
fi

# 每日 03:15 备份至本地 4TB
cat > /etc/systemd/system/quant-daily-backup.service <<EOF
[Unit]
Description=Quant Daily Backup to 4TB Drive
After=docker.service

[Service]
Type=oneshot
Environment=BACKUP_ENV_FILE=${ENV_FILE}
ExecStart=${APP_DIR}/daily_backup_4tb.sh
EOF

cat > /etc/systemd/system/quant-daily-backup.timer <<'EOF'
[Unit]
Description=Run Quant Daily Backup at 03:15

[Timer]
OnCalendar=*-*-* 03:15:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

# 每周日 04:00 固化周备并推送群晖 NAS
cat > /etc/systemd/system/quant-weekly-nas.service <<EOF
[Unit]
Description=Quant Weekly Cold Archive to Synology NAS
After=network-online.target

[Service]
Type=oneshot
Environment=BACKUP_ENV_FILE=${ENV_FILE}
ExecStart=${APP_DIR}/weekly_archive_nas.sh
EOF

cat > /etc/systemd/system/quant-weekly-nas.timer <<'EOF'
[Unit]
Description=Run Quant Weekly NAS Archive on Sunday 04:00

[Timer]
OnCalendar=Sun *-*-* 04:00:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now quant-daily-backup.timer quant-weekly-nas.timer
systemctl list-timers 'quant-*' --no-pager

echo "✅ 备份服务与定时器已安装就绪。"
