-- P3.6 Task 2: 初始化 L0 全球宏观风险因果历史表与只追加不可篡改快照留档表（幂等）
-- 依赖：P0/P2/P3 已创建 quant_ops 库与最小权限账号 quant_app
-- 执行身份：必须由 PostgreSQL 超级用户执行（通过 01_run_p3_6_db_init.sh 调用），严禁将只追加表 owner 设为 quant_app

\connect quant_ops

-- 1. L0 全球风险体制因果日频历史表（严格无前视，供 :8702 回测沙箱、Mac IS 研发与 :8710 历史查询）
CREATE TABLE IF NOT EXISTS global_risk_regime_history (
  ref_date                DATE NOT NULL,
  model_version           TEXT NOT NULL DEFAULT 'causal_v1',
  release_time            TIMESTAMPTZ NOT NULL,
  regime                  TEXT NOT NULL CHECK (regime IN ('NORMAL','FRAGILE','STRESS','CRISIS')),
  composite_stress_score  NUMERIC NOT NULL,
  stress_slope_5d         NUMERIC NOT NULL DEFAULT 0,
  global_position_scale   NUMERIC NOT NULL CHECK (global_position_scale BETWEEN 0 AND 1),
  spy_ewma_es_975_pct     NUMERIC,
  vix                     NUMERIC,
  vix_term_ratio          NUMERIC,
  skew                    NUMERIC,
  move                    NUMERIC,
  hy_oas_pct              NUMERIC,
  fed_net_liq_bn          NUMERIC,
  fed_net_liq_4w_chg_pct  NUMERIC,
  absorption_ratio_pct    NUMERIC,
  absorption_ratio_zscore NUMERIC,
  carry_unwind_score      NUMERIC,
  simm_squeeze_score      NUMERIC,
  bucket_scales           JSONB NOT NULL DEFAULT '{}'::jsonb,
  snapshot_hash           TEXT NOT NULL DEFAULT '',
  ingested_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (ref_date, model_version)
);

CREATE INDEX IF NOT EXISTS idx_global_risk_pit_release
  ON global_risk_regime_history (model_version, release_time DESC);

CREATE INDEX IF NOT EXISTS idx_global_risk_regime_date
  ON global_risk_regime_history (regime, ref_date DESC);

-- 2. CISA 只追加防篡改实盘快照归档表（永久保存每次同步真实看到的 Snapshot #hash，防上游数据修订抹掉历史真相）
CREATE TABLE IF NOT EXISTS global_risk_snapshot_log (
  id                       BIGSERIAL PRIMARY KEY,
  observed_at              TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  snapshot_hash            TEXT NOT NULL CHECK (length(trim(snapshot_hash)) > 0),
  data_trust_status        TEXT NOT NULL DEFAULT 'VERIFIED_LIVE',
  regime                   TEXT NOT NULL CHECK (regime IN ('NORMAL','FRAGILE','STRESS','CRISIS')),
  prev_regime              TEXT,
  regime_changed           BOOLEAN NOT NULL DEFAULT false,
  composite_stress_score   NUMERIC NOT NULL,
  stress_slope_5d          NUMERIC NOT NULL DEFAULT 0,
  global_position_scale    NUMERIC NOT NULL CHECK (global_position_scale BETWEEN 0 AND 1),
  trading_halt_recommended BOOLEAN NOT NULL DEFAULT false,
  halt_reasons             JSONB NOT NULL DEFAULT '[]'::jsonb,
  bucket_risk_gates        JSONB NOT NULL DEFAULT '[]'::jsonb,
  symbol_overrides         JSONB NOT NULL DEFAULT '[]'::jsonb,
  cro_brief_md             TEXT NOT NULL DEFAULT '',
  trigger_source           TEXT NOT NULL DEFAULT 'manual_sync'
);

CREATE INDEX IF NOT EXISTS idx_global_risk_snap_observed
  ON global_risk_snapshot_log (observed_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_global_risk_snap_changed
  ON global_risk_snapshot_log (regime_changed, observed_at DESC);

-- 3. CISA 最小特权授权与防篡改红线收回
GRANT SELECT, INSERT, UPDATE ON global_risk_regime_history TO quant_app;

GRANT SELECT, INSERT ON global_risk_snapshot_log TO quant_app;
GRANT USAGE, SELECT ON SEQUENCE global_risk_snapshot_log_id_seq TO quant_app;
REVOKE UPDATE, DELETE, TRUNCATE ON global_risk_snapshot_log FROM quant_app;

-- 4. 权限矩阵审计回显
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
  AND t.tablename IN ('global_risk_regime_history', 'global_risk_snapshot_log')
ORDER BY t.tablename;

-- 5. CISA 防篡改红线实弹自检（模拟 quant_app 尝试 UPDATE/DELETE 只追加快照表，必须全部触发 insufficient_privilege）
DO $$
DECLARE
  v_owner TEXT;
  v_blocked_update BOOLEAN := false;
  v_blocked_delete BOOLEAN := false;
BEGIN
  SELECT tableowner INTO v_owner
  FROM pg_tables
  WHERE schemaname = 'public' AND tablename = 'global_risk_snapshot_log';

  IF v_owner = 'quant_app' THEN
    RAISE EXCEPTION 'CISA VIOLATION: global_risk_snapshot_log owner must NOT be quant_app';
  END IF;

  SET LOCAL ROLE quant_app;
  BEGIN
    UPDATE global_risk_snapshot_log SET trigger_source = 'tamper' WHERE id = -1;
  EXCEPTION WHEN insufficient_privilege THEN
    v_blocked_update := true;
  END;
  BEGIN
    DELETE FROM global_risk_snapshot_log WHERE id = -1;
  EXCEPTION WHEN insufficient_privilege THEN
    v_blocked_delete := true;
  END;
  RESET ROLE;

  IF NOT (v_blocked_update AND v_blocked_delete) THEN
    RAISE EXCEPTION 'CISA VIOLATION: quant_app was NOT blocked from mutating global_risk_snapshot_log';
  END IF;

  RAISE NOTICE 'CISA 防篡改红线校验通过: quant_app 对 global_risk_snapshot_log 的 UPDATE/DELETE 均触发 insufficient_privilege';
END $$;
