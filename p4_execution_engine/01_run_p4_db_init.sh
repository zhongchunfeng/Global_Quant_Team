#!/usr/bin/env bash
set -euo pipefail

# P4 Task 2: 在 NUC 上以 PostgreSQL 超级用户幂等初始化 P4 执行引擎数据库表并执行 CISA 防篡改实测
# 运行用户：spooner（非 root，依赖 n8n_postgres 容器已运行）

if [[ "${EUID}" -eq 0 ]]; then
  echo "[ERROR] 禁止以 root 运行，请使用普通用户 spooner 执行。" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SQL_FILE="${SCRIPT_DIR}/01_init_p4_tables.sql"
PG_CONTAINER="${PG_CONTAINER:-n8n_postgres}"

if [[ ! -f "${SQL_FILE}" ]]; then
  echo "[ERROR] 找不到 SQL 文件: ${SQL_FILE}" >&2
  exit 1
fi

PG_USER="$(docker exec "${PG_CONTAINER}" printenv POSTGRES_USER | tr -d '\r\n')"
if [[ -z "${PG_USER}" ]]; then
  echo "[ERROR] 无法从 ${PG_CONTAINER} 容器读取 POSTGRES_USER" >&2
  exit 1
fi

echo "[1/3] 使用超级用户 ${PG_USER} 执行 P4 幂等 DDL 初始化..."
docker exec -i "${PG_CONTAINER}" psql -v ON_ERROR_STOP=1 -U "${PG_USER}" -d quant_ops < "${SQL_FILE}"

echo "[2/3] 核验 symbol_registry / exec_intent 扩展列及 P4 新表约束..."
docker exec -i "${PG_CONTAINER}" psql -v ON_ERROR_STOP=1 -U "${PG_USER}" -d quant_ops -c "
SELECT column_name, data_type
FROM information_schema.columns
WHERE table_schema = 'public'
  AND (
    (table_name = 'symbol_registry' AND column_name = 'swap_rollover3days')
    OR (table_name = 'exec_intent' AND column_name IN (
      'magic','symbol','timeframe','bar_time','action','target_direction',
      'target_lots','sl_points','tp_points','expected_price','valid_until',
      'trace_id','l2_check','l1_check','reconciled_at','updated_at'
    ))
  )
ORDER BY table_name, column_name;

SELECT conname, pg_get_constraintdef(oid) AS constraint_def
FROM pg_constraint
WHERE conrelid = 'public.exec_intent'::regclass
  AND conname = 'exec_intent_status_check';
"

echo "[3/3] 执行 CISA 防篡改实弹自检（以 quant_app 尝试 UPDATE/DELETE execution_deals 必须触发 insufficient_privilege）..."
docker exec -i "${PG_CONTAINER}" psql -v ON_ERROR_STOP=1 -U "${PG_USER}" -d quant_ops <<'EOSQL'
DO $$
DECLARE
  v_owner TEXT;
  v_tbl TEXT;
  v_blocked_update BOOLEAN;
  v_blocked_delete BOOLEAN;
BEGIN
  -- 1. 校验 execution_deals 为只追加表且 owner 非 quant_app，UPDATE/DELETE 均须被拒绝
  SELECT tableowner INTO v_owner
  FROM pg_tables
  WHERE schemaname = 'public' AND tablename = 'execution_deals';

  IF v_owner = 'quant_app' THEN
    RAISE EXCEPTION 'CISA VIOLATION: execution_deals owner must NOT be quant_app';
  END IF;

  v_blocked_update := false;
  v_blocked_delete := false;

  SET LOCAL ROLE quant_app;
  BEGIN
    UPDATE execution_deals SET symbol = 'TAMPER' WHERE deal_ticket = -1;
  EXCEPTION WHEN insufficient_privilege THEN
    v_blocked_update := true;
  END;

  BEGIN
    DELETE FROM execution_deals WHERE deal_ticket = -1;
  EXCEPTION WHEN insufficient_privilege THEN
    v_blocked_delete := true;
  END;
  RESET ROLE;

  IF NOT (v_blocked_update AND v_blocked_delete) THEN
    RAISE EXCEPTION 'CISA VIOLATION: quant_app was NOT blocked from UPDATE/DELETE on execution_deals';
  END IF;
  RAISE NOTICE 'CISA 防篡改通过: quant_app 对 execution_deals 的 UPDATE/DELETE 均触发 insufficient_privilege';

  -- 2. 校验 exec_intent / portfolio_risk_state / reconcile_audit 禁止 DELETE
  FOREACH v_tbl IN ARRAY ARRAY['exec_intent', 'portfolio_risk_state', 'reconcile_audit']
  LOOP
    v_blocked_delete := false;
    SET LOCAL ROLE quant_app;
    BEGIN
      EXECUTE format('DELETE FROM %I WHERE false', v_tbl);
    EXCEPTION WHEN insufficient_privilege THEN
      v_blocked_delete := true;
    END;
    RESET ROLE;

    IF NOT v_blocked_delete THEN
      RAISE EXCEPTION 'CISA VIOLATION: quant_app was NOT blocked from DELETE on %', v_tbl;
    END IF;
    RAISE NOTICE 'CISA 防篡改通过: quant_app 对 % 的 DELETE 触发 insufficient_privilege', v_tbl;
  END LOOP;
END $$;
EOSQL

echo "✅ P4 数据库幂等初始化与 CISA 最小特权防篡改校验完成。"
