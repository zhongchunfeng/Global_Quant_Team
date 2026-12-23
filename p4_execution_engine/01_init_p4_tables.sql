\connect quant_ops

-- P4 Task 2: 执行引擎层数据库幂等 DDL 扩展与 CISA 最小特权边界
-- 依赖：P0/P3/P3.7 已创建 quant_ops 库、symbol_registry、exec_intent 与应用账号 quant_app
-- 执行身份：必须由 PostgreSQL 超级用户执行（通过 01_run_p4_db_init.sh 调用），严禁将只追加表 execution_deals 的 owner 设为 quant_app

-- 1. 幂等扩展 symbol_registry：补齐 MT5 三倍掉期日（0=Sun..6=Sat，默认 3=Wednesday）
ALTER TABLE symbol_registry
  ADD COLUMN IF NOT EXISTS swap_rollover3days INT NOT NULL DEFAULT 3 CHECK (swap_rollover3days BETWEEN 0 AND 6);

-- 2. 幂等扩展 exec_intent：补齐 P4 执行闭环、对账与三道防线审计列
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS magic INT;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS symbol TEXT;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS timeframe TEXT;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS bar_time TIMESTAMPTZ;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS action TEXT;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS target_direction TEXT;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS target_lots NUMERIC;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS sl_points NUMERIC;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS tp_points NUMERIC;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS expected_price NUMERIC;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS valid_until TIMESTAMPTZ;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS trace_id TEXT;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS l2_check JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS l1_check JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS reconciled_at TIMESTAMPTZ;
ALTER TABLE exec_intent ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now();

ALTER TABLE exec_intent ALTER COLUMN status SET DEFAULT 'pending';

-- 2.1 动态查找并删除既有 status CHECK 约束后重建命名约束 exec_intent_status_check（兼容不同 PG 版本自动约束名）
DO $$
DECLARE
  v_con RECORD;
BEGIN
  FOR v_con IN
    SELECT c.conname
    FROM pg_constraint c
    JOIN pg_class t ON t.oid = c.conrelid
    JOIN pg_namespace n ON n.oid = t.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'exec_intent'
      AND c.contype = 'c'
      AND pg_get_constraintdef(c.oid) ~* '\mstatus\M'
  LOOP
    EXECUTE format('ALTER TABLE public.exec_intent DROP CONSTRAINT IF EXISTS %I', v_con.conname);
  END LOOP;

  ALTER TABLE public.exec_intent
    ADD CONSTRAINT exec_intent_status_check
    CHECK (status IN (
      'pending',
      'sent',
      'filled',
      'partial',
      'rejected',
      'expired',
      'reconcile_mismatch',
      'emergency_closed'
    ));
END $$;

