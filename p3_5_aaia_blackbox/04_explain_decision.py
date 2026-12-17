#!/usr/bin/env python3
"""
P3.5 Task 5: 人类决策问询与全链路溯源解释器 (04_explain_decision.py)

核心职责：
当人类 CIO / 审计员询问“这项决策是如何、为什么做出来的？”时，本工具以 100% 只读方式
跨 7 张核心表收集全链路审计证据，现场用 Python hashlib.sha256 重算每条记录的防篡改哈希链，
执行导出前敏感信息脱敏门禁，生成一份可直接在 Obsidian 审阅的《决策溯源卷宗》(MD + JSON)。

设计红线（防“二次幻觉”）：
- 证据收集、时间线拼装、角色分歧对比与决定性因素提取 100% 由确定性 SQL + Python 完成
- 可选 --ai-summary 默认关闭；即使显式开启，也仅允许基于已验真的 JSON 证据包生成附带
  [log_id#X] / [oos_id#Y] 原文锚点的辅助解读，并标注为 TIER_4_AGENT_REPORT
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CST = timezone(timedelta(hours=8))

REDACT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"Bearer\s+[A-Za-z0-9._\-]{8,}", re.IGNORECASE), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}"), "sk-[REDACTED]"),
    (
        re.compile(
            r"(API_SERVER_KEY|OPENAI_API_KEY|DEEPSEEK_API_KEY|GEMINI_API_KEY|POSTGRES_PASSWORD)\s*[:=]\s*\S+",
            re.IGNORECASE,
        ),
        r"\1=[REDACTED]",
    ),
]


def to_hex(text: str) -> str:
    return text.encode("utf-8").hex()


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def redact_str(text: str) -> tuple[str, int]:
    hits = 0
    out = text
    for pat, repl in REDACT_PATTERNS:
        out, n = pat.subn(repl, out)
        hits += n
    return out, hits


def redact_obj(obj: Any) -> tuple[Any, int]:
    if isinstance(obj, str):
        return redact_str(obj)
    if isinstance(obj, list):
        total = 0
        out_list = []
        for item in obj:
            cleaned, n = redact_obj(item)
            total += n
            out_list.append(cleaned)
        return out_list, total
    if isinstance(obj, dict):
        total = 0
        out_dict = {}
        for k, v in obj.items():
            cleaned, n = redact_obj(v)
            total += n
            out_dict[k] = cleaned
        return out_dict, total
    return obj, 0


def get_pg_user(container: str) -> str:
    if os.environ.get("QUANT_PG_HOST"):
        return os.environ.get("QUANT_PG_USER", "quant_app").strip()
    res = subprocess.run(
        ["docker", "exec", container, "printenv", "POSTGRES_USER"],
        capture_output=True,
        text=True,
        check=True,
    )
    user = res.stdout.strip()
    if not user:
        raise RuntimeError(f"无法读取容器 {container} 的 POSTGRES_USER")
    return user


def query_json(container: str, pg_user: str, sql: str) -> Any:
    pg_host = os.environ.get("QUANT_PG_HOST", "").strip()
    pg_port = os.environ.get("QUANT_PG_PORT", "5432").strip()
    pg_db = os.environ.get("QUANT_PG_DB", "quant_ops").strip()
    if pg_host:
        cmd = ["psql", "-v", "ON_ERROR_STOP=1", "-h", pg_host, "-p", pg_port, "-U", pg_user, "-d", pg_db, "-t", "-A", "-c", sql]
    else:
        cmd = ["docker", "exec", "-i", container, "psql", "-v", "ON_ERROR_STOP=1", "-U", pg_user, "-d", pg_db, "-t", "-A", "-c", sql]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    raw = res.stdout.strip()
    return json.loads(raw) if raw else None


def compute_canonical_record_hash(row: dict[str, Any]) -> str:
    parts = [
        "adl-v1",
        row.get("prev_hash") or "",
        row.get("ts_utc_canon") or "",
        row.get("trace_id") or "",
        row.get("workflow_id") or "",
        row.get("ref_id") or "",
        row.get("actor") or "",
        row.get("defense_line") or "",
        row.get("evidence_tier") or "",
        row.get("model_provider") or "",
        row.get("model_id") or "",
        row.get("temperature_canon") or "",
        row.get("latency_ms_canon") or "",
        row.get("token_usage_canon") or "{}",
        sha256_hex(row.get("input_snapshot_canon") or "{}"),
        row.get("input_sha256") or "",
        sha256_hex(row.get("reasoning_text") or ""),
        sha256_hex(row.get("output_text") or ""),
        row.get("output_sha256") or "",
        row.get("verdict_canon") or "{}",
        row.get("veto_flag_canon") or "",
        row.get("hitl_required_canon") or "false",
        row.get("hitl_status") or "not_required",
    ]
    return sha256_hex("|".join(parts))


def verify_row_hash(row: dict[str, Any]) -> dict[str, Any]:
    expected_prev = row.get("predecessor_record_hash") or "GENESIS"
    actual_prev = row.get("prev_hash") or ""
    recalc = compute_canonical_record_hash(row)
    actual_hash = row.get("record_hash") or ""

    if actual_prev != expected_prev:
        return {
            "status": "TAMPER_ALERT",
            "detail": f"BROKEN_PREV_LINK (expected={expected_prev[:12]}, actual={actual_prev[:12]})",
        }
    if actual_hash != recalc:
        return {
            "status": "TAMPER_ALERT",
            "detail": f"HASH_MISMATCH (expected={recalc[:12]}, actual={actual_hash[:12]})",
        }
    return {
        "status": "HASH_VERIFIED",
        "detail": f"{actual_prev[:10]} -> {actual_hash[:12]}",
    }


def build_filter_clause(args: argparse.Namespace) -> tuple[str, str]:
    clauses: list[str] = []
    desc_parts: list[str] = []

    if args.strategy_id:
        h = to_hex(args.strategy_id)
        clauses.append(
            f"(ref_id = convert_from(decode('{h}', 'hex'), 'UTF8') "
            f"OR input_snapshot->>'strategy_id' = convert_from(decode('{h}', 'hex'), 'UTF8'))"
        )
        desc_parts.append(f"strategy_id={args.strategy_id}")

    if args.trace_id:
        h = to_hex(args.trace_id)
        clauses.append(f"trace_id = convert_from(decode('{h}', 'hex'), 'UTF8')")
        desc_parts.append(f"trace_id={args.trace_id}")

    if args.job_id:
        h = to_hex(args.job_id)
        clauses.append(
            f"(ref_id = convert_from(decode('{h}', 'hex'), 'UTF8') "
            f"OR input_snapshot->>'job_id' = convert_from(decode('{h}', 'hex'), 'UTF8') "
            f"OR verdict->>'job_id' = convert_from(decode('{h}', 'hex'), 'UTF8'))"
        )
        desc_parts.append(f"job_id={args.job_id}")

    if args.date:
        h = to_hex(args.date)
        clauses.append(
            f"(ts AT TIME ZONE 'Asia/Shanghai')::date = convert_from(decode('{h}', 'hex'), 'UTF8')::date"
        )
        desc_parts.append(f"date_cst={args.date}")

    if args.window is not None:
        clauses.append(f"ts >= now() - interval '{int(args.window)} hours'")
        desc_parts.append(f"window={int(args.window)}h")

    if args.actor:
        h = to_hex(args.actor)
        clauses.append(f"actor = convert_from(decode('{h}', 'hex'), 'UTF8')")
        desc_parts.append(f"actor={args.actor}")

    if args.workflow:
        h = to_hex(args.workflow)
        clauses.append(f"workflow_id = convert_from(decode('{h}', 'hex'), 'UTF8')")
        desc_parts.append(f"workflow={args.workflow}")

    if not clauses:
        limit_traces = max(1, int(args.latest))
        clauses.append(
            f"trace_id IN (SELECT trace_id FROM (SELECT trace_id, max(id) AS max_id FROM agent_decision_log GROUP BY trace_id ORDER BY max_id DESC LIMIT {limit_traces}) lt)"
        )
        desc_parts.append(f"latest_traces={limit_traces}")

    return " AND ".join(clauses), ", ".join(desc_parts)


def collect_dossier_data(container: str, pg_user: str, args: argparse.Namespace) -> dict[str, Any]:
    where_sql, query_desc = build_filter_clause(args)

    # 额外为 strategy_id / job_id 显式锚定上下文（哪怕黑匣子尚无记录，仍可查出历史 Tier 1 证据）
    explicit_sid_sql = (
        f"SELECT convert_from(decode('{to_hex(args.strategy_id)}', 'hex'), 'UTF8') AS sid"
        if args.strategy_id
        else "SELECT NULL::text AS sid WHERE false"
    )
    explicit_jid_sql = (
        f"SELECT convert_from(decode('{to_hex(args.job_id)}', 'hex'), 'UTF8') AS jid"
        if args.job_id
        else "SELECT NULL::text AS jid WHERE false"
    )

    sql = f"""
    WITH matched_adl AS (
      SELECT
        a.*,
        (SELECT p.record_hash FROM agent_decision_log p WHERE p.id < a.id ORDER BY p.id DESC LIMIT 1) AS predecessor_record_hash
      FROM agent_decision_log a
      WHERE {where_sql}
      ORDER BY a.ts ASC, a.id ASC
      LIMIT {int(args.limit)}
    ),
    related_sids AS (
      SELECT DISTINCT sid FROM (
        {explicit_sid_sql}
        UNION
        SELECT ref_id FROM matched_adl WHERE ref_id NOT LIKE 'daily_%' AND ref_id NOT LIKE 'macro_%'
        UNION
        SELECT input_snapshot->>'strategy_id' FROM matched_adl WHERE input_snapshot ? 'strategy_id'
        UNION
        SELECT rq.strategy_id FROM research_queue rq WHERE rq.job_id IN ({explicit_jid_sql})
      ) u WHERE sid IS NOT NULL AND length(trim(sid)) > 0
    ),
    related_jids AS (
      SELECT DISTINCT jid FROM (
        {explicit_jid_sql}
        UNION
        SELECT input_snapshot->>'job_id' FROM matched_adl WHERE input_snapshot ? 'job_id'
        UNION
        SELECT verdict->>'job_id' FROM matched_adl WHERE verdict ? 'job_id'
      ) u WHERE jid IS NOT NULL AND length(trim(jid)) > 0
    ),
    time_bounds AS (
      SELECT
        coalesce(min(ts) - interval '24 hours', now() - interval '48 hours') AS min_ts,
        coalesce(max(ts) + interval '24 hours', now() + interval '24 hours') AS max_ts
      FROM matched_adl
    )
    SELECT json_build_object(
      'decision_logs', (
        SELECT coalesce(json_agg(json_build_object(
          'id', id,
          'ts_utc_canon', to_char(ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
          'ts_cst', to_char(ts AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI:SS.MS "+08:00"'),
          'trace_id', trace_id,
          'workflow_id', workflow_id,
          'ref_id', ref_id,
          'actor', actor,
          'defense_line', defense_line,
          'evidence_tier', evidence_tier,
          'model_provider', model_provider,
          'model_id', model_id,
          'temperature', temperature,
          'temperature_canon', coalesce(temperature::text, ''),
          'latency_ms', latency_ms,
          'latency_ms_canon', coalesce(latency_ms::text, ''),
          'token_usage', token_usage,
          'token_usage_canon', token_usage::text,
          'input_snapshot', input_snapshot,
          'input_snapshot_canon', input_snapshot::text,
          'input_sha256', input_sha256,
          'reasoning_text', reasoning_text,
          'output_text', output_text,
          'output_sha256', output_sha256,
          'verdict', verdict,
          'verdict_canon', verdict::text,
          'veto_flag', veto_flag,
          'veto_flag_canon', coalesce(veto_flag::text, ''),
          'hitl_required', hitl_required,
          'hitl_required_canon', hitl_required::text,
          'hitl_status', hitl_status,
          'prev_hash', prev_hash,
          'record_hash', record_hash,
          'predecessor_record_hash', predecessor_record_hash
        ) ORDER BY ts ASC, id ASC), '[]'::json)
        FROM matched_adl
      ),
      'strategies', (
        SELECT coalesce(json_agg(row_to_json(s) ORDER BY s.updated_at DESC), '[]'::json)
        FROM strategy s
        WHERE s.strategy_id IN (SELECT sid FROM related_sids)
      ),
      'oos_eval_logs', (
        SELECT coalesce(json_agg(json_build_object(
          'id', o.id,
          'strategy_id', o.strategy_id,
          'git_commit', o.git_commit,
          'is_sharpe', o.is_sharpe,
          'oos_sharpe', o.oos_sharpe,
          'oos_is_ratio', o.oos_is_ratio,
          'deflated_sharpe', o.deflated_sharpe,
          'passed', o.passed,
          'detail', o.detail,
          'evaluated_at_cst', to_char(o.evaluated_at AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI:SS "+08:00"'),
          'evaluated_at_utc', to_char(o.evaluated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
        ) ORDER BY o.id ASC), '[]'::json)
        FROM oos_eval_log o
        WHERE o.strategy_id IN (SELECT sid FROM related_sids)
      ),
      'gate_artifacts', (
        SELECT coalesce(json_agg(json_build_object(
          'strategy_id', ga.strategy_id,
          'stage', ga.stage,
          'kind', ga.kind,
          'git_commit', ga.git_commit,
          'author', ga.author,
          'created_at_cst', to_char(ga.created_at AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI:SS "+08:00"'),
          'created_at_utc', to_char(ga.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
        ) ORDER BY ga.created_at ASC), '[]'::json)
        FROM gate_artifact ga
        WHERE ga.strategy_id IN (SELECT sid FROM related_sids)
      ),
      'audit_logs', (
        SELECT coalesce(json_agg(json_build_object(
          'id', al.id,
          'ts_cst', to_char(al.ts AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI:SS "+08:00"'),
          'ts_utc', to_char(al.ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
          'actor', al.actor,
          'action', al.action,
          'strategy_id', al.strategy_id,
          'detail', al.detail
        ) ORDER BY al.id ASC), '[]'::json)
        FROM audit_log al
        WHERE al.strategy_id IN (SELECT sid FROM related_sids)
           OR (al.detail ? 'trace_id' AND al.detail->>'trace_id' IN (SELECT DISTINCT trace_id FROM matched_adl))
      ),
      'research_jobs', (
        SELECT coalesce(json_agg(json_build_object(
          'job_id', rq.job_id,
          'strategy_id', rq.strategy_id,
          'target_agent', rq.target_agent,
          'stage', rq.stage,
          'status', rq.status,
          'attempts', rq.attempts,
          'last_error', rq.last_error,
          'created_at_cst', to_char(rq.created_at AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI:SS "+08:00"'),
          'updated_at_cst', to_char(rq.updated_at AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI:SS "+08:00"')
        ) ORDER BY rq.created_at ASC), '[]'::json)
        FROM research_queue rq
        WHERE rq.job_id IN (SELECT jid FROM related_jids)
           OR rq.strategy_id IN (SELECT sid FROM related_sids)
      ),
      'blackout_events', (
        SELECT coalesce(json_agg(json_build_object(
          'event_id', be.event_id,
          'symbol', be.symbol,
          'event_name', be.event_name,
          'impact', be.impact,
          'start_ts_utc', to_char(be.start_ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
          'end_ts_utc', to_char(be.end_ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
          'source_agent', be.source_agent
        ) ORDER BY be.start_ts ASC), '[]'::json)
        FROM blackout_events be, time_bounds tb
        WHERE EXISTS (SELECT 1 FROM matched_adl WHERE workflow_id IN ('WF-02', 'WF-04'))
          AND be.end_ts >= tb.min_ts
          AND be.start_ts <= tb.max_ts
      )
    )::text;
    """
    raw_data = query_json(container, pg_user, sql)
    if not isinstance(raw_data, dict):
        raise RuntimeError("数据库返回异常溯源数据包")
    raw_data["query_desc"] = query_desc
    return raw_data


def build_dossier(raw_data: dict[str, Any], max_snippet: int) -> dict[str, Any]:
    # 1. 先基于未修改原文完成密码学验真（防止脱敏破坏原始 SHA-256 校验）
    verified_logs: list[dict[str, Any]] = []
    verified_ok = 0
    tamper_alerts = 0

    for row in raw_data.get("decision_logs") or []:
        check = verify_row_hash(row)
        if check["status"] == "HASH_VERIFIED":
            verified_ok += 1
        else:
            tamper_alerts += 1
        # 移除仅用于验签的 canonical 字段，并附带验真结果
        clean_row = {
            k: v
            for k, v in row.items()
            if not k.endswith("_canon") and k != "predecessor_record_hash"
        }
        clean_row["ts_utc"] = row.get("ts_utc_canon") or ""
        clean_row["hash_verification"] = check
        verified_logs.append(clean_row)

    # 2. 对全量出口数据执行敏感信息脱敏门禁（A2 复用）
    redacted_logs, r1 = redact_obj(verified_logs)
    redacted_audits, r2 = redact_obj(raw_data.get("audit_logs") or [])
    redacted_jobs, r3 = redact_obj(raw_data.get("research_jobs") or [])
    total_redactions = r1 + r2 + r3

    # 3. 确定性归因提取（Why This Decision — 绝不让模型猜）
    decisive_factors: list[str] = []
    for o in raw_data.get("oos_eval_logs") or []:
        status_txt = "通过 (PASS)" if o.get("passed") else "未通过 (FAIL)"
        decisive_factors.append(
            f"[oos_id#{o['id']}] Tier 1 独立 OOS 盲测 {status_txt}: 策略 `{o['strategy_id']}` "
            f"(IS Sharpe={o.get('is_sharpe')}, OOS Sharpe={o.get('oos_sharpe')}, OOS/IS={o.get('oos_is_ratio')}) "
            f"于 {o.get('evaluated_at_cst')}"
        )

    for r in redacted_logs:
        if r.get("veto_flag") is True:
            decisive_factors.append(
                f"[log_id#{r['id']}] `{r['actor']}` ({r['defense_line']}) 于 {r['ts_cst']} 投出否决票 (`veto_flag=true`)，"
                f"判决摘要: `{json.dumps(r.get('verdict', {}), ensure_ascii=False)}`"
            )
        if r.get("actor") == "human_cio":
            decisive_factors.append(
                f"[log_id#{r['id']}] 人类 CIO (`HITL_HUMAN`) 于 {r['ts_cst']} 签署终审 `{r.get('hitl_status')}`，"
                f"理由: {r.get('reasoning_text')}"
            )
        verdict = r.get("verdict") or {}
        if isinstance(verdict, dict) and verdict.get("error"):
            decisive_factors.append(
                f"[log_id#{r['id']}] `{r['actor']}` ({r['workflow_id']}) 于 {r['ts_cst']} 触发上游异常: {verdict.get('error')}"
            )

    if not decisive_factors and redacted_logs:
        last_r = redacted_logs[-1]
        decisive_factors.append(
            f"[log_id#{last_r['id']}] 最新决策由 `{last_r['actor']}` ({last_r['workflow_id']}) 于 {last_r['ts_cst']} 输出，无否决或异常标记。"
        )

    # 4. 同 trace_id 下多角色表决与分歧矩阵
    by_trace: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in redacted_logs:
        by_trace[str(r["trace_id"])].append(r)

    challenge_matrix: list[dict[str, Any]] = []
    for tid, rows in by_trace.items():
        veto_actors = [r["actor"] for r in rows if r.get("veto_flag") is True]
        pass_actors = [r["actor"] for r in rows if r.get("veto_flag") is False]
        challenge_matrix.append(
            {
                "trace_id": tid,
                "workflow_id": rows[0]["workflow_id"],
                "ref_id": rows[0]["ref_id"],
                "roles": [r["actor"] for r in rows],
                "veto_actors": veto_actors,
                "pass_actors": pass_actors,
                "has_divergence": bool(veto_actors and pass_actors),
                "start_cst": rows[0]["ts_cst"],
                "end_cst": rows[-1]["ts_cst"],
            }
        )

    # 5. 统一跨表时间线（按时间升序）
    unified_timeline: list[dict[str, Any]] = []
    for o in raw_data.get("oos_eval_logs") or []:
        unified_timeline.append(
            {
                "sort_utc": o["evaluated_at_utc"],
                "ts_cst": o["evaluated_at_cst"],
                "source": f"oos_eval_log#{o['id']}",
                "tier": "TIER_1_REEXEC",
                "actor": "backtest_engine",
                "event": f"OOS 盲测 {'PASS' if o.get('passed') else 'FAIL'} (IS={o.get('is_sharpe')}, OOS={o.get('oos_sharpe')}, ratio={o.get('oos_is_ratio')})",
            }
        )
    for ga in raw_data.get("gate_artifacts") or []:
        unified_timeline.append(
            {
                "sort_utc": ga["created_at_utc"],
                "ts_cst": ga["created_at_cst"],
                "source": f"gate_artifact:{ga['stage']}/{ga['kind']}",
                "tier": "TIER_3_SYSTEM_LOG",
                "actor": ga["author"],
                "event": f"关口交付物落库 ({ga['stage']} · {ga['kind']} · commit={ga['git_commit']})",
            }
        )
    for al in redacted_audits:
        unified_timeline.append(
            {
                "sort_utc": al["ts_utc"],
                "ts_cst": al["ts_cst"],
                "source": f"audit_log#{al['id']}",
                "tier": "TIER_3_SYSTEM_LOG",
                "actor": al["actor"],
                "event": f"系统动作 `{al['action']}` | {json.dumps(al.get('detail', {}), ensure_ascii=False)[:220]}",
            }
        )
    for r in redacted_logs:
        badge = "✅" if r["hash_verification"]["status"] == "HASH_VERIFIED" else "🚨"
        unified_timeline.append(
            {
                "sort_utc": r["ts_utc"],
                "ts_cst": r["ts_cst"],
                "source": f"agent_decision_log#{r['id']}",
                "tier": r["evidence_tier"],
                "actor": f"{r['actor']} ({r['defense_line']})",
                "event": f"{badge} [{r['workflow_id']}] model=`{r['model_id']}` veto=`{r.get('veto_flag')}` hitl=`{r.get('hitl_status')}`",
            }
        )
    unified_timeline.sort(key=lambda x: str(x["sort_utc"]))

    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "generated_at_cst": datetime.now(CST).isoformat(),
        "query": raw_data["query_desc"],
        "verification_summary": {
            "total_decision_logs": len(redacted_logs),
            "hash_verified": verified_ok,
            "tamper_alerts": tamper_alerts,
            "redactions_applied": total_redactions,
        },
        "decisive_factors": decisive_factors,
        "challenge_matrix": challenge_matrix,
        "strategies": raw_data.get("strategies") or [],
        "oos_eval_logs": raw_data.get("oos_eval_logs") or [],
        "gate_artifacts": raw_data.get("gate_artifacts") or [],
        "research_jobs": redacted_jobs,
        "blackout_events": raw_data.get("blackout_events") or [],
        "audit_logs": redacted_audits,
        "decision_logs": redacted_logs,
        "unified_timeline": unified_timeline,
        "max_snippet": max_snippet,
        "ai_summary": None,
    }


def generate_optional_ai_summary(
    dossier: dict[str, Any],
    llm_url: str,
    llm_model: str,
    llm_key_env: str,
) -> str:
    api_key = os.environ.get(llm_key_env, "").strip()
    if not api_key:
        raise RuntimeError(f"启用 --ai-summary 需要设置环境变量 {llm_key_env}")

    # 仅传已脱敏、已验真的精简证据包，避免超长上下文
    compact_evidence = {
        "query": dossier["query"],
        "verification_summary": dossier["verification_summary"],
        "decisive_factors": dossier["decisive_factors"],
        "challenge_matrix": dossier["challenge_matrix"],
        "oos_eval_logs": dossier["oos_eval_logs"],
        "decision_logs": [
            {
                "log_id": r["id"],
                "ts_cst": r["ts_cst"],
                "workflow_id": r["workflow_id"],
                "actor": r["actor"],
                "defense_line": r["defense_line"],
                "model_id": r["model_id"],
                "veto_flag": r["veto_flag"],
                "hitl_status": r["hitl_status"],
                "verdict": r["verdict"],
                "hash_status": r["hash_verification"]["status"],
                "reasoning_preview": (r.get("reasoning_text") or "")[:600],
                "output_preview": (r.get("output_text") or "")[:800],
            }
            for r in dossier["decision_logs"]
        ],
    }

    prompt = (
        "你是只读审计解释助手。请严格仅基于以下已验真的 JSON 决策证据包，用简体中文向人类 CIO 说明："
        "这项决策是在什么时间、由哪些角色、基于什么客观数据与推理过程做出的，以及为什么得出最终结论。"
        "硬性要求：1) 严禁编造证据包之外的任何数字或事实；2) 每一条关键陈述末尾必须附带原文锚点"
        "（如 [log_id#12] 或 [oos_id#5]）；3) 控制在 350 字以内。\n\n证据包：\n"
        + json.dumps(compact_evidence, ensure_ascii=False)
    )
    payload = json.dumps(
        {
            "model": llm_model,
            "temperature": 0.1,
            "messages": [{"role": "user", "content": prompt}],
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        llm_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            text = body.get("choices", [{}])[0].get("message", {}).get("content", "")
            cleaned, _ = redact_str(text.strip())
            return cleaned or "(AI 摘要为空)"
    except urllib.error.URLError as exc:
        return f"(AI 摘要调用失败，不影响确定性溯源卷宗: {exc})"


def clip_display(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + f"\n... [已折叠，完整原文见同名 JSON，共 {len(text)} 字符]"


def render_markdown(dossier: dict[str, Any]) -> str:
    vs = dossier["verification_summary"]
    date_str = dossier["generated_at_cst"][:10]
    limit = int(dossier.get("max_snippet", 2000))
    verify_badge = (
        "🚨 TAMPER_ALERT（存在哈希断链或内容被改，请勿采信！）"
        if vs["tamper_alerts"] > 0
        else ("✅ HASH_VERIFIED（全量命中行经 Python 独立重算验真通过）" if vs["total_decision_logs"] > 0 else "ℹ️ 暂无黑匣子记录")
    )

    lines: list[str] = [
        "---",
        f'title: "人类决策溯源卷宗 ({dossier["query"]})"',
        "type: synthesis",
        "tags: [AAIA, 决策溯源, 可解释性, agent_decision_log, 审计卷宗]",
        f"last_updated: {date_str}",
        "---",
        "",
        f"# 人类决策溯源卷宗 — `{dossier['query']}`",
        "",
        f"- **调卷时间**：`{dossier['generated_at_cst']}`（UTC: `{dossier['generated_at_utc']}`）",
        f"- **密码学验真**：{verify_badge}（通过 `{vs['hash_verified']}` / 总计 `{vs['total_decision_logs']}` / 告警 `{vs['tamper_alerts']}`）",
        f"- **出口脱敏门禁**：已执行 A2 敏感模式扫描（本次拦截脱敏 `{vs['redactions_applied']}` 处）",
        "",
        "## 一、一页式归因结论（Why This Decision）",
        "",
    ]
    if dossier["decisive_factors"]:
        for item in dossier["decisive_factors"]:
            lines.append(f"- {item}")
    else:
        lines.append("- 未命中任何决策日志或客观评估记录，请检查查询条件（`--strategy-id` / `--trace-id` / `--date`）。")

    if dossier.get("ai_summary"):
        lines.extend(
            [
                "",
                "> [!NOTE] AI 辅助自然语言解读（`TIER_4_AGENT_REPORT` · 仅供参考，一切以以下确定性原文账本为准）",
                ">",
            ]
        )
        for sline in str(dossier["ai_summary"]).splitlines():
            lines.append(f"> {sline}")

    if dossier["challenge_matrix"]:
        lines.extend(
            [
                "",
                "## 二、多角色参与与分歧对照表（有效挑战核验）",
                "",
                "| Trace ID | 工作流 | 业务对象 | 参与角色 | 放行角色 | 否决角色 | 是否存在分歧 | 起止时间 (CST) |",
                "| :--- | :--- | :--- | :--- | :--- | :--- | :---: | :--- |",
            ]
        )
        for c in dossier["challenge_matrix"]:
            lines.append(
                f"| `{c['trace_id']}` | `{c['workflow_id']}` | `{c['ref_id']}` | {', '.join(c['roles'])} | "
                f"{', '.join(c['pass_actors']) or '-'} | {', '.join(c['veto_actors']) or '-'} | "
                f"{'⚡ 是' if c['has_divergence'] else '一致'} | `{c['start_cst'][:19]}` ~ `{c['end_cst'][11:19]}` |"
            )

    if dossier["strategies"] or dossier["oos_eval_logs"] or dossier["blackout_events"] or dossier["research_jobs"]:
        lines.extend(["", "## 三、客观底数与业务上下文（Tier 1 & Tier 3）", ""])
        if dossier["strategies"]:
            lines.append("### 3.1 策略主表状态")
            lines.append("| Strategy ID | 当前 Stage | 品种 | 版本 | 资金上限 | 更新时间 |")
            lines.append("| :--- | :---: | :--- | :---: | :---: | :--- |")
            for s in dossier["strategies"]:
                lines.append(
                    f"| `{s['strategy_id']}` | `{s['stage']}` | `{s.get('symbols')}` | {s.get('version')} | {s.get('capital_cap')} | `{s.get('updated_at')}` |"
                )
            lines.append("")
        if dossier["oos_eval_logs"]:
            lines.append("### 3.2 Tier 1 独立 OOS 盲测记录 (`oos_eval_log`)")
            lines.append("| OOS ID | 时间 (CST) | 策略 ID | IS Sharpe | OOS Sharpe | OOS/IS | Deflated Sharpe | 结果 |")
            lines.append("| ---: | :--- | :--- | ---: | ---: | ---: | ---: | :---: |")
            for o in dossier["oos_eval_logs"]:
                lines.append(
                    f"| {o['id']} | `{o['evaluated_at_cst']}` | `{o['strategy_id']}` | {o.get('is_sharpe')} | {o.get('oos_sharpe')} | {o.get('oos_is_ratio')} | {o.get('deflated_sharpe')} | {'✅ PASS' if o.get('passed') else '⛔ FAIL'} |"
                )
            lines.append("")
        if dossier["research_jobs"]:
            lines.append("### 3.3 Mac 异步研究队列 (`research_queue`)")
            lines.append("| Job ID | 策略 ID | 角色 | 阶段 | 状态 | 尝试次数 | 最后错误 |")
            lines.append("| :--- | :--- | :--- | :---: | :---: | ---: | :--- |")
            for j in dossier["research_jobs"]:
                lines.append(
                    f"| `{j['job_id']}` | `{j['strategy_id']}` | `{j['target_agent']}` | `{j['stage']}` | `{j['status']}` | {j['attempts']} | `{j.get('last_error') or '-'}` |"
                )
            lines.append("")
        if dossier["blackout_events"]:
            lines.append("### 3.4 关联宏观禁交易窗口 (`blackout_events`)")
            lines.append("| 品种 | 事件名称 | 级别 | 开始 (UTC) | 结束 (UTC) | 来源角色 |")
            lines.append("| :--- | :--- | :---: | :--- | :--- | :--- |")
            for b in dossier["blackout_events"]:
                lines.append(
                    f"| `{b['symbol']}` | {b['event_name']} | `{b['impact']}` | `{b['start_ts_utc']}` | `{b['end_ts_utc']}` | `{b['source_agent']}` |"
                )
            lines.append("")

    if dossier["unified_timeline"]:
        lines.extend(
            [
                "## 四、全链路精确时间线（按时间升序）",
                "",
                "| 时间 (CST) | 证据源 | 证据等级 | 角色/防线 | 事件摘要 |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for ev in dossier["unified_timeline"]:
            safe_event = str(ev["event"]).replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| `{ev['ts_cst']}` | `{ev['source']}` | `{ev['tier']}` | `{ev['actor']}` | {safe_event} |"
            )

    lines.extend(["", "## 五、逐角色详细决策黑匣子账本（输入 × 思维链 × 输出 × 哈希指纹）", ""])
    if not dossier["decision_logs"]:
        lines.append("当前查询条件下尚无 `agent_decision_log` 记录。")
    else:
        for r in dossier["decision_logs"]:
            hv = r["hash_verification"]
            hv_icon = "✅ HASH_VERIFIED" if hv["status"] == "HASH_VERIFIED" else f"🚨 TAMPER_ALERT ({hv['detail']})"
            lines.extend(
                [
                    f"### `[log_id#{r['id']}]` {r['ts_cst']} · `{r['actor']}` ({r['defense_line']}) · `{r['workflow_id']}`",
                    f"- **追踪标识**：`trace_id={r['trace_id']}` | `ref_id={r['ref_id']}` | **证据等级**：`{r['evidence_tier']}`",
                    f"- **模型供应链**：`{r['model_provider']} / {r['model_id']}` | `temp={r.get('temperature')}` | `latency_ms={r.get('latency_ms')}` | `usage={json.dumps(r.get('token_usage', {}), ensure_ascii=False)}`",
                    f"- **结构化表决**：`veto_flag={r.get('veto_flag')}` | `hitl_required={r.get('hitl_required')}` | `hitl_status={r.get('hitl_status')}` | `verdict={json.dumps(r.get('verdict', {}), ensure_ascii=False)}`",
                    f"- **密码学验真**：{hv_icon} (`prev={str(r.get('prev_hash', ''))[:12]}` → `hash={str(r.get('record_hash', ''))[:12]}`)",
                    "",
                    "**1) 当时看到的输入信息快照 (`input_snapshot`)：**",
                    "```json",
                    clip_display(json.dumps(r.get("input_snapshot", {}), ensure_ascii=False, indent=2), limit),
                    "```",
                    "",
                ]
            )
            reasoning = (r.get("reasoning_text") or "").strip()
            if reasoning:
                lines.extend(
                    [
                        "**2) 核心推理/思维链 (`reasoning_text`)：**",
                        "```text",
                        clip_display(reasoning, limit),
                        "```",
                        "",
                    ]
                )
            else:
                lines.append("**2) 核心推理/思维链 (`reasoning_text`)**：*(该模型/角色无独立 CoT 字段)*\n")

            output = (r.get("output_text") or "").strip()
            lines.extend(
                [
                    "**3) 正式输出 (`output_text`)：**",
                    "```text",
                    clip_display(output or "(空)", limit),
                    "```",
                    "",
                ]
            )

    return "\n".join(lines).rstrip() + "\n"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Task 5: 人类决策问询与全链路溯源解释器（100% 只读，跨表收集审计证据并现场哈希验真）"
    )
    parser.add_argument("--strategy-id", default="", help="按策略 ID 追溯全生命周期决策")
    parser.add_argument("--trace-id", default="", help="按单次工作流 trace_id 精确还原")
    parser.add_argument("--job-id", default="", help="按 Mac 异步任务 job_id 溯源")
    parser.add_argument("--date", default="", help="按 CST 日期过滤（格式 YYYY-MM-DD）")
    parser.add_argument("--window", type=int, default=None, help="按最近 N 小时过滤")
    parser.add_argument("--actor", default="", help="按角色过滤（如 validator / risk / pm / macro / human_cio）")
    parser.add_argument("--workflow", default="", help="按工作流过滤（WF-02 / WF-04 / WF-06 / WF-09 / HITL）")
    parser.add_argument("--latest", type=int, default=3, help="未指定过滤条件时，默认拉取最近 N 条 trace（默认 3）")
    parser.add_argument("--limit", type=int, default=100, help="最多拉取多少条 decision_log（默认 100）")
    parser.add_argument("--max-snippet", type=int, default=2000, help="Markdown 展示单块最大字符数（0 为不折叠，JSON 永远完整）")
    parser.add_argument("--out-dir", default="./decision_dossiers", help="溯源卷宗输出目录")
    parser.add_argument("--container", default="n8n_postgres", help="PostgreSQL 容器名")
    parser.add_argument("--ai-summary", action="store_true", help="可选：基于已验真 JSON 证据包生成带原文锚点的 AI 辅助解读")
    parser.add_argument("--llm-url", default="http://172.17.0.1:8647/v1/chat/completions", help="--ai-summary 使用的只读网关地址")
    parser.add_argument("--llm-model", default="cio-advisor", help="--ai-summary 使用的模型/角色名")
    parser.add_argument("--llm-key-env", default="CIO_ADVISOR_API_KEY", help="--ai-summary 认证 Key 所在环境变量名")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    pg_user = get_pg_user(args.container)
    raw_data = collect_dossier_data(args.container, pg_user, args)
    dossier = build_dossier(raw_data, args.max_snippet)

    if args.ai_summary and dossier["decision_logs"]:
        dossier["ai_summary"] = generate_optional_ai_summary(
            dossier=dossier,
            llm_url=args.llm_url,
            llm_model=args.llm_model,
            llm_key_env=args.llm_key_env,
        )

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9_\-]+", "_", args.strategy_id or args.trace_id or args.job_id or args.date or f"latest_{args.latest}").strip("_")[:48]
    stamp = datetime.now(CST).strftime("%Y%m%d_%H%M%S")
    md_path = out_dir / f"Decision_Dossier_{slug}_{stamp}.md"
    json_path = out_dir / f"Decision_Dossier_{slug}_{stamp}.json"

    md_path.write_text(render_markdown(dossier), encoding="utf-8")
    json_path.write_text(json.dumps(dossier, ensure_ascii=False, indent=2), encoding="utf-8")

    vs = dossier["verification_summary"]
    print(
        f"决策溯源卷宗已生成 | 查询=[{dossier['query']}] | 命中日志={vs['total_decision_logs']} "
        f"| 哈希验真={vs['hash_verified']}/{vs['total_decision_logs']} | 篡改告警={vs['tamper_alerts']}"
    )
    print(f"Markdown 卷宗: {md_path.resolve()}")
    print(f"JSON 证据包:   {json_path.resolve()}")
    return 2 if vs["tamper_alerts"] > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
