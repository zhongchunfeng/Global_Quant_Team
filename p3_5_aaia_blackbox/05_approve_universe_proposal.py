#!/usr/bin/env python3
"""人类 CIO 动态标的物提案终审审批与落库 CLI（AAIA HITL 不可篡改留痕）。

安全与治理红线:
1. 支持整单批准/拒绝，以及 --approve-symbols 子集部分批准；禁止对已终审提案重复执行。
2. 若二防 risk (DeepSeek Reasoner) 投下 veto_flag=true，默认硬阻断批准，仅显式 --override-veto 可覆写并永久留痕。
3. 新增/重上架标的强制锁定 status = 'research_only'、活跃池总数严格 <= 12，事务内加 pg_advisory_xact_lock 防并发越限。
4. 下架标的强制校验 strategy (G4/G5/G6) 与 research_queue (queued/running，联表 strategy.symbols + 边界匹配) 冲突，命中默认硬阻断（除非 --force-retire）；下架仅逻辑禁用不物理删表。
5. 所有数据库文本均经 Hex 编码后 decode(..., 'hex') 传入，彻底免疫 SQL 注入与引号转义。
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any

MAX_ACTIVE_SYMBOLS = 12
PENDING_PROPOSAL_STATUSES = {"pending_risk", "pending_cio"}
BLOCKING_STAGES = {"G4", "G5", "G6"}
BLOCKING_JOB_STATUSES = {"queued", "running"}
VALID_DB_ASSET_CLASSES = {"METAL", "INDEX", "FX", "ENERGY", "CRYPTO"}
APPROVAL_ADVISORY_LOCK_KEY = 9041002


def to_hex(text: str) -> str:
    return text.encode("utf-8").hex()


def _opt_int(mapping: dict[str, Any], key: str, default: int) -> int:
    val = mapping.get(key)
    return int(val) if val is not None else default


def _opt_float(mapping: dict[str, Any], key: str, default: float) -> float:
    val = mapping.get(key)
    return float(val) if val is not None else default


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
        cmd = [
            "psql", "-v", "ON_ERROR_STOP=1",
            "-h", pg_host, "-p", pg_port, "-U", pg_user, "-d", pg_db,
            "-t", "-A", "-c", sql,
        ]
    else:
        cmd = [
            "docker", "exec", "-i", container,
            "psql", "-v", "ON_ERROR_STOP=1",
            "-U", pg_user, "-d", pg_db,
            "-t", "-A", "-c", sql,
        ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    raw = res.stdout.strip()
    if not raw:
        return None
    return json.loads(raw)


def _symbol_mentioned_in_text(sym: str, text: str) -> bool:
    if not sym or not text:
        return False
    pattern = rf"(?<![A-Za-z0-9_.-]){re.escape(sym)}(?![A-Za-z0-9_.-])"
    return bool(re.search(pattern, text))


def validate_retire_conflicts(
    symbols_to_retire: list[str],
    active_strategies: list[dict[str, Any]],
    pending_jobs: list[dict[str, Any]],
    force_retire: bool = False,
) -> list[str]:
    """核查待下架标的是否存在 G4/G5/G6 活跃策略或运行/排队中任务（联表 strategy_symbols + 精确边界匹配）。"""
    if force_retire or not symbols_to_retire:
        return []
    retire_set = set(symbols_to_retire)
    conflicts: list[str] = []

    for strat in active_strategies:
        stage = str(strat.get("stage", "")).upper()
        if stage not in BLOCKING_STAGES:
            continue
        syms = strat.get("symbols") or []
        if isinstance(syms, str):
            syms = [syms]
        hit = sorted(retire_set & {str(s) for s in syms})
        if hit:
            conflicts.append(f"活跃策略 {strat.get('strategy_id')} (stage={stage}) 正在使用标的 {hit}")

    for job in pending_jobs:
        st = str(job.get("status", "")).lower()
        if st not in BLOCKING_JOB_STATUSES:
            continue
        job_sym = str(job.get("symbol") or "").strip()
        strat_syms = job.get("strategy_symbols") or []
        if isinstance(strat_syms, str):
            strat_syms = [strat_syms]
        linked_syms = {str(s).strip() for s in strat_syms if str(s).strip()}
        if job_sym:
            linked_syms.add(job_sym)
        payload_txt = json.dumps(job.get("payload") or {}, ensure_ascii=False)
        for sym in sorted(retire_set):
            if sym in linked_syms or _symbol_mentioned_in_text(sym, payload_txt):
                conflicts.append(f"研究任务 {job.get('job_id')} (status={st}) 正在引用标的 {sym}")

    return conflicts


def build_approval_plan(
    proposal: dict[str, Any],
    decision: str,
    approve_symbols: list[str] | None,
    override_veto: bool,
    active_count: int,
    max_active_symbols: int = MAX_ACTIVE_SYMBOLS,
    active_symbols_set: set[str] | None = None,
) -> dict[str, Any]:
    """根据人类 CIO 决议、提案待审状态、部分批准清单与二防风控否决状态，生成确定性执行计划。"""
    if decision not in {"approve", "reject"}:
        raise ValueError(f"非法 decision: {decision}")

    curr_status = str(proposal.get("status") or "").strip().lower()
    if curr_status not in PENDING_PROPOSAL_STATUSES:
        raise ValueError(f"提案当前状态为 {curr_status}，仅允许审批待审态 {sorted(PENDING_PROPOSAL_STATUSES)}")

    proposed = list(proposal.get("proposed_symbols") or [])
    if not proposed:
        raise ValueError("提案 proposed_symbols 为空")

    if decision == "reject":
        return {
            "proposal_id": proposal["proposal_id"],
            "trace_id": proposal["trace_id"],
            "decision": "reject",
            "next_status": "rejected",
            "veto_overridden": False,
            "to_onboard": [],
            "to_retire": [],
            "approved_symbols": [],
            "rejected_symbols": [str(x["symbol"]) for x in proposed if x.get("symbol")],
        }

    risk_review = proposal.get("risk_review") or {}
    risk_veto = bool(risk_review.get("veto_flag", False))
    if risk_veto and not override_veto:
        raise ValueError("二防风控已对该提案投出 veto_flag=true，拒绝批准；如确认承担风险请显式追加 --override-veto")

    selected_set = {s.strip() for s in approve_symbols if s.strip()} if approve_symbols else None
    to_onboard: list[dict[str, Any]] = []
    to_retire: list[dict[str, Any]] = []
    rejected_symbols: list[str] = []
    seen: set[str] = set()

    for item in proposed:
        sym = str(item.get("symbol", "")).strip()
        act = str(item.get("action", "onboard")).strip().lower()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        if selected_set is not None and sym not in selected_set:
            rejected_symbols.append(sym)
            continue
        if act == "onboard":
            spec = item.get("spec") or {}
            cls_raw = str(item.get("asset_class") or spec.get("inferred_asset_class") or "").upper().strip()
            if cls_raw not in VALID_DB_ASSET_CLASSES:
                raise ValueError(f"标的 {sym} 资产类别非法 ({cls_raw!r})，仅允许 {sorted(VALID_DB_ASSET_CLASSES)}")
            to_onboard.append({**item, "symbol": sym, "asset_class": cls_raw, "target_status": "research_only"})
        elif act == "retire":
            to_retire.append({**item, "symbol": sym, "target_status": "disabled", "target_tier": "retired"})
        else:
            rejected_symbols.append(sym)

    approved_symbols = [x["symbol"] for x in to_onboard] + [x["symbol"] for x in to_retire]
    if not approved_symbols:
        raise ValueError("经 --approve-symbols 筛选后无任何可批准标的")

    # 精确去重计算净增活跃数
    if active_symbols_set is not None:
        net_add = sum(1 for x in to_onboard if x["symbol"] not in active_symbols_set)
        net_rem = sum(1 for x in to_retire if x["symbol"] in active_symbols_set)
        projected_active = len(active_symbols_set) + net_add - net_rem
    else:
        projected_active = active_count + len(to_onboard) - len(to_retire)

    if projected_active > max_active_symbols:
        raise ValueError(
            f"批准后活跃标的池将达 {projected_active} 个，超过硬上限 {max_active_symbols} 个（请减少新增或同步下架旧标的）"
        )

    next_status = "partially_approved" if rejected_symbols else "applied"
    return {
        "proposal_id": proposal["proposal_id"],
        "trace_id": proposal["trace_id"],
        "decision": "approve",
        "next_status": next_status,
        "veto_overridden": risk_veto and override_veto,
        "to_onboard": to_onboard,
        "to_retire": to_retire,
        "approved_symbols": approved_symbols,
        "rejected_symbols": rejected_symbols,
    }


def fetch_approval_context(container: str, pg_user: str, proposal_id: str) -> dict[str, Any]:
    pid_hex = to_hex(proposal_id)
    sql = f"""
    WITH target AS (SELECT convert_from(decode('{pid_hex}', 'hex'), 'UTF8') AS pid)
    SELECT json_build_object(
      'proposal', (SELECT row_to_json(p) FROM universe_proposals p, target WHERE p.proposal_id = target.pid),
      'active_symbols', (
        SELECT coalesce(json_agg(symbol ORDER BY symbol), '[]'::json)
        FROM symbol_registry
        WHERE ingest_enabled = true AND status <> 'disabled'
      ),
      'active_count', (SELECT count(*)::int FROM symbol_registry WHERE ingest_enabled = true AND status <> 'disabled'),
      'active_strategies', (
        SELECT coalesce(json_agg(json_build_object('strategy_id', strategy_id, 'stage', stage, 'symbols', symbols)), '[]'::json)
        FROM strategy
        WHERE stage IN ('G4','G5','G6')
      ),
      'pending_jobs', (
        SELECT coalesce(json_agg(json_build_object(
          'job_id', q.job_id,
          'status', q.status,
          'payload', q.payload,
          'strategy_symbols', coalesce(s.symbols, ARRAY[]::text[])
        )), '[]'::json)
        FROM research_queue q
        LEFT JOIN strategy s ON s.strategy_id = q.strategy_id
        WHERE q.status IN ('queued','running')
      )
    )::text;
    """
    data = run_psql_json(container, pg_user, sql)
    if not isinstance(data, dict) or data.get("proposal") is None:
        raise RuntimeError(f"未找到选标提案: {proposal_id}")
    return data


def apply_approval_transaction(
    container: str,
    pg_user: str,
    plan: dict[str, Any],
    cio_name: str,
    reason: str,
) -> dict[str, Any]:
    """在带事务级锁的单一 PostgreSQL 事务中原子写入 HITL 签字、symbol_registry 与提案状态。"""
    pid_hex = to_hex(plan["proposal_id"])
    trace_hex = to_hex(plan["trace_id"])
    cio_hex = to_hex(cio_name)
    reason_hex = to_hex(reason)
    status_hex = to_hex(plan["next_status"])
    approved_hex = to_hex(json.dumps(plan["approved_symbols"], ensure_ascii=False))
    hitl_status = "approved_by_human" if plan["decision"] == "approve" else "rejected_by_human"
    verdict_hex = to_hex(
        json.dumps(
            {
                "decision": plan["decision"],
                "next_status": plan["next_status"],
                "veto_overridden": plan["veto_overridden"],
                "approved_symbols": plan["approved_symbols"],
                "rejected_symbols": plan["rejected_symbols"],
            },
            ensure_ascii=False,
        )
    )
    input_hex = to_hex(
        json.dumps(
            {
                "proposal_id": plan["proposal_id"],
                "decided_at_utc": datetime.now(timezone.utc).isoformat(),
                "to_onboard": [x["symbol"] for x in plan["to_onboard"]],
                "to_retire": [x["symbol"] for x in plan["to_retire"]],
            },
            ensure_ascii=False,
        )
    )

    stmts: list[str] = [
        "BEGIN;",
        f"SELECT pg_advisory_xact_lock({APPROVAL_ADVISORY_LOCK_KEY});",
        f"""
        DO $$
        DECLARE
          v_updated INT;
        BEGIN
          UPDATE universe_proposals
          SET status = convert_from(decode('{status_hex}','hex'),'UTF8'),
              approved_symbols = convert_from(decode('{approved_hex}','hex'),'UTF8')::jsonb,
              cio_decision_by = convert_from(decode('{cio_hex}','hex'),'UTF8'),
              cio_decision_reason = convert_from(decode('{reason_hex}','hex'),'UTF8'),
              decided_at = now()
          WHERE proposal_id = convert_from(decode('{pid_hex}','hex'),'UTF8')
            AND status IN ('pending_risk', 'pending_cio');
          GET DIAGNOSTICS v_updated = ROW_COUNT;
          IF v_updated <> 1 THEN
            RAISE EXCEPTION '提案已终审或不存在，拒绝重复审批: %', convert_from(decode('{pid_hex}','hex'),'UTF8');
          END IF;
        END $$;
        """,
    ]

    # 1. 新增/重上架标的 UPSERT（严格保护 0 值，且将曾 disabled/retired 标的重置回 research_only/satellite）
    for item in plan["to_onboard"]:
        spec = item.get("spec") or {}
        sym_hex = to_hex(item["symbol"])
        desc_hex = to_hex(str(item.get("description") or spec.get("description") or item["symbol"]))
        cls_raw = str(item["asset_class"]).upper()
        tfs = item.get("recommended_timeframes") or ["M15", "H1", "H4", "D1"]
        tags = item.get("blackout_tags") or ["USD_MACRO", "DAILY_ROLLOVER", "WEEKEND_GAP"]
        tfs_hex = to_hex(json.dumps(tfs, ensure_ascii=False))
        tags_hex = to_hex(json.dumps(tags, ensure_ascii=False))
        point_val = _opt_float(spec, "point", 0.01)
        tick_size_val = _opt_float(spec, "trade_tick_size", point_val)
        stmts.append(
            f"""
            INSERT INTO symbol_registry (
              symbol, description, asset_class, digits, point,
              trade_contract_size, trade_tick_value, trade_tick_size,
              volume_min, volume_max, volume_step, filling_mode, trade_stops_level,
              default_slippage_points, max_lots_cap, ingest_enabled,
              ingest_timeframes, blackout_tags, status,
              swap_long, swap_short, swap_mode, universe_tier, approved_proposal_id, updated_at
            ) VALUES (
              convert_from(decode('{sym_hex}','hex'),'UTF8'),
              convert_from(decode('{desc_hex}','hex'),'UTF8'),
              '{cls_raw}',
              {_opt_int(spec, 'digits', 2)},
              {point_val},
              {_opt_float(spec, 'trade_contract_size', 1.0)},
              {_opt_float(spec, 'trade_tick_value', 0.01)},
              {tick_size_val},
              {_opt_float(spec, 'volume_min', 0.01)},
              {_opt_float(spec, 'volume_max', 100.0)},
              {_opt_float(spec, 'volume_step', 0.01)},
              {_opt_int(spec, 'filling_mode', 2)},
              {_opt_int(spec, 'trade_stops_level', 0)},
              30,
              {_opt_float(item, 'max_lots_cap', 0.10)},
              true,
              ARRAY(SELECT jsonb_array_elements_text(convert_from(decode('{tfs_hex}','hex'),'UTF8')::jsonb)),
              ARRAY(SELECT jsonb_array_elements_text(convert_from(decode('{tags_hex}','hex'),'UTF8')::jsonb)),
              'research_only',
              {_opt_float(spec, 'swap_long', 0.0)},
              {_opt_float(spec, 'swap_short', 0.0)},
              {_opt_int(spec, 'swap_mode', 0)},
              'satellite',
              convert_from(decode('{pid_hex}','hex'),'UTF8'),
              now()
            )
            ON CONFLICT (symbol) DO UPDATE SET
              description = EXCLUDED.description,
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
              max_lots_cap = EXCLUDED.max_lots_cap,
              ingest_timeframes = EXCLUDED.ingest_timeframes,
              blackout_tags = EXCLUDED.blackout_tags,
              swap_long = EXCLUDED.swap_long,
              swap_short = EXCLUDED.swap_short,
              swap_mode = EXCLUDED.swap_mode,
              ingest_enabled = true,
              status = CASE WHEN symbol_registry.status = 'disabled' THEN 'research_only' ELSE symbol_registry.status END,
              universe_tier = CASE WHEN symbol_registry.universe_tier = 'retired' THEN 'satellite' ELSE symbol_registry.universe_tier END,
              approved_proposal_id = EXCLUDED.approved_proposal_id,
              updated_at = now();
            """
        )

    # 2. 下架标的（仅逻辑禁用，不物理删除）
    for item in plan["to_retire"]:
        sym_hex = to_hex(item["symbol"])
        stmts.append(
            f"""
            UPDATE symbol_registry
            SET status = 'disabled',
                ingest_enabled = false,
                universe_tier = 'retired',
                updated_at = now()
            WHERE symbol = convert_from(decode('{sym_hex}','hex'),'UTF8');
            """
        )

    # 3. 事务内复核活跃池硬上限（防并发突破 12 品种红线）
    stmts.append(
        f"""
        DO $$
        DECLARE
          v_active INT;
        BEGIN
          SELECT count(*) INTO v_active
          FROM symbol_registry
          WHERE ingest_enabled = true AND status <> 'disabled';
          IF v_active > {MAX_ACTIVE_SYMBOLS} THEN
            RAISE EXCEPTION '活跃标的池达 % 个，突破硬上限 %，已回滚事务', v_active, {MAX_ACTIVE_SYMBOLS};
          END IF;
        END $$;
        """
    )

    # 4. 写入不可篡改 HITL_HUMAN 签字与 audit_log
    stmts.append(
        f"""
        INSERT INTO agent_decision_log (
          trace_id, workflow_id, ref_id, actor, defense_line, evidence_tier,
          model_provider, model_id, temperature, latency_ms, token_usage,
          input_snapshot, reasoning_text, output_text,
          verdict, veto_flag, hitl_required, hitl_status
        ) VALUES (
          convert_from(decode('{trace_hex}','hex'),'UTF8'),
          'HITL',
          convert_from(decode('{pid_hex}','hex'),'UTF8'),
          'human_cio',
          'HITL_HUMAN',
          'TIER_3_SYSTEM_LOG',
          'human',
          convert_from(decode('{cio_hex}','hex'),'UTF8'),
          NULL, 0, '{{}}'::jsonb,
          convert_from(decode('{input_hex}','hex'),'UTF8')::jsonb,
          '',
          convert_from(decode('{reason_hex}','hex'),'UTF8'),
          convert_from(decode('{verdict_hex}','hex'),'UTF8')::jsonb,
          {str(plan['decision'] == 'reject').lower()},
          true,
          '{hitl_status}'
        );

        INSERT INTO audit_log (actor, action, strategy_id, detail)
        VALUES (
          'human_cio',
          'UNIVERSE_PROPOSAL_{plan['decision'].upper()}',
          convert_from(decode('{pid_hex}','hex'),'UTF8'),
          convert_from(decode('{verdict_hex}','hex'),'UTF8')::jsonb
        );
        COMMIT;
        """
    )

    run_psql_json(container, pg_user, "\n".join(stmts))
    return {"ok": True, "proposal_id": plan["proposal_id"], "status": plan["next_status"], "approved_symbols": plan["approved_symbols"]}


def main() -> int:
    parser = argparse.ArgumentParser(description="人类 CIO 标的物提案审批与自动落库/回补 CLI")
    parser.add_argument("--proposal-id", required=True, help="universe_proposals.proposal_id")
    parser.add_argument("--decision", required=True, choices=["approve", "reject"])
    parser.add_argument("--approve-symbols", default="", help="可选：逗号分隔子集标的（支持部分批准）")
    parser.add_argument("--override-veto", action="store_true", help="显式覆写二防 CRO 一票否决")
    parser.add_argument("--force-retire", action="store_true", help="强制下架（忽略活跃策略/任务冲突）")
    parser.add_argument("--skip-backfill", action="store_true", help="批准新增后跳过自动历史 K 线回补")
    parser.add_argument("--cio-name", default=os.environ.get("HUMAN_CIO_NAME", "human_cio"))
    parser.add_argument("--reason", required=True, help="审批理由（不可篡改留痕）")
    parser.add_argument("--pg-container", default=os.environ.get("PG_CONTAINER", "n8n_postgres"))
    args = parser.parse_args()

    pg_user = get_pg_user(args.pg_container)
    ctx = fetch_approval_context(args.pg_container, pg_user, args.proposal_id)
    subset = [s.strip() for s in args.approve_symbols.split(",") if s.strip()] if args.approve_symbols.strip() else None
    active_set = {str(s) for s in (ctx.get("active_symbols") or [])}

    plan = build_approval_plan(
        proposal=ctx["proposal"],
        decision=args.decision,
        approve_symbols=subset,
        override_veto=args.override_veto,
        active_count=int(ctx["active_count"]),
        active_symbols_set=active_set,
    )

    retire_syms = [x["symbol"] for x in plan["to_retire"]]
    conflicts = validate_retire_conflicts(
        symbols_to_retire=retire_syms,
        active_strategies=list(ctx.get("active_strategies") or []),
        pending_jobs=list(ctx.get("pending_jobs") or []),
        force_retire=args.force_retire,
    )
    if conflicts:
        print(json.dumps({"ok": False, "error": "下架冲突硬阻断", "conflicts": conflicts}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    result = apply_approval_transaction(args.pg_container, pg_user, plan, args.cio_name, args.reason)

    backfill_results: list[dict[str, Any]] = []
    backfill_failed = False
    if plan["to_onboard"] and not args.skip_backfill:
        backfill_script = pathlib.Path(__file__).resolve().parents[1] / "p3_research_pipeline" / "02_backfill_historical_bars.py"
        for item in plan["to_onboard"]:
            sym = item["symbol"]
            proc = subprocess.run(
                [sys.executable, str(backfill_script), "--symbol", sym],
                capture_output=True,
                text=True,
                shell=False,
            )
            if proc.returncode != 0:
                backfill_failed = True
            backfill_results.append({"symbol": sym, "exit_code": proc.returncode, "tail": (proc.stdout + proc.stderr)[-400:]})

    result["backfill"] = backfill_results
    if backfill_failed:
        result["ok"] = False
        result["warning"] = "提案已落库，但部分新增标的历史 K 线回补失败，请人工重试 02_backfill_historical_bars.py"
        print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stderr)
        return 3

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