CREATE INDEX IF NOT EXISTS idx_exec_intent_status_created
  ON exec_intent (status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_exec_intent_strategy_bar
  ON exec_intent (strategy_id, symbol, bar_time DESC);

CREATE INDEX IF NOT EXISTS idx_exec_intent_trace_id
  ON exec_intent (trace_id);

-- 3. 新建只追加真实成交明细表 execution_deals（记录 Arrival Slippage 与实测 Swap）
CREATE TABLE IF NOT EXISTS execution_deals (
  deal_ticket      BIGINT PRIMARY KEY,
  order_ticket     BIGINT,
  position_ticket  BIGINT,
  intent_id        TEXT,
  strategy_id      TEXT,
  magic            INT,
  symbol           TEXT NOT NULL DEFAULT '',
  side             TEXT NOT NULL DEFAULT '',
  entry_type       TEXT NOT NULL DEFAULT '',
  volume           NUMERIC NOT NULL DEFAULT 0,
  expected_price   NUMERIC,
  exec_price       NUMERIC NOT NULL,
  slippage_points  NUMERIC,
  commission       NUMERIC NOT NULL DEFAULT 0,
  swap             NUMERIC NOT NULL DEFAULT 0,
  profit           NUMERIC NOT NULL DEFAULT 0,
  deal_time        TIMESTAMPTZ NOT NULL,
  ingested_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_execution_deals_strategy_time
  ON execution_deals (strategy_id, deal_time DESC);

CREATE INDEX IF NOT EXISTS idx_execution_deals_intent
  ON execution_deals (intent_id);

CREATE INDEX IF NOT EXISTS idx_execution_deals_deal_time
  ON execution_deals (deal_time DESC);

-- 4. 新建 L2 组合与单策略风控状态表 portfolio_risk_state
CREATE TABLE IF NOT EXISTS portfolio_risk_state (
  scope_key        TEXT PRIMARY KEY,
  hwm_equity       NUMERIC NOT NULL DEFAULT 0,
  day_start_equity NUMERIC NOT NULL DEFAULT 0,
  day_anchor_date  DATE,
  current_dd_pct   NUMERIC NOT NULL DEFAULT 0,
  status           TEXT NOT NULL DEFAULT 'ACTIVE'
                   CHECK (status IN ('ACTIVE','WARN','PAUSED','FROZEN')),
  reason           TEXT NOT NULL DEFAULT '',
  updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 5. 新建 WF-08 持仓对账与孤儿单/裸奔单审计表 reconcile_audit
CREATE TABLE IF NOT EXISTS reconcile_audit (
  reconcile_id   TEXT PRIMARY KEY,
  ts             TIMESTAMPTZ NOT NULL DEFAULT now(),
  drift_count    INT NOT NULL DEFAULT 0,
  naked_sl_count INT NOT NULL DEFAULT 0,
  orphan_count   INT NOT NULL DEFAULT 0,
  drift_detail   JSONB NOT NULL DEFAULT '{}'::jsonb,
  auto_action    TEXT NOT NULL DEFAULT '',
  resolved       BOOLEAN NOT NULL DEFAULT false
);

CREATE INDEX IF NOT EXISTS idx_reconcile_audit_ts
  ON reconcile_audit (ts DESC);

CREATE INDEX IF NOT EXISTS idx_reconcile_audit_unresolved
  ON reconcile_audit (resolved, ts DESC);

-- 6. CISA 最小特权授权与防篡改红线回收
-- 6.1 execution_deals 严格只追加：quant_app 仅保留 SELECT, INSERT，显式回收 UPDATE/DELETE/TRUNCATE
GRANT SELECT, INSERT ON execution_deals TO quant_app;
REVOKE UPDATE, DELETE, TRUNCATE ON execution_deals FROM quant_app;

-- 6.2 状态推进表：保留 SELECT, INSERT, UPDATE，显式回收 DELETE/TRUNCATE
GRANT SELECT, INSERT, UPDATE ON exec_intent TO quant_app;
REVOKE DELETE, TRUNCATE ON exec_intent FROM quant_app;

GRANT SELECT, INSERT, UPDATE ON portfolio_risk_state TO quant_app;
REVOKE DELETE, TRUNCATE ON portfolio_risk_state FROM quant_app;

GRANT SELECT, INSERT, UPDATE ON reconcile_audit TO quant_app;
REVOKE DELETE, TRUNCATE ON reconcile_audit FROM quant_app;

GRANT SELECT, INSERT, UPDATE ON symbol_registry TO quant_app;
REVOKE DELETE, TRUNCATE ON symbol_registry FROM quant_app;

-- 7. 权限矩阵审计回显
SELECT
  t.tablename,
  t.tableowner,
  has_table_privilege('quant_app', t.tablename, 'SELECT') AS can_select,
  has_table_privilege('quant_app', t.tablename, 'INSERT') AS can_insert,
  has_table_privilege('quant_app', t.tablename, 'UPDATE') AS can_update,
  has_table_privilege('quant_app', t.tablename, 'DELETE') AS can_delete,
  has_table_privilege('quant_app', t.tablename, 'TRUNCATE') AS can_truncate
FROM pg_tables t
WHERE t.schemaname = 'public'
  AND t.tablename IN (
    'symbol_registry',
    'exec_intent',
    'execution_deals',
    'portfolio_risk_state',
    'reconcile_audit'
  )
ORDER BY t.tablename;
