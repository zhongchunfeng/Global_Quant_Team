-- P2: 扩展 quant_ops 只读运营表（幂等，可重复执行）
-- 依赖：P0 已创建 quant_ops 库与最小权限账号 quant_app

\connect quant_ops

-- 1. 同源行情 K 线表（WF-01 写入）
CREATE TABLE IF NOT EXISTS market_bars (
  symbol       TEXT NOT NULL,
  timeframe    TEXT NOT NULL CHECK (timeframe IN ('M1','M5','M15','H1','H4','D1')),
  bar_time     TIMESTAMPTZ NOT NULL,
  open         NUMERIC NOT NULL,
  high         NUMERIC NOT NULL,
  low          NUMERIC NOT NULL,
  close        NUMERIC NOT NULL,
  tick_volume  BIGINT NOT NULL,
  spread       INT NOT NULL,
  ingested_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (symbol, timeframe, bar_time)
);

CREATE INDEX IF NOT EXISTS idx_market_bars_lookup
  ON market_bars (symbol, timeframe, bar_time DESC);

-- 2. 双品种宏观禁交易事件表（WF-02 写入）
CREATE TABLE IF NOT EXISTS blackout_events (
  event_id     TEXT PRIMARY KEY,
  symbol       TEXT NOT NULL,
  event_name   TEXT NOT NULL,
  impact       TEXT NOT NULL CHECK (impact IN ('HIGH','MEDIUM')),
  start_ts     TIMESTAMPTZ NOT NULL,
  end_ts       TIMESTAMPTZ NOT NULL,
  source_agent TEXT NOT NULL,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  CHECK (end_ts > start_ts)
);

CREATE INDEX IF NOT EXISTS idx_blackout_events_window
  ON blackout_events (symbol, start_ts, end_ts);

-- 3. CISA 最小特权：仅授予应用账号读写更新权限（禁止 DROP/TRUNCATE）
GRANT SELECT, INSERT, UPDATE ON market_bars, blackout_events TO quant_app;
