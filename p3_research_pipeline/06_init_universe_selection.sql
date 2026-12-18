-- P3.6 动态标的物选择模块（Universe Selection）幂等 DDL
-- 依赖：P0/P3 已创建 quant_ops 库、symbol_registry 与最小权限账号 quant_app

\connect quant_ops

-- 1. 幂等扩展 symbol_registry（补齐隔夜掉期元数据、分层标签与提案溯源）
ALTER TABLE symbol_registry ADD COLUMN IF NOT EXISTS swap_long NUMERIC NOT NULL DEFAULT 0;
ALTER TABLE symbol_registry ADD COLUMN IF NOT EXISTS swap_short NUMERIC NOT NULL DEFAULT 0;
ALTER TABLE symbol_registry ADD COLUMN IF NOT EXISTS swap_mode INT NOT NULL DEFAULT 0;
ALTER TABLE symbol_registry ADD COLUMN IF NOT EXISTS universe_tier TEXT NOT NULL DEFAULT 'core'
  CHECK (universe_tier IN ('core','satellite','candidate','retired'));
ALTER TABLE symbol_registry ADD COLUMN IF NOT EXISTS approved_proposal_id TEXT;

-- 2. 新建 universe_proposals 选标提案治理表（严禁 DELETE/TRUNCATE，完整留痕）
CREATE TABLE IF NOT EXISTS universe_proposals (
  proposal_id           TEXT PRIMARY KEY,
  trace_id              TEXT NOT NULL,
  action_type           TEXT NOT NULL CHECK (action_type IN ('onboard','retire','rebalance_pool')),
  proposed_by           TEXT NOT NULL,
  model_id              TEXT NOT NULL,
  macro_source_mode     TEXT NOT NULL CHECK (macro_source_mode IN ('hybrid_openbb','mt5_only_fallback')),
  deterministic_metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
  proposed_symbols      JSONB NOT NULL DEFAULT '[]'::jsonb,
  approved_symbols      JSONB NOT NULL DEFAULT '[]'::jsonb,
  research_rationale    TEXT NOT NULL DEFAULT '',
  risk_review           JSONB,
  status                TEXT NOT NULL DEFAULT 'pending_risk'
                        CHECK (status IN ('pending_risk','pending_cio','approved','partially_approved','rejected','applied')),
  cio_decision_by       TEXT,
  cio_decision_reason   TEXT,
  decided_at            TIMESTAMPTZ,
  created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_universe_proposals_status_created
  ON universe_proposals (status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_universe_proposals_trace_id
  ON universe_proposals (trace_id);

-- 3. CISA 最小特权：quant_app 仅保留读写与状态推进权，显式回收删除/截断权限
GRANT SELECT, INSERT, UPDATE ON universe_proposals TO quant_app;
REVOKE DELETE, TRUNCATE ON universe_proposals FROM quant_app;
