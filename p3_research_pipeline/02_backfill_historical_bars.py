#!/usr/bin/env python3
"""P3 Task 1: 通用历史 K 线批量回补与微观结构点差基线计算脚本（零第三方依赖）。

功能:
1. 从 quant_ops.symbol_registry 读取 ingest_enabled=true 的全部品种与周期（支持 --symbol 指定单品种）。
2. 通过 NUC 本地签名中继 (172.17.0.1:8701) 从 HK MT5 执行桥一次拉取最多 5000 根历史 K 线。
3. 通过临时表 + COPY 批量幂等 Upsert 写入 quant_ops.market_bars。
4. 自动聚合更新 symbol_microstructure（按 hour_utc 统计点差中位数与 P95）。

安全约束:
- 密钥与 Token 从 /etc/quant-bridge/relay.env 读取，严禁硬编码。
- 全部外部子进程调用不使用 shell=True。
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request

DEFAULT_ENV_FILE = "/etc/quant-bridge/relay.env"
PG_CONTAINER = os.environ.get("PG_CONTAINER", "n8n_postgres")


def load_relay_env(env_path: str) -> dict[str, str]:
    """从受控文件读取中继地址与认证 Token。"""
    if not os.path.exists(env_path):
        raise FileNotFoundError(f"未找到中继配置文件: {env_path}（请使用 sudo 运行或设置 RELAY_ENV_FILE）")
    cfg: dict[str, str] = {}
    with open(env_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    return cfg


def get_pg_user() -> str:
    if os.environ.get("QUANT_PG_HOST"):
        return os.environ.get("QUANT_PG_USER", "quant_app")
    res = subprocess.run(
        ["docker", "exec", PG_CONTAINER, "printenv", "POSTGRES_USER"],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _psql_prefix(pg_user: str) -> list[str]:
    pg_host = os.environ.get("QUANT_PG_HOST", "").strip()
    pg_port = os.environ.get("QUANT_PG_PORT", "5432").strip()
    pg_db = os.environ.get("QUANT_PG_DB", "quant_ops").strip()
    if pg_host:
        return ["psql", "-v", "ON_ERROR_STOP=1", "-h", pg_host, "-p", pg_port, "-U", pg_user, "-d", pg_db]
    return ["docker", "exec", "-i", PG_CONTAINER, "psql", "-v", "ON_ERROR_STOP=1", "-U", pg_user, "-d", pg_db]


def run_psql(pg_user: str, sql: str, stdin_data: str | None = None) -> str:
    cmd = _psql_prefix(pg_user) + ["-t", "-A", "-c", sql]
    res = subprocess.run(cmd, input=stdin_data, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"psql 执行失败 (exit {res.returncode}): {res.stderr.strip()}")
    return res.stdout.strip()


def run_psql_script(pg_user: str, script: str) -> str:
    cmd = _psql_prefix(pg_user)
    res = subprocess.run(cmd, input=script, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"psql 脚本失败 (exit {res.returncode}): {res.stderr.strip()}")
    return res.stdout


def fetch_targets(pg_user: str, target_symbol: str | None) -> list[tuple[str, str]]:
    if target_symbol:
        sql = (
            "SELECT symbol || '|' || tf FROM symbol_registry, unnest(ingest_timeframes) AS tf "
            f"WHERE symbol = '{target_symbol.replace(chr(39), '')}' ORDER BY 1;"
        )
    else:
        sql = (
            "SELECT symbol || '|' || tf FROM symbol_registry, unnest(ingest_timeframes) AS tf "
            "WHERE ingest_enabled = true ORDER BY 1;"
        )
    out = run_psql(pg_user, sql)
    pairs: list[tuple[str, str]] = []
    for line in out.splitlines():
        if "|" in line:
            sym, tf = line.split("|", 1)
            pairs.append((sym.strip(), tf.strip()))
    return pairs


def fetch_rates(relay_url: str, token: str, symbol: str, timeframe: str, count: int) -> list[dict]:
    query = urllib.parse.urlencode({"symbol": symbol, "timeframe": timeframe, "count": count})
    req = urllib.request.Request(
        f"{relay_url}/rates?{query}",
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("rates", [])


def upsert_bars(pg_user: str, symbol: str, timeframe: str, rates: list[dict]) -> int:
    if not rates:
        return 0
    # 按时间戳去重（保留最后一条），防止同一批次内重复主键触发 PostgreSQL ON CONFLICT 报错
    dedup = {int(r["time"]): r for r in rates}
    ordered_rates = [dedup[ts] for ts in sorted(dedup)]

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    for r in ordered_rates:
        writer.writerow([
            symbol,
            timeframe,
            int(r["time"]),
            r["open"],
            r["high"],
            r["low"],
            r["close"],
            int(r["tick_volume"]),
            int(r["spread"]),
        ])
    csv_payload = buf.getvalue()
    script = (
        "CREATE TEMP TABLE tmp_bars (\n"
        "  symbol TEXT, timeframe TEXT, epoch_ts BIGINT,\n"
        "  open NUMERIC, high NUMERIC, low NUMERIC, close NUMERIC,\n"
        "  tick_volume BIGINT, spread INT\n"
        ");\n"
        "\\copy tmp_bars FROM STDIN WITH (FORMAT csv)\n"
        f"{csv_payload}"
        "\\.\n"
        "INSERT INTO market_bars (symbol, timeframe, bar_time, open, high, low, close, tick_volume, spread)\n"
        "SELECT symbol, timeframe, to_timestamp(epoch_ts), open, high, low, close, tick_volume, spread\n"
        "FROM tmp_bars\n"
        "ON CONFLICT (symbol, timeframe, bar_time) DO UPDATE SET\n"
        "  open = EXCLUDED.open,\n"
        "  high = EXCLUDED.high,\n"
        "  low = EXCLUDED.low,\n"
        "  close = EXCLUDED.close,\n"
        "  tick_volume = EXCLUDED.tick_volume,\n"
        "  spread = EXCLUDED.spread,\n"
        "  ingested_at = now();\n"
    )
    run_psql_script(pg_user, script)
    return len(ordered_rates)


def refresh_microstructure(pg_user: str) -> None:
    sql = """
    INSERT INTO symbol_microstructure (
      symbol, hour_utc, window_days, median_spread, p95_spread, avg_tick_volume, sample_count, updated_at
    )
    SELECT
      symbol,
      EXTRACT(HOUR FROM (bar_time AT TIME ZONE 'UTC'))::INT AS hour_utc,
      30 AS window_days,
      percentile_cont(0.50) WITHIN GROUP (ORDER BY spread)::NUMERIC AS median_spread,
      percentile_cont(0.95) WITHIN GROUP (ORDER BY spread)::NUMERIC AS p95_spread,
      AVG(tick_volume)::NUMERIC(18,2) AS avg_tick_volume,
      COUNT(*)::INT AS sample_count,
      now()
    FROM market_bars
    WHERE timeframe = 'M15'
      AND bar_time >= now() - interval '30 days'
    GROUP BY symbol, EXTRACT(HOUR FROM (bar_time AT TIME ZONE 'UTC'))::INT
    ON CONFLICT (symbol, hour_utc, window_days) DO UPDATE SET
      median_spread = EXCLUDED.median_spread,
      p95_spread = EXCLUDED.p95_spread,
      avg_tick_volume = EXCLUDED.avg_tick_volume,
      sample_count = EXCLUDED.sample_count,
      updated_at = now();
    """
    run_psql(pg_user, sql)


def main() -> None:
    parser = argparse.ArgumentParser(description="批量回补 MT5 历史 K 线并更新点差基线")
    parser.add_argument("--symbol", default=None, help="可选：只回补指定品种（如 NAS100.）")
    parser.add_argument("--count", type=int, default=5000, help="每个周期拉取根数（10~5000，默认 5000）")
    args = parser.parse_args()

    if not 10 <= args.count <= 5000:
        print("错误: --count 必须在 10 到 5000 之间", file=sys.stderr)
        sys.exit(1)

    if os.environ.get("RELAY_BASE_URL") and os.environ.get("RELAY_AUTH_TOKEN"):
        relay_url = os.environ["RELAY_BASE_URL"].rstrip("/")
        token = os.environ["RELAY_AUTH_TOKEN"].strip()
    else:
        env_path = os.environ.get("RELAY_ENV_FILE", DEFAULT_ENV_FILE)
        cfg = load_relay_env(env_path)
        relay_url = f"http://{cfg.get('RELAY_BIND_HOST', '172.17.0.1')}:{cfg.get('RELAY_PORT', '8701')}"
        token = cfg["RELAY_AUTH_TOKEN"]
    pg_user = get_pg_user()

    targets = fetch_targets(pg_user, args.symbol)
    if not targets:
        print("未在 symbol_registry 中找到匹配的采集目标。", file=sys.stderr)
        sys.exit(1)

    total = 0
    for sym, tf in targets:
        print(f"正在拉取 {sym} [{tf}] 最近 {args.count} 根 K 线...")
        rates = fetch_rates(relay_url, token, sym, tf, args.count)
        written = upsert_bars(pg_user, sym, tf, rates)
        total += written
        print(f"  [ok] {sym} [{tf}] 已幂等写入 {written} 根。")

    print("正在基于 M15 样本更新 symbol_microstructure 点差基线...")
    refresh_microstructure(pg_user)
    print(f"✅ 历史回补完成，总计处理 {total} 根 K 线。")


if __name__ == "__main__":
    main()
