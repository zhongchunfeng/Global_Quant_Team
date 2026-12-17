#!/usr/bin/env bash
set -euo pipefail

# Tier 2: 每周归档至 4TB weekly/ 并通过 SSH/rsync 单向推送至群晖 NAS（不删除历史）
# 依赖受控配置文件: /etc/quant-bridge/backup.env

ENV_FILE="${BACKUP_ENV_FILE:-/etc/quant-bridge/backup.env}"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "错误: 缺少配置文件 ${ENV_FILE}" >&2
  exit 1
fi
# shellcheck source=/dev/null
source "$ENV_FILE"

: "${ARCHIVE_4TB_MOUNT:?请在 backup.env 中配置 ARCHIVE_4TB_MOUNT}"
: "${ARCHIVE_4TB_DIR:?请在 backup.env 中配置 ARCHIVE_4TB_DIR}"
: "${NAS_SSH_TARGET:=}"
: "${NAS_SSH_PORT:=22}"
: "${NAS_SSH_KEY:=}"
: "${NAS_DEST_DIR:=}"
: "${NAS_RSYNC_URL:=}"
: "${NAS_RSYNC_PASS_FILE:=}"
: "${LOG_DIR:=/var/log/quant-backup}"

mkdir -p "$LOG_DIR"
LOG_FILE="${LOG_DIR}/weekly_nas.log"
log() {
  printf '%s [WEEKLY] %s\n' "$(date '+%Y-%m-%d %H:%M:%S%z')" "$*" | tee -a "$LOG_FILE"
}

if ! mountpoint -q "$ARCHIVE_4TB_MOUNT"; then
  log "FATAL: ${ARCHIVE_4TB_MOUNT} 未挂载！中止周归档。"
  exit 1
fi

WEEK_TAG="$(date '+%G-W%V')"
WEEK_DIR="${ARCHIVE_4TB_DIR}/weekly/${WEEK_TAG}"
install -d -m 700 "$WEEK_DIR"

# 1. 将最新日备归档固化到 4TB weekly 目录（每周留存，不随日备清理）
latest_quant="$(ls -1t "${ARCHIVE_4TB_DIR}/daily/postgres"/quant_ops_*.dump 2>/dev/null | head -n1 || true)"
latest_n8n="$(ls -1t "${ARCHIVE_4TB_DIR}/daily/postgres"/n8n_*.dump 2>/dev/null | head -n1 || true)"
latest_gitea="$(ls -1t "${ARCHIVE_4TB_DIR}/daily/gitea"/gitea_*.tar.gz 2>/dev/null | head -n1 || true)"
latest_audit="$(ls -1t "${ARCHIVE_4TB_DIR}/daily/audit"/audit_log_*.csv.gz 2>/dev/null | head -n1 || true)"

for f in "$latest_quant" "$latest_n8n" "$latest_gitea" "$latest_audit"; do
  if [[ -n "$f" && -f "$f" ]]; then
    cp -pn "$f" "$WEEK_DIR/"
    chmod 600 "${WEEK_DIR}/$(basename "$f")"
  fi
done
log "已固化周归档至本地 4TB: ${WEEK_DIR}"

# 2. 单向推送至群晖 NAS（严禁使用 --delete，防误删连带销毁 NAS 备份）
if [[ -n "$NAS_RSYNC_URL" ]]; then
  if [[ -z "$NAS_RSYNC_PASS_FILE" || ! -f "$NAS_RSYNC_PASS_FILE" ]]; then
    log "FATAL: 已配置 NAS_RSYNC_URL 但缺少密码文件 NAS_RSYNC_PASS_FILE=${NAS_RSYNC_PASS_FILE}"
    exit 1
  fi
  chmod 600 "$NAS_RSYNC_PASS_FILE"
  log "开始单向推送周归档至群晖 rsync 服务: ${NAS_RSYNC_URL}"
  rsync -rltvz --no-perms --no-owner --no-group --ignore-existing --password-file="$NAS_RSYNC_PASS_FILE" "${ARCHIVE_4TB_DIR}/weekly/" "${NAS_RSYNC_URL}/weekly/"
elif [[ -n "$NAS_SSH_TARGET" && -n "$NAS_DEST_DIR" ]]; then
  SSH_OPTS="-p ${NAS_SSH_PORT} -o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new"
  if [[ -n "$NAS_SSH_KEY" ]]; then
    SSH_OPTS="${SSH_OPTS} -i ${NAS_SSH_KEY}"
  fi
  log "开始单向推送周归档至群晖 NAS (SSH): ${NAS_SSH_TARGET}:${NAS_DEST_DIR}"
  rsync -rltvz --no-perms --no-owner --no-group --ignore-existing -e "ssh ${SSH_OPTS}" "${ARCHIVE_4TB_DIR}/weekly/" "${NAS_SSH_TARGET}:${NAS_DEST_DIR}/weekly/"
else
  log "WARN: 未配置群晖 NAS 推送参数，跳过远程同步。"
  exit 0
fi

log "✅ Tier 2 群晖 NAS 周归档完成。"
