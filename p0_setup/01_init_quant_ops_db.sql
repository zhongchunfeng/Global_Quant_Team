-- P0: 初始化 quant_ops 数据库与状态机表结构（幂等，可重复执行）
-- 用法（在 NUC 上通过 01_run_db_init.sh 执行，禁止硬编码密码）:
--   psql -v ON_ERROR_STOP=1 -v app_pass="$QUANT_DB_PASS" -f 01_init_quant_ops_db.sql

-- 1. 创建最小权限应用账号（幂等）
SELECT format('CREATE ROLE quant_app WITH LOGIN PASSWORD %L', :'app_pass')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'quant_app')\gexec

-- 2. 创建独立数据库 quant_ops（幂等）
SELECT 'CREATE DATABASE quant_ops OWNER quant_app'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'quant_ops')\gexec

\connect quant_ops

-- 确保 schema 权限正确
ALTER SCHEMA public OWNER TO quant_app;

-- 3. 策略生命周期状态机主表
CREATE TABLE IF NOT EXISTS strategy (
  strategy_id    TEXT PRIMARY KEY,
  magic          INT UNIQUE,
  symbols        TEXT[] NOT NULL DEFAULT '{}',
  stage          TEXT NOT NULL CHECK (stage IN
                  ('G0','G1','G2','G3','G4','G5','G6','G7','G8','G9')),
  version        INT  NOT NULL DEFAULT 1,
  capital_cap    NUMERIC,
  kill_criteria  JSONB NOT NULL DEFAULT '{}',
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 4. 关口交付物表
CREATE TABLE IF NOT EXISTS gate_artifact (
  strategy_id TEXT REFERENCES strategy(strategy_id) ON DELETE RESTRICT,
  stage       TEXT NOT NULL,
  kind        TEXT NOT NULL,
  git_commit  TEXT NOT NULL,
  author      TEXT NOT NULL,
  payload     JSONB NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (strategy_id, stage, kind)
);

-- 5. 不可篡改审计日志表（只追加）
CREATE TABLE IF NOT EXISTS audit_log (
  id          BIGSERIAL PRIMARY KEY,
  ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
  actor       TEXT NOT NULL,
  action      TEXT NOT NULL,
  strategy_id TEXT,
  detail      JSONB NOT NULL
);

-- 6. 跨境执行意图幂等表
CREATE TABLE IF NOT EXISTS exec_intent (
  intent_id   TEXT PRIMARY KEY,
  strategy_id TEXT REFERENCES strategy(strategy_id) ON DELETE RESTRICT,
  payload     JSONB NOT NULL,
  status      TEXT NOT NULL CHECK (status IN ('sent','filled','partial','rejected','expired')),
  broker_ret  JSONB,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 7. 香港执行桥账户快照表
CREATE TABLE IF NOT EXISTS account_snapshot (
  ts           TIMESTAMPTZ PRIMARY KEY,
  equity       NUMERIC NOT NULL,
  margin_level NUMERIC NOT NULL,
  positions    JSONB NOT NULL,
  bridge_state TEXT NOT NULL CHECK (bridge_state IN ('Normal','Degraded','Frozen'))
);

-- 8. 最小特权：回收应用账号对审计日志的修改与删除权限
GRANT SELECT, INSERT, UPDATE ON strategy, gate_artifact, exec_intent, account_snapshot TO quant_app;
GRANT SELECT, INSERT ON audit_log TO quant_app;
GRANT USAGE, SELECT ON SEQUENCE audit_log_id_seq TO quant_app;
REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM quant_app;
