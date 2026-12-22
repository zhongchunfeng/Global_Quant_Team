#!/usr/bin/env python3
"""P3.6 Task 2: Global FRM V2 (:8703) -> quant_ops PIT 历史同步与只追加快照归档工具。

职责与安全红线:
1. 纯 Python 标准库实现（零第三方依赖），可运行于 NUC 宿主机或 quant_ops_console 容器内。
2. 仅通过环境变量读取 FRM_BRIDGE_URL / FRM_QUANT_SERVICE_TOKEN 与数据库连接参数，严禁硬编码密钥或日志打印明文 Token。
3. 支持两种受控模式:
   - incremental: 同步近 N 天因果体制历史、PIT 宏观序列、极端禁交建议 + 只追加实盘快照留档
   - backfill: 一次性全量回补（默认 2500 天，覆盖 2019-10 至今）+ 实盘快照留档
4. 数据库写入全部采用 Hex 编码 + jsonb_to_recordset 参数化批量 UPSERT，免疫任何特殊字符与逗号拆参风险。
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


def _fetch_json(url: str, token: str, timeout: float = 30.0) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    if token:
        headers["X-FRM-Service-Token"] = token
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise RuntimeError(f"期望 JSON 对象，实际收到 {type(data).__name__}")
        return data


def _hex_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8").hex()


def _run_psql(sql: str) -> str:
    """支持容器直连 PG (QUANT_DB_HOST/psql) 或宿主机 docker exec n8n_postgres 双模式。"""
    db_host = os.environ.get("QUANT_DB_HOST", "").strip()
    db_port = os.environ.get("QUANT_DB_PORT", "5432").strip()
    db_name = os.environ.get("QUANT_DB_NAME", "quant_ops").strip()
    db_user = os.environ.get("QUANT_DB_USER", "quant_app").strip()
    db_pass = os.environ.get("QUANT_DB_PASSWORD", "").strip()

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

    # Fallback: NUC 宿主机通过 docker exec n8n_postgres 执行（优先用 quant_app 最小特权）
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
            # 宿主机若未给 quant_app 配免密 peer/trust，可回退由 env 指定 PG_SUPERUSER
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
    # 分批写入避免单条 SQL 过长（2500d * 15 序列约 3.7 万行）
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


def _render_markdown(report: dict[str, Any]) -> str:
    gate = report.get("live_risk_gate", {})
    snap_meta = report.get("snapshot_log", {})
    lines = [
        f"# L0 全球宏观风险数据同步报告（`{report['mode']}`）",
        "",
        f"- **执行时间 (UTC)**：`{report['executed_at_utc']}`",
        f"- **上游 FRM 端点**：`{report['frm_bridge_url']}`",
        f"- **实时快照 Hash**：`#{gate.get('snapshot_hash', 'N/A')}`（可信度：`{gate.get('data_trust_status', 'N/A')}`）",
        f"- **当前全球风险体制**：`{gate.get('regime', 'N/A')}`（压力分 `{gate.get('composite_stress_score', 'N/A')}/100`，5d 斜率 `{gate.get('stress_slope_5d', 'N/A')}`，全局仓位乘数 `{gate.get('global_position_scale', 'N/A')}x`）",
        f"- **只追加快照留档 ID**：`#{snap_meta.get('id', 'N/A')}`（前体制：`{snap_meta.get('prev_regime') or '首次记录'}`，是否跳变：`{snap_meta.get('regime_changed')}`）",
        "",
        "## 数据库写入汇总",
        "",
        "| 目标账本 | 拉取条数 | 成功写入/更新条数 | 说明 |",
        "| :--- | :---: | :---: | :--- |",
        f"| `global_risk_regime_history` | `{report['fetched']['regime_history']}` | `{report['written']['regime_history']}` | 严格零前视因果日频体制序列（`{report['model_version']}`） |",
        f"| `macro_indicators` | `{report['fetched']['macro_pit']}` | `{report['written']['macro_pit']}` | 15 条 PIT 原始宏观序列（含 TGA/RRP/OVX 与 NFCI 5d 滞后） |",
        f"| `blackout_events` | `{report['fetched']['blackout_advisories']}` | `{report['written']['blackout_advisories']}` | 极端体制自动禁交易建议 |",
        f"| `global_risk_snapshot_log` | `1` | `1` | CISA 只追加不可篡改实盘快照留档 |",
    ]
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
    parser = argparse.ArgumentParser(description="同步 Global FRM V2 (:8703) 因果历史与只追加快照到 quant_ops")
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

    regime_rows = regime_resp.get("rows") or []
    macro_rows = macro_resp.get("rows") or []
    advisories = blackout_resp.get("active_advisories") or []
    model_version = str(regime_resp.get("model_version", "causal_v1"))
    snap_hash = str(gate_resp.get("snapshot_hash", regime_resp.get("snapshot_hash", "")))

    print(
        f"[INFO] 拉取成功: regime_history={len(regime_rows)} 行, macro_pit={len(macro_rows)} 行, "
        f"blackout_advisories={len(advisories)} 条, live_regime={gate_resp.get('regime')} (#{snap_hash})",
        flush=True,
    )

    written_regime = 0
    written_macro = 0
    written_blackout = 0
    snap_log_res: dict[str, Any] = {"id": None, "prev_regime": None, "regime_changed": False}

    if args.dry_run:
        print("[INFO] --dry-run 模式：跳过数据库写入。", flush=True)
    else:
        written_regime = _upsert_regime_history(regime_rows, model_version, snap_hash)
        written_macro = _upsert_macro_pit(macro_rows)
        written_blackout = _insert_blackout_advisories(advisories)
        snap_log_res = _append_snapshot_log(gate_resp, brief_resp, args.trigger_source)
        print(
            f"[OK] 数据库写入完成: regime_history={written_regime}, macro_pit={written_macro}, "
            f"blackout={written_blackout}, snapshot_log_id={snap_log_res.get('id')}",
            flush=True,
        )

    report: dict[str, Any] = {
        "executed_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": args.mode,
        "dry_run": args.dry_run,
        "frm_bridge_url": frm_url,
        "model_version": model_version,
        "fetched": {
            "regime_history": len(regime_rows),
            "macro_pit": len(macro_rows),
            "blackout_advisories": len(advisories),
        },
        "written": {
            "regime_history": written_regime,
            "macro_pit": written_macro,
            "blackout_advisories": written_blackout,
            "snapshot_log": 0 if args.dry_run else 1,
        },
        "snapshot_log": snap_log_res,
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
