#!/usr/bin/env bash
set -euo pipefail

# P3.6 Task 2: 在 NUC 上以 PostgreSQL 超级用户幂等初始化 L0 全球宏观风险历史表与只追加快照留档表
# 运行用户：spooner（非 root，依赖 n8n_postgres 容器已运行）

if [[ "${EUID}" -eq 0 ]]; then
  echo "[ERROR] 禁止以 root 运行，请使用普通用户 spooner 执行。" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SQL_FILE="${SCRIPT_DIR}/01_init_p3_6_global_risk_tables.sql"

if [[ ! -f "${SQL_FILE}" ]]; then
  echo "[ERROR] 找不到 SQL 文件: ${SQL_FILE}" >&2
  exit 1
fi

PG_USER="$(docker exec n8n_postgres printenv POSTGRES_USER | tr -d '\r\n')"
if [[ -z "${PG_USER}" ]]; then
  echo "[ERROR] 无法从 n8n_postgres 容器读取 POSTGRES_USER" >&2
  exit 1
fi

echo "[1/2] 使用超级用户 ${PG_USER} 执行 P3.6 DDL 初始化与 CISA 防篡改校验..."
docker exec -i n8n_postgres psql -v ON_ERROR_STOP=1 -U "${PG_USER}" -d quant_ops < "${SQL_FILE}"

echo "[2/2] 验证表结构行数状态..."
docker exec -i n8n_postgres psql -v ON_ERROR_STOP=1 -U "${PG_USER}" -d quant_ops -c "
SELECT 'global_risk_regime_history' AS table_name, count(*) AS row_count, min(ref_date)::text AS min_date, max(ref_date)::text AS max_date FROM global_risk_regime_history
UNION ALL
SELECT 'global_risk_snapshot_log', count(*), min(observed_at)::text, max(observed_at)::text FROM global_risk_snapshot_log;
"

echo "✅ P3.6 数据库表初始化与 CISA 权限红线校验完成。"
