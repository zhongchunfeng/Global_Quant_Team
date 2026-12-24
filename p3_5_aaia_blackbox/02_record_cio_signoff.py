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
import math
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any

GIT_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
FILE_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
SYMBOL_RE = re.compile(r"^[A-Za-z0-9._-]+$")
VALID_TIMEFRAMES = frozenset({"M1", "M5", "M15", "H1", "H4", "D1"})
MAX_INT32 = 2147483647


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"禁止非有限 JSON 数值: {token}")


def parse_params_json(raw: str | None) -> dict[str, Any]:
    """严格解析 --params-json，必须为合法 JSON object 且拒绝 NaN/Infinity。"""
    if raw is None:
        return {}
    try:
        parsed = json.loads(raw, parse_constant=_reject_non_finite)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"--params-json 解析失败: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("--params-json 必须解析为 JSON object (dict)")
    return parsed


def _validate_positive_finite(
    value: float | None,
    name: str,
    *,
    max_value: float | None = None,
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须为数值，禁止传入布尔值")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须为有限正数") from exc
    if not math.isfinite(num) or num <= 0.0:
        raise ValueError(f"{name} 必须为有限正数")
    if max_value is not None and num > max_value:
        raise ValueError(f"{name} 不能大于 {max_value}")
    return num


def _validate_magic(magic: int | None) -> int | None:
    if magic is None:
        return None
    if isinstance(magic, bool) or not isinstance(magic, int):
        raise ValueError("--magic 必须为整数（禁止布尔值）")
    if magic < 1 or magic > MAX_INT32:
        raise ValueError(f"--magic 必须在 1..{MAX_INT32} 范围内")
    return magic


def _validate_symbol(symbol: str | None, ctx: dict[str, Any], *, required: bool) -> str | None:
    if symbol is not None:
        cleaned = symbol.strip()
        if not cleaned or not SYMBOL_RE.fullmatch(cleaned):
            raise ValueError(f"--symbol 格式非法: {symbol!r}")
        return cleaned
    strategy_symbols = (ctx.get("strategy") or {}).get("symbols") or []
    inferred = str(strategy_symbols[0]).strip() if strategy_symbols else ""
    if inferred:
        if not SYMBOL_RE.fullmatch(inferred):
            raise ValueError(f"策略首标的 symbol 格式非法: {inferred!r}")
        return inferred
    if required:
        raise ValueError("缺少 --symbol 且无法从 strategy.symbols[0] 推断")
    return None


def _validate_timeframe(timeframe: str) -> str:
    cleaned = str(timeframe or "").strip()
    if cleaned not in VALID_TIMEFRAMES:
        raise ValueError(f"--timeframe 必须在 {sorted(VALID_TIMEFRAMES)} 内，当前值: {timeframe!r}")
    return cleaned


def _validate_fingerprint_triplet(
    *,
    file_path: str | None,
    git_commit: str | None,
    source_sha256: str | None,
    promote_g5: bool,
) -> tuple[str, str, str] | None:
    provided = (file_path is not None, git_commit is not None, source_sha256 is not None)
    if not any(provided):
        return None
    if not all(provided):
        raise ValueError("--file-path、--git-commit、--source-sha256 必须三者同时提供")
    if not promote_g5:
        raise ValueError("源码指纹三件套仅允许与 --promote-g5 联用")

    assert file_path is not None and git_commit is not None and source_sha256 is not None
    clean_path = file_path.strip()
    if not clean_path or clean_path.startswith("/") or ".." in clean_path or not FILE_PATH_RE.fullmatch(clean_path):
        raise ValueError(f"--file-path 格式非法: {file_path!r}")

    clean_commit = git_commit.strip()
    if not GIT_COMMIT_RE.fullmatch(clean_commit):
        raise ValueError(f"--git-commit 格式非法，需匹配 7~64 位十六进制: {git_commit!r}")

    clean_sha = source_sha256.strip()
    if not SHA256_RE.fullmatch(clean_sha):
        raise ValueError(f"--source-sha256 格式非法，需为 64 位十六进制 SHA256: {source_sha256!r}")
    return clean_path, clean_commit, clean_sha.lower()


