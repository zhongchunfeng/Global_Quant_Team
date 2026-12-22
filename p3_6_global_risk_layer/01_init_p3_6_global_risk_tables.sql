-- P3.6 Task 2 & V4.0 全栈风险数据模型：初始化 L0 全球宏观风险历史表、24 顶点日频历史表与 CISA 只追加不可篡改快照留档表（幂等）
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

-- 2. CISA 只追加防篡改实盘快照归档表（轻量体制与闸门日志）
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

-- 3. V4.0 全栈统一风险数据模型只追加快照表（永久保存完整 8 KPI / 24 顶点 / 传染矩阵 / G4流动性 / SEC信用 / CVaR回测 / 十席摘要）
CREATE TABLE IF NOT EXISTS global_risk_model_snapshots (
  id                       BIGSERIAL PRIMARY KEY,
  observed_at              TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  schema_version           TEXT NOT NULL DEFAULT 'risk_model_v1',
  snapshot_hash            TEXT NOT NULL CHECK (length(trim(snapshot_hash)) > 0),
  data_mode                TEXT NOT NULL DEFAULT 'LIVE_KEYLESS_GLOBAL',
  data_trust_status        TEXT NOT NULL DEFAULT 'VERIFIED_LIVE',
  regime                   TEXT NOT NULL CHECK (regime IN ('NORMAL','FRAGILE','STRESS','CRISIS')),
  composite_stress_score   NUMERIC NOT NULL,
  stress_slope_5d          NUMERIC NOT NULL DEFAULT 0,
  global_position_scale    NUMERIC NOT NULL CHECK (global_position_scale BETWEEN 0 AND 1),
  trading_halt_recommended BOOLEAN NOT NULL DEFAULT false,
  halt_reasons             JSONB NOT NULL DEFAULT '[]'::jsonb,
  kpi_metrics              JSONB NOT NULL DEFAULT '{}'::jsonb,
  bucket_risk_gates        JSONB NOT NULL DEFAULT '[]'::jsonb,
  symbol_overrides         JSONB NOT NULL DEFAULT '[]'::jsonb,
  tail_risks               JSONB NOT NULL DEFAULT '[]'::jsonb,
  stylized_facts           JSONB NOT NULL DEFAULT '[]'::jsonb,
  contagion_summary        JSONB NOT NULL DEFAULT '{}'::jsonb,
  credit_liquidity         JSONB NOT NULL DEFAULT '{}'::jsonb,
  credit_watchlist         JSONB NOT NULL DEFAULT '[]'::jsonb,
  portfolio_sandbox        JSONB NOT NULL DEFAULT '{}'::jsonb,
  governance_meta          JSONB NOT NULL DEFAULT '{}'::jsonb,
  seat_digests             JSONB NOT NULL DEFAULT '{}'::jsonb,
  trigger_source           TEXT NOT NULL DEFAULT 'manual_sync'
);

CREATE INDEX IF NOT EXISTS idx_global_risk_model_snap_observed
  ON global_risk_model_snapshots (observed_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_global_risk_model_snap_hash
  ON global_risk_model_snapshots (snapshot_hash, observed_at DESC);

-- 4. V4.0 全球 24 风险顶点日频历史演化表（支持单顶点 GARCH-EVT / FRTB / Hill α 跨期曲线）
CREATE TABLE IF NOT EXISTS global_risk_vertex_history (
  ref_date                 DATE NOT NULL,
  symbol                   TEXT NOT NULL,
  asset_name               TEXT NOT NULL DEFAULT '',
  category                 TEXT NOT NULL DEFAULT '',
  asset_bucket             TEXT NOT NULL DEFAULT '',
  liquidity_horizon_days   INTEGER NOT NULL DEFAULT 10,
  cond_volatility_1d       NUMERIC,
  ewma_es_975              NUMERIC,
  garch_evt_es_975         NUMERIC,
  tail_gap_bps             NUMERIC,
  frtb_lh_es_975           NUMERIC,
  gpd_xi                   NUMERIC,
  skewness                 NUMERIC,
  excess_kurtosis          NUMERIC,
  hill_tail_index          NUMERIC,
  leverage_corr            NUMERIC,
  model_status             TEXT NOT NULL DEFAULT 'ACTIVE',
  snapshot_hash            TEXT NOT NULL DEFAULT '',
  ingested_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (ref_date, symbol)
);

CREATE INDEX IF NOT EXISTS idx_global_risk_vertex_sym_date
  ON global_risk_vertex_history (symbol, ref_date DESC);

-- 5. CISA 最小特权授权与防篡改红线收回
GRANT SELECT, INSERT, UPDATE ON global_risk_regime_history TO quant_app;
GRANT SELECT, INSERT, UPDATE ON global_risk_vertex_history TO quant_app;

GRANT SELECT, INSERT ON global_risk_snapshot_log TO quant_app;
GRANT USAGE, SELECT ON SEQUENCE global_risk_snapshot_log_id_seq TO quant_app;
REVOKE UPDATE, DELETE, TRUNCATE ON global_risk_snapshot_log FROM quant_app;

GRANT SELECT, INSERT ON global_risk_model_snapshots TO quant_app;
GRANT USAGE, SELECT ON SEQUENCE global_risk_model_snapshots_id_seq TO quant_app;
REVOKE UPDATE, DELETE, TRUNCATE ON global_risk_model_snapshots FROM quant_app;

-- 6. 权限矩阵审计回显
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
    'global_risk_regime_history',
    'global_risk_snapshot_log',
    'global_risk_model_snapshots',
    'global_risk_vertex_history'
  )
ORDER BY t.tablename;

-- 7. CISA 防篡改红线实弹自检（对两张只追加快照表均模拟 quant_app 尝试 UPDATE/DELETE，必须全部触发 insufficient_privilege）
DO $$
DECLARE
  v_owner TEXT;
  v_tbl TEXT;
  v_blocked_update BOOLEAN;
  v_blocked_delete BOOLEAN;
BEGIN
  FOREACH v_tbl IN ARRAY ARRAY['global_risk_snapshot_log', 'global_risk_model_snapshots']
  LOOP
    v_blocked_update := false;
    v_blocked_delete := false;

    SELECT tableowner INTO v_owner
    FROM pg_tables
    WHERE schemaname = 'public' AND tablename = v_tbl;

    IF v_owner = 'quant_app' THEN
      RAISE EXCEPTION 'CISA VIOLATION: % owner must NOT be quant_app', v_tbl;
    END IF;

    SET LOCAL ROLE quant_app;
    BEGIN
      EXECUTE format('UPDATE %I SET trigger_source = ''tamper'' WHERE id = -1', v_tbl);
    EXCEPTION WHEN insufficient_privilege THEN
      v_blocked_update := true;
    END;
    BEGIN
      EXECUTE format('DELETE FROM %I WHERE id = -1', v_tbl);
    EXCEPTION WHEN insufficient_privilege THEN
      v_blocked_delete := true;
    END;
    RESET ROLE;

    IF NOT (v_blocked_update AND v_blocked_delete) THEN
      RAISE EXCEPTION 'CISA VIOLATION: quant_app was NOT blocked from mutating %', v_tbl;
    END IF;

    RAISE NOTICE 'CISA 防篡改红线校验通过: quant_app 对 % 的 UPDATE/DELETE 均触发 insufficient_privilege', v_tbl;
  END LOOP;
END $$;
