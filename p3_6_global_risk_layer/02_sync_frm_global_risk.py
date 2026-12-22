#!/usr/bin/env python3
"""P3.6 & V4.0: Global FRM V2 (:8703) -> quant_ops 统一风险数据模型同步、24 顶点历史与只追加快照归档工具。

职责与安全红线:
1. 纯 Python 标准库实现（零第三方依赖），可运行于 NUC 宿主机或 quant_ops_console 容器内。
2. 仅通过环境变量读取 FRM_BRIDGE_URL / FRM_QUANT_SERVICE_TOKEN 与数据库连接参数，严禁硬编码密钥或日志打印明文 Token。
3. 支持两种受控模式:
   - incremental: 同步近 N 天因果体制历史、PIT 宏观序列、极端禁交建议 + 24 顶点日频历史 + 只追加实盘快照与完整风险模型快照
   - backfill: 一次性全量回补（默认 2500 天，覆盖 2019-10 至今）+ 实盘快照与完整风险模型快照归档
4. 数据库写入全部采用 Hex 编码 + jsonb_to_recordset 参数化批量写入，免疫任何特殊字符与注入风险。
5. 输出标准 Markdown 底稿与 JSON 证据包，供 :8710 全栈指挥中心直接渲染。
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from risk_data_model import (  # noqa: E402
    SCHEMA_VERSION,
    build_compact_seat_digests,
    extract_vertex_history_rows,
    normalize_risk_terminal_payload,
)


def _fetch_json(url: str, token: str, timeout: float = 30.0) -> Any:
    headers = {"Accept": "application/json"}
    if token:
        headers["X-FRM-Service-Token"] = token
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw)


def _fetch_optional_json(url: str, token: str, timeout: float = 25.0) -> tuple[Any, str | None]:
    try:
        return _fetch_json(url, token, timeout=timeout), None
    except Exception as exc:
        return None, str(exc)


def _hex_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8").hex()


def _run_psql(sql: str) -> str:
    """支持容器直连 PG (QUANT_DB_HOST/psql) 或宿主机 docker exec n8n_postgres 双模式。"""
    db_host = (os.environ.get("QUANT_DB_HOST") or os.environ.get("QUANT_PG_HOST") or "").strip()
    db_port = (os.environ.get("QUANT_DB_PORT") or os.environ.get("QUANT_PG_PORT") or "5432").strip()
    db_name = (os.environ.get("QUANT_DB_NAME") or os.environ.get("QUANT_PG_DB") or "quant_ops").strip()
    db_user = (os.environ.get("QUANT_DB_USER") or os.environ.get("QUANT_PG_USER") or "quant_app").strip()
    db_pass = (os.environ.get("QUANT_DB_PASSWORD") or os.environ.get("PGPASSWORD") or "").strip()

    if db_host and shutil.which("psql"):
        env = dict(os.environ)
        if db_pass:
            env["PGPASSWORD"] = db_pass
        cmd = [
            "psql",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            db_host,
            "-p",
            db_port,
            "-U",
            db_user,
            "-d",
            db_name,
            "-t",
            "-A",
        ]
        proc = subprocess.run(cmd, input=sql, text=True, capture_output=True, env=env, timeout=60)
        if proc.returncode != 0:
            raise RuntimeError(f"psql 执行失败: {proc.stderr.strip()}")
        return proc.stdout.strip()

    if shutil.which("docker"):
        cmd = [
            "docker",
            "exec",
            "-i",
            "n8n_postgres",
            "psql",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            db_user,
            "-d",
            db_name,
            "-t",
            "-A",
        ]
        proc = subprocess.run(cmd, input=sql, text=True, capture_output=True, timeout=60)
        if proc.returncode != 0:
            pg_super = os.environ.get("PG_SUPERUSER", "").strip()
            if pg_super:
                cmd_s = [
                    "docker",
                    "exec",
                    "-i",
                    "n8n_postgres",
                    "psql",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-U",
                    pg_super,
                    "-d",
                    db_name,
                    "-t",
                    "-A",
                ]
                proc2 = subprocess.run(cmd_s, input=sql, text=True, capture_output=True, timeout=60)
                if proc2.returncode == 0:
                    return proc2.stdout.strip()
            raise RuntimeError(f"docker psql 执行失败: {proc.stderr.strip()}")
        return proc.stdout.strip()

    raise RuntimeError("未找到可用的 psql 客户端或 docker 命令，无法写入 PostgreSQL")


def _upsert_regime_history(rows: list[dict[str, Any]], model_version: str, snapshot_hash: str) -> int:
    if not rows:
        return 0
    enriched = [
        {
            **r,
            "model_version": model_version,
            "snapshot_hash": snapshot_hash,
        }
        for r in rows
    ]
    hex_str = _hex_json(enriched)
    sql = f"""