def _validate_g4_bundle(
    *,
    file_path: str | None,
    git_commit: str | None,
    source_sha256: str | None,
    promote_g5: bool,
    resolved_symbol: str | None,
    timeframe: str,
    params: dict[str, Any] | None,
    backtest_max_dd: float | None,
    linked_wf06_trace_id: str | None,
) -> tuple[str, dict[str, Any]] | None:
    triplet = _validate_fingerprint_triplet(
        file_path=file_path,
        git_commit=git_commit,
        source_sha256=source_sha256,
        promote_g5=promote_g5,
    )
    if triplet is None:
        return None
    clean_path, clean_commit, clean_sha = triplet

    if not resolved_symbol:
        raise ValueError("写入 g4_promotion_bundle 必须提供或可推断有效 symbol")
    if params is not None and not isinstance(params, dict):
        raise ValueError("params 必须为 dict")

    payload: dict[str, Any] = {
        "file_path": clean_path,
        "source_sha256": clean_sha,
        "symbol": resolved_symbol,
        "timeframe": timeframe,
        "params": dict(params or {}),
        "defense_line": "HITL_HUMAN",
        "hitl_status": "approved_by_human",
        "hitl_approved": True,
        "linked_wf06_trace_id": linked_wf06_trace_id,
    }
    if backtest_max_dd is not None:
        payload["backtest_max_dd_pct"] = backtest_max_dd
    return clean_commit, payload


def _build_promote_and_bundle_sql(
    *,
    sid_hex: str,
    promote_g5: bool,
    capital_cap: float | None,
    magic: int | None,
    backtest_max_dd: float | None,
    g4_bundle: tuple[str, dict[str, Any]] | None,
) -> tuple[str, str, str, str, str]:
    g4b_cte = ""
    g4_written_expr = "false"
    if g4_bundle is not None:
        commit_hex = to_hex(g4_bundle[0])
        payload_hex = to_hex(json.dumps(g4_bundle[1], ensure_ascii=False))
        g4b_cte = f""",
    g4b AS (
      INSERT INTO gate_artifact (strategy_id, stage, kind, git_commit, author, payload)
      VALUES (
        convert_from(decode('{sid_hex}', 'hex'), 'UTF8'),
        'G4',
        'g4_promotion_bundle',
        convert_from(decode('{commit_hex}', 'hex'), 'UTF8'),
        'human_cio',
        convert_from(decode('{payload_hex}', 'hex'), 'UTF8')::jsonb
      )
      ON CONFLICT (strategy_id, stage, kind) DO UPDATE
        SET git_commit = EXCLUDED.git_commit,
            author = EXCLUDED.author,
            payload = EXCLUDED.payload,
            created_at = now()
      RETURNING kind
    )"""
        g4_written_expr = "(SELECT kind FROM g4b) = 'g4_promotion_bundle'"

    promote_cte = ""
    promoted_expr = "false"
    magic_expr = f"(SELECT magic FROM strategy WHERE strategy_id = convert_from(decode('{sid_hex}', 'hex'), 'UTF8'))"
    if promote_g5:
        set_parts = ["stage = 'G5'"]
        if capital_cap is not None:
            set_parts.append(f"capital_cap = {capital_cap}")
        if magic is not None:
            set_parts.append(f"magic = {magic}")
        if backtest_max_dd is not None:
            kill_hex = to_hex(json.dumps({"backtest_max_dd_pct": backtest_max_dd}, ensure_ascii=False))
            set_parts.append(
                f"kill_criteria = COALESCE(kill_criteria, '{{}}'::jsonb) || convert_from(decode('{kill_hex}', 'hex'), 'UTF8')::jsonb"
            )
        set_parts.append("updated_at = now()")
        set_clause = ", ".join(set_parts)
        promote_cte = f""",
    prom AS (
      UPDATE strategy
      SET {set_clause}
      WHERE strategy_id = convert_from(decode('{sid_hex}', 'hex'), 'UTF8')
      RETURNING stage, magic
    )"""
        promoted_expr = "(SELECT stage FROM prom) = 'G5'"
        magic_expr = "(SELECT magic FROM prom)"

    return g4b_cte, promote_cte, g4_written_expr, promoted_expr, magic_expr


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


