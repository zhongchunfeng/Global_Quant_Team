-- P3.5 Task 1: 初始化基于 ISACA AAIA 框架的 agent_decision_log 决策黑匣子（幂等，可重复执行）
-- 依赖：P0/P2/P3 已创建 quant_ops 库与最小权限账号 quant_app
-- 执行身份：必须由 PostgreSQL 超级用户执行（通过 01_run_aaia_db_init.sh 调用），严禁将表 owner 设为 quant_app

\connect quant_ops

-- 1. 决策黑匣子只追加主表（覆盖 AAIA 思维模型 2/4/5/6 与 Tier 1~5 证据分级）
CREATE TABLE IF NOT EXISTS agent_decision_log (
  id             BIGSERIAL PRIMARY KEY,
  ts             TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  trace_id       TEXT NOT NULL CHECK (length(trim(trace_id)) > 0),
  workflow_id    TEXT NOT NULL CHECK (length(trim(workflow_id)) > 0),
  ref_id         TEXT NOT NULL CHECK (length(trim(ref_id)) > 0),

  -- AAIA 治理与三道防线标签
  actor          TEXT NOT NULL CHECK (length(trim(actor)) > 0),
  defense_line   TEXT NOT NULL CHECK (defense_line IN (
                   'L1_RESEARCH',
                   'L2_CHALLENGE',
                   'L3_AUDIT',
                   'HITL_ADVISORY',
                   'HITL_HUMAN',
                   'OPS_EXEC'
                 )),
  evidence_tier  TEXT NOT NULL CHECK (evidence_tier IN (
                   'TIER_1_REEXEC',
                   'TIER_2_EXTERNAL',
                   'TIER_3_SYSTEM_LOG',
                   'TIER_4_AGENT_REPORT',
                   'TIER_5_UNVERIFIED'
                 )),

  -- 基础模型供应链元数据（AAIA 思维模型 4）
  model_provider TEXT NOT NULL DEFAULT 'unknown',
  model_id       TEXT NOT NULL DEFAULT 'unknown',
  temperature    NUMERIC,
  latency_ms     INT CHECK (latency_ms IS NULL OR latency_ms >= 0),
  token_usage    JSONB NOT NULL DEFAULT '{}'::jsonb,

  -- 过程可重放证据（AAIA 思维模型 2）
  input_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
  input_sha256   TEXT NOT NULL DEFAULT '',
  reasoning_text TEXT NOT NULL DEFAULT '',
  output_text    TEXT NOT NULL DEFAULT '',
  output_sha256  TEXT NOT NULL DEFAULT '',

  -- 结构化判决与人机回环控制（AAIA 思维模型 5 & 6）
  verdict        JSONB NOT NULL DEFAULT '{}'::jsonb,
  veto_flag      BOOLEAN,
  hitl_required  BOOLEAN NOT NULL DEFAULT false,
  hitl_status    TEXT NOT NULL DEFAULT 'not_required' CHECK (hitl_status IN (
                   'not_required',
                   'pending_human',
                   'approved_by_human',
                   'rejected_by_human'
                 )),

  -- 密码学防篡改链（由 PG16 原生 sha256 触发器强制覆盖计算）
  prev_hash      TEXT NOT NULL DEFAULT '',
  record_hash    TEXT NOT NULL DEFAULT ''
);

-- 2. 检索索引（支撑 A1~A7 审计与 Task 5 人类多维问询）
CREATE INDEX IF NOT EXISTS idx_adl_trace_ts
  ON agent_decision_log (trace_id, ts ASC, id ASC);

CREATE INDEX IF NOT EXISTS idx_adl_ref_ts
  ON agent_decision_log (ref_id, ts ASC, id ASC);

CREATE INDEX IF NOT EXISTS idx_adl_workflow_ts
  ON agent_decision_log (workflow_id, ts DESC);

CREATE INDEX IF NOT EXISTS idx_adl_actor_ts
  ON agent_decision_log (actor, ts DESC);

CREATE INDEX IF NOT EXISTS idx_adl_model_ts
  ON agent_decision_log (model_id, ts DESC);

CREATE INDEX IF NOT EXISTS idx_adl_ts_desc
  ON agent_decision_log (ts DESC);