WITH payload AS (
  SELECT * FROM jsonb_to_recordset(
    convert_from(decode('{hex_str}', 'hex'), 'UTF8')::jsonb
  ) AS t(
    ref_date DATE,
    model_version TEXT,
    release_time TIMESTAMPTZ,
    regime TEXT,
    composite_stress_score NUMERIC,
    stress_slope_5d NUMERIC,
    global_position_scale NUMERIC,
    spy_ewma_es_975_pct NUMERIC,
    vix NUMERIC,
    vix_term_ratio NUMERIC,
    skew NUMERIC,
    move NUMERIC,
    hy_oas_pct NUMERIC,
    fed_net_liq_bn NUMERIC,
    fed_net_liq_4w_chg_pct NUMERIC,
    absorption_ratio_pct NUMERIC,
    absorption_ratio_zscore NUMERIC,
    carry_unwind_score NUMERIC,
    simm_squeeze_score NUMERIC,
    bucket_scales JSONB,
    snapshot_hash TEXT
  )
),
upserted AS (
  INSERT INTO global_risk_regime_history (
    ref_date, model_version, release_time, regime, composite_stress_score,
    stress_slope_5d, global_position_scale, spy_ewma_es_975_pct,
    vix, vix_term_ratio, skew, move, hy_oas_pct,
    fed_net_liq_bn, fed_net_liq_4w_chg_pct,
    absorption_ratio_pct, absorption_ratio_zscore,
    carry_unwind_score, simm_squeeze_score, bucket_scales, snapshot_hash
  )
  SELECT
    ref_date, model_version, release_time, regime, composite_stress_score,
    COALESCE(stress_slope_5d, 0), global_position_scale, spy_ewma_es_975_pct,
    vix, vix_term_ratio, skew, move, hy_oas_pct,
    fed_net_liq_bn, fed_net_liq_4w_chg_pct,
    absorption_ratio_pct, absorption_ratio_zscore,
    carry_unwind_score, simm_squeeze_score, COALESCE(bucket_scales, '{{}}'::jsonb), COALESCE(snapshot_hash, '')
  FROM payload
  ON CONFLICT (ref_date, model_version) DO UPDATE SET
    release_time = EXCLUDED.release_time,
    regime = EXCLUDED.regime,
    composite_stress_score = EXCLUDED.composite_stress_score,
    stress_slope_5d = EXCLUDED.stress_slope_5d,
    global_position_scale = EXCLUDED.global_position_scale,
    spy_ewma_es_975_pct = EXCLUDED.spy_ewma_es_975_pct,
    vix = EXCLUDED.vix,
    vix_term_ratio = EXCLUDED.vix_term_ratio,
    skew = EXCLUDED.skew,
    move = EXCLUDED.move,
    hy_oas_pct = EXCLUDED.hy_oas_pct,
    fed_net_liq_bn = EXCLUDED.fed_net_liq_bn,
    fed_net_liq_4w_chg_pct = EXCLUDED.fed_net_liq_4w_chg_pct,
    absorption_ratio_pct = EXCLUDED.absorption_ratio_pct,
    absorption_ratio_zscore = EXCLUDED.absorption_ratio_zscore,
    carry_unwind_score = EXCLUDED.carry_unwind_score,
    simm_squeeze_score = EXCLUDED.simm_squeeze_score,
    bucket_scales = EXCLUDED.bucket_scales,
    snapshot_hash = EXCLUDED.snapshot_hash,
    ingested_at = now()
  RETURNING 1
)
SELECT count(*) FROM upserted;
"""
    out = _run_psql(sql)
    return int(out.splitlines()[-1].strip()) if out else 0


def _upsert_macro_pit(rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    total = 0
    batch_size = 2000
    for i in range(0, len(rows), batch_size):
        chunk = rows[i : i + batch_size]
        hex_str = _hex_json(chunk)
        sql = f"""
