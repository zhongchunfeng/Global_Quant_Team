#!/usr/bin/env bash
set -euo pipefail

# 幂等初始化动态标的物选择模块数据库表与扩展列（NUC 执行）

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SQL_FILE="${SCRIPT_DIR}/06_init_universe_selection.sql"
PG_CONTAINER="${PG_CONTAINER:-n8n_postgres}"

if [[ ! -f "${SQL_FILE}" ]]; then
  echo "[ERROR] 未找到 SQL 文件: ${SQL_FILE}" >&2
  exit 1
fi

PG_SUPERUSER="$(docker exec "${PG_CONTAINER}" printenv POSTGRES_USER | tr -d '\r\n')"
if [[ -z "${PG_SUPERUSER}" ]]; then
  echo "[ERROR] 无法从容器 ${PG_CONTAINER} 读取 POSTGRES_USER" >&2
  exit 1
fi

echo "[1/2] 执行幂等 DDL: ${SQL_FILE}"
docker exec -i "${PG_CONTAINER}" psql -v ON_ERROR_STOP=1 -U "${PG_SUPERUSER}" -d quant_ops < "${SQL_FILE}"

echo "[2/2] 核验 symbol_registry 扩展列与 universe_proposals 权限"
docker exec -i "${PG_CONTAINER}" psql -v ON_ERROR_STOP=1 -U "${PG_SUPERUSER}" -d quant_ops -c "
SELECT column_name, data_type
FROM information_schema.columns
WHERE table_name = 'symbol_registry'
  AND column_name IN ('swap_long','swap_short','swap_mode','universe_tier','approved_proposal_id')
ORDER BY column_name;

SELECT table_name,
       has_table_privilege('quant_app', table_name, 'SELECT') AS can_select,
       has_table_privilege('quant_app', table_name, 'INSERT') AS can_insert,
       has_table_privilege('quant_app', table_name, 'UPDATE') AS can_update,
       has_table_privilege('quant_app', table_name, 'DELETE') AS can_delete,
       has_table_privilege('quant_app', table_name, 'TRUNCATE') AS can_truncate
FROM information_schema.tables
WHERE table_schema = 'public' AND table_name IN ('symbol_registry', 'universe_proposals')
ORDER BY table_name;
"

echo "[OK] 动态标的物选择模块数据库初始化完成。"
