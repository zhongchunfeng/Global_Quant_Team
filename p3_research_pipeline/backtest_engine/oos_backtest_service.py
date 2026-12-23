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
import threading
import time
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
RELAY_BASE_URL = os.environ.get("RELAY_BASE_URL", "http://172.17.0.1:8701").rstrip("/")
RELAY_AUTH_TOKEN = os.environ.get("RELAY_AUTH_TOKEN", "").strip()
N8N_BASE_URL = os.environ.get("N8N_BASE_URL", "http://127.0.0.1:5678").rstrip("/")
_RAW_WF11_URL = os.environ.get("N8N_WF11_UNIVERSE_URL", "").strip()
_RAW_WF10_URL = os.environ.get("N8N_WF10_UNIVERSE_URL", "").strip()
_WF11_USED_LEGACY_URL = bool(not _RAW_WF11_URL and _RAW_WF10_URL)
N8N_WF11_UNIVERSE_URL = (
    _RAW_WF11_URL
    or _RAW_WF10_URL
    or f"{N8N_BASE_URL}/webhook/wf11/universe-propose"
)
_RAW_WF11_TOKEN = os.environ.get("WF11_WEBHOOK_TOKEN", "").strip()
_RAW_WF10_TOKEN = os.environ.get("WF10_WEBHOOK_TOKEN", "").strip()
_WF11_USED_LEGACY_TOKEN = bool(not _RAW_WF11_TOKEN and _RAW_WF10_TOKEN)
WF11_WEBHOOK_TOKEN = _RAW_WF11_TOKEN or _RAW_WF10_TOKEN
OPENBB_MACRO_BASE_URL = os.environ.get("OPENBB_MACRO_BASE_URL", "http://127.0.0.1:8090").rstrip("/")
OPENBB_MACRO_ENDPOINTS_JSON = os.environ.get("OPENBB_MACRO_ENDPOINTS_JSON", "").strip()
OPENBB_API_KEY = os.environ.get("OPENBB_API_KEY", "").strip()
OPENBB_TIMEOUT_SEC = max(1, int(os.environ.get("OPENBB_TIMEOUT_SEC", "3")))
CATALOG_CACHE_TTL_SEC = max(30, int(os.environ.get("CATALOG_CACHE_TTL_SEC", "900")))
UNIVERSE_SNAPSHOT_FETCH_COUNT = 500

ALLOWED_TIMEFRAMES = {"M1", "M5", "M15", "H1", "H4", "D1"}
ASSET_CLASSES_RE = re.compile(r"^[A-Z,]{0,64}$")
SYMBOL_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
ALLOWED_PROPOSAL_ACTIONS = {"onboard", "retire", "rebalance_pool"}
MAX_PROPOSAL_BODY_BYTES = 512 * 1024

