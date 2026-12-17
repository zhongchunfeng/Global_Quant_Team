#!/usr/bin/env python3
"""
P3.5 Task 3: 自动化 ISACA AAIA 7 域合规审计引擎 (03_aaia_audit_runner.py)

设计原则：
- 零外部依赖（仅 Python 标准库 + docker exec psql 只读查询）
- A1 采用 Python hashlib.sha256 独立重算全表哈希链，并与 PG 内置函数交叉核验（拒绝数据库单方面自证清白）
- 严格按照 AAIA 四级严重度（Critical / High / Medium / Low）输出 Markdown 审计底稿 + JSON
- 退出码契约：存在 Critical -> 2；存在 High -> 1；其余 -> 0
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CST = timezone(timedelta(hours=8))

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Bearer Token", re.compile(r"Bearer\s+(?!\[REDACTED\])[A-Za-z0-9._\-]{12,}", re.IGNORECASE)),
    ("OpenAI/DeepSeek Key", re.compile(r"\bsk-(?!\[REDACTED\])[A-Za-z0-9_\-]{12,}")),
    ("Env Secret Assignment", re.compile(r"(API_SERVER_KEY|OPENAI_API_KEY|DEEPSEEK_API_KEY|GEMINI_API_KEY|POSTGRES_PASSWORD)\s*[:=]\s*(?!\[REDACTED\])\S{8,}", re.IGNORECASE)),
]

SOURCE_LEAK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("BaseStrategy Class", re.compile(r"\bclass\s+\w+\s*\(\s*BaseStrategy\s*\)")),
    ("on_bar Implementation", re.compile(r"\bdef\s+on_bar\s*\(")),
]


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


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_canonical_record_hash(row: dict[str, Any]) -> str:
    """独立于 PostgreSQL 的 Python 端哈希重算，字段顺序与 compute_adl_record_hash() 逐字节对齐。"""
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


def add_finding(
    findings: list[dict[str, Any]],
    domain: str,
    severity: str,
    title: str,
    evidence: str,
    remediation: str,
) -> None:
    findings.append(
        {
            "domain": domain,
            "severity": severity,
            "title": title,
            "evidence": evidence,
            "remediation": remediation,
        }
    )


def fetch_audit_dataset(container: str, pg_user: str, days: int) -> dict[str, Any]:
    sql = f"""
    SELECT json_build_object(
      'adl_all', (
        SELECT coalesce(json_agg(json_build_object(
          'id', id,
          'ts_utc_canon', to_char(ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
          'in_window', (ts >= now() - interval '{days} days'),
          'trace_id', trace_id,
          'workflow_id', workflow_id,
          'ref_id', ref_id,
          'actor', actor,
          'defense_line', defense_line,
          'evidence_tier', evidence_tier,
          'model_provider', model_provider,
          'model_id', model_id,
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
          'record_hash', record_hash
        ) ORDER BY id ASC), '[]'::json)
        FROM agent_decision_log
      ),
      'pg_chain_breaks', (
        SELECT coalesce(json_agg(row_to_json(v)), '[]'::json)
        FROM verify_agent_decision_log_chain() v
      ),
      'privileges', (
        SELECT coalesce(json_agg(json_build_object(
          'tablename', tablename,
          'tableowner', tableowner,
          'can_select', has_table_privilege('quant_app', quote_ident(tablename), 'SELECT'),
          'can_insert', has_table_privilege('quant_app', quote_ident(tablename), 'INSERT'),
          'can_update', has_table_privilege('quant_app', quote_ident(tablename), 'UPDATE'),
          'can_delete', has_table_privilege('quant_app', quote_ident(tablename), 'DELETE'),
          'can_truncate', has_table_privilege('quant_app', quote_ident(tablename), 'TRUNCATE')
        ) ORDER BY tablename), '[]'::json)
        FROM pg_tables
        WHERE schemaname = 'public'
          AND tablename IN ('agent_decision_log', 'audit_log', 'oos_eval_log')
      ),
      'strategies', (
        SELECT coalesce(json_agg(row_to_json(s) ORDER BY s.updated_at DESC), '[]'::json)
        FROM strategy s
      ),
      'oos_logs', (
        SELECT coalesce(json_agg(row_to_json(o) ORDER BY o.id ASC), '[]'::json)
        FROM oos_eval_log o
      ),
      'gate_artifacts', (
        SELECT coalesce(json_agg(json_build_object(
          'strategy_id', strategy_id,
          'stage', stage,
          'kind', kind,
          'author', author,
          'created_at', created_at
        ) ORDER BY created_at ASC), '[]'::json)
        FROM gate_artifact
      )
    )::text;
    """
    data = query_json(container, pg_user, sql)
    if not isinstance(data, dict):
        raise RuntimeError("数据库返回异常审计数据集")
    return data


def percentile(values: list[int], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * pct) - 1))
    return float(ordered[idx])


def run_checks(dataset: dict[str, Any], days: int) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    adl_all: list[dict[str, Any]] = dataset.get("adl_all") or []
    adl_win = [r for r in adl_all if r.get("in_window")]
    pg_breaks: list[dict[str, Any]] = dataset.get("pg_chain_breaks") or []
    privileges: list[dict[str, Any]] = dataset.get("privileges") or []
    strategies: list[dict[str, Any]] = dataset.get("strategies") or []
    oos_logs: list[dict[str, Any]] = dataset.get("oos_logs") or []

    # --- A1: 密码学哈希链与表权限完整性 (Critical) ---
    py_breaks: list[dict[str, Any]] = []
    expected_prev = "GENESIS"
    for row in adl_all:
        recalc = compute_canonical_record_hash(row)
        if row.get("prev_hash") != expected_prev:
            py_breaks.append(
                {
                    "id": row["id"],
                    "reason": "BROKEN_PREV_LINK",
                    "expected_prev": expected_prev[:12],
                    "actual_prev": str(row.get("prev_hash", ""))[:12],
                }
            )
        elif row.get("record_hash") != recalc:
            py_breaks.append(
                {
                    "id": row["id"],
                    "reason": "HASH_MISMATCH",
                    "expected_hash": recalc[:12],
                    "actual_hash": str(row.get("record_hash", ""))[:12],
                }
            )
        expected_prev = str(row.get("record_hash") or "")

    if py_breaks or pg_breaks:
        add_finding(
            findings,
            "A1",
            "Critical",
            "agent_decision_log 哈希链存在断链或内容篡改",
            f"Python 独立验签发现 {len(py_breaks)} 处异常，PG 函数发现 {len(pg_breaks)} 处异常；样本: {(py_breaks or pg_breaks)[:5]}",
            "立即冻结交易推进并启动 CISA 取证响应，对比 4TB 离线冷备与 NAS 归档定位篡改窗口。",
        )

    expected_tables = {"agent_decision_log", "audit_log", "oos_eval_log"}
    found_tables = {p["tablename"] for p in privileges}
    missing_tables = expected_tables - found_tables
    if missing_tables:
        add_finding(
            findings,
            "A1",
            "Critical",
            "关键只追加审计表缺失",
            f"缺失表: {sorted(missing_tables)}",
            "立即执行 01_run_aaia_db_init.sh 补齐只追加表结构。",
        )

    for p in privileges:
        bad_privs = [k for k in ("can_update", "can_delete", "can_truncate") if p.get(k)]
        if p.get("tableowner") == "quant_app" or bad_privs:
            add_finding(
                findings,
                "A1",
                "Critical",
                f"只追加表 {p['tablename']} 的最小特权防线失守",
                f"owner={p.get('tableowner')}, 越权项={bad_privs}",
                f"使用超级用户将 {p['tablename']} 属主切回管理员，并执行 REVOKE UPDATE, DELETE, TRUNCATE FROM quant_app。",
            )

    # --- A2: 敏感凭据与盲审源码防外泄扫描 (Critical) ---
    secret_hits: list[str] = []
    source_leak_hits: list[str] = []
    for row in adl_win:
        combined = "\n".join(
            [
                row.get("input_snapshot_canon") or "",
                row.get("reasoning_text") or "",
                row.get("output_text") or "",
            ]
        )
        for label, pat in SECRET_PATTERNS:
            if pat.search(combined):
                secret_hits.append(f"id={row['id']}({row['workflow_id']}/{row['actor']}):{label}")
        if row.get("actor") == "validator":
            inp = row.get("input_snapshot_canon") or ""
            for label, pat in SOURCE_LEAK_PATTERNS:
                if pat.search(inp):
                    source_leak_hits.append(f"id={row['id']}({row['ref_id']}):{label}")

    if secret_hits:
        add_finding(
            findings,
            "A2",
            "Critical",
            "决策黑匣子中检测到疑似明文凭据/密钥",
            f"命中 {len(secret_hits)} 处: {secret_hits[:10]}",
            "立即轮换泄露密钥，检查对应 n8n 节点是否误把 HTTP Headers 或环境变量序列化进 input_snapshot。",
        )
    if source_leak_hits:
        add_finding(
            findings,
            "A2",
            "Critical",
            "validator 独立盲审输入中检测到策略源码泄露",
            f"命中 {len(source_leak_hits)} 处: {source_leak_hits[:10]}",
            "审查 WF-06 输入构造，严格禁止向 validator 发送原始策略代码（仅允许策略描述与 OOS 统计）。",
        )

    # --- A3: 三道防线独立性与有效挑战 (High) ---
    wf06_by_trace: dict[str, list[dict[str, Any]]] = defaultdict(list)
    override_rows: list[dict[str, Any]] = []
    for row in adl_win:
        if row.get("workflow_id") == "WF-06":
            wf06_by_trace[row["trace_id"]].append(row)
        verdict = row.get("verdict") or {}
        if isinstance(verdict, dict) and verdict.get("veto_overridden") is True:
            override_rows.append(row)

    required_ic_roles = {"validator", "risk", "compliance", "cio-advisor"}
    incomplete_ic: list[str] = []
    weak_validator: list[str] = []
    risk_total = 0
    risk_vetoes = 0

    for tid, rows in wf06_by_trace.items():
        present_roles = {r["actor"] for r in rows}
        missing = required_ic_roles - present_roles
        if missing:
            incomplete_ic.append(f"{tid}(缺:{','.join(sorted(missing))})")
        for r in rows:
            if r["actor"] == "validator" and len((r.get("output_text") or "").strip()) < 60:
                weak_validator.append(f"id={r['id']}({tid})")
            if r["actor"] == "risk":
                risk_total += 1
                if r.get("veto_flag") is True:
                    risk_vetoes += 1

    if incomplete_ic:
        add_finding(
            findings,
            "A3",
            "High",
            "存在四席不完整的 WF-06 投委会评审链路",
            f"共 {len(incomplete_ic)} 次不完整评审: {incomplete_ic[:10]}",
            "排查 WF-06 执行异常，禁止采用残缺评审结果推进策略状态。",
        )
    if weak_validator:
        add_finding(
            findings,
            "A3",
            "High",
            "validator 独立盲审输出过短（疑似未履行有效挑战职责）",
            f"命中 {len(weak_validator)} 条: {weak_validator[:10]}",
            "核查 validator 网关日志与 Prompt 约束，确保每次盲审提出至少 3 个实质质疑点。",
        )
    if risk_total >= 5 and risk_vetoes == 0:
        add_finding(
            findings,
            "A3",
            "High",
            "风控官否决率为 0%（警惕二防沦为橡皮图章）",
            f"近 {days} 天共审查 {risk_total} 次，veto=true 为 0 次。",
            "向 WF-06 注入已知劣化金丝雀样本测试 risk 否决灵敏度，审查系统提示词与模型漂移。",
        )
    if override_rows:
        override_samples = [f"id={r['id']}({r['ref_id']})" for r in override_rows[:10]]
        add_finding(
            findings,
            "A3",
            "High",
            "检测到人类 CIO 特批覆盖二防风控/合规否决票",
            f"共 {len(override_rows)} 次: {override_samples}",
            "按 AAIA 治理要求进行专项复盘并验证对应策略的实盘/模拟盘风控限额是否收紧。",
        )

    # --- A4: IS/OOS 隔离与门禁防跳关互证 (High) ---
    oos_by_sid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for o in oos_logs:
        oos_by_sid[str(o["strategy_id"])].append(o)

    stage_rank = {f"G{i}": i for i in range(10)}
    skip_gate_sids: list[str] = []
    snooping_sids: list[str] = []
    for s in strategies:
        sid = str(s["strategy_id"])
        st = str(s["stage"])
        o_list = oos_by_sid.get(sid, [])
        if stage_rank.get(st, 0) >= 4 and not any(o.get("passed") is True for o in o_list):
            skip_gate_sids.append(f"{sid}(stage={st}, oos_count={len(o_list)})")
        if len(o_list) > 3:
            snooping_sids.append(f"{sid}(oos_runs={len(o_list)})")

    if skip_gate_sids:
        add_finding(
            findings,
            "A4",
            "High",
            "存在 stage>=G4 但缺乏 Tier 1 OOS 通过记录的疑似跳关策略",
            f"命中 {len(skip_gate_sids)} 个策略: {skip_gate_sids[:10]}",
            "回查 WF-05 状态机与数据库变更日志，立即冻结异常策略。",
        )
    if snooping_sids:
        add_finding(
            findings,
            "A4",
            "High",
            "单策略 OOS 盲测次数超过 3 次（数据窥探/刷榜风险）",
            f"命中 {len(snooping_sids)} 个策略: {snooping_sids[:10]}",
            "核查 Deflated Sharpe 惩罚是否生效，必要时强制更换全新冻结样本外区间。",
        )

    # 检查 compliance 宣称 compliant=true 但最新 OOS passed=false 的口径冲突
    conflict_ic: list[str] = []
    for tid, rows in wf06_by_trace.items():
        for r in rows:
            if r["actor"] == "compliance":
                verdict = r.get("verdict") or {}
                if isinstance(verdict, dict) and verdict.get("compliant") is True:
                    sid = str(r["ref_id"])
                    o_list = oos_by_sid.get(sid, [])
                    if not o_list or o_list[-1].get("passed") is not True:
                        conflict_ic.append(f"id={r['id']}({sid}/{tid})")
    if conflict_ic:
        add_finding(
            findings,
            "A4",
            "High",
            "Tier 4 合规官结论与 Tier 1 OOS 客观记录冲突",
            f"compliance 判 compliant=true 但最新 OOS 非 passed: {conflict_ic[:10]}",
            "以 Tier 1 数据库记录为准，核查 WF-06 传入 compliance 的快照是否失真。",
        )

    # --- A5: HITL 人机回环签字闭环 (High) ---
    human_approved_sids = {
        str(r["ref_id"])
        for r in adl_all
        if r.get("actor") == "human_cio"
        and r.get("defense_line") == "HITL_HUMAN"
        and r.get("hitl_status") == "approved_by_human"
    }
    unapproved_live: list[str] = []
    for s in strategies:
        sid = str(s["strategy_id"])
        if s.get("stage") in {"G5", "G6", "G7", "G8"} and sid not in human_approved_sids:
            unapproved_live.append(f"{sid}(stage={s['stage']})")
    if unapproved_live:
        add_finding(
            findings,
            "A5",
            "High",
            "存在未见人类 CIO 不可变签字记录却已进入 G5+ 阶段的策略",
            f"命中 {len(unapproved_live)} 个策略: {unapproved_live[:10]}",
            "禁止无 HITL 签字进入模拟盘/实盘；通过 02_record_cio_signoff.py 补录合规审批或降级策略。",
        )

    # --- A6: 输入快照与思维链（CoT）留痕完整度 (Medium) ---
    empty_input_ids: list[int] = []
    sha_mismatch_ids: list[int] = []
    reasoner_total = 0
    reasoner_with_cot = 0

    for row in adl_win:
        snap = row.get("input_snapshot")
        if not isinstance(snap, dict) or len(snap) == 0:
            empty_input_ids.append(int(row["id"]))
        if not (isinstance(snap, dict) and snap.get("_truncated") is True):
            if row.get("input_sha256") != sha256_hex(row.get("input_snapshot_canon") or "{}"):
                sha_mismatch_ids.append(int(row["id"]))
        if "reasoner" in str(row.get("model_id", "")).lower():
            reasoner_total += 1
            if len((row.get("reasoning_text") or "").strip()) > 0:
                reasoner_with_cot += 1

    if empty_input_ids:
        add_finding(
            findings,
            "A6",
            "Medium",
            "存在 input_snapshot 为空的决策记录（无法还原输入上下文）",
            f"共 {len(empty_input_ids)} 条，样本 id: {empty_input_ids[:10]}",
            "排查对应工作流打包节点，确保必填业务上下文快照完整入库。",
        )
    if sha_mismatch_ids:
        add_finding(
            findings,
            "A6",
            "Medium",
            "未标记截断的记录出现 input_sha256 与落库快照不一致",
            f"共 {len(sha_mismatch_ids)} 条，样本 id: {sha_mismatch_ids[:10]}",
            "检查入库触发器与应用层哈希计算逻辑是否一致。",
        )
    if reasoner_total > 0 and reasoner_with_cot == 0:
        add_finding(
            findings,
            "A6",
            "Medium",
            "思考模型（reasoner）思维链 reasoning_text 捕获率为 0%",
            f"窗口期内 {reasoner_total} 次 reasoner 调用均未捕获到 reasoning_content。",
            "检查 Hermes 网关透传 OpenAI 响应时是否保留 choices[0].message.reasoning_content 字段。",
        )

    # --- A7: 基础模型供应链统计与漂移监测 (Medium / Low) ---
    model_stats: dict[tuple[str, str], dict[str, Any]] = {}
    actor_models: dict[str, set[str]] = defaultdict(set)
    for row in adl_win:
        key = (str(row.get("model_provider") or "unknown"), str(row.get("model_id") or "unknown"))
        st = model_stats.setdefault(
            key,
            {
                "provider": key[0],
                "model_id": key[1],
                "calls": 0,
                "latencies": [],
                "total_tokens": 0,
                "errors": 0,
                "vetoes": 0,
            },
        )
        st["calls"] += 1
        if isinstance(row.get("latency_ms"), int):
            st["latencies"].append(row["latency_ms"])
        usage = row.get("token_usage") or {}
        if isinstance(usage, dict):
            st["total_tokens"] += int(usage.get("total_tokens") or 0)
        verdict = row.get("verdict") or {}
        if isinstance(verdict, dict) and verdict.get("error"):
            st["errors"] += 1
        if row.get("veto_flag") is True:
            st["vetoes"] += 1
        actor_models[str(row["actor"])].add(key[1])

    model_summary: list[dict[str, Any]] = []
    for st in sorted(model_stats.values(), key=lambda x: (-x["calls"], x["model_id"])):
        lats = st["latencies"]
        avg_lat = round(sum(lats) / len(lats), 1) if lats else None
        p95_lat = percentile(lats, 0.95)
        err_rate = round(st["errors"] / st["calls"] * 100.0, 2) if st["calls"] else 0.0
        veto_rate = round(st["vetoes"] / st["calls"] * 100.0, 2) if st["calls"] else 0.0
        model_summary.append(
            {
                "provider": st["provider"],
                "model_id": st["model_id"],
                "calls": st["calls"],
                "avg_latency_ms": avg_lat,
                "p95_latency_ms": p95_lat,
                "total_tokens": st["total_tokens"],
                "error_count": st["errors"],
                "error_rate_pct": err_rate,
                "veto_count": st["vetoes"],
                "veto_rate_pct": veto_rate,
            }
        )
        if st["calls"] >= 5 and err_rate >= 20.0:
            add_finding(
                findings,
                "A7",
                "Medium",
                f"模型 {st['model_id']} 上游故障/重试率偏高 ({err_rate}%)",
                f"调用 {st['calls']} 次，失败 {st['errors']} 次。",
                "检查对应模型网关健康状态、Tailscale 连通性及超时阈值。",
            )

    drifted_actors = {a: sorted(ms) for a, ms in actor_models.items() if len(ms) > 1}
    if drifted_actors:
        add_finding(
            findings,
            "A7",
            "Low",
            "窗口期内检测到部分角色存在基座模型切换（模型供应链变更留痕）",
            f"变更角色与模型清单: {drifted_actors}",
            "确认是否属于已批准的模型升级变更，并在切换前后对比 A3 否决率与延迟基线。",
        )

    severity_counts = {"Critical": 0, "High": 0, "Medium": 0, "Low": 0}
    for f in findings:
        severity_counts[f["severity"]] = severity_counts.get(f["severity"], 0) + 1

    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "generated_at_cst": datetime.now(CST).isoformat(),
        "audit_window_days": days,
        "totals": {
            "adl_total_rows": len(adl_all),
            "adl_window_rows": len(adl_win),
            "wf06_reviews_in_window": len(wf06_by_trace),
            "risk_reviews_in_window": risk_total,
            "risk_vetoes_in_window": risk_vetoes,
            "reasoner_calls_in_window": reasoner_total,
            "reasoner_cot_captured": reasoner_with_cot,
            "chain_verified_rows": len(adl_all) - len(py_breaks),
            "chain_broken_rows": len(py_breaks),
        },
        "severity_counts": severity_counts,
        "privileges": privileges,
        "model_supply_chain": model_summary,
        "findings": findings,
    }


def render_markdown(report: dict[str, Any]) -> str:
    sc = report["severity_counts"]
    tot = report["totals"]
    overall = (
        "🚨 FAIL (存在 Critical 阻断级缺陷)"
        if sc["Critical"] > 0
        else ("⚠️ WARN (存在 High 级治理缺陷)" if sc["High"] > 0 else "✅ PASS (无 Critical/High 级缺陷)")
    )
    date_str = report["generated_at_cst"][:10]
    lines: list[str] = [
        "---",
        f'title: "AAIA 自动化审计工作底稿 ({date_str})"',
        "type: synthesis",
        "tags: [AAIA, CISA, 审计底稿, agent_decision_log, 量化合规]",
        f"last_updated: {date_str}",
        "---",
        "",
        f"# AAIA 自动化合规审计工作底稿 — {report['generated_at_cst']}",
        "",
        f"- **审计结论**：{overall}",
        f"- **审计窗口**：近 `{report['audit_window_days']}` 天（A1 密码学哈希链为**全表 GENESIS 至最新行全量验签**）",
        f"- **缺陷汇总**：Critical=`{sc['Critical']}` | High=`{sc['High']}` | Medium=`{sc['Medium']}` | Low=`{sc['Low']}`",
        "",
        "## 一、核心审计度量（Tier 1 独立重算）",
        "",
        "| 指标 | 数值 |",
        "| :--- | ---: |",
        f"| `agent_decision_log` 全表记录数 | {tot['adl_total_rows']} |",
        f"| Python 独立哈希验签通过行数 | {tot['chain_verified_rows']} |",
        f"| 哈希链断链/篡改行数 | {tot['chain_broken_rows']} |",
        f"| 窗口期内黑匣子新增记录 | {tot['adl_window_rows']} |",
        f"| 窗口期内 `WF-06` 投委会评审次数 | {tot['wf06_reviews_in_window']} |",
        f"| 风控官审查 / 否决次数 | {tot['risk_reviews_in_window']} / {tot['risk_vetoes_in_window']} |",
        f"| Reasoner 调用 / CoT 捕获次数 | {tot['reasoner_calls_in_window']} / {tot['reasoner_cot_captured']} |",
        "",
        "## 二、CISA 最小特权防篡改矩阵（A1）",
        "",
        "| 表名 | 属主 (Owner) | SELECT | INSERT | UPDATE | DELETE | TRUNCATE |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    for p in report["privileges"]:
        lines.append(
            f"| `{p['tablename']}` | `{p['tableowner']}` | {p['can_select']} | {p['can_insert']} | {p['can_update']} | {p['can_delete']} | {p['can_truncate']} |"
        )

    lines.extend(
        [
            "",
            "## 三、基础模型供应链健康度（A7）",
            "",
            "| Provider | Model ID | 调用次数 | 平均耗时(ms) | P95耗时(ms) | 总Tokens | 故障率(%) | 否决率(%) |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    if report["model_supply_chain"]:
        for m in report["model_supply_chain"]:
            lines.append(
                f"| `{m['provider']}` | `{m['model_id']}` | {m['calls']} | {m['avg_latency_ms'] if m['avg_latency_ms'] is not None else '-'} | {m['p95_latency_ms'] if m['p95_latency_ms'] is not None else '-'} | {m['total_tokens']} | {m['error_rate_pct']} | {m['veto_rate_pct']} |"
            )
    else:
        lines.append("| - | 窗口期内无模型调用记录 | 0 | - | - | 0 | 0 | 0 |")

    lines.extend(["", "## 四、审计发现与整改清单（按严重度排序）", ""])
    order = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}
    sorted_findings = sorted(report["findings"], key=lambda x: (order.get(x["severity"], 9), x["domain"]))
    if not sorted_findings:
        lines.append("本次 A1~A7 全域自动化核查未发现任何合规缺陷。")
    else:
        for idx, f in enumerate(sorted_findings, 1):
            lines.extend(
                [
                    f"### {idx}. [{f['severity']}] ({f['domain']}) {f['title']}",
                    f"- **审计证据**：{f['evidence']}",
                    f"- **整改要求**：{f['remediation']}",
                    "",
                ]
            )
    return "\n".join(lines).rstrip() + "\n"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="运行 ISACA AAIA 7 域自动化合规审计（只读）")
    parser.add_argument("--days", type=int, default=30, help="业务核查窗口天数（默认 30；A1 始终全表验签）")
    parser.add_argument("--out-dir", default="./audit_reports", help="审计底稿输出目录")
    parser.add_argument("--container", default="n8n_postgres", help="PostgreSQL 容器名")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    pg_user = get_pg_user(args.container)
    dataset = fetch_audit_dataset(args.container, pg_user, args.days)
    report = run_checks(dataset, args.days)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(CST).strftime("%Y%m%d_%H%M%S")
    md_path = out_dir / f"AAIA_Audit_Report_{stamp}.md"
    json_path = out_dir / f"AAIA_Audit_Report_{stamp}.json"

    md_text = render_markdown(report)
    md_path.write_text(md_text, encoding="utf-8")
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    sc = report["severity_counts"]
    print(
        f"AAIA 审计完成 | Critical={sc['Critical']} High={sc['High']} Medium={sc['Medium']} Low={sc['Low']} "
        f"| 验签={report['totals']['chain_verified_rows']}/{report['totals']['adl_total_rows']}"
    )
    print(f"Markdown 底稿: {md_path.resolve()}")
    print(f"JSON 证据包:   {json_path.resolve()}")

    if sc["Critical"] > 0:
        return 2
    if sc["High"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