WITH payload AS (
  SELECT * FROM jsonb_to_recordset(
    convert_from(decode('{hex_str}', 'hex'), 'UTF8')::jsonb
  ) AS t(
    series_id TEXT,
    ref_period TEXT,
    release_time TIMESTAMPTZ,
    actual NUMERIC,
    forecast NUMERIC,
    previous NUMERIC,
    unit TEXT,
    source TEXT
  )
),
upserted AS (
  INSERT INTO macro_indicators (
    series_id, ref_period, release_time, actual, forecast, previous, unit, source
  )
  SELECT series_id, ref_period, release_time, actual, forecast, previous, unit, source
  FROM payload
  ON CONFLICT (series_id, ref_period, release_time) DO UPDATE SET
    actual = EXCLUDED.actual,
    previous = EXCLUDED.previous,
    ingested_at = now()
  RETURNING 1
)
SELECT count(*) FROM upserted;
"""
        out = _run_psql(sql)
        total += int(out.splitlines()[-1].strip()) if out else 0
    return total


def _insert_blackout_advisories(rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    hex_str = _hex_json(rows)
    sql = f"""
WITH advisories AS (
  SELECT * FROM jsonb_to_recordset(
    convert_from(decode('{hex_str}', 'hex'), 'UTF8')::jsonb
  ) AS t(
    event_id TEXT,
    symbol TEXT,
    event_name TEXT,
    impact TEXT,
    start_ts TIMESTAMPTZ,
    end_ts TIMESTAMPTZ,
    source_agent TEXT
  )
),
inserted AS (
  INSERT INTO blackout_events (
    event_id, symbol, event_name, impact, start_ts, end_ts, source_agent
  )
  SELECT event_id, symbol, event_name, impact, start_ts, end_ts, source_agent
  FROM advisories
  ON CONFLICT (event_id) DO NOTHING
  RETURNING 1
)
SELECT count(*) FROM inserted;
"""
    out = _run_psql(sql)
    return int(out.splitlines()[-1].strip()) if out else 0


def _append_snapshot_log(
    risk_gate: dict[str, Any],
    cro_brief: dict[str, Any],
    trigger_source: str,
) -> dict[str, Any]:
    record = {
        "snapshot_hash": str(risk_gate.get("snapshot_hash", "unknown")),
        "data_trust_status": str(risk_gate.get("data_trust_status", "PARTIAL_DEGRADED")),
        "regime": str(risk_gate.get("regime", "FRAGILE")),
        "composite_stress_score": float(risk_gate.get("composite_stress_score", 0.0)),
        "stress_slope_5d": float(risk_gate.get("stress_slope_5d", 0.0)),
        "global_position_scale": float(risk_gate.get("global_position_scale", 1.0)),
        "trading_halt_recommended": bool(risk_gate.get("trading_halt_recommended", False)),
        "halt_reasons": risk_gate.get("halt_reasons", []),
        "bucket_risk_gates": risk_gate.get("bucket_risk_gates", []),
        "symbol_overrides": risk_gate.get("symbol_overrides", []),
        "cro_brief_md": str(cro_brief.get("summary_markdown", "")),
        "trigger_source": trigger_source,
    }
    hex_str = _hex_json(record)
    sql = f"""
