"""quant_ops PostgreSQL 只读遥测、今日新闻情报聚合与队列安全入队层。"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any

from config import Settings
from job_runner import redact_line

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
      'wf11_last_review', (SELECT to_char(max(ts) AT TIME ZONE 'Asia/Shanghai', 'MM-DD HH24:MI') FROM agent_decision_log WHERE workflow_id = 'WF-11' OR (workflow_id = 'WF-10' AND ref_id LIKE 'univ_%')),
      'wf11_active_symbols', (SELECT count(*) FROM symbol_registry WHERE ingest_enabled = true AND status <> 'disabled'),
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
        raise RuntimeError("无法读取自动化编排状态汇总")
    l0_sql = """
    SELECT json_build_object(
      'wf10_last_sync', (SELECT to_char(max(observed_at) AT TIME ZONE 'Asia/Shanghai', 'MM-DD HH24:MI') FROM global_risk_snapshot_log),
      'wf10_regime', coalesce((SELECT regime FROM global_risk_snapshot_log ORDER BY observed_at DESC LIMIT 1), 'N/A')
    )::text;
    """
    try:
        l0_meta = run_psql_json(settings, l0_sql)
        if isinstance(l0_meta, dict):
            data["wf10_last_sync"] = l0_meta.get("wf10_last_sync")
            data["wf10_regime"] = l0_meta.get("wf10_regime", "N/A")
        else:
            data.setdefault("wf10_last_sync", None)
            data.setdefault("wf10_regime", "N/A")
    except Exception:
        data.setdefault("wf10_last_sync", None)
        data.setdefault("wf10_regime", "N/A")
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


def fetch_l0_db_summary(settings: Settings) -> dict[str, Any]:
    """查询 L0 全球风险历史表与只追加快照留档表的汇总状态（未建表时安全降级）。"""
    sql = """
    WITH hist_meta AS (
      SELECT
        count(*)::int AS total_days,
        min(ref_date)::text AS min_date,
        max(ref_date)::text AS max_date,
        count(*) FILTER (WHERE regime = 'NORMAL')::int AS normal_days,
        count(*) FILTER (WHERE regime = 'FRAGILE')::int AS fragile_days,
        count(*) FILTER (WHERE regime = 'STRESS')::int AS stress_days,
        count(*) FILTER (WHERE regime = 'CRISIS')::int AS crisis_days
      FROM global_risk_regime_history
      WHERE model_version = 'causal_v1'
    ),
    latest_hist AS (
      SELECT row_to_json(t) AS row_data FROM (
        SELECT ref_date::text, release_time::text, regime,
               composite_stress_score::float8, stress_slope_5d::float8,
               global_position_scale::float8, spy_ewma_es_975_pct::float8,
               vix::float8, vix_term_ratio::float8, skew::float8, move::float8,
               hy_oas_pct::float8, fed_net_liq_bn::float8, fed_net_liq_4w_chg_pct::float8,
               absorption_ratio_pct::float8, carry_unwind_score::float8,
               bucket_scales, snapshot_hash
        FROM global_risk_regime_history
        WHERE model_version = 'causal_v1'
        ORDER BY ref_date DESC
        LIMIT 1
      ) t
    ),
    latest_snap AS (
      SELECT row_to_json(s) AS snap_data FROM (
        SELECT id, observed_at::text, snapshot_hash, data_trust_status,
               regime, prev_regime, regime_changed,
               composite_stress_score::float8, stress_slope_5d::float8,
               global_position_scale::float8, trading_halt_recommended,
               halt_reasons, bucket_risk_gates, symbol_overrides, trigger_source
        FROM global_risk_snapshot_log
        ORDER BY observed_at DESC, id DESC
        LIMIT 1
      ) s
    ),
    snap_meta AS (
      SELECT
        count(*)::int AS total_snapshots,
        count(*) FILTER (WHERE regime_changed)::int AS regime_transitions
      FROM global_risk_snapshot_log
    ),
    latest_model_kpi AS (
      SELECT kpi_metrics
      FROM global_risk_model_snapshots
      ORDER BY observed_at DESC, id DESC
      LIMIT 1
    )
    SELECT json_build_object(
      'tables_ready', true,
      'history_meta', (SELECT row_to_json(hist_meta) FROM hist_meta),
      'latest_history', (SELECT row_data FROM latest_hist),
      'snapshot_meta', (SELECT row_to_json(snap_meta) FROM snap_meta),
      'latest_snapshot', (SELECT snap_data FROM latest_snap),
      'latest_model_kpi', (SELECT kpi_metrics FROM latest_model_kpi)
    )::text;
    """
    try:
        return run_psql_json(settings, sql)
    except Exception as exc:
        return {
            "tables_ready": False,
            "error": redact_line(str(exc)),
            "history_meta": {"total_days": 0, "min_date": None, "max_date": None, "normal_days": 0, "fragile_days": 0, "stress_days": 0, "crisis_days": 0},
            "latest_history": None,
            "snapshot_meta": {"total_snapshots": 0, "regime_transitions": 0},
            "latest_snapshot": None,
        }


def fetch_l0_regime_history(
    settings: Settings,
    days: int = 180,
    regime: str = "ALL",
    start_date: str = "",
    end_date: str = "",
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    """分页查询 L0 全球风险日频因果历史序列并返回走势图采样点。"""
    import re

    conds = ["model_version = 'causal_v1'"]
    reg_clean = (regime or "ALL").strip().upper()
    if reg_clean in ("NORMAL", "FRAGILE", "STRESS", "CRISIS"):
        conds.append(f"regime = '{reg_clean}'")

    date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    if start_date and date_re.match(start_date.strip()):
        conds.append(f"ref_date >= DATE '{start_date.strip()}'")
    if end_date and date_re.match(end_date.strip()):
        conds.append(f"ref_date <= DATE '{end_date.strip()}'")

    if not start_date and not end_date and 1 <= days < 2500:
        conds.append(
            f"ref_date >= COALESCE((SELECT max(ref_date) FROM global_risk_regime_history WHERE model_version='causal_v1'), CURRENT_DATE) - INTERVAL '{int(days)} days'"
        )

    where_sql = " AND ".join(conds)
    lim = max(1, min(int(limit), 2500))
    off = max(0, int(offset))

    sql = f"""
    WITH filtered AS (
      SELECT
        ref_date::text AS ref_date,
        to_char(release_time AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI') || ' UTC' AS release_time,
        regime,
        composite_stress_score::float8 AS composite_stress_score,
        stress_slope_5d::float8 AS stress_slope_5d,
        global_position_scale::float8 AS global_position_scale,
        spy_ewma_es_975_pct::float8 AS spy_ewma_es_975_pct,
        vix::float8 AS vix,
        vix_term_ratio::float8 AS vix_term_ratio,
        skew::float8 AS skew,
        move::float8 AS move,
        hy_oas_pct::float8 AS hy_oas_pct,
        fed_net_liq_bn::float8 AS fed_net_liq_bn,
        fed_net_liq_4w_chg_pct::float8 AS fed_net_liq_4w_chg_pct,
        absorption_ratio_pct::float8 AS absorption_ratio_pct,
        carry_unwind_score::float8 AS carry_unwind_score,
        simm_squeeze_score::float8 AS simm_squeeze_score,
        bucket_scales,
        snapshot_hash
      FROM global_risk_regime_history
      WHERE {where_sql}
    ),
    paged AS (
      SELECT * FROM filtered ORDER BY ref_date DESC LIMIT {lim} OFFSET {off}
    ),
    chart_pts AS (
      SELECT ref_date, regime, composite_stress_score, global_position_scale, vix_term_ratio, move, hy_oas_pct
      FROM filtered
      ORDER BY ref_date ASC
    )
    SELECT json_build_object(
      'total', (SELECT count(*)::int FROM filtered),
      'rows', COALESCE((SELECT json_agg(row_to_json(paged) ORDER BY paged.ref_date DESC) FROM paged), '[]'::json),
      'chart_series', COALESCE((SELECT json_agg(row_to_json(chart_pts) ORDER BY chart_pts.ref_date ASC) FROM chart_pts), '[]'::json)
    )::text;
    """
    try:
        return run_psql_json(settings, sql)
    except Exception as exc:
        return {"total": 0, "rows": [], "chart_series": [], "error": redact_line(str(exc))}


def fetch_l0_snapshot_logs(settings: Settings, limit: int = 100) -> dict[str, Any]:
    """查询 CISA 只追加防篡改实盘快照留档记录。"""
    lim = max(1, min(int(limit), 500))
    sql = f"""
    WITH snaps AS (
      SELECT
        id,
        to_char(observed_at AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI:SS') AS observed_cst,
        snapshot_hash,
        data_trust_status,
        regime,
        prev_regime,
        regime_changed,
        composite_stress_score::float8 AS composite_stress_score,
        stress_slope_5d::float8 AS stress_slope_5d,
        global_position_scale::float8 AS global_position_scale,
        trading_halt_recommended,
        halt_reasons,
        bucket_risk_gates,
        symbol_overrides,
        trigger_source
      FROM global_risk_snapshot_log
      ORDER BY observed_at DESC, id DESC
      LIMIT {lim}
    )
    SELECT json_build_object(
      'total', (SELECT count(*)::int FROM global_risk_snapshot_log),
      'snapshots', COALESCE((SELECT json_agg(row_to_json(snaps) ORDER BY snaps.id DESC) FROM snaps), '[]'::json)
    )::text;
    """
    try:
        return run_psql_json(settings, sql)
    except Exception as exc:
        return {"total": 0, "snapshots": [], "error": redact_line(str(exc))}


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


def fetch_risk_model_snapshots(settings: Settings, limit: int = 50) -> dict[str, Any]:
    """轻量列出 V4.0 全量风险模型只追加快照元信息（不拉取大 JSONB 载荷）。"""
    lim = max(1, min(int(limit), 200))
    sql = f"""
    WITH items AS (
      SELECT
        id,
        to_char(observed_at AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI:SS') AS observed_cst,
        observed_at::text AS observed_at,
        schema_version,
        snapshot_hash,
        data_mode,
        data_trust_status,
        regime,
        composite_stress_score::float8 AS composite_stress_score,
        stress_slope_5d::float8 AS stress_slope_5d,
        global_position_scale::float8 AS global_position_scale,
        trading_halt_recommended,
        jsonb_array_length(COALESCE(tail_risks, '[]'::jsonb))::int AS vertex_count,
        jsonb_array_length(COALESCE(credit_watchlist, '[]'::jsonb))::int AS watchlist_count,
        trigger_source
      FROM global_risk_model_snapshots
      ORDER BY observed_at DESC, id DESC
      LIMIT {lim}
    )
    SELECT json_build_object(
      'tables_ready', true,
      'total', (SELECT count(*)::int FROM global_risk_model_snapshots),
      'snapshots', COALESCE((SELECT json_agg(row_to_json(items) ORDER BY items.id DESC) FROM items), '[]'::json)
    )::text;
    """
    try:
        return run_psql_json(settings, sql)
    except Exception as exc:
        return {"tables_ready": False, "total": 0, "snapshots": [], "error": redact_line(str(exc))}


def fetch_risk_model_snapshot_detail(settings: Settings, snapshot_id: int | None = None) -> dict[str, Any] | None:
    """按 ID（或最新一条）读取完整 V4.0 风险数据模型只追加快照载荷。"""
    where_clause = f"WHERE id = {int(snapshot_id)}" if (snapshot_id is not None and int(snapshot_id) > 0) else ""
    sql = f"""
    SELECT row_to_json(t)::text FROM (
      SELECT
        id,
        to_char(observed_at AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI:SS') AS observed_cst,
        observed_at::text AS observed_at,
        schema_version,
        snapshot_hash,
        data_mode,
        data_trust_status,
        regime,
        composite_stress_score::float8 AS composite_stress_score,
        stress_slope_5d::float8 AS stress_slope_5d,
        global_position_scale::float8 AS global_position_scale,
        trading_halt_recommended,
        halt_reasons,
        kpi_metrics,
        bucket_risk_gates,
        symbol_overrides,
        tail_risks,
        stylized_facts,
        contagion_summary,
        credit_liquidity,
        credit_watchlist,
        portfolio_sandbox,
        governance_meta,
        seat_digests,
        trigger_source
      FROM global_risk_model_snapshots
      {where_clause}
      ORDER BY observed_at DESC, id DESC
      LIMIT 1
    ) t;
    """
    try:
        res = run_psql_json(settings, sql)
        return res if isinstance(res, dict) and res.get("id") else None
    except Exception:
        return None


def fetch_risk_vertex_history(settings: Settings, symbol: str, days: int = 180) -> dict[str, Any]:
    """查询单个全球风险顶点在 global_risk_vertex_history 中的日频尾部风险演化序列。"""
    import re

    sym = (symbol or "").strip().upper()
    if not re.match(r"^[A-Z0-9.\-]{1,12}$", sym):
        raise ValueError(f"非法风险顶点代码: {symbol}")
    lim_days = max(1, min(int(days), 2500))
    sql = f"""
    WITH rows_q AS (
      SELECT
        ref_date::text AS ref_date,
        symbol,
        asset_name,
        category,
        asset_bucket,
        liquidity_horizon_days,
        cond_volatility_1d::float8 AS cond_volatility_1d,
        ewma_es_975::float8 AS ewma_es_975,
        garch_evt_es_975::float8 AS garch_evt_es_975,
        tail_gap_bps::float8 AS tail_gap_bps,
        frtb_lh_es_975::float8 AS frtb_lh_es_975,
        gpd_xi::float8 AS gpd_xi,
        skewness::float8 AS skewness,
        excess_kurtosis::float8 AS excess_kurtosis,
        hill_tail_index::float8 AS hill_tail_index,
        leverage_corr::float8 AS leverage_corr,
        model_status,
        snapshot_hash
      FROM global_risk_vertex_history
      WHERE symbol = '{sym}'
        AND ref_date >= CURRENT_DATE - INTERVAL '{lim_days} days'
      ORDER BY ref_date ASC
    )
    SELECT json_build_object(
      'symbol', '{sym}',
      'count', (SELECT count(*)::int FROM rows_q),
      'rows', COALESCE((SELECT json_agg(row_to_json(rows_q) ORDER BY rows_q.ref_date ASC) FROM rows_q), '[]'::json)
    )::text;
    """
    try:
        return run_psql_json(settings, sql)
    except Exception as exc:
        return {"symbol": sym, "count": 0, "rows": [], "error": redact_line(str(exc))}


def _empty_p4_summary(error: str | None = None) -> dict[str, Any]:
    res: dict[str, Any] = {
        "p4_ready": False,
        "portfolio_risk_states": [],
        "recent_intents": [],
        "recent_deals": [],
        "tca_summary": {
            "deal_count": 0,
            "avg_slippage_points": None,
            "total_swap": 0.0,
            "total_commission": 0.0,
            "total_profit": 0.0,
        },
        "recent_reconciles": [],
    }
    if error:
        res["error"] = error
    return res


def fetch_p4_execution_summary(settings: Settings, limit: int = 30) -> dict[str, Any]:
    """纯只读聚合 P4 执行闭环表（缺表或缺 P4 扩展列时优雅降级，不抛异常）。"""
    safe_limit = max(1, min(int(limit), 100))
    # 先用元数据探针确认 P4 表与 exec_intent 扩展列存在，避免 PG 解析期直接报 relation does not exist
    probe_sql = """
    SELECT json_build_object(
      'p4_ready',
      (
        to_regclass('public.execution_deals') IS NOT NULL
        AND to_regclass('public.portfolio_risk_state') IS NOT NULL
        AND to_regclass('public.reconcile_audit') IS NOT NULL
        AND to_regclass('public.exec_intent') IS NOT NULL
        AND EXISTS (
          SELECT 1
          FROM information_schema.columns
          WHERE table_schema = 'public'
            AND table_name = 'exec_intent'
            AND column_name = 'magic'
        )
      )
    )::text;
    """
    try:
        probe = run_psql_json(settings, probe_sql)
        if not isinstance(probe, dict) or not probe.get("p4_ready"):
            return _empty_p4_summary()

        # 仅选取最小只读展示列，刻意排除 l1_check/l2_check/drift_detail 内部明细 JSON
        agg_sql = f"""
        WITH risk_q AS (
          SELECT
            scope_key,
            status,
            current_dd_pct::float8 AS current_dd_pct,
            hwm_equity::float8 AS hwm_equity,
            day_start_equity::float8 AS day_start_equity,
            day_anchor_date::text AS day_anchor_date,
            reason,
            updated_at::text AS updated_at
          FROM portfolio_risk_state
          ORDER BY CASE WHEN scope_key = 'PORTFOLIO' THEN 0 ELSE 1 END, scope_key ASC
          LIMIT {safe_limit}
        ),
        intents_q AS (
          SELECT
            intent_id,
            strategy_id,
            magic,
            symbol,
            timeframe,
            bar_time::text AS bar_time,
            action,
            target_direction,
            target_lots::float8 AS target_lots,
            sl_points::float8 AS sl_points,
            tp_points::float8 AS tp_points,
            expected_price::float8 AS expected_price,
            status,
            trace_id,
            created_at::text AS created_at,
            updated_at::text AS updated_at
          FROM exec_intent
          ORDER BY created_at DESC, intent_id DESC
          LIMIT {safe_limit}
        ),
        deals_q AS (
          SELECT
            deal_ticket::text AS deal_ticket,
            order_ticket::text AS order_ticket,
            position_ticket::text AS position_ticket,
            intent_id,
            strategy_id,
            magic,
            symbol,
            side,
            entry_type,
            volume::float8 AS volume,
            expected_price::float8 AS expected_price,
            exec_price::float8 AS exec_price,
            slippage_points::float8 AS slippage_points,
            commission::float8 AS commission,
            swap::float8 AS swap,
            profit::float8 AS profit,
            deal_time::text AS deal_time
          FROM execution_deals
          ORDER BY deal_time DESC, deal_ticket DESC
          LIMIT {safe_limit}
        ),
        tca_q AS (
          SELECT
            count(*)::int AS deal_count,
            round(avg(slippage_points)::numeric, 4)::float8 AS avg_slippage_points,
            COALESCE(round(sum(swap)::numeric, 4), 0)::float8 AS total_swap,
            COALESCE(round(sum(commission)::numeric, 4), 0)::float8 AS total_commission,
            COALESCE(round(sum(profit)::numeric, 4), 0)::float8 AS total_profit
          FROM deals_q
        ),
        rec_q AS (
          SELECT
            reconcile_id,
            ts::text AS ts,
            drift_count::int AS drift_count,
            naked_sl_count::int AS naked_sl_count,
            orphan_count::int AS orphan_count,
            auto_action,
            resolved
          FROM reconcile_audit
          ORDER BY ts DESC, reconcile_id DESC
          LIMIT {safe_limit}
        )
        SELECT json_build_object(
          'p4_ready', true,
          'portfolio_risk_states', COALESCE((SELECT json_agg(row_to_json(risk_q) ORDER BY CASE WHEN risk_q.scope_key = 'PORTFOLIO' THEN 0 ELSE 1 END, risk_q.scope_key ASC) FROM risk_q), '[]'::json),
          'recent_intents', COALESCE((SELECT json_agg(row_to_json(intents_q) ORDER BY intents_q.created_at::timestamptz DESC, intents_q.intent_id DESC) FROM intents_q), '[]'::json),
          'recent_deals', COALESCE((SELECT json_agg(row_to_json(deals_q) ORDER BY deals_q.deal_time::timestamptz DESC, deals_q.deal_ticket::bigint DESC) FROM deals_q), '[]'::json),
          'tca_summary', (SELECT row_to_json(tca_q) FROM tca_q),
          'recent_reconciles', COALESCE((SELECT json_agg(row_to_json(rec_q) ORDER BY rec_q.ts::timestamptz DESC, rec_q.reconcile_id DESC) FROM rec_q), '[]'::json)
        )::text;
        """
        data = run_psql_json(settings, agg_sql)
        if not isinstance(data, dict):
            return _empty_p4_summary()
        return {
            "p4_ready": True,
            "portfolio_risk_states": list(data.get("portfolio_risk_states") or []),
            "recent_intents": list(data.get("recent_intents") or []),
            "recent_deals": list(data.get("recent_deals") or []),
            "tca_summary": data.get("tca_summary") or _empty_p4_summary()["tca_summary"],
            "recent_reconciles": list(data.get("recent_reconciles") or []),
        }
    except Exception as exc:
        return _empty_p4_summary(error=redact_line(str(exc)))
