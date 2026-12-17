#!/usr/bin/env bash
set -euo pipefail

# Tier 1: NUC 本地 4TB 存储每日备份脚本（PostgreSQL 全库 + Gitea + audit_log CSV）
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
: "${PG_CONTAINER:=n8n_postgres}"
: "${GITEA_DATA_DIR:=/home/spooner/docker/n8n/gitea_data}"
: "${RETENTION_DAYS:=14}"
: "${LOG_DIR:=/var/log/quant-backup}"

mkdir -p "$LOG_DIR"
LOG_FILE="${LOG_DIR}/daily_backup.log"
log() {
  printf '%s [DAILY] %s\n' "$(date '+%Y-%m-%d %H:%M:%S%z')" "$*" | tee -a "$LOG_FILE"
}

# CISA 防写爆系统盘铁律：强制校验 4TB 独立盘已真实挂载
if ! mountpoint -q "$ARCHIVE_4TB_MOUNT"; then
  log "FATAL: ${ARCHIVE_4TB_MOUNT} 未挂载！中止备份以防止写满系统盘。"
  exit 1
fi

DATE_TAG="$(date '+%Y%m%d')"
PG_DIR="${ARCHIVE_4TB_DIR}/daily/postgres"
GITEA_DIR="${ARCHIVE_4TB_DIR}/daily/gitea"
AUDIT_DIR="${ARCHIVE_4TB_DIR}/daily/audit"

install -d -m 700 "$ARCHIVE_4TB_DIR" "$PG_DIR" "$GITEA_DIR" "$AUDIT_DIR"

PG_USER="$(docker exec "$PG_CONTAINER" printenv POSTGRES_USER | tr -d '\r\n')"
PG_DEFAULT_DB="$(docker exec "$PG_CONTAINER" printenv POSTGRES_DB | tr -d '\r\n')"

# 1. 备份 quant_ops 与 n8n 数据库 (custom 压缩格式，支持单表/全库精准恢复)
for db in quant_ops "$PG_DEFAULT_DB"; do
  out_file="${PG_DIR}/${db}_${DATE_TAG}.dump"
  tmp_file="${out_file}.tmp"
  log "正在 pg_dump 数据库: ${db} -> ${out_file}"
  docker exec "$PG_CONTAINER" pg_dump -U "$PG_USER" -Fc "$db" > "$tmp_file"
  chmod 600 "$tmp_file"
  mv -f "$tmp_file" "$out_file"
done

# 2. 备份 Gitea 策略代码仓库
if [[ -d "$GITEA_DATA_DIR" ]]; then
  gitea_out="${GITEA_DIR}/gitea_${DATE_TAG}.tar.gz"
  gitea_tmp="${gitea_out}.tmp"
  log "正在打包 Gitea 数据目录 -> ${gitea_out}"
  tar -czf "$gitea_tmp" -C "$(dirname "$GITEA_DATA_DIR")" "$(basename "$GITEA_DATA_DIR")"
  chmod 600 "$gitea_tmp"
  mv -f "$gitea_tmp" "$gitea_out"
else
  log "WARN: 未找到 Gitea 目录 ${GITEA_DATA_DIR}，跳过打包。"
fi

# 3. 导出不可篡改 audit_log 存证 CSV
audit_out="${AUDIT_DIR}/audit_log_${DATE_TAG}.csv.gz"
audit_tmp="${audit_out}.tmp"
log "正在导出 audit_log 存证 -> ${audit_out}"
docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d quant_ops -c "\COPY (SELECT * FROM audit_log ORDER BY id ASC) TO STDOUT WITH CSV HEADER" | gzip -c > "$audit_tmp"
chmod 600 "$audit_tmp"
mv -f "$audit_tmp" "$audit_out"

# 4. 清理超过 RETENTION_DAYS 的本地日备
log "清理 ${RETENTION_DAYS} 天前的旧日备..."
find "$PG_DIR" -type f -name "*.dump" -mtime "+${RETENTION_DAYS}" -delete
find "$GITEA_DIR" -type f -name "*.tar.gz" -mtime "+${RETENTION_DAYS}" -delete
find "$AUDIT_DIR" -type f -name "*.csv.gz" -mtime "+${RETENTION_DAYS}" -delete

log "✅ Tier 1 每日备份完成。"
