"""quant_ops PostgreSQL 只读遥测、今日新闻情报聚合与队列安全入队层。"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any

from config import Settings

CST = timezone(timedelta(hours=8))


def _to_hex(text: str) -> str:
    return text.encode("utf-8").hex()


def run_psql_json(settings: Settings, sql: str) -> Any:
    """支持容器直连 (QUANT_PG_HOST) 与宿主机 docker exec 双模查询。"""
    if settings.pg_host:
        cmd = [
            "psql",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            settings.pg_host,
            "-p",
            settings.pg_port,
            "-U",
            settings.pg_user,
            "-d",
            settings.pg_db,
            "-t",
            "-A",
            "-c",
            sql,
        ]
    else:
        pg_user = subprocess.run(
            ["docker", "exec", settings.pg_container, "printenv", "POSTGRES_USER"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        cmd = [
            "docker",
            "exec",
            "-i",
            settings.pg_container,
            "psql",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            pg_user,
            "-d",
            settings.pg_db,
            "-t",
            "-A",
            "-c",
            sql,
        ]

    res = subprocess.run(cmd, capture_output=True, text=True, env=os.environ.copy())
    if res.returncode != 0:
        raise RuntimeError(f"psql 查询失败 (exit {res.returncode}): {res.stderr.strip()}")
    raw = res.stdout.strip()
    return json.loads(raw) if raw else None


def fetch_overview_daily(settings: Settings, date_cst: str | None = None) -> dict[str, Any]:
    """V3 首页数据：聚焦当日获取到的宏观新闻、禁交窗、PM 运营日结与智能体最新情报流。"""
    target_date = date_cst or datetime.now(CST).strftime("%Y-%m-%d")
    d_hex = _to_hex(target_date)

    sql = f"""
    WITH target AS (
      SELECT convert_from(decode('{d_hex}', 'hex'), 'UTF8')::date AS dt
    ),
    adl_exists AS (
      SELECT to_regclass('public.agent_decision_log') IS NOT NULL AS ok
    ),
    macro_events AS (
      SELECT coalesce(json_agg(json_build_object(
        'event_id', be.event_id,
        'symbol', be.symbol,
        'event_name', be.event_name,
        'impact', be.impact,
        'start_cst', to_char(be.start_ts AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI'),
        'end_cst', to_char(be.end_ts AT TIME ZONE 'Asia/Shanghai', 'HH24:MI'),
        'start_utc', to_char(be.start_ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI"Z"'),
        'source_agent', be.source_agent
      ) ORDER BY be.start_ts ASC), '[]'::json) AS items
      FROM blackout_events be, target
      WHERE (be.start_ts AT TIME ZONE 'Asia/Shanghai')::date BETWEEN target.dt AND target.dt + 1
         OR (be.created_at AT TIME ZONE 'Asia/Shanghai')::date = target.dt
    ),
    latest_snap AS (
      SELECT json_build_object(
        'equity', (SELECT equity FROM account_snapshot ORDER BY ts DESC LIMIT 1),
        'margin_level', (SELECT margin_level FROM account_snapshot ORDER BY ts DESC LIMIT 1),
        'bridge_state', (SELECT bridge_state FROM account_snapshot ORDER BY ts DESC LIMIT 1),
        'latest_ts_cst', (SELECT to_char(ts AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI:SS') FROM account_snapshot ORDER BY ts DESC LIMIT 1),
        'hb_24h', (SELECT count(*) FROM account_snapshot WHERE ts >= now() - interval '24 hours'),
        'normal_24h', (SELECT count(*) FROM account_snapshot WHERE ts >= now() - interval '24 hours' AND bridge_state = 'Normal')
      ) AS snap
    ),
    latest_pm_audit AS (
      SELECT json_build_object(
        'ts_cst', to_char(al.ts AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI'),
        'trace_id', coalesce(al.detail->>'trace_id', 'audit#' || al.id::text),
        'report', coalesce(al.detail->>'report', al.detail->>'message', al.detail::text)
      ) AS item
      FROM audit_log al
      WHERE al.action = 'WF-04_DAILY_REPORT'
      ORDER BY al.id DESC
      LIMIT 1
    ),
    daily_audit_feed AS (
      SELECT coalesce(json_agg(json_build_object(
        'id', al.id,
        'ts_cst', to_char(al.ts AT TIME ZONE 'Asia/Shanghai', 'HH24:MI'),
        'date_cst', to_char(al.ts AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD'),
        'actor', al.actor,
        'action', al.action,
        'strategy_id', al.strategy_id,
        'trace_id', al.detail->>'trace_id',
        'summary', left(coalesce(al.detail->>'message', al.detail->>'reason', al.detail::text), 180)
      ) ORDER BY al.id DESC), '[]'::json) AS items
      FROM (
        SELECT * FROM audit_log
        ORDER BY id DESC
        LIMIT 15
      ) al
    ),
    daily_jobs AS (
      SELECT coalesce(json_agg(json_build_object(
        'job_id', rq.job_id,
        'strategy_id', rq.strategy_id,
        'target_agent', rq.target_agent,
        'stage', rq.stage,
        'status', rq.status,
        'updated_cst', to_char(rq.updated_at AT TIME ZONE 'Asia/Shanghai', 'MM-DD HH24:MI'),
        'reply_preview', left(coalesce(rq.result->>'reply', rq.last_error, ''), 180)
      ) ORDER BY rq.updated_at DESC), '[]'::json) AS items
      FROM (
        SELECT * FROM research_queue
        ORDER BY updated_at DESC
        LIMIT 8
      ) rq
    )
    SELECT json_build_object(
      'date_cst', (SELECT to_char(dt, 'YYYY-MM-DD') FROM target),
      'adl_initialized', (SELECT ok FROM adl_exists),
      'macro_events', (SELECT items FROM macro_events),
      'account', (SELECT snap FROM latest_snap),
      'pm_briefing', (SELECT item FROM latest_pm_audit),
      'audit_feed', (SELECT items FROM daily_audit_feed),
      'research_feed', (SELECT items FROM daily_jobs),
      'total_bars', (SELECT count(*) FROM market_bars),
      'pending_g4_count', (SELECT count(*) FROM strategy WHERE stage IN ('G3', 'G4')),
      'pending_g4_top', (SELECT strategy_id FROM strategy WHERE stage IN ('G3', 'G4') ORDER BY updated_at DESC LIMIT 1),
      'queue_pending', (SELECT count(*) FROM research_queue WHERE status IN ('queued', 'running'))
    )::text;
    """
    data = run_psql_json(settings, sql)
    if not isinstance(data, dict):
        raise RuntimeError("无法获取今日总览数据")

    # 若 agent_decision_log 已初始化，补充黑匣子实时计数、链尾哈希与当日智能体决策流
    adl_summary: dict[str, Any] = {
        "total_rows": 0,
        "today_rows": 0,
        "tail_hash": "",
        "chain_breaks": 0,
        "recent_decisions": [],
    }
    if data.get("adl_initialized"):
        adl_sql = f"""
        WITH target AS (
          SELECT convert_from(decode('{d_hex}', 'hex'), 'UTF8')::date AS dt
        )
        SELECT json_build_object(
          'total_rows', (SELECT count(*) FROM agent_decision_log),
          'today_rows', (SELECT count(*) FROM agent_decision_log, target WHERE (ts AT TIME ZONE 'Asia/Shanghai')::date = target.dt),
          'tail_hash', coalesce((SELECT left(record_hash, 12) FROM agent_decision_log ORDER BY id DESC LIMIT 1), ''),
          'chain_breaks', (SELECT count(*) FROM verify_agent_decision_log_chain()),
          'recent_decisions', (
            SELECT coalesce(json_agg(json_build_object(
              'id', a.id,
              'ts_cst', to_char(a.ts AT TIME ZONE 'Asia/Shanghai', 'MM-DD HH24:MI'),
              'trace_id', a.trace_id,
              'workflow_id', a.workflow_id,
              'ref_id', a.ref_id,
              'actor', a.actor,
              'defense_line', a.defense_line,
              'model_id', a.model_id,
              'veto_flag', a.veto_flag,
              'hitl_status', a.hitl_status,
              'output_preview', left(regexp_replace(a.output_text, E'[\\r\\n]+', ' ', 'g'), 160)
            ) ORDER BY a.id DESC), '[]'::json)
            FROM (SELECT * FROM agent_decision_log ORDER BY id DESC LIMIT 12) a
          )
        )::text;
        """
        adl_data = run_psql_json(settings, adl_sql)
        if isinstance(adl_data, dict):
            adl_summary = adl_data

    data["blackbox"] = adl_summary
    return data


def fetch_n8n_and_strategies(settings: Settings) -> dict[str, Any]:
    """为 n8n 编排拓扑页与各模块下拉框提供实时工作流状态和策略列表。"""
    sql = """
    SELECT json_build_object(
      'wf01_last_bar', (SELECT to_char(max(ingested_at) AT TIME ZONE 'Asia/Shanghai', 'MM-DD HH24:MI') FROM market_bars),
      'wf01_total_bars', (SELECT count(*) FROM market_bars),
      'wf02_last_sync', (SELECT to_char(max(ts) AT TIME ZONE 'Asia/Shanghai', 'MM-DD HH24:MI') FROM audit_log WHERE action = 'WF-02_BLACKOUT_SYNC'),
      'wf02_active_events', (SELECT count(*) FROM blackout_events WHERE end_ts >= now()),
      'wf04_last_report', (SELECT to_char(max(ts) AT TIME ZONE 'Asia/Shanghai', 'MM-DD HH24:MI') FROM audit_log WHERE action = 'WF-04_DAILY_REPORT'),
      'wf05_strategies_count', (SELECT count(*) FROM strategy),
      'wf06_last_ic', (SELECT to_char(max(ts) AT TIME ZONE 'Asia/Shanghai', 'MM-DD HH24:MI') FROM audit_log WHERE actor = 'ic_committee'),
      'wf07_last_hb', (SELECT to_char(max(ts) AT TIME ZONE 'Asia/Shanghai', 'MM-DD HH24:MI:SS') FROM account_snapshot),
      'wf07_state', coalesce((SELECT bridge_state FROM account_snapshot ORDER BY ts DESC LIMIT 1), 'Unknown'),
      'wf09_queued', (SELECT count(*) FROM research_queue WHERE status = 'queued'),
      'wf09_running', (SELECT count(*) FROM research_queue WHERE status = 'running'),
      'wf09_done', (SELECT count(*) FROM research_queue WHERE status = 'done'),
      'wf09_failed', (SELECT count(*) FROM research_queue WHERE status = 'failed'),
      'strategies', (
        SELECT coalesce(json_agg(json_build_object(
          'strategy_id', s.strategy_id,
          'stage', s.stage,
          'symbols', s.symbols,
          'updated_at', to_char(s.updated_at AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI')
        ) ORDER BY s.updated_at DESC), '[]'::json)
        FROM (SELECT * FROM strategy ORDER BY updated_at DESC LIMIT 30) s
      ),
      'symbols', (
        SELECT coalesce(json_agg(symbol ORDER BY symbol), '[]'::json)
        FROM symbol_registry
        WHERE ingest_enabled = true
      )
    )::text;
    """
    data = run_psql_json(settings, sql)
    if not isinstance(data, dict):
        raise RuntimeError("无法读取 n8n 状态汇总")
    return data


def enqueue_wf09_job(
    settings: Settings,
    strategy_id: str,
    target_agent: str,
    stage: str,
    task_text: str,
) -> dict[str, Any]:
    """安全通过 Hex 编码向 research_queue 投递 Mac 研究任务。"""
    job_id = f"job_web_{int(datetime.now(timezone.utc).timestamp())}"
    payload_hex = _to_hex(json.dumps({"task": task_text, "source": "web_console"}, ensure_ascii=False))
    jid_hex = _to_hex(job_id)
    sid_hex = _to_hex(strategy_id)
    agent_hex = _to_hex(target_agent)
    stage_hex = _to_hex(stage)

    sql = f"""
    WITH ins AS (
      INSERT INTO research_queue (job_id, strategy_id, target_agent, stage, payload)
      VALUES (
        convert_from(decode('{jid_hex}', 'hex'), 'UTF8'),
        convert_from(decode('{sid_hex}', 'hex'), 'UTF8'),
        convert_from(decode('{agent_hex}', 'hex'), 'UTF8'),
        convert_from(decode('{stage_hex}', 'hex'), 'UTF8'),
        convert_from(decode('{payload_hex}', 'hex'), 'UTF8')::jsonb
      )
      RETURNING job_id, strategy_id, target_agent, stage, status
    )
    SELECT json_build_object(
      'job_id', job_id,
      'strategy_id', strategy_id,
      'target_agent', target_agent,
      'stage', stage,
      'status', status
    )::text FROM ins;
    """
    return run_psql_json(settings, sql)


def record_ops_audit_log(
    settings: Settings,
    actor: str,
    action: str,
    detail: dict[str, Any],
    strategy_id: str | None = None,
) -> dict[str, Any]:
    """安全通过 Hex 编码向 quant_ops.audit_log 追加运维审计记录。"""
    actor_hex = _to_hex(actor)
    action_hex = _to_hex(action)
    detail_hex = _to_hex(json.dumps(detail, ensure_ascii=False))
    sid_expr = (
        f"convert_from(decode('{_to_hex(strategy_id)}', 'hex'), 'UTF8')"
        if strategy_id
        else "NULL"
    )
    sql = f"""
    WITH ins AS (
      INSERT INTO audit_log (actor, action, strategy_id, detail)
      VALUES (
        convert_from(decode('{actor_hex}', 'hex'), 'UTF8'),
        convert_from(decode('{action_hex}', 'hex'), 'UTF8'),
        {sid_expr},
        convert_from(decode('{detail_hex}', 'hex'), 'UTF8')::jsonb
      )
      RETURNING id, ts
    )
    SELECT json_build_object('id', id, 'ts', ts)::text FROM ins;
    """
    return run_psql_json(settings, sql)


def fetch_active_symbols(settings: Settings) -> list[str]:
    """从 symbol_registry 动态读取当前活跃品种清单；数据库不可达时安全回退默认双品种。"""
    fallback = ["XAUUSD-ECN", "NAS100."]
    sql = """
    SELECT coalesce(json_agg(symbol ORDER BY symbol), '[]'::json)::text
    FROM symbol_registry
    WHERE ingest_enabled = true AND status <> 'disabled';
    """
    try:
        rows = run_psql_json(settings, sql)
        if isinstance(rows, list):
            cleaned = [str(s).strip() for s in rows if str(s).strip()]
            if cleaned:
                return cleaned
    except Exception:
        pass
    return fallback