WITH prev AS (
  SELECT regime AS prev_regime
  FROM global_risk_snapshot_log
  ORDER BY observed_at DESC, id DESC
  LIMIT 1
),
src AS (
  SELECT * FROM jsonb_to_record(
    convert_from(decode('{hex_str}', 'hex'), 'UTF8')::jsonb
  ) AS t(
    snapshot_hash TEXT,
    data_trust_status TEXT,
    regime TEXT,
    composite_stress_score NUMERIC,
    stress_slope_5d NUMERIC,
    global_position_scale NUMERIC,
    trading_halt_recommended BOOLEAN,
    halt_reasons JSONB,
    bucket_risk_gates JSONB,
    symbol_overrides JSONB,
    cro_brief_md TEXT,
    trigger_source TEXT
  )
),
ins AS (
  INSERT INTO global_risk_snapshot_log (
    snapshot_hash, data_trust_status, regime, prev_regime, regime_changed,
    composite_stress_score, stress_slope_5d, global_position_scale,
    trading_halt_recommended, halt_reasons, bucket_risk_gates,
    symbol_overrides, cro_brief_md, trigger_source
  )
  SELECT
    s.snapshot_hash,
    s.data_trust_status,
    s.regime,
    (SELECT prev_regime FROM prev),
    CASE
      WHEN (SELECT prev_regime FROM prev) IS NULL THEN false
      WHEN (SELECT prev_regime FROM prev) <> s.regime THEN true
      ELSE false
    END,
    s.composite_stress_score,
    s.stress_slope_5d,
    s.global_position_scale,
    s.trading_halt_recommended,
    s.halt_reasons,
    s.bucket_risk_gates,
    s.symbol_overrides,
    s.cro_brief_md,
    s.trigger_source
  FROM src s
  RETURNING id, prev_regime, regime_changed
)
SELECT json_build_object('id', id, 'prev_regime', prev_regime, 'regime_changed', regime_changed)::text FROM ins;
"""
    out = _run_psql(sql)
    if out:
        return json.loads(out.splitlines()[-1].strip())
    return {"id": None, "prev_regime": None, "regime_changed": False}


def _upsert_vertex_history(rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    hex_str = _hex_json(rows)
    sql = f"""