_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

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
      SELECT symbol, asset_class, digits, point::float8,
             trade_contract_size::float8, trade_tick_value::float8, trade_tick_size::float8,
             volume_min::float8, volume_max::float8, volume_step::float8,
             trade_stops_level, default_slippage_points, max_lots_cap::float8,
             COALESCE(swap_long, 0)::float8 AS swap_long,
             COALESCE(swap_short, 0)::float8 AS swap_short,
             COALESCE(swap_mode, 0) AS swap_mode,
             COALESCE(swap_rollover3days, 3) AS swap_rollover3days
      FROM symbol_registry
      WHERE symbol = :'sym'
    ) t;
    """
    out = _psql_query(sql, {"sym": symbol})
    if not out:
        raise ValueError(f"品种未在 symbol_registry 注册: {symbol}")
    return json.loads(out)


def fetch_global_risk_history(max_release_ts: int | None = None, model_version: str = "causal_v1") -> list[dict[str, Any]]:
    """读取严格 PIT 因果全球风险体制历史；若表尚未初始化则优雅返回空列表。"""
    where_clause = "WHERE model_version = :'mv'"
    pvars: dict[str, str] = {"mv": model_version}
    if max_release_ts is not None:
        where_clause += " AND release_time <= to_timestamp(:'max_ts'::bigint)"
        pvars["max_ts"] = str(int(max_release_ts))
    sql = f"""
    SELECT coalesce(json_agg(row_to_json(r) ORDER BY r.release_time ASC), '[]'::json)::text
    FROM (
      SELECT ref_date::text AS ref_date,
             EXTRACT(EPOCH FROM release_time)::bigint AS release_time,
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
             absorption_ratio_zscore::float8 AS absorption_ratio_zscore,
             carry_unwind_score::float8 AS carry_unwind_score,
             simm_squeeze_score::float8 AS simm_squeeze_score,
             bucket_scales
      FROM global_risk_regime_history
      {where_clause}
      ORDER BY release_time ASC
    ) r;
    """
    try:
        out = _psql_query(sql, pvars)
        return json.loads(out or "[]")
    except Exception as exc:
        logger.warning("读取 global_risk_regime_history 失败（降级空列表）: %s", exc)
        return []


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


def _strip_trades_from_detail(value: Any) -> Any:
    """防御性剥离任意层级的 trades 全量明细，避免 oos_eval_log.detail JSONB 膨胀。"""
    if isinstance(value, dict):
        return {k: _strip_trades_from_detail(v) for k, v in value.items() if k != "trades"}
    if isinstance(value, list):
        return [_strip_trades_from_detail(item) for item in value]
    return value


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
    sanitized_detail = _strip_trades_from_detail(detail)
    detail_b64 = base64.b64encode(json.dumps(sanitized_detail, ensure_ascii=False).encode("utf-8")).decode("ascii")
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


def _relay_get_json(path_and_query: str, timeout: int = 20) -> dict[str, Any]:
    if not RELAY_AUTH_TOKEN:
        raise RuntimeError("未配置 RELAY_AUTH_TOKEN，无法向 NUC 中继拉取数据")
    req = urllib.request.Request(
        f"{RELAY_BASE_URL}{path_and_query}",
        method="GET",
        headers={"Authorization": f"Bearer {RELAY_AUTH_TOKEN}"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_current_symbol_registry() -> list[dict[str, Any]]:
    sql = """
    SELECT coalesce(json_agg(row_to_json(t) ORDER BY t.symbol ASC), '[]'::json)::text
    FROM (
      SELECT symbol, description, asset_class, status, ingest_enabled,
             ingest_timeframes, blackout_tags, max_lots_cap::float8,
             volume_min::float8, trade_tick_value::float8, trade_tick_size::float8
      FROM symbol_registry
      ORDER BY symbol ASC
    ) t;
    """
    return json.loads(_psql_query(sql) or "[]")


def fetch_universe_catalog(refresh: bool = False, asset_classes: str = "FX,METAL,INDEX,ENERGY") -> dict[str, Any]:
    """拉取 HK MT5 全量可交易目录（带 15 分钟 TTL 缓存）并附带当前 symbol_registry。"""
    cleaned = asset_classes.strip().upper()
    if not ASSET_CLASSES_RE.match(cleaned):
        raise ValueError("非法 asset_classes 参数")
    cache_key = cleaned or "DEFAULT"
    now = time.time()
    cached_hit = False
    catalog_data: dict[str, Any] | None = None

    if not refresh:
        with _CATALOG_CACHE_LOCK:
            entry = _CATALOG_CACHE.get(cache_key)
            if entry and (now - entry[0]) < CATALOG_CACHE_TTL_SEC:
                catalog_data = entry[1]
                cached_hit = True

    if catalog_data is None:
        query = f"?{urllib.parse.urlencode({'asset_classes': cleaned})}" if cleaned else ""
        catalog_data = _relay_get_json(f"/symbols/catalog{query}", timeout=25)
        with _CATALOG_CACHE_LOCK:
            _CATALOG_CACHE[cache_key] = (now, catalog_data)

    registry = fetch_current_symbol_registry()
    return {
        "cached": cached_hit,
        "ttl_sec": CATALOG_CACHE_TTL_SEC,
        "catalog": catalog_data,
        "current_registry": registry,
    }


def fetch_universe_is_snapshot(symbol: str, timeframe: str = "D1", count: int = 500) -> dict[str, Any]:
    """为 Mac 选标模块提供强制物理截断（前 70% IS）的 D1 K 线快照。

    防滑窗套取 OOS 约束:
    - 已入库品种：先对全量 market_bars 执行 split_is_oos 彻底物理隔离后 30% OOS，再在 IS 内切片 [-count:]。
    - 未入库品种：服务端固定向 HK 拉取固定深度 500 根 D1，先截断丢弃后 30% OOS，再在 IS 内切片 [-count:]。
    """
    if not SYMBOL_RE.match(symbol):
        raise ValueError("非法 symbol 参数")
    if timeframe != "D1":
        raise ValueError("选标快照仅允许拉取 D1 周期，防止高负载与越权扫盘")
    if count < 10 or count > 500:
        raise ValueError("count 必须在 10~500 之间")

    db_bars = fetch_market_bars(symbol, "D1")
    if len(db_bars) >= 100:
        source = "quant_ops_market_bars"
        raw_bars = db_bars
    else:
        query = urllib.parse.urlencode({"symbol": symbol, "timeframe": "D1", "count": str(UNIVERSE_SNAPSHOT_FETCH_COUNT)})
        relay_payload = _relay_get_json(f"/rates?{query}", timeout=20)
        raw_bars = list(relay_payload.get("rates") or [])
        source = "hk_relay_is_truncated"

    if len(raw_bars) < 100:
        return {
            "symbol": symbol,
            "timeframe": "D1",
            "source": source,
            "total_raw_count": len(raw_bars),
            "count": 0,
            "split_note": "样本不足 100 根，拒绝返回以保护 IS/OOS 隔离",
            "bars": [],
        }

    is_all, _oos_discarded = split_is_oos(raw_bars)
    is_bars = is_all[-count:]
    return {
        "symbol": symbol,
        "timeframe": "D1",
        "source": source,
        "total_raw_count": len(raw_bars),
        "count": len(is_bars),
        "split_note": f"服务端已物理丢弃全量后 {int((1 - IS_RATIO) * 100)}% OOS 样本，仅返回前 {int(IS_RATIO * 100)}% IS 切片",
        "bars": is_bars,
    }


def fetch_macro_context() -> dict[str, Any]:
    """聚合 quant_ops PIT 宏观基线与可选可降级的 OpenBB 宏观增强数据。"""
    macro_sql = """
    SELECT coalesce(json_agg(row_to_json(m)), '[]'::json)::text
    FROM (
      SELECT series_id, ref_period, release_time, actual::float8, forecast::float8, previous::float8, unit, source
      FROM macro_indicators
      ORDER BY release_time DESC
      LIMIT 40
    ) m;
    """
    blackout_sql = """
    SELECT coalesce(json_agg(row_to_json(b)), '[]'::json)::text
    FROM (
      SELECT symbol, event_name, impact, start_ts, end_ts
      FROM blackout_events
      WHERE end_ts >= now() - interval '7 days'
      ORDER BY start_ts DESC
      LIMIT 40
    ) b;
    """
    db_macro = json.loads(_psql_query(macro_sql) or "[]")
    recent_blackouts = json.loads(_psql_query(blackout_sql) or "[]")

    openbb_data: dict[str, Any] = {}
    openbb_status = "disabled_unconfigured"
    endpoints: dict[str, str] = {}
    if OPENBB_MACRO_ENDPOINTS_JSON:
        try:
            parsed = json.loads(OPENBB_MACRO_ENDPOINTS_JSON)
            if isinstance(parsed, dict):
                endpoints = {str(k): str(v) for k, v in parsed.items() if str(v).startswith("/")}
            if not endpoints:
                logger.warning("OPENBB_MACRO_ENDPOINTS_JSON 格式无效或未包含以 / 开头的只读端点，降级回纯 MT5 基线")
                openbb_status = "degraded_fallback"
        except Exception as exc:
            logger.warning("OPENBB_MACRO_ENDPOINTS_JSON 解析失败，降级回纯 MT5 基线: %s", exc)
            openbb_status = "degraded_fallback"

    if endpoints:
        headers: dict[str, str] = {}
        if OPENBB_API_KEY:
            headers["Authorization"] = f"Bearer {OPENBB_API_KEY}"
        any_ok = False
        any_fail = False
        for key, ep in endpoints.items():
            try:
                req = urllib.request.Request(f"{OPENBB_MACRO_BASE_URL}{ep}", headers=headers, method="GET")
                with urllib.request.urlopen(req, timeout=OPENBB_TIMEOUT_SEC) as resp:
                    openbb_data[key] = json.loads(resp.read().decode("utf-8"))
                    any_ok = True
            except Exception as exc:
                logger.warning("OpenBB 端点 %s 获取失败，自动降级: %s", ep, exc)
                any_fail = True
        if any_ok and not any_fail:
            openbb_status = "ok"
        elif any_ok:
            openbb_status = "partial_ok"
        else:
            openbb_status = "degraded_fallback"

    mode = "hybrid_openbb" if openbb_status in {"ok", "partial_ok"} else "mt5_only_fallback"
    return {
        "macro_source_mode": mode,
        "openbb_status": openbb_status,
        "db_macro_indicators": db_macro,
        "recent_blackouts": recent_blackouts,
        "openbb_data": openbb_data,
    }


def forward_universe_proposal(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """校验 Mac 选标提案并由 NUC 本机代理转发至 WF-11 Webhook（零公网暴露，兼容旧环境变量）。"""
    proposal_id = str(payload.get("proposal_id", "")).strip()
    action_type = str(payload.get("action_type", "")).strip()
    proposed_symbols = payload.get("proposed_symbols")
    if not ID_RE.match(proposal_id):
        raise ValueError("proposal_id 缺失或格式非法")
    if action_type not in ALLOWED_PROPOSAL_ACTIONS:
        raise ValueError(f"非法 action_type: {action_type}")
    if not isinstance(proposed_symbols, list) or len(proposed_symbols) == 0:
        raise ValueError("proposed_symbols 必须为非空数组")

    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_PROPOSAL_BODY_BYTES:
        raise ValueError("提案体积超限 (>512KB)")

    headers = {"Content-Type": "application/json"}
    if _WF11_USED_LEGACY_URL or _WF11_USED_LEGACY_TOKEN:
        logger.warning(
            "wf11_legacy_env_fallback: 检测到回退使用旧环境变量 N8N_WF10_UNIVERSE_URL/WF10_WEBHOOK_TOKEN，请尽快迁移至 N8N_WF11_UNIVERSE_URL 与 WF11_WEBHOOK_TOKEN"
        )
    if WF11_WEBHOOK_TOKEN:
        headers["X-WF11-Token"] = WF11_WEBHOOK_TOKEN
        if _WF11_USED_LEGACY_TOKEN or "/wf10/" in N8N_WF11_UNIVERSE_URL:
            headers["X-WF10-Token"] = WF11_WEBHOOK_TOKEN

    req = urllib.request.Request(
        N8N_WF11_UNIVERSE_URL,
        data=raw,
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=240) as resp:
            body_txt = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(body_txt) if body_txt.strip() else {"ok": True}
    except urllib.error.HTTPError as exc:
        err_txt = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(err_txt)
        except Exception:
            return exc.code, {"detail": err_txt or str(exc)}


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
            include_risk = qs.get("include_risk", ["1"])[0].strip() not in ("0", "false", "False")
            try:
                spec = fetch_symbol_spec(symbol)
                all_bars = fetch_market_bars(symbol, timeframe)
                is_bars, _ = split_is_oos(all_bars)
                is_cutoff_ts = int(is_bars[-1]["time"])
                is_risk = fetch_global_risk_history(max_release_ts=is_cutoff_ts) if include_risk else []
                self._send_json(200, {
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "split_note": f"仅返回前 {int(IS_RATIO*100)}% IS 样本与严格截断至 IS 截止时刻的 L0 风险历史，后 {int((1-IS_RATIO)*100)}% OOS 已物理隔离",
                    "spec": spec,
                    "count": len(is_bars),
                    "bars": is_bars,
                    "risk_count": len(is_risk),
                    "risk_history": is_risk,
                })
            except Exception as exc:
                self._send_json(400, {"detail": str(exc)})
            return

        if parsed.path == "/universe/catalog":
            qs = urllib.parse.parse_qs(parsed.query)
            refresh = qs.get("refresh", ["false"])[0].strip().lower() in {"1", "true", "yes"}
            asset_classes = qs.get("asset_classes", ["FX,METAL,INDEX,ENERGY"])[0].strip()
            try:
                self._send_json(200, fetch_universe_catalog(refresh=refresh, asset_classes=asset_classes))
            except Exception as exc:
                self._send_json(400, {"detail": str(exc)})
            return

        if parsed.path == "/universe/is_snapshot":
            qs = urllib.parse.parse_qs(parsed.query)
            symbol = qs.get("symbol", [""])[0].strip()
            timeframe = qs.get("timeframe", ["D1"])[0].strip()
            count_raw = qs.get("count", ["500"])[0].strip()
            try:
                if not count_raw.isdigit():
                    raise ValueError("count 必须为整数")
                self._send_json(200, fetch_universe_is_snapshot(symbol, timeframe=timeframe, count=int(count_raw)))
            except Exception as exc:
                self._send_json(400, {"detail": str(exc)})
            return

        if parsed.path == "/universe/macro_context":
            try:
                self._send_json(200, fetch_macro_context())
            except Exception as exc:
                self._send_json(500, {"detail": str(exc)})
            return

        self._send_json(404, {"detail": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._verify_auth():
            self._send_json(401, {"detail": "Unauthorized"})
            return

        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/universe/propose":
            try:
                body = self._read_json_body()
                code, res = forward_universe_proposal(body)
                self._send_json(code, res)
            except ValueError as exc:
                self._send_json(400, {"detail": str(exc)})
            except Exception as exc:
                logger.exception("转发 WF-11 选标提案异常")
                self._send_json(502, {"detail": str(exc)})
            return

        try:
            body = self._read_json_body()
            symbol = str(body.get("symbol", "")).strip()
            timeframe = str(body.get("timeframe", "H1")).strip()
            params = body.get("params") or {}
            initial_equity = float(body.get("initial_equity", 10000.0))
            l0_mode = str(body.get("l0_risk_gate_mode", "off") or "off").strip().lower()
            compare_l0 = bool(body.get("compare_l0_gate", False))

            spec = fetch_symbol_spec(symbol)
            all_bars = fetch_market_bars(symbol, timeframe)
            is_bars, oos_bars = split_is_oos(all_bars)
            source = self._resolve_strategy_source(body)

            is_cutoff_ts = int(is_bars[-1]["time"])
            oos_cutoff_ts = int(oos_bars[-1]["time"])
            # 物理隔离：IS 沙箱绝不接收任何 release_time > is_cutoff_ts 的 OOS 风险记录
            is_risk_history = fetch_global_risk_history(max_release_ts=is_cutoff_ts)

            if parsed.path == "/evaluate/is":
                res = execute_in_sandbox(
                    strategy_source=source,
                    spec=spec,
                    bars=is_bars,
                    params=params,
                    initial_equity=initial_equity,
                    n_trials=1,
                    min_trades=15,
                    risk_history=is_risk_history,
                    l0_risk_gate_mode=l0_mode,
                )
                resp_body: dict[str, Any] = {"stage": "IS_ONLY", "symbol": symbol, "timeframe": timeframe, **res}
                if compare_l0 and res.get("audit_passed"):
                    alt_mode = "scale_and_halt_crisis" if l0_mode == "off" else "off"
                    alt_res = execute_in_sandbox(
                        strategy_source=source,
                        spec=spec,
                        bars=is_bars,
                        params=params,
                        initial_equity=initial_equity,
                        n_trials=1,
                        min_trades=15,
                        risk_history=is_risk_history,
                        l0_risk_gate_mode=alt_mode,
                    )
                    resp_body["ab_comparison"] = {
                        "baseline_mode": l0_mode,
                        "compare_mode": alt_mode,
                        "compare_metrics": alt_res.get("metrics"),
                    }
                self._send_json(200, resp_body)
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
                    risk_history=is_risk_history,
                    l0_risk_gate_mode=l0_mode,
                )
                if not is_res["audit_passed"]:
                    log_oos_eval(strategy_id, git_commit, None, None, None, None, False, is_res)
                    self._send_json(200, {"stage": "OOS_GATE", "passed": False, "gate_reasons": ["AST 静态审计未通过"], "is_result": is_res, "oos_result": None})
                    return

                oos_risk_history = fetch_global_risk_history(max_release_ts=oos_cutoff_ts)
                oos_res = execute_in_sandbox(
                    strategy_source=source, spec=spec, bars=oos_bars,
                    params=params, initial_equity=initial_equity,
                    n_trials=total_trials + 1, min_trades=5,
                    risk_history=oos_risk_history,
                    l0_risk_gate_mode=l0_mode,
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
