#!/usr/bin/env python3
"""
P3.5 Task 2: 人类 CIO 终审签字落库工具（AAIA HITL 不可篡改留痕）

设计原则：
- 零外部依赖，通过 docker exec n8n_postgres psql 连接 quant_ops
- 所有文本经 Hex 编码传给 PostgreSQL decode(..., 'hex')，彻底免疫 SQL 注入与转义错误
- 强制检查该策略最新的 WF-06 投委会记录：若存在未解决的风控否决或合规未通过，默认拒绝推进至 G5
  （仅在显式提供 --override-veto 时允许强制特批，并在 verdict 中永久打标 veto_overridden=true 供 AAIA 审计）
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any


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
        raise RuntimeError(f"无法从容器 {container} 获取 POSTGRES_USER")
    return user


def run_psql_json(container: str, pg_user: str, sql: str) -> Any:
    pg_host = os.environ.get("QUANT_PG_HOST", "").strip()
    pg_port = os.environ.get("QUANT_PG_PORT", "5432").strip()
    pg_db = os.environ.get("QUANT_PG_DB", "quant_ops").strip()
    if pg_host:
        cmd = ["psql", "-v", "ON_ERROR_STOP=1", "-h", pg_host, "-p", pg_port, "-U", pg_user, "-d", pg_db, "-t", "-A", "-c", sql]
    else:
        cmd = ["docker", "exec", "-i", container, "psql", "-v", "ON_ERROR_STOP=1", "-U", pg_user, "-d", pg_db, "-t", "-A", "-c", sql]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    raw = res.stdout.strip()
    if not raw:
        return None
    return json.loads(raw)


def to_hex(text: str) -> str:
    return text.encode("utf-8").hex()


def fetch_strategy_context(container: str, pg_user: str, strategy_id: str) -> dict[str, Any]:
    sid_hex = to_hex(strategy_id)
    sql = f"""
    WITH target AS (SELECT convert_from(decode('{sid_hex}', 'hex'), 'UTF8') AS sid),
    latest_trace AS (
      SELECT trace_id
      FROM agent_decision_log, target
      WHERE workflow_id = 'WF-06' AND ref_id = target.sid
      ORDER BY id DESC
      LIMIT 1
    ),
    ic_rows AS (
      SELECT coalesce(json_agg(json_build_object(
        'id', id,
        'ts', ts,
        'actor', actor,
        'defense_line', defense_line,
        'veto_flag', veto_flag,
        'verdict', verdict,
        'hitl_status', hitl_status,
        'record_hash', left(record_hash, 12)
      ) ORDER BY id ASC), '[]'::json) AS rows
      FROM agent_decision_log
      WHERE trace_id = (SELECT trace_id FROM latest_trace)
    )
    SELECT json_build_object(
      'strategy', (SELECT row_to_json(s) FROM strategy s, target WHERE s.strategy_id = target.sid),
      'latest_wf06_trace_id', (SELECT trace_id FROM latest_trace),
      'ic_rows', (SELECT rows FROM ic_rows),
      'latest_oos', (SELECT row_to_json(o) FROM oos_eval_log o, target WHERE o.strategy_id = target.sid ORDER BY o.id DESC LIMIT 1)
    )::text;
    """
    data = run_psql_json(container, pg_user, sql)
    if not isinstance(data, dict) or data.get("strategy") is None:
        raise ValueError(f"策略不存在: {strategy_id}")
    return data


def record_signoff(
    container: str,
    pg_user: str,
    strategy_id: str,
    decision: str,
    reason: str,
    trace_id: str,
    capital_cap: float | None,
    promote_g5: bool,
    override_veto: bool,
    ctx: dict[str, Any],
) -> dict[str, Any]:
    ic_rows = ctx.get("ic_rows") or []
    any_veto = any(r.get("veto_flag") is True for r in ic_rows)
    has_ic = len(ic_rows) >= 4

    if promote_g5:
        if decision != "approve":
            raise ValueError("--promote-g5 仅可与 --decision approve 联用")
        if not has_ic and not override_veto:
            raise ValueError("该策略尚无完整的 WF-06 四席评审记录，默认禁止推进 G5（如确需特批请显式传 --override-veto）")
        if any_veto and not override_veto:
            raise ValueError("该策略最新 WF-06 存在 veto_flag=true 否决票，默认禁止推进 G5（如确需人类 CIO 特批请显式传 --override-veto）")

    hitl_status = "approved_by_human" if decision == "approve" else "rejected_by_human"
    veto_flag = decision != "approve"
    now_iso = datetime.now(timezone.utc).isoformat()
    effective_trace = trace_id or ctx.get("latest_wf06_trace_id") or f"hitl_{strategy_id}_{int(datetime.now().timestamp())}"

    input_snapshot = {
        "strategy_id": strategy_id,
        "current_stage": ctx["strategy"].get("stage"),
        "linked_wf06_trace_id": ctx.get("latest_wf06_trace_id"),
        "ic_summary": ic_rows,
        "latest_oos": ctx.get("latest_oos"),
        "signed_at_utc": now_iso,
    }
    verdict = {
        "decision": decision,
        "reason": reason,
        "promote_g5": promote_g5,
        "capital_cap": capital_cap,
        "had_ic_veto": any_veto,
        "veto_overridden": bool(override_veto and (any_veto or not has_ic)),
    }

    record = [
        {
            "trace_id": effective_trace,
            "workflow_id": "HITL",
            "ref_id": strategy_id,
            "actor": "human_cio",
            "defense_line": "HITL_HUMAN",
            "evidence_tier": "TIER_3_SYSTEM_LOG",
            "model_provider": "human",
            "model_id": "human-cio",
            "temperature": None,
            "latency_ms": None,
            "token_usage": {},
            "input_snapshot": input_snapshot,
            "reasoning_text": reason,
            "output_text": f"[HUMAN CIO SIGNOFF] decision={decision} | promote_g5={promote_g5} | reason={reason}",
            "verdict": verdict,
            "veto_flag": veto_flag,
            "hitl_required": True,
            "hitl_status": hitl_status,
        }
    ]

    rec_hex = to_hex(json.dumps(record, ensure_ascii=False))
    sid_hex = to_hex(strategy_id)
    audit_detail_hex = to_hex(
        json.dumps(
            {
                "trace_id": effective_trace,
                "decision": decision,
                "reason": reason,
                "promote_g5": promote_g5,
                "capital_cap": capital_cap,
                "veto_overridden": verdict["veto_overridden"],
            },
            ensure_ascii=False,
        )
    )
    action_name = "HUMAN_CIO_APPROVED" if decision == "approve" else "HUMAN_CIO_REJECTED"

    promote_cte = ""
    if promote_g5:
        cap_expr = f", capital_cap = {capital_cap}" if capital_cap is not None else ""
        promote_cte = f""",
    prom AS (
      UPDATE strategy
      SET stage = 'G5'{cap_expr}, updated_at = now()
      WHERE strategy_id = convert_from(decode('{sid_hex}', 'hex'), 'UTF8')
      RETURNING stage
    )"""
        promoted_expr = "(SELECT stage FROM prom) = 'G5'"
    else:
        promoted_expr = "false"

    sql = f"""
    WITH ins AS (
      INSERT INTO agent_decision_log (
        trace_id, workflow_id, ref_id, actor, defense_line, evidence_tier,
        model_provider, model_id, temperature, latency_ms, token_usage,
        input_snapshot, reasoning_text, output_text,
        verdict, veto_flag, hitl_required, hitl_status
      )
      SELECT
        x.trace_id, x.workflow_id, x.ref_id, x.actor, x.defense_line, x.evidence_tier,
        x.model_provider, x.model_id, x.temperature, x.latency_ms, x.token_usage,
        x.input_snapshot, x.reasoning_text, x.output_text,
        x.verdict, x.veto_flag, x.hitl_required, x.hitl_status
      FROM jsonb_to_recordset(convert_from(decode('{rec_hex}', 'hex'), 'UTF8')::jsonb) AS x(
        trace_id TEXT, workflow_id TEXT, ref_id TEXT, actor TEXT, defense_line TEXT, evidence_tier TEXT,
        model_provider TEXT, model_id TEXT, temperature NUMERIC, latency_ms INT, token_usage JSONB,
        input_snapshot JSONB, reasoning_text TEXT, output_text TEXT,
        verdict JSONB, veto_flag BOOLEAN, hitl_required BOOLEAN, hitl_status TEXT
      )
      RETURNING id, ts, trace_id, hitl_status, prev_hash, record_hash
    ),
    aud AS (
      INSERT INTO audit_log (actor, action, strategy_id, detail)
      VALUES (
        'human_cio',
        '{action_name}',
        convert_from(decode('{sid_hex}', 'hex'), 'UTF8'),
        convert_from(decode('{audit_detail_hex}', 'hex'), 'UTF8')::jsonb
      )
      RETURNING id AS audit_id
    ){promote_cte}
    SELECT json_build_object(
      'decision_log_id', (SELECT id FROM ins),
      'ts', (SELECT ts FROM ins),
      'trace_id', (SELECT trace_id FROM ins),
      'hitl_status', (SELECT hitl_status FROM ins),
      'prev_hash', (SELECT left(prev_hash, 12) FROM ins),
      'record_hash', (SELECT left(record_hash, 12) FROM ins),
      'audit_id', (SELECT audit_id FROM aud),
      'promoted_to_g5', {promoted_expr}
    )::text;
    """
    return run_psql_json(container, pg_user, sql)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="记录人类 CIO 终审签字（写入不可变 agent_decision_log）")
    parser.add_argument("--strategy-id", required=True, help="目标策略 ID")
    parser.add_argument("--decision", required=True, choices=["approve", "reject"], help="审批决定")
    parser.add_argument("--reason", required=True, help="人类 CIO 决策理由（强制填写，进入不可变黑匣子）")
    parser.add_argument("--trace-id", default="", help="关联的 WF-06 trace_id（留空则自动关联最新 WF-06）")
    parser.add_argument("--capital-cap", type=float, default=None, help="可选：核准的资金上限（USD）")
    parser.add_argument("--promote-g5", action="store_true", help="批准同时将 strategy.stage 推进至 G5（模拟盘准入）")
    parser.add_argument("--override-veto", action="store_true", help="显式特批覆盖二防否决票（将在 AAIA 审计中重点标红）")
    parser.add_argument("--container", default="n8n_postgres", help="PostgreSQL 容器名，默认 n8n_postgres")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if len(args.reason.strip()) < 4:
        print("错误: --reason 不能为空或过短，必须写明具体审批依据。", file=sys.stderr)
        return 2

    pg_user = get_pg_user(args.container)
    ctx = fetch_strategy_context(args.container, pg_user, args.strategy_id)
    out = record_signoff(
        container=args.container,
        pg_user=pg_user,
        strategy_id=args.strategy_id,
        decision=args.decision,
        reason=args.reason.strip(),
        trace_id=args.trace_id.strip(),
        capital_cap=args.capital_cap,
        promote_g5=args.promote_g5,
        override_veto=args.override_veto,
        ctx=ctx,
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
