-- 新品种注册模板：先在 HK 用 01_probe_mt5_symbols.py 探测真实规格，再替换下方占位值执行
-- 默认锁定为 research_only（仅研发与回测，严禁跳过 G0~G4 直接下单）

\connect quant_ops

INSERT INTO symbol_registry (
  symbol, description, asset_class, digits, point,
  trade_contract_size, trade_tick_value, trade_tick_size,
  volume_min, volume_max, volume_step, filling_mode, trade_stops_level,
  default_slippage_points, max_lots_cap, ingest_enabled, ingest_timeframes, blackout_tags, status
) VALUES (
  'REPLACE_SYMBOL_NAME',        -- 如 'EURUSD-ECN' 或 'USOIL.'（务必以 HK 探测为准）
  'REPLACE_DESCRIPTION',
  'FX',                         -- 可选: METAL | INDEX | FX | ENERGY | CRYPTO
  5, 0.00001,                   -- digits, point
  100000.0, 1.0, 0.00001,       -- contract_size, tick_value, tick_size
  0.01, 100.0, 0.01, 2, 0,      -- volume_min, volume_max, volume_step, filling_mode, trade_stops_level
  20, 0.10, true,
  ARRAY['M15','H1','H4','D1'],
  ARRAY['USD_MACRO','DAILY_ROLLOVER'],
  'research_only'
)
ON CONFLICT (symbol) DO NOTHING;
