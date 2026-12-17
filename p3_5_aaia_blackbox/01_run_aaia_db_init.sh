#!/usr/bin/env bash
set -euo pipefail

# P3.5 Task 1: 幂等初始化 AAIA 决策黑匣子表与防篡改哈希链，并执行 CISA 权限红线自检
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SQL_FILE="${SCRIPT_DIR}/01_init_aaia_blackbox.sql"

if [[ ! -f "$SQL_FILE" ]]; then
  echo "错误: 未找到 ${SQL_FILE}" >&2
  exit 1
fi

PG_USER="$(docker exec n8n_postgres printenv POSTGRES_USER | tr -d '\r\n')"
if [[ -z "$PG_USER" ]]; then
  echo "错误: 无法读取 n8n_postgres 的 POSTGRES_USER" >&2
  exit 1
fi

echo "[1/3] 正在初始化 agent_decision_log 与 PG16 哈希链触发器 (超级用户: ${PG_USER})..."
docker exec -i n8n_postgres psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d postgres < "$SQL_FILE"

echo "[2/3] 校验表属主与 quant_app 最小特权矩阵..."
docker exec -i n8n_postgres psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d quant_ops -c "
SELECT tablename, tableowner,
       has_table_privilege('quant_app', quote_ident(tablename), 'SELECT')   AS can_select,
       has_table_privilege('quant_app', quote_ident(tablename), 'INSERT')   AS can_insert,
       has_table_privilege('quant_app', quote_ident(tablename), 'UPDATE')   AS can_update,
       has_table_privilege('quant_app', quote_ident(tablename), 'DELETE')   AS can_delete,
       has_table_privilege('quant_app', quote_ident(tablename), 'TRUNCATE') AS can_truncate
FROM pg_tables
WHERE schemaname = 'public'
  AND tablename IN ('agent_decision_log', 'audit_log', 'oos_eval_log')
ORDER BY tablename;
"

echo "[3/3] 执行 CISA 防篡改红线实弹探针（以 quant_app 身份尝试 UPDATE/DELETE 必须被拒绝）..."
docker exec -i n8n_postgres psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d quant_ops <<'EOF'
DO $$
DECLARE
  v_denied_update BOOLEAN := false;
  v_denied_delete BOOLEAN := false;
BEGIN
  EXECUTE 'SET LOCAL ROLE quant_app';

  BEGIN
    UPDATE agent_decision_log SET output_text = 'tamper_test' WHERE id = -1;
  EXCEPTION WHEN insufficient_privilege THEN
    v_denied_update := true;
  END;

  BEGIN
    DELETE FROM agent_decision_log WHERE id = -1;
  EXCEPTION WHEN insufficient_privilege THEN
    v_denied_delete := true;
  END;

  RESET ROLE;

  IF NOT v_denied_update OR NOT v_denied_delete THEN
    RAISE EXCEPTION 'CISA 红线失败: quant_app 未被阻断 (denied_update=%, denied_delete=%)',
      v_denied_update, v_denied_delete;
  END IF;

  RAISE NOTICE 'CISA 防篡改红线校验通过: quant_app UPDATE/DELETE 均触发 insufficient_privilege。';
END;
$$;
EOF

echo "✅ P3.5 Task 1 数据库初始化与防篡改红线校验完成。"