def _check_promote_gate(
    *,
    decision: str,
    promote_g5: bool,
    override_veto: bool,
    has_ic: bool,
    any_veto: bool,
) -> None:
    if not promote_g5:
        return
    if decision != "approve":
        raise ValueError("--promote-g5 仅可与 --decision approve 联用")
    if not has_ic and not override_veto:
        raise ValueError("该策略尚无完整的 WF-06 四席评审记录，默认禁止推进 G5（如确需特批请显式传 --override-veto）")
    if any_veto and not override_veto:
        raise ValueError("该策略最新 WF-06 存在 veto_flag=true 否决票，默认禁止推进 G5（如确需人类 CIO 特批请显式传 --override-veto）")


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
    *,
    file_path: str | None = None,
    git_commit: str | None = None,
    source_sha256: str | None = None,
    symbol: str | None = None,
    timeframe: str = "H1",
    params: dict[str, Any] | None = None,
    magic: int | None = None,
    backtest_max_dd: float | None = None,
) -> dict[str, Any]:
    ic_rows = ctx.get("ic_rows") or []
    any_veto = any(r.get("veto_flag") is True for r in ic_rows)
    has_ic = len(ic_rows) >= 4

    _check_promote_gate(
        decision=decision,
        promote_g5=promote_g5,
        override_veto=override_veto,
        has_ic=has_ic,
        any_veto=any_veto,
    )

    clean_cap = _validate_positive_finite(capital_cap, "--capital-cap")
    clean_magic = _validate_magic(magic)
    clean_bt_dd = _validate_positive_finite(backtest_max_dd, "--backtest-max-dd", max_value=100.0)
    clean_tf = _validate_timeframe(timeframe)
    has_any_bundle = any(x is not None for x in (file_path, git_commit, source_sha256))
    resolved_symbol = _validate_symbol(symbol, ctx, required=has_any_bundle)
    g4_bundle = _validate_g4_bundle(
        file_path=file_path,
        git_commit=git_commit,
        source_sha256=source_sha256,
        promote_g5=promote_g5,
        resolved_symbol=resolved_symbol,
        timeframe=clean_tf,
        params=params,
        backtest_max_dd=clean_bt_dd,
        linked_wf06_trace_id=ctx.get("latest_wf06_trace_id"),
    )
    existing_magic = (ctx.get("strategy") or {}).get("magic")
    if g4_bundle is not None and clean_magic is None and existing_magic is None:
        raise ValueError("绑定 G4 晋级指纹推进 G5 时必须提供 --magic（或策略表已分配非空 magic）")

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
    verdict: dict[str, Any] = {
        "decision": decision,
        "reason": reason,
        "promote_g5": promote_g5,
        "capital_cap": clean_cap,
        "had_ic_veto": any_veto,
        "veto_overridden": bool(override_veto and (any_veto or not has_ic)),
        "g4_bundle_written": g4_bundle is not None,
    }
    if clean_magic is not None:
        verdict["magic"] = clean_magic
    if clean_bt_dd is not None:
        verdict["backtest_max_dd_pct"] = clean_bt_dd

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
    audit_detail: dict[str, Any] = {
        "trace_id": effective_trace,
        "decision": decision,
        "reason": reason,
        "promote_g5": promote_g5,
        "capital_cap": clean_cap,
        "veto_overridden": verdict["veto_overridden"],
        "g4_bundle_written": g4_bundle is not None,
    }
    if clean_magic is not None:
        audit_detail["magic"] = clean_magic
    if clean_bt_dd is not None:
        audit_detail["backtest_max_dd_pct"] = clean_bt_dd
    if g4_bundle is not None:
        audit_detail["git_commit"] = g4_bundle[0]
        audit_detail["file_path"] = g4_bundle[1]["file_path"]
        audit_detail["source_sha256"] = g4_bundle[1]["source_sha256"]

    audit_detail_hex = to_hex(json.dumps(audit_detail, ensure_ascii=False))
    action_name = "HUMAN_CIO_APPROVED" if decision == "approve" else "HUMAN_CIO_REJECTED"

    g4b_cte, promote_cte, g4_written_expr, promoted_expr, magic_expr = _build_promote_and_bundle_sql(
        sid_hex=sid_hex,
        promote_g5=promote_g5,
        capital_cap=clean_cap,
        magic=clean_magic,
        backtest_max_dd=clean_bt_dd,
        g4_bundle=g4_bundle,
    )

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
    ){g4b_cte}{promote_cte}
    SELECT json_build_object(
      'decision_log_id', (SELECT id FROM ins),
      'ts', (SELECT ts FROM ins),
      'trace_id', (SELECT trace_id FROM ins),
      'hitl_status', (SELECT hitl_status FROM ins),
      'prev_hash', (SELECT left(prev_hash, 12) FROM ins),
      'record_hash', (SELECT left(record_hash, 12) FROM ins),
      'audit_id', (SELECT audit_id FROM aud),
      'promoted_to_g5', {promoted_expr},
      'g4_bundle_written', {g4_written_expr},
      'magic', {magic_expr}
    )::text;
    """
    return run_psql_json(container, pg_user, sql)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="记录人类 CIO 终审签字（写入不可变 agent_decision_log）")
    parser.add_argument("--strategy-id", required=True, help="目标策略 ID")
    parser.add_argument("--decision", required=True, choices=["approve", "reject"], help="审批决定")
    parser.add_argument("--reason", required=True, help="人类 CIO 决策理由（强制填写，进入不可变黑匣子）")
    parser.add_argument("--trace-id", default="", help="关联的 WF-06 trace_id（留空则自动关联最新 WF-06）")
    parser.add_argument("--capital-cap", type=float, default=None, help="可选：核准的资金上限（USD）")
    parser.add_argument("--promote-g5", action="store_true", help="批准同时将 strategy.stage 推进至 G5（模拟盘准入）")
    parser.add_argument("--override-veto", action="store_true", help="显式特批覆盖二防否决票（将在 AAIA 审计中重点标红）")
    parser.add_argument("--file-path", default=None, help="可选（需三件套齐备且与 --promote-g5 联用）：Gitea 策略相对路径")
    parser.add_argument("--git-commit", default=None, help="可选（需三件套齐备且与 --promote-g5 联用）：Gitea main 分支 commit SHA")
    parser.add_argument("--source-sha256", default=None, help="可选（需三件套齐备且与 --promote-g5 联用）：策略源码 64 位 SHA256")
    parser.add_argument("--symbol", default=None, help="可选：目标交易标的（未提供时从 strategy.symbols[0] 推断）")
    parser.add_argument("--timeframe", default="H1", help="可选：策略周期，默认 H1（支持 M1/M5/M15/H1/H4/D1）")
    parser.add_argument("--params-json", default=None, help="可选：策略参数 JSON object")
    parser.add_argument("--magic", type=int, default=None, help="可选：分配给策略的 MT5 Magic Number（1..2147483647）")
    parser.add_argument("--backtest-max-dd", type=float, default=None, help="可选：回测最大回撤百分比（0 < x <= 100）")
    parser.add_argument("--container", default="n8n_postgres", help="PostgreSQL 容器名，默认 n8n_postgres")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if len(args.reason.strip()) < 4:
        print("错误: --reason 不能为空或过短，必须写明具体审批依据。", file=sys.stderr)
        return 2

    try:
        params = parse_params_json(args.params_json)
        _validate_positive_finite(args.capital_cap, "--capital-cap")
        _validate_magic(args.magic)
        _validate_positive_finite(args.backtest_max_dd, "--backtest-max-dd", max_value=100.0)
        _validate_timeframe(args.timeframe)
        if args.symbol is not None and not SYMBOL_RE.fullmatch(args.symbol.strip()):
            raise ValueError(f"--symbol 格式非法: {args.symbol!r}")
        _validate_fingerprint_triplet(
            file_path=args.file_path,
            git_commit=args.git_commit,
            source_sha256=args.source_sha256,
            promote_g5=args.promote_g5,
        )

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
            file_path=args.file_path,
            git_commit=args.git_commit,
            source_sha256=args.source_sha256,
            symbol=args.symbol,
            timeframe=args.timeframe,
            params=params,
            magic=args.magic,
            backtest_max_dd=args.backtest_max_dd,
        )
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
