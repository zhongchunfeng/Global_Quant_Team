#!/usr/bin/env python3
"""P3 NUC OOS 物理隔离回测服务端 (172.17.0.1:8702)。

核心职责:
1. IS / OOS 物理切分：前 70% 为 IS（样本内），后 30% 为 OOS（样本外）。Mac 端仅允许读 /data/is_bars。
2. 每次评估强制经过 AST 审计 + 断网 Docker 只读沙箱（sandbox_runner.py）。
3. /evaluate/oos 自动校验门禁条件（OOS/IS 夏普比 >= 0.5、交易次数达标、无违规）并只追加记账至 oos_eval_log。
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from typing import Any

from sandbox_runner import execute_in_sandbox

BIND_HOST = os.environ.get("BACKTEST_BIND_HOST", "172.17.0.1")
BIND_PORT = int(os.environ.get("BACKTEST_PORT", "8702"))
AUTH_TOKEN = os.environ.get("BACKTEST_AUTH_TOKEN", "").strip()
PG_CONTAINER = os.environ.get("PG_CONTAINER", "n8n_postgres")
IS_RATIO = float(os.environ.get("IS_SPLIT_RATIO", "0.70"))
MAX_OOS_PER_STRATEGY = int(os.environ.get("MAX_OOS_EVALS_PER_STRATEGY", "3"))
GITEA_URL = os.environ.get("GITEA_URL", "http://127.0.0.1:3001").rstrip("/")
GITEA_TOKEN = os.environ.get("GITEA_TOKEN", "").strip()
GITEA_REPO = os.environ.get("GITEA_REPO", "quant_cio/quant-strategies").strip("/")
LOG_DIR = os.environ.get("BACKTEST_LOG_DIR", "/var/log/quant-backtest")

ALLOWED_TIMEFRAMES = {"M1", "M5", "M15", "H1", "H4", "D1"}
SYMBOL_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

os.makedirs(LOG_DIR, exist_ok=True)
logger = logging.getLogger("quant_backtest_service")
logger.setLevel(logging.INFO)
_fh = RotatingFileHandler(
    os.path.join(LOG_DIR, "backtest.log"), maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
)
_fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
logger.addHandler(_fh)
logger.addHandler(logging.StreamHandler(sys.stdout))


def _get_pg_user() -> str:
    res = subprocess.run(
        ["docker", "exec", PG_CONTAINER, "printenv", "POSTGRES_USER"],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _psql_query(sql: str, psql_vars: dict[str, str] | None = None) -> str:
    pg_user = _get_pg_user()
    cmd = ["docker", "exec", "-i", PG_CONTAINER, "psql", "-v", "ON_ERROR_STOP=1", "-U", pg_user, "-d", "quant_ops", "-t", "-A"]
    if psql_vars:
        for k, v in psql_vars.items():
            cmd.extend(["-v", f"{k}={v}"])
    res = subprocess.run(cmd, input=sql, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"psql 查询失败 (exit {res.returncode}): {res.stderr.strip()}")
    return res.stdout.strip()


def fetch_symbol_spec(symbol: str) -> dict[str, Any]:
    if not SYMBOL_RE.match(symbol):
        raise ValueError("非法 symbol 参数")
    sql = """
    SELECT row_to_json(t)::text FROM (
      SELECT symbol, digits, point::float8,
             trade_contract_size::float8, trade_tick_value::float8, trade_tick_size::float8,
             volume_min::float8, volume_max::float8, volume_step::float8,
             trade_stops_level, default_slippage_points, max_lots_cap::float8
      FROM symbol_registry
      WHERE symbol = :'sym'
    ) t;
    """
    out = _psql_query(sql, {"sym": symbol})
    if not out:
        raise ValueError(f"品种未在 symbol_registry 注册: {symbol}")
    return json.loads(out)


def fetch_market_bars(symbol: str, timeframe: str) -> list[dict[str, Any]]:
    if not SYMBOL_RE.match(symbol) or timeframe not in ALLOWED_TIMEFRAMES:
        raise ValueError("非法 symbol 或 timeframe")
    sql = """
    SELECT coalesce(json_agg(row_to_json(b) ORDER BY b.time ASC), '[]'::json)::text
    FROM (
      SELECT EXTRACT(EPOCH FROM bar_time)::bigint AS time,
             open::float8 AS open,
             high::float8 AS high,
             low::float8 AS low,
             close::float8 AS close,
             tick_volume::bigint AS tick_volume,
             spread::int AS spread
      FROM market_bars
      WHERE symbol = :'sym' AND timeframe = :'tf'
      ORDER BY bar_time ASC
    ) b;
    """
    out = _psql_query(sql, {"sym": symbol, "tf": timeframe})
    return json.loads(out or "[]")


def fetch_source_from_gitea(file_path: str, ref: str) -> str:
    clean_path = file_path.lstrip("/")
    url = f"{GITEA_URL}/api/v1/repos/{GITEA_REPO}/raw/{urllib.parse.quote(clean_path)}?ref={urllib.parse.quote(ref)}"
    headers = {}
    if GITEA_TOKEN:
        headers["Authorization"] = f"token {GITEA_TOKEN}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read().decode("utf-8")


def get_oos_counts(strategy_id: str) -> tuple[int, int]:
    sql = """
    SELECT
      (SELECT count(*) FROM oos_eval_log WHERE strategy_id = :'sid')::text
      || '|' ||
      (SELECT count(*) FROM oos_eval_log)::text;
    """
    out = _psql_query(sql, {"sid": strategy_id})
    s_cnt, total_cnt = out.split("|", 1)
    return int(s_cnt), int(total_cnt)


def log_oos_eval(
    strategy_id: str,
    git_commit: str,
    is_sharpe: float | None,
    oos_sharpe: float | None,
    oos_is_ratio: float | None,
    deflated_sharpe: float | None,
    passed: bool,
    detail: dict[str, Any],
) -> None:
    detail_b64 = base64.b64encode(json.dumps(detail, ensure_ascii=False).encode("utf-8")).decode("ascii")
    sql = """
    INSERT INTO oos_eval_log (
      strategy_id, git_commit, is_sharpe, oos_sharpe, oos_is_ratio, deflated_sharpe, passed, detail
    ) VALUES (
      :'sid', :'commit',
      NULLIF(:'is_sr', '')::numeric,
      NULLIF(:'oos_sr', '')::numeric,
      NULLIF(:'ratio', '')::numeric,
      NULLIF(:'dsr', '')::numeric,
      :'passed'::boolean,
      convert_from(decode(:'detail_b64', 'base64'), 'UTF8')::jsonb
    );
    """
    _psql_query(sql, {
        "sid": strategy_id,
        "commit": git_commit,
        "is_sr": "" if is_sharpe is None else str(is_sharpe),
        "oos_sr": "" if oos_sharpe is None else str(oos_sharpe),
        "ratio": "" if oos_is_ratio is None else str(oos_is_ratio),
        "dsr": "" if deflated_sharpe is None else str(deflated_sharpe),
        "passed": "true" if passed else "false",
        "detail_b64": detail_b64,
    })


def split_is_oos(bars: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if len(bars) < 100:
        raise ValueError(f"总 K 线样本不足 ({len(bars)} 根)，至少需 100 根才可切分 IS/OOS")
    cut = int(len(bars) * IS_RATIO)
    return bars[:cut], bars[cut:]


class BacktestHandler(BaseHTTPRequestHandler):
    server_version = "QuantBacktestService/1.0"

    def log_message(self, format: str, *args: object) -> None:
        logger.info("%s - %s", self.client_address[0], format % args)

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _verify_auth(self) -> bool:
        if not AUTH_TOKEN:
            return False
        auth = self.headers.get("Authorization", "")
        return hmac.compare_digest(auth.encode("utf-8"), f"Bearer {AUTH_TOKEN}".encode("utf-8"))

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _resolve_strategy_source(self, body: dict[str, Any]) -> str:
        if body.get("strategy_source"):
            return str(body["strategy_source"])
        if body.get("gitea_path") and body.get("git_commit"):
            return fetch_source_from_gitea(str(body["gitea_path"]), str(body["git_commit"]))
        raise ValueError("必须提供 strategy_source 或 (gitea_path + git_commit)")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self._send_json(200, {"ok": True, "is_ratio": IS_RATIO, "max_oos_per_strategy": MAX_OOS_PER_STRATEGY})
            return

        if not self._verify_auth():
            self._send_json(401, {"detail": "Unauthorized"})
            return

        if parsed.path == "/data/is_bars":
            qs = urllib.parse.parse_qs(parsed.query)
            symbol = qs.get("symbol", [""])[0].strip()
            timeframe = qs.get("timeframe", ["H1"])[0].strip()
            try:
                spec = fetch_symbol_spec(symbol)
                all_bars = fetch_market_bars(symbol, timeframe)
                is_bars, _ = split_is_oos(all_bars)
                self._send_json(200, {
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "split_note": f"仅返回前 {int(IS_RATIO*100)}% IS 样本，后 {int((1-IS_RATIO)*100)}% OOS 已物理隔离",
                    "spec": spec,
                    "count": len(is_bars),
                    "bars": is_bars,
                })
            except Exception as exc:
                self._send_json(400, {"detail": str(exc)})
            return

        self._send_json(404, {"detail": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._verify_auth():
            self._send_json(401, {"detail": "Unauthorized"})
            return

        parsed = urllib.parse.urlparse(self.path)
        try:
            body = self._read_json_body()
            symbol = str(body.get("symbol", "")).strip()
            timeframe = str(body.get("timeframe", "H1")).strip()
            params = body.get("params") or {}
            initial_equity = float(body.get("initial_equity", 10000.0))

            spec = fetch_symbol_spec(symbol)
            all_bars = fetch_market_bars(symbol, timeframe)
            is_bars, oos_bars = split_is_oos(all_bars)
            source = self._resolve_strategy_source(body)

            if parsed.path == "/evaluate/is":
                res = execute_in_sandbox(
                    strategy_source=source,
                    spec=spec,
                    bars=is_bars,
                    params=params,
                    initial_equity=initial_equity,
                    n_trials=1,
                    min_trades=15,
                )
                self._send_json(200, {"stage": "IS_ONLY", "symbol": symbol, "timeframe": timeframe, **res})
                return

            if parsed.path == "/evaluate/oos":
                strategy_id = str(body.get("strategy_id", "")).strip()
                git_commit = str(body.get("git_commit", "manual")).strip()
                if not ID_RE.match(strategy_id):
                    raise ValueError("strategy_id 格式非法")

                s_cnt, total_trials = get_oos_counts(strategy_id)
                if s_cnt >= MAX_OOS_PER_STRATEGY:
                    self._send_json(429, {
                        "detail": f"策略 {strategy_id} 已达 OOS 盲测次数上限 ({MAX_OOS_PER_STRATEGY} 次)，禁止刷榜调参"
                    })
                    return

                is_res = execute_in_sandbox(
                    strategy_source=source, spec=spec, bars=is_bars,
                    params=params, initial_equity=initial_equity,
                    n_trials=total_trials + 1, min_trades=15,
                )
                if not is_res["audit_passed"]:
                    log_oos_eval(strategy_id, git_commit, None, None, None, None, False, is_res)
                    self._send_json(200, {"stage": "OOS_GATE", "passed": False, "gate_reasons": ["AST 静态审计未通过"], "is_result": is_res, "oos_result": None})
                    return

                oos_res = execute_in_sandbox(
                    strategy_source=source, spec=spec, bars=oos_bars,
                    params=params, initial_equity=initial_equity,
                    n_trials=total_trials + 1, min_trades=5,
                )

                is_m = is_res["metrics"]
                oos_m = oos_res["metrics"]
                reasons: list[str] = []

                if is_m["trades_count"] < 15:
                    reasons.append(f"IS 交易笔数不足 ({is_m['trades_count']} < 15)")
                if oos_m["trades_count"] < 5:
                    reasons.append(f"OOS 交易笔数不足 ({oos_m['trades_count']} < 5)")
                if is_m["sharpe_annual"] <= 0:
                    reasons.append(f"IS 年化夏普非正 ({is_m['sharpe_annual']})")
                if oos_m["sharpe_annual"] <= 0:
                    reasons.append(f"OOS 年化夏普非正 ({oos_m['sharpe_annual']})")

                oos_is_ratio = (oos_m["sharpe_annual"] / is_m["sharpe_annual"]) if is_m["sharpe_annual"] > 0 else 0.0
                if oos_is_ratio < 0.5:
                    reasons.append(f"OOS/IS 夏普比过低 ({oos_is_ratio:.2f} < 0.50，疑似过拟合)")
                if oos_m["max_drawdown_pct"] > 15.0:
                    reasons.append(f"OOS 最大回撤超限 ({oos_m['max_drawdown_pct']}% > 15.0%)")

                passed = len(reasons) == 0
                summary = {
                    "stage": "OOS_GATE",
                    "strategy_id": strategy_id,
                    "git_commit": git_commit,
                    "passed": passed,
                    "gate_reasons": reasons,
                    "oos_is_ratio": round(oos_is_ratio, 4),
                    "is_metrics": is_m,
                    "oos_metrics": oos_m,
                }
                log_oos_eval(
                    strategy_id,
                    git_commit,
                    is_m["sharpe_annual"],
                    oos_m["sharpe_annual"],
                    round(oos_is_ratio, 4),
                    oos_m["deflated_sharpe_prob"],
                    passed,
                    summary,
                )
                self._send_json(200, summary)
                return

            self._send_json(404, {"detail": "Not found"})
        except Exception as exc:
            logger.exception("评估异常")
            self._send_json(400, {"detail": str(exc)})


def main() -> None:
    if len(AUTH_TOKEN) < 16:
        logger.critical("BACKTEST_AUTH_TOKEN 未设置或长度不足，拒绝启动")
        sys.exit(1)
    server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), BacktestHandler)
    logger.info("quant-backtest-service listening on http://%s:%s", BIND_HOST, BIND_PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