WITH payload AS (
  SELECT * FROM jsonb_to_recordset(
    convert_from(decode('{hex_str}', 'hex'), 'UTF8')::jsonb
  ) AS t(
    ref_date DATE,
    symbol TEXT,
    asset_name TEXT,
    category TEXT,
    asset_bucket TEXT,
    liquidity_horizon_days INTEGER,
    cond_volatility_1d NUMERIC,
    ewma_es_975 NUMERIC,
    garch_evt_es_975 NUMERIC,
    tail_gap_bps NUMERIC,
    frtb_lh_es_975 NUMERIC,
    gpd_xi NUMERIC,
    skewness NUMERIC,
    excess_kurtosis NUMERIC,
    hill_tail_index NUMERIC,
    leverage_corr NUMERIC,
    model_status TEXT,
    snapshot_hash TEXT
  )
),
upserted AS (
  INSERT INTO global_risk_vertex_history (
    ref_date, symbol, asset_name, category, asset_bucket, liquidity_horizon_days,
    cond_volatility_1d, ewma_es_975, garch_evt_es_975, tail_gap_bps,
    frtb_lh_es_975, gpd_xi, skewness, excess_kurtosis, hill_tail_index,
    leverage_corr, model_status, snapshot_hash
  )
  SELECT
    ref_date, symbol, asset_name, category, asset_bucket, liquidity_horizon_days,
    cond_volatility_1d, ewma_es_975, garch_evt_es_975, tail_gap_bps,
    frtb_lh_es_975, gpd_xi, skewness, excess_kurtosis, hill_tail_index,
    leverage_corr, model_status, snapshot_hash
  FROM payload
  ON CONFLICT (ref_date, symbol) DO UPDATE SET
    asset_name = EXCLUDED.asset_name,
    category = EXCLUDED.category,
    asset_bucket = EXCLUDED.asset_bucket,
    liquidity_horizon_days = EXCLUDED.liquidity_horizon_days,
    cond_volatility_1d = EXCLUDED.cond_volatility_1d,
    ewma_es_975 = EXCLUDED.ewma_es_975,
    garch_evt_es_975 = EXCLUDED.garch_evt_es_975,
    tail_gap_bps = EXCLUDED.tail_gap_bps,
    frtb_lh_es_975 = EXCLUDED.frtb_lh_es_975,
    gpd_xi = EXCLUDED.gpd_xi,
    skewness = EXCLUDED.skewness,
    excess_kurtosis = EXCLUDED.excess_kurtosis,
    hill_tail_index = EXCLUDED.hill_tail_index,
    leverage_corr = EXCLUDED.leverage_corr,
    model_status = EXCLUDED.model_status,
    snapshot_hash = EXCLUDED.snapshot_hash,
    ingested_at = now()
  RETURNING 1
)
SELECT count(*) FROM upserted;
"""
    out = _run_psql(sql)
    return int(out.splitlines()[-1].strip()) if out else 0


def _append_model_snapshot(
    raw_snapshot: dict[str, Any],
    normalized: dict[str, Any],
    watchlist: list[dict[str, Any]],
    models: list[dict[str, Any]],
    security: dict[str, Any],
    trigger_source: str,
) -> int | None:
    shared = normalized.get("shared_core") or {}
    meta = normalized.get("meta") or {}
    kpi_metrics = {
        **(normalized.get("kpi_map") or {}),
        "headline_summary": shared.get("headline_summary", ""),
    }
    gov_meta = {
        "row_count_prices": meta.get("row_count_prices", 0),
        "row_count_macro": meta.get("row_count_macro", 0),
        "start_date": meta.get("start_date", ""),
        "end_date": meta.get("end_date", ""),
        "lineage": (normalized.get("governance") or {}).get("lineage") or [],
        "data_quality": raw_snapshot.get("data_quality") or [],
        "models": models,
        "security": security,
    }
    record = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_hash": str(shared.get("snapshot_hash") or "unknown"),
        "data_mode": str(meta.get("data_mode") or "LIVE_KEYLESS_GLOBAL"),
        "data_trust_status": str(shared.get("data_trust_status") or "VERIFIED_LIVE"),
        "regime": str(shared.get("regime") or "FRAGILE"),
        "composite_stress_score": float(shared.get("composite_stress_score") or 0.0),
        "stress_slope_5d": float(shared.get("stress_slope_5d") or 0.0),
        "global_position_scale": float(shared.get("global_position_scale") or 1.0),
        "trading_halt_recommended": bool(shared.get("trading_halt_recommended", False)),
        "halt_reasons": shared.get("halt_reasons") or [],
        "kpi_metrics": kpi_metrics,
        "bucket_risk_gates": shared.get("bucket_risk_gates") or [],
        "symbol_overrides": shared.get("symbol_overrides") or [],
        "tail_risks": raw_snapshot.get("tail_risks") or [],
        "stylized_facts": raw_snapshot.get("stylized_facts") or [],
        "contagion_summary": raw_snapshot.get("contagion") or {},
        "credit_liquidity": raw_snapshot.get("credit_liquidity") or {},
        "credit_watchlist": watchlist,
        "portfolio_sandbox": raw_snapshot.get("default_portfolio") or {},
        "governance_meta": gov_meta,
        "seat_digests": build_compact_seat_digests(normalized),
        "trigger_source": trigger_source,
    }
    hex_str = _hex_json(record)
    sql = f"""
