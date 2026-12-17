-- P3 Task 1: 初始化品种注册中心、PIT宏观/微观表、Mac任务队列与OOS防作弊审计表（幂等）
-- 依赖：P0/P2 已创建 quant_ops 库与最小权限账号 quant_app

\connect quant_ops

-- 1. 标的物元数据注册中心（单一真相来源：新增研究品种只需在此表注册）
CREATE TABLE IF NOT EXISTS symbol_registry (
  symbol                  TEXT PRIMARY KEY,
  description             TEXT NOT NULL DEFAULT '',
  asset_class             TEXT NOT NULL CHECK (asset_class IN ('METAL','INDEX','FX','ENERGY','CRYPTO')),
  digits                  INT NOT NULL,
  point                   NUMERIC NOT NULL,
  trade_contract_size     NUMERIC NOT NULL,
  trade_tick_value        NUMERIC NOT NULL,
  trade_tick_size         NUMERIC NOT NULL,
  volume_min              NUMERIC NOT NULL,
  volume_max              NUMERIC NOT NULL,
  volume_step             NUMERIC NOT NULL,
  filling_mode            INT NOT NULL,
  trade_stops_level       INT NOT NULL DEFAULT 0,
  default_slippage_points INT NOT NULL DEFAULT 30,
  max_lots_cap            NUMERIC NOT NULL DEFAULT 0.10,
  ingest_enabled          BOOLEAN NOT NULL DEFAULT true,
  ingest_timeframes       TEXT[] NOT NULL DEFAULT ARRAY['M15','H1','H4','D1'],
  blackout_tags           TEXT[] NOT NULL DEFAULT ARRAY['USD_MACRO'],
  status                  TEXT NOT NULL DEFAULT 'research_only'
                          CHECK (status IN ('research_only','paper_demo','live','disabled')),
  updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 预置 P1 实测锁定的两大核心品种（幂等 upsert）
INSERT INTO symbol_registry (
  symbol, description, asset_class, digits, point,
  trade_contract_size, trade_tick_value, trade_tick_size,
  volume_min, volume_max, volume_step, filling_mode, trade_stops_level,
  default_slippage_points, max_lots_cap, ingest_enabled, ingest_timeframes, blackout_tags, status
) VALUES
(
  'XAUUSD-ECN', 'Gold US Dollar (VTMarkets ECN)', 'METAL', 2, 0.01,
  100.0, 1.0, 0.01,
  0.01, 100.0, 0.01, 2, 20,
  30, 0.10, true, ARRAY['M15','H1','H4','D1'], ARRAY['USD_MACRO','DAILY_ROLLOVER','WEEKEND_GAP'], 'paper_demo'
),
(
  'NAS100.', 'NAS100 Cash (VTMarkets)', 'INDEX', 2, 0.01,
  1.0, 0.01, 0.01,
  0.1, 125.0, 0.1, 2, 0,
  50, 0.50, true, ARRAY['M15','H1','H4','D1'], ARRAY['USD_MACRO','US_OPEN','DAILY_ROLLOVER','WEEKEND_GAP'], 'paper_demo'
)
ON CONFLICT (symbol) DO UPDATE SET
  digits = EXCLUDED.digits,
  point = EXCLUDED.point,
  trade_contract_size = EXCLUDED.trade_contract_size,
  trade_tick_value = EXCLUDED.trade_tick_value,
  trade_tick_size = EXCLUDED.trade_tick_size,
  volume_min = EXCLUDED.volume_min,
  volume_max = EXCLUDED.volume_max,
  volume_step = EXCLUDED.volume_step,
  filling_mode = EXCLUDED.filling_mode,
  trade_stops_level = EXCLUDED.trade_stops_level,
  updated_at = now();

-- 2. Point-in-Time (PIT) 宏观经济指标表（强制 release_time 防止数据修正未来函数）
CREATE TABLE IF NOT EXISTS macro_indicators (
  series_id    TEXT NOT NULL,
  ref_period   TEXT NOT NULL,
  release_time TIMESTAMPTZ NOT NULL,
  actual       NUMERIC,
  forecast     NUMERIC,
  previous     NUMERIC,
  unit         TEXT NOT NULL DEFAULT '',
  source       TEXT NOT NULL DEFAULT 'FRED',
  ingested_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (series_id, ref_period, release_time)
);

CREATE INDEX IF NOT EXISTS idx_macro_pit_lookup
  ON macro_indicators (series_id, release_time DESC);

-- 3. 微观结构与点差基线表（支撑回测真实成本与 L1 3 倍点差熔断）
CREATE TABLE IF NOT EXISTS symbol_microstructure (
  symbol          TEXT NOT NULL REFERENCES symbol_registry(symbol) ON DELETE CASCADE,
  hour_utc        INT NOT NULL CHECK (hour_utc BETWEEN 0 AND 23),
  window_days     INT NOT NULL DEFAULT 30,
  median_spread   NUMERIC NOT NULL,
  p95_spread      NUMERIC NOT NULL,
  avg_tick_volume NUMERIC NOT NULL,
  sample_count    INT NOT NULL,
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (symbol, hour_utc, window_days)
);

-- 4. WF-09 Mac 算力异步任务队列表
CREATE TABLE IF NOT EXISTS research_queue (
  job_id       TEXT PRIMARY KEY,
  strategy_id  TEXT NOT NULL,
  target_agent TEXT NOT NULL CHECK (target_agent IN ('researcher','constructor','quantdev')),
  stage        TEXT NOT NULL CHECK (stage IN ('G0','G1','G2','G3')),
  payload      JSONB NOT NULL,
  status       TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed')),
  result       JSONB,
  attempts     INT NOT NULL DEFAULT 0,
  last_error   TEXT NOT NULL DEFAULT '',
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_research_queue_pending
  ON research_queue (status, created_at ASC);

-- 5. OOS 盲测评估只追加审计表（记录评估次数计算 Deflated Sharpe，防数据窥探）
CREATE TABLE IF NOT EXISTS oos_eval_log (
  id              BIGSERIAL PRIMARY KEY,
  strategy_id     TEXT NOT NULL,
  git_commit      TEXT NOT NULL,
  is_sharpe       NUMERIC,
  oos_sharpe      NUMERIC,
  oos_is_ratio    NUMERIC,
  deflated_sharpe NUMERIC,
  passed          BOOLEAN NOT NULL,
  detail          JSONB NOT NULL DEFAULT '{}'::jsonb,
  evaluated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 6. CISA 最小特权：授权 quant_app 读写，回收 oos_eval_log 改删权限
GRANT SELECT, INSERT, UPDATE ON symbol_registry, macro_indicators, symbol_microstructure, research_queue TO quant_app;
GRANT SELECT, INSERT ON oos_eval_log TO quant_app;
GRANT USAGE, SELECT ON SEQUENCE oos_eval_log_id_seq TO quant_app;
REVOKE UPDATE, DELETE, TRUNCATE ON oos_eval_log FROM quant_app;