-- 3. 确定性单行哈希计算纯函数（供触发器与 A1/Task 5 验真共用，确保零口径漂移）
CREATE OR REPLACE FUNCTION compute_adl_record_hash(
  p_prev_hash      TEXT,
  p_ts             TIMESTAMPTZ,
  p_trace_id       TEXT,
  p_workflow_id    TEXT,
  p_ref_id         TEXT,
  p_actor          TEXT,
  p_defense_line   TEXT,
  p_evidence_tier  TEXT,
  p_model_provider TEXT,
  p_model_id       TEXT,
  p_temperature    NUMERIC,
  p_latency_ms     INT,
  p_token_usage    JSONB,
  p_input_snapshot JSONB,
  p_input_sha256   TEXT,
  p_reasoning_text TEXT,
  p_output_text    TEXT,
  p_output_sha256  TEXT,
  p_verdict        JSONB,
  p_veto_flag      BOOLEAN,
  p_hitl_required  BOOLEAN,
  p_hitl_status    TEXT
) RETURNS TEXT
LANGUAGE plpgsql
IMMUTABLE
AS $$
DECLARE
  v_canonical TEXT;
BEGIN
  -- 将落库明文摘要与声明摘要同时纳入哈希载荷，确保任何一字节被暗改都能在 A1/Task 5 暴露
  v_canonical := concat_ws(
    '|',
    'adl-v1',
    coalesce(p_prev_hash, ''),
    to_char(p_ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
    coalesce(p_trace_id, ''),
    coalesce(p_workflow_id, ''),
    coalesce(p_ref_id, ''),
    coalesce(p_actor, ''),
    coalesce(p_defense_line, ''),
    coalesce(p_evidence_tier, ''),
    coalesce(p_model_provider, ''),
    coalesce(p_model_id, ''),
    coalesce(p_temperature::text, ''),
    coalesce(p_latency_ms::text, ''),
    coalesce(p_token_usage::text, '{}'),
    encode(sha256(convert_to(coalesce(p_input_snapshot::text, '{}'), 'UTF8')), 'hex'),
    coalesce(p_input_sha256, ''),
    encode(sha256(convert_to(coalesce(p_reasoning_text, ''), 'UTF8')), 'hex'),
    encode(sha256(convert_to(coalesce(p_output_text, ''), 'UTF8')), 'hex'),
    coalesce(p_output_sha256, ''),
    coalesce(p_verdict::text, '{}'),
    coalesce(p_veto_flag::text, ''),
    coalesce(p_hitl_required::text, 'false'),
    coalesce(p_hitl_status, 'not_required')
  );
  RETURN encode(sha256(convert_to(v_canonical, 'UTF8')), 'hex');
END;
$$;

-- 4. BEFORE INSERT 触发器：事务级轻量锁防分叉 + 自动补齐 SHA-256 + 强制生成链式哈希
CREATE OR REPLACE FUNCTION fn_adl_before_insert_hash_chain()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
  v_prev_hash TEXT;
BEGIN
  -- 使用固定 64-bit 锁键串行化哈希链尾部推进，避免并发写入产生 prev_hash 分叉
  PERFORM pg_advisory_xact_lock(9041001);

  IF NEW.ts IS NULL THEN
    NEW.ts := clock_timestamp();
  END IF;

  IF NEW.token_usage IS NULL THEN
    NEW.token_usage := '{}'::jsonb;
  END IF;
  IF NEW.input_snapshot IS NULL THEN
    NEW.input_snapshot := '{}'::jsonb;
  END IF;
  IF NEW.verdict IS NULL THEN
    NEW.verdict := '{}'::jsonb;
  END IF;
  IF NEW.reasoning_text IS NULL THEN
    NEW.reasoning_text := '';
  END IF;
  IF NEW.output_text IS NULL THEN
    NEW.output_text := '';
  END IF;

  -- 若应用层未预计算原文哈希（例如未触发截断时），由 PG16 原生 sha256 自动补全
  IF NEW.input_sha256 IS NULL OR length(trim(NEW.input_sha256)) = 0 THEN
    NEW.input_sha256 := encode(sha256(convert_to(NEW.input_snapshot::text, 'UTF8')), 'hex');
  END IF;

  IF NEW.output_sha256 IS NULL OR length(trim(NEW.output_sha256)) = 0 THEN
    NEW.output_sha256 := encode(sha256(convert_to(NEW.output_text, 'UTF8')), 'hex');
  END IF;

  SELECT record_hash
    INTO v_prev_hash
    FROM public.agent_decision_log
   ORDER BY id DESC
   LIMIT 1;

  NEW.prev_hash := coalesce(v_prev_hash, 'GENESIS');
  NEW.record_hash := public.compute_adl_record_hash(
    NEW.prev_hash,
    NEW.ts,
    NEW.trace_id,
    NEW.workflow_id,
    NEW.ref_id,
    NEW.actor,
    NEW.defense_line,
    NEW.evidence_tier,
    NEW.model_provider,
    NEW.model_id,
    NEW.temperature,
    NEW.latency_ms,
    NEW.token_usage,
    NEW.input_snapshot,
    NEW.input_sha256,
    NEW.reasoning_text,
    NEW.output_text,
    NEW.output_sha256,
    NEW.verdict,
    NEW.veto_flag,
    NEW.hitl_required,
    NEW.hitl_status
  );

  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_adl_before_insert_hash_chain ON agent_decision_log;
CREATE TRIGGER trg_adl_before_insert_hash_chain
  BEFORE INSERT ON agent_decision_log
  FOR EACH ROW
  EXECUTE FUNCTION fn_adl_before_insert_hash_chain();

-- 5. 全链校验只读函数（供 A1 审计与人工排障快速调用）
CREATE OR REPLACE FUNCTION verify_agent_decision_log_chain()
RETURNS TABLE (
  row_id        BIGINT,
  status        TEXT,
  expected_prev TEXT,
  actual_prev   TEXT,
  expected_hash TEXT,
  actual_hash   TEXT
)
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
  r          RECORD;
  v_prev     TEXT := 'GENESIS';
  v_recalc   TEXT;
BEGIN
  FOR r IN
    SELECT * FROM public.agent_decision_log ORDER BY id ASC
  LOOP
    v_recalc := public.compute_adl_record_hash(
      r.prev_hash,
      r.ts,
      r.trace_id,
      r.workflow_id,
      r.ref_id,
      r.actor,
      r.defense_line,
      r.evidence_tier,
      r.model_provider,
      r.model_id,
      r.temperature,
      r.latency_ms,
      r.token_usage,
      r.input_snapshot,
      r.input_sha256,
      r.reasoning_text,
      r.output_text,
      r.output_sha256,
      r.verdict,
      r.veto_flag,
      r.hitl_required,
      r.hitl_status
    );

    IF r.prev_hash <> v_prev THEN
      row_id := r.id;
      status := 'BROKEN_PREV_LINK';
      expected_prev := v_prev;
      actual_prev := r.prev_hash;
      expected_hash := v_recalc;
      actual_hash := r.record_hash;
      RETURN NEXT;
    ELSIF r.record_hash <> v_recalc THEN
      row_id := r.id;
      status := 'HASH_MISMATCH';
      expected_prev := v_prev;
      actual_prev := r.prev_hash;
      expected_hash := v_recalc;
      actual_hash := r.record_hash;
      RETURN NEXT;
    END IF;

    v_prev := r.record_hash;
  END LOOP;
END;
$$;

-- 6. CISA 最小特权加固：严格保证 quant_app 仅可 SELECT + INSERT，物理禁止 UPDATE/DELETE/TRUNCATE
REVOKE ALL ON TABLE agent_decision_log FROM PUBLIC, quant_app;
GRANT SELECT, INSERT ON TABLE agent_decision_log TO quant_app;
GRANT USAGE, SELECT ON SEQUENCE agent_decision_log_id_seq TO quant_app;
REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE agent_decision_log FROM quant_app;

-- 同步加固已有只追加表的权限（幂等防御）
REVOKE UPDATE, DELETE, TRUNCATE ON TABLE audit_log, oos_eval_log FROM quant_app;
GRANT EXECUTE ON FUNCTION compute_adl_record_hash(
  TEXT, TIMESTAMPTZ, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT,
  NUMERIC, INT, JSONB, JSONB, TEXT, TEXT, TEXT, TEXT, JSONB, BOOLEAN, BOOLEAN, TEXT
) TO quant_app;
GRANT EXECUTE ON FUNCTION verify_agent_decision_log_chain() TO quant_app;