WITH src AS (
  SELECT * FROM jsonb_to_record(
    convert_from(decode('{hex_str}', 'hex'), 'UTF8')::jsonb
  ) AS t(
    schema_version TEXT,
    snapshot_hash TEXT,
    data_mode TEXT,
    data_trust_status TEXT,
    regime TEXT,
    composite_stress_score NUMERIC,
    stress_slope_5d NUMERIC,
    global_position_scale NUMERIC,
    trading_halt_recommended BOOLEAN,
    halt_reasons JSONB,
    kpi_metrics JSONB,
    bucket_risk_gates JSONB,
    symbol_overrides JSONB,
    tail_risks JSONB,
    stylized_facts JSONB,
    contagion_summary JSONB,
    credit_liquidity JSONB,
    credit_watchlist JSONB,
    portfolio_sandbox JSONB,
    governance_meta JSONB,
    seat_digests JSONB,
    trigger_source TEXT
  )
),
ins AS (
  INSERT INTO global_risk_model_snapshots (
    schema_version, snapshot_hash, data_mode, data_trust_status, regime,
    composite_stress_score, stress_slope_5d, global_position_scale,
    trading_halt_recommended, halt_reasons, kpi_metrics, bucket_risk_gates,
    symbol_overrides, tail_risks, stylized_facts, contagion_summary,
    credit_liquidity, credit_watchlist, portfolio_sandbox, governance_meta,
    seat_digests, trigger_source
  )
  SELECT
    schema_version, snapshot_hash, data_mode, data_trust_status, regime,
    composite_stress_score, stress_slope_5d, global_position_scale,
    trading_halt_recommended, halt_reasons, kpi_metrics, bucket_risk_gates,
    symbol_overrides, tail_risks, stylized_facts, contagion_summary,
    credit_liquidity, credit_watchlist, portfolio_sandbox, governance_meta,
    seat_digests, trigger_source
  FROM src
  RETURNING id
)
SELECT id FROM ins;
"""
    out = _run_psql(sql)
    return int(out.splitlines()[-1].strip()) if out else None


def _render_markdown(report: dict[str, Any]) -> str:
    gate = report.get("live_risk_gate", {})
    snap_meta = report.get("snapshot_log", {})
    lines = [
        f"# L0 全球宏观风险与全栈风险模型同步报告（`{report['mode']}`）",
        "",
        f"- **执行时间 (UTC)**：`{report['executed_at_utc']}`",
        f"- **上游 FRM 端点**：`{report['frm_bridge_url']}`",
        f"- **实时快照 Hash**：`#{gate.get('snapshot_hash', 'N/A')}`（可信度：`{gate.get('data_trust_status', 'N/A')}`）",
        f"- **当前全球风险体制**：`{gate.get('regime', 'N/A')}`（压力分 `{gate.get('composite_stress_score', 'N/A')}/100`，5d 斜率 `{gate.get('stress_slope_5d', 'N/A')}`，全局仓位乘数 `{gate.get('global_position_scale', 'N/A')}x`）",
        f"- **只追加轻量快照留档 ID**：`#{snap_meta.get('id', 'N/A')}`（前体制：`{snap_meta.get('prev_regime') or '首次记录'}`，是否跳变：`{snap_meta.get('regime_changed')}`）",
        f"- **全栈统一风险模型只追加快照 ID**：`#{report.get('model_snapshot_id') or 'N/A'}`（Schema: `{SCHEMA_VERSION}`）",
        "",
        "## 数据库写入汇总",
        "",
        "| 目标账本 | 拉取条数 | 成功写入/更新条数 | 说明 |",
        "| :--- | :---: | :---: | :--- |",
        f"| `global_risk_regime_history` | `{report['fetched']['regime_history']}` | `{report['written']['regime_history']}` | 严格零前视因果日频体制序列（`{report['model_version']}`） |",
        f"| `global_risk_vertex_history` | `{report['fetched']['vertices']}` | `{report['written']['vertex_history']}` | 24 全球风险顶点 GARCH-EVT / FRTB / Hill α 日频演化 |",
        f"| `macro_indicators` | `{report['fetched']['macro_pit']}` | `{report['written']['macro_pit']}` | 15 条 PIT 原始宏观序列（含 TGA/RRP/OVX 与 NFCI 5d 滞后） |",
        f"| `blackout_events` | `{report['fetched']['blackout_advisories']}` | `{report['written']['blackout_advisories']}` | 极端体制自动禁交易建议 |",
        f"| `global_risk_snapshot_log` | `1` | `{report['written']['snapshot_log']}` | CISA 只追加不可篡改轻量实盘快照 |",
        f"| `global_risk_model_snapshots` | `1` | `{report['written']['model_snapshot']}` | CISA 只追加全量风险数据模型快照（含 10 席摘要） |",
    ]
    warnings = report.get("warnings") or []
    if warnings:
        lines.extend(["", "## 可选端点降级提示", ""])
        for w in warnings:
            lines.append(f"- {w}")
    buckets = gate.get("bucket_risk_gates") or []
    if buckets:
        lines.extend(
            [
                "",
                "## 6 大资产桶通用风险闸门",
                "",
                "| 资产桶 | 覆盖资产数 | 均 1D ES (%) | 最大 1D ES (%) | 桶仓位乘数 | 建议禁行 |",
                "| :--- | :---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for b in buckets:
            lines.append(
                f"| `{b['bucket']}` | {b['asset_count']} | {b['avg_es_1d_pct']}% | {b['max_es_1d_pct']}% | `{b['bucket_position_scale']}x` | `{b['bucket_halt_recommended']}` |"
            )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="同步 Global FRM V2 (:8703) 全量风险数据模型与因果历史到 quant_ops")
    parser.add_argument("--mode", choices=["incremental", "backfill"], default="incremental")
    parser.add_argument("--days", type=int, default=0, help="自定义拉取天数（0=按模式默认: incremental=14, backfill=2500）")
    parser.add_argument("--since", default="", help="可选 ISO 起始日期 YYYY-MM-DD（优先于 --days）")
    parser.add_argument("--trigger-source", default="cli_sync", help="写入只追加快照表的触发来源标识")
    parser.add_argument("--dry-run", action="store_true", help="仅拉取校验不写入数据库")
    parser.add_argument("--out-dir", default="", help="可选报告输出目录（生成 Markdown 与 JSON 证据包）")
    args = parser.parse_args()

    frm_url = os.environ.get("FRM_BRIDGE_URL", "http://172.17.0.1:8703").strip().rstrip("/")
    frm_token = os.environ.get("FRM_QUANT_SERVICE_TOKEN", "").strip()

    limit_days = args.days if args.days > 0 else (2500 if args.mode == "backfill" else 14)
    qs_dict: dict[str, str] = {"limit_days": str(min(max(limit_days, 1), 2500))}
    if args.since.strip():
        qs_dict["since"] = args.since.strip()
    qs = urllib.parse.urlencode(qs_dict)

    print(f"[INFO] 正在从 {frm_url} 拉取 Global FRM V2 数据 (mode={args.mode}, {qs})...", flush=True)
    try:
        regime_resp = _fetch_json(f"{frm_url}/api/v1/quant-team/regime-history?{qs}", frm_token, timeout=60.0)
        macro_resp = _fetch_json(f"{frm_url}/api/v1/quant-team/macro-pit?{qs}", frm_token, timeout=60.0)
        gate_resp = _fetch_json(f"{frm_url}/api/v1/quant-team/risk-gate", frm_token, timeout=30.0)
        brief_resp = _fetch_json(f"{frm_url}/api/v1/quant-team/cro-brief", frm_token, timeout=30.0)
        blackout_resp = _fetch_json(f"{frm_url}/api/v1/quant-team/blackout-advisories", frm_token, timeout=30.0)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        print(f"[ERROR] 上游 FRM 接口返回 HTTP {exc.code}: {body}", file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        print(f"[ERROR] 无法连接 FRM 服务 ({frm_url}): {exc}", file=sys.stderr)
        sys.exit(2)

    warnings: list[str] = []
    full_snap, err_snap = _fetch_optional_json(f"{frm_url}/api/v1/dashboard/snapshot", frm_token, timeout=40.0)
    if err_snap or not isinstance(full_snap, dict):
        warnings.append(f"/api/v1/dashboard/snapshot 拉取降级: {err_snap or '非对象响应'}")
        full_snap = {}

    watchlist, err_wl = _fetch_optional_json(f"{frm_url}/api/v1/credit/watchlist", frm_token, timeout=50.0)
    if err_wl or not isinstance(watchlist, list):
        warnings.append(f"/api/v1/credit/watchlist 拉取降级: {err_wl or '非数组响应'}")
        watchlist = []

    models, err_md = _fetch_optional_json(f"{frm_url}/api/v1/governance/models", frm_token, timeout=20.0)
    if err_md or not isinstance(models, list):
        warnings.append(f"/api/v1/governance/models 拉取降级: {err_md or '非数组响应'}")
        models = []

    security, err_sec = _fetch_optional_json(f"{frm_url}/api/v1/governance/security", frm_token, timeout=20.0)
    if err_sec or not isinstance(security, dict):
        warnings.append(f"/api/v1/governance/security 拉取降级: {err_sec or '非对象响应'}")
        security = {}

    normalized_model = normalize_risk_terminal_payload(
        snapshot=full_snap,
        risk_gate=gate_resp,
        watchlist=watchlist,
        models=models,
        security=security,
        source="FRM_LIVE_8703",
    )
    vertex_rows = extract_vertex_history_rows(normalized_model)

    regime_rows = regime_resp.get("rows") or []
    macro_rows = macro_resp.get("rows") or []
    advisories = blackout_resp.get("active_advisories") or []
    model_version = str(regime_resp.get("model_version", "causal_v1"))
    snap_hash = str(gate_resp.get("snapshot_hash", regime_resp.get("snapshot_hash", "")))

    print(
        f"[INFO] 拉取成功: regime_history={len(regime_rows)} 行, vertices={len(vertex_rows)} 顶点, "
        f"macro_pit={len(macro_rows)} 行, blackout={len(advisories)} 条, "
        f"watchlist={len(watchlist)} 主体, live_regime={gate_resp.get('regime')} (#{snap_hash})",
        flush=True,
    )

    written_regime = 0
    written_macro = 0
    written_blackout = 0
    written_vertex = 0
    model_snap_id: int | None = None
    snap_log_res: dict[str, Any] = {"id": None, "prev_regime": None, "regime_changed": False}

    if args.dry_run:
        print("[INFO] --dry-run 模式：跳过数据库写入。", flush=True)
    else:
        written_regime = _upsert_regime_history(regime_rows, model_version, snap_hash)
        written_macro = _upsert_macro_pit(macro_rows)
        written_blackout = _insert_blackout_advisories(advisories)
        snap_log_res = _append_snapshot_log(gate_resp, brief_resp, args.trigger_source)
        try:
            written_vertex = _upsert_vertex_history(vertex_rows)
            model_snap_id = _append_model_snapshot(
                full_snap,
                normalized_model,
                watchlist,
                models,
                security,
                args.trigger_source,
            )
        except Exception as exc:
            warnings.append(f"V4.0 扩展风险表写入降级（请确认已执行最新版 01_run_p3_6_db_init.sh）: {exc}")
        print(
            f"[OK] 数据库写入完成: regime_history={written_regime}, vertex_history={written_vertex}, "
            f"macro_pit={written_macro}, blackout={written_blackout}, "
            f"snapshot_log_id={snap_log_res.get('id')}, model_snapshot_id={model_snap_id}",
            flush=True,
        )

    report: dict[str, Any] = {
        "executed_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": args.mode,
        "dry_run": args.dry_run,
        "frm_bridge_url": frm_url,
        "model_version": model_version,
        "risk_model_schema": SCHEMA_VERSION,
        "fetched": {
            "regime_history": len(regime_rows),
            "vertices": len(vertex_rows),
            "macro_pit": len(macro_rows),
            "blackout_advisories": len(advisories),
            "credit_watchlist": len(watchlist),
            "governance_models": len(models),
        },
        "written": {
            "regime_history": written_regime,
            "vertex_history": written_vertex,
            "macro_pit": written_macro,
            "blackout_advisories": written_blackout,
            "snapshot_log": 0 if args.dry_run else 1,
            "model_snapshot": 1 if model_snap_id else 0,
        },
        "snapshot_log": snap_log_res,
        "model_snapshot_id": model_snap_id,
        "warnings": warnings,
        "live_risk_gate": gate_resp,
    }

    md_text = _render_markdown(report)
    if args.out_dir.strip():
        out_dir = Path(args.out_dir.strip())
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        md_path = out_dir / f"frm_l0_sync_{args.mode}_{stamp}.md"
        json_path = out_dir / f"frm_l0_sync_{args.mode}_{stamp}.json"
        md_path.write_text(md_text, encoding="utf-8")
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Markdown 底稿: {md_path}", flush=True)
        print(f"JSON 证据包: {json_path}", flush=True)
    else:
        print(md_text, flush=True)


if __name__ == "__main__":
    main()
