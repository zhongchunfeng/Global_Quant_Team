#!/usr/bin/env python3
"""P4 红蓝对抗演练套件与 >=99% 信号一致性校验器（纯标准库，零外部依赖）。

核心能力:
1. compare_replay_vs_live_signals: 严格对齐比较离线重放信号与执行意图（空集 Fail-Closed，>=0.99 通过）。
2. run_local_simulation_drills: 串联真实 ExecLedgerDB / L1RiskGuard / mt5_bridge /
   engine_core / eval_latest_signal / ExecutionEngineService 完成 6 项闭环实证演练，零假断言。
3. CLI 支持:
   - --mode local-sim（默认离线全真演练，输出结构化 JSON 证据）
   - --mode demo-live --confirm-demo-1404139（强校验 login==1404139 且 trade_mode==0，支持 --parity-only）
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import importlib.util
import json
import logging
import math
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Mapping
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
P1_BRIDGE_DIR = REPO_ROOT / "p1_hk_bridge"
P3_BT_DIR = REPO_ROOT / "p3_research_pipeline" / "backtest_engine"
P3_TEMPLATE_STRATEGY = REPO_ROOT / "p3_research_pipeline" / "mac_dev_kit" / "template_strategy.py"
P4_EXEC_DIR = REPO_ROOT / "p4_execution_engine"

for _mod_dir in (str(P1_BRIDGE_DIR), str(P3_BT_DIR), str(P4_EXEC_DIR)):
    if _mod_dir not in sys.path:
        sys.path.insert(0, _mod_dir)

import engine_core  # noqa: E402
import eval_latest_signal  # noqa: E402
import exec_risk_guard  # noqa: E402
import nuc_execution_engine as nuc_eng  # noqa: E402

ALLOWED_DEMO_LOGIN = 1404139
ALLOWED_DEMO_TRADE_MODE = 0
PARITY_THRESHOLD = 0.99
LOT_EPS = 1e-6
DEFAULT_NUC_URL = "http://172.17.0.1:8704"
DEFAULT_BRIDGE_URL = "http://100.84.210.46:8700"
DEFAULT_HTTP_TIMEOUT_SEC = 10.0
_STRICT_INT_RE = re.compile(r"^-?\d+$")

HttpCallFn = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, Any]]]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_strict_int(raw: Any) -> int | None:
    """严格解析整数：明确拒绝 bool、float 与含杂质字符串。"""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if _STRICT_INT_RE.fullmatch(text):
            return int(text)
    return None


def _extract_direction_strict(row: Mapping[str, Any]) -> tuple[int | None, str | None]:
    has_target = "target_direction" in row
    has_dir = "direction" in row
    if not has_target and not has_dir:
        return None, "MISSING_DIRECTION"
    raw = row.get("target_direction") if has_target else row.get("direction")
    val = _parse_strict_int(raw)
    if val is None or val not in (-1, 0, 1):
        return None, "INVALID_DIRECTION"
    return val, None


def _extract_lots_strict(row: Mapping[str, Any]) -> tuple[bool, float | None, str | None]:
    has_target = "target_lots" in row
    has_lots = "lots" in row
    if not has_target and not has_lots:
        return False, None, None
    raw = row.get("target_lots") if has_target else row.get("lots")
    if isinstance(raw, bool) or raw is None:
        return True, None, "INVALID_LOTS"
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return True, None, "INVALID_LOTS"
    if not math.isfinite(val) or val < 0.0:
        return True, None, "INVALID_LOTS"
    return True, val, None


def _extract_symbol_strict(row: Mapping[str, Any]) -> tuple[bool, str | None, str | None]:
    if "symbol" not in row:
        return False, None, None
    raw = row.get("symbol")
    if not isinstance(raw, str) or not raw.strip():
        return True, None, "INVALID_SYMBOL"
    return True, raw.strip(), None


def _normalize_row_key_strict(row: Mapping[str, Any]) -> tuple[int | None, str | None]:
    if "bar_time" not in row or row["bar_time"] is None:
        return None, "INVALID_BAR_TIME"
    raw_ts = row["bar_time"]
    if isinstance(raw_ts, bool):
        return None, "INVALID_BAR_TIME"
    if isinstance(raw_ts, int):
        return raw_ts, None
    if isinstance(raw_ts, str):
        text = raw_ts.strip()
        if not text:
            return None, "INVALID_BAR_TIME"
        if _STRICT_INT_RE.fullmatch(text):
            return int(text), None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None, "INVALID_BAR_TIME"
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp()), None
    return None, "INVALID_BAR_TIME"


def _index_parity_rows(
    rows: list[Any],
    label: str,
) -> tuple[dict[int, Mapping[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    indexed: dict[int, Mapping[str, Any]] = {}
    duplicates: list[dict[str, Any]] = []
    invalid_rows: list[dict[str, Any]] = []
    tag = label.upper()
    for idx, row in enumerate(rows):
        if not isinstance(row, Mapping):
            invalid_rows.append({"index": idx, "reason": f"INVALID_{tag}_RECORD_TYPE", "value": repr(row)})
            continue
        bar_ts, err = _normalize_row_key_strict(row)
        if err is not None or bar_ts is None:
            invalid_rows.append({"index": idx, "reason": f"{tag}_{err}", "value": repr(row.get("bar_time"))})
            continue
        if bar_ts in indexed:
            duplicates.append({"bar_time": bar_ts, "index": idx, "reason": f"DUPLICATE_{tag}_BAR_TIME"})
            continue
        indexed[bar_ts] = row
    return indexed, duplicates, invalid_rows


def _compare_single_pair(bar_ts: int, r_row: Mapping[str, Any], l_row: Mapping[str, Any]) -> dict[str, Any] | None:
    r_has_sym, r_sym, r_sym_err = _extract_symbol_strict(r_row)
    l_has_sym, l_sym, l_sym_err = _extract_symbol_strict(l_row)
    if r_sym_err or l_sym_err:
        return {"bar_time": bar_ts, "reason": r_sym_err or l_sym_err, "replay": r_row.get("symbol"), "live": l_row.get("symbol")}
    if r_has_sym != l_has_sym:
        return {"bar_time": bar_ts, "reason": "SYMBOL_MISSING_ONE_SIDE", "replay": r_sym, "live": l_sym}
    if r_has_sym and r_sym != l_sym:
        return {"bar_time": bar_ts, "reason": "SYMBOL_MISMATCH", "replay": r_sym, "live": l_sym}

    r_dir, r_dir_err = _extract_direction_strict(r_row)
    l_dir, l_dir_err = _extract_direction_strict(l_row)
    if r_dir_err or l_dir_err:
        return {"bar_time": bar_ts, "reason": r_dir_err or l_dir_err, "replay": r_row, "live": l_row}
    if r_dir != l_dir:
        return {"bar_time": bar_ts, "reason": "DIRECTION_MISMATCH", "replay": r_dir, "live": l_dir}

    r_has_lots, r_lots, r_lots_err = _extract_lots_strict(r_row)
    l_has_lots, l_lots, l_lots_err = _extract_lots_strict(l_row)
    if r_lots_err or l_lots_err:
        return {"bar_time": bar_ts, "reason": r_lots_err or l_lots_err, "replay": r_row, "live": l_row}
    if r_has_lots != l_has_lots:
        return {"bar_time": bar_ts, "reason": "LOTS_MISSING_ONE_SIDE", "replay": r_lots, "live": l_lots}
    if r_has_lots and r_lots is not None and l_lots is not None and abs(r_lots - l_lots) > LOT_EPS:
        return {"bar_time": bar_ts, "reason": "LOTS_MISMATCH", "replay": r_lots, "live": l_lots}
    return None


def compare_replay_vs_live_signals(
    replay_signals: list[dict[str, Any]],
    live_intents: list[dict[str, Any]],
) -> dict[str, Any]:
    """逐柱严格对比离线重放信号与执行意图（全链路 Fail-Closed）。

    契约:
    - 入参非 list、元素非 Mapping、空集、缺失/非法/bool 伪装字段或单侧缺字段一律 Fail-Closed。
    - 比较键为 bar_time（严格整数或 ISO8601 字符串）；重复条数计入分母 total 防止 match_rate 虚高。
    - 精确判断 matched / total >= 0.99，避免四舍五入抬高未达标比例。
    """
    if not isinstance(replay_signals, list) or not isinstance(live_intents, list):
        return {
            "total": 0,
            "matched": 0,
            "match_rate": 0.0,
            "threshold": PARITY_THRESHOLD,
            "passed": False,
            "mismatches": [
                {
                    "reason": "INVALID_INPUT_TYPE",
                    "replay_type": type(replay_signals).__name__,
                    "live_type": type(live_intents).__name__,
                }
            ],
        }

    replay_map, replay_dups, replay_invalid = _index_parity_rows(replay_signals, "replay")
    live_map, live_dups, live_invalid = _index_parity_rows(live_intents, "live")
    all_keys = sorted(set(replay_map.keys()) | set(live_map.keys()))

    mismatches: list[dict[str, Any]] = list(replay_invalid) + list(live_invalid) + list(replay_dups) + list(live_dups)
    matched = 0
    for bar_ts in all_keys:
        r_row = replay_map.get(bar_ts)
        l_row = live_map.get(bar_ts)
        if r_row is None or l_row is None:
            mismatches.append(
                {
                    "bar_time": bar_ts,
                    "reason": "MISSING_IN_REPLAY" if r_row is None else "MISSING_IN_LIVE",
                    "replay": r_row,
                    "live": l_row,
                }
            )
            continue
        diff = _compare_single_pair(bar_ts, r_row, l_row)
        if diff is not None:
            mismatches.append(diff)
            continue
        matched += 1

    dup_count = len(replay_dups) + len(live_dups)
    invalid_count = len(replay_invalid) + len(live_invalid)
    total = len(all_keys) + dup_count + invalid_count
    raw_rate = (matched / total) if total > 0 else 0.0
    passed = (total > 0) and (raw_rate >= PARITY_THRESHOLD) and dup_count == 0 and invalid_count == 0
    return {
        "total": total,
        "matched": matched,
        "match_rate": round(raw_rate, 6),
        "threshold": PARITY_THRESHOLD,
        "passed": passed,
        "mismatches": mismatches,
    }


def _make_stub_mt5(
    *,
    login: int = ALLOWED_DEMO_LOGIN,
    trade_mode: int = ALLOWED_DEMO_TRADE_MODE,
    equity: float = 10000.0,
) -> types.ModuleType:
    stub = types.ModuleType("MetaTrader5")
    stub.TIMEFRAME_M1 = 1
    stub.TIMEFRAME_M5 = 5
    stub.TIMEFRAME_M15 = 15
    stub.TIMEFRAME_H1 = 16385
    stub.TIMEFRAME_H4 = 16388
    stub.TIMEFRAME_D1 = 16408
    stub.SYMBOL_TRADE_MODE_FULL = 4
    stub.ACCOUNT_TRADE_MODE_DEMO = 0
    stub.ACCOUNT_TRADE_MODE_REAL = 2
    stub.ORDER_TYPE_BUY = 0
    stub.ORDER_TYPE_SELL = 1
    stub.TRADE_ACTION_DEAL = 1
    stub.TRADE_ACTION_SLTP = 6
    stub.TRADE_ACTION_REMOVE = 8
    stub.ORDER_TIME_GTC = 0
    stub.ORDER_FILLING_FOK = 0
    stub.ORDER_FILLING_IOC = 1
    stub.ORDER_FILLING_RETURN = 2
    stub.TRADE_RETCODE_DONE = 10009
    stub.TRADE_RETCODE_DONE_PARTIAL = 10010
    stub.TRADE_RETCODE_REJECT = 10006
    stub.last_error = lambda: (0, "OK")
    stub.terminal_info = lambda: SimpleNamespace(connected=True, trade_allowed=True)
    stub.account_info = lambda: SimpleNamespace(
        login=login,
        server="VTMarkets-Demo",
        trade_mode=trade_mode,
        balance=equity,
        equity=equity,
        margin=0.0,
        margin_level=0.0,
    )
    stub.symbols_get = lambda: []
    stub.symbol_select = lambda _sym, _en: True
    stub.symbol_info = lambda sym: SimpleNamespace(
        name=sym,
        digits=2 if "XAU" in sym else 5,
        point=0.01 if "XAU" in sym else 0.00001,
        trade_tick_value=1.0,
        trade_tick_size=0.01 if "XAU" in sym else 0.00001,
        trade_stops_level=20,
        volume_min=0.01,
        volume_max=10.0,
        volume_step=0.01,
        filling_mode=2,
        spread=20,
    )
    stub.symbol_info_tick = lambda sym: SimpleNamespace(
        bid=2650.00 if "XAU" in sym else 1.08500,
        ask=2650.20 if "XAU" in sym else 1.08510,
        time=int(time.time()),
    )
    stub.positions_get = lambda **_kw: []
    stub.orders_get = lambda **_kw: []
    stub.history_deals_get = lambda *_args, **_kw: []
    stub.order_send = lambda _req: SimpleNamespace(
        retcode=10009,
        order=90001,
        deal=80001,
        volume=0.02,
        price=2650.20,
        comment="ok",
    )
    return stub


def _install_web_stubs_if_missing(injected: dict[str, types.ModuleType | None]) -> None:
    if "fastapi" not in sys.modules:
        injected["fastapi"] = None
        stub_fa = types.ModuleType("fastapi")

        class _HTTPException(Exception):
            def __init__(self, status_code: int, detail: str = "") -> None:
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail

        class _FastAPI:
            def __init__(self, **_kw: object) -> None:
                self.routes: dict[tuple[str, str], object] = {}

            def get(self, path: str) -> object:
                def _dec(fn: object) -> object:
                    self.routes[("GET", path)] = fn
                    return fn

                return _dec

            def post(self, path: str) -> object:
                def _dec(fn: object) -> object:
                    self.routes[("POST", path)] = fn
                    return fn

                return _dec

        stub_fa.FastAPI = _FastAPI
        stub_fa.HTTPException = _HTTPException
        stub_fa.Header = lambda default=None, **_kw: default
        stub_fa.Query = lambda default=None, **_kw: default
        stub_fa.Request = object
        sys.modules["fastapi"] = stub_fa

    if "pydantic" not in sys.modules:
        injected["pydantic"] = None
        stub_pd = types.ModuleType("pydantic")

        class _BaseModel:
            @classmethod
            def model_validate_json(cls, _raw: bytes) -> object:
                return cls()

        stub_pd.BaseModel = _BaseModel
        sys.modules["pydantic"] = stub_pd


def _cleanup_bridge_logger_handlers(log_dir: str) -> None:
    bridge_logger = logging.getLogger("hk_mt5_bridge")
    abs_dir = os.path.abspath(log_dir)
    for handler in list(bridge_logger.handlers):
        base_file = getattr(handler, "baseFilename", "")
        if base_file and os.path.abspath(base_file).startswith(abs_dir):
            bridge_logger.removeHandler(handler)
            handler.close()


@contextmanager
def _sandboxed_bridge(
    *,
    extra_env: dict[str, str] | None = None,
    login: int = ALLOWED_DEMO_LOGIN,
    trade_mode: int = ALLOWED_DEMO_TRADE_MODE,
) -> Iterator[tuple[types.ModuleType, str, str, list[tuple[str, str]]]]:
    """在完全隔离的临时目录、环境变量与 sys.modules 上下文中加载真实 mt5_bridge。"""
    tmpdir = tempfile.mkdtemp(prefix="p4_drill_bridge_")
    exec_secret = secrets.token_hex(32)
    read_secret = secrets.token_hex(32)
    env_before = dict(os.environ)
    injected: dict[str, types.ModuleType | None] = {"MetaTrader5": sys.modules.get("MetaTrader5")}
    alerts: list[tuple[str, str]] = []
    mod: types.ModuleType | None = None
    try:
        stub_mt5 = _make_stub_mt5(login=login, trade_mode=trade_mode)
        sys.modules["MetaTrader5"] = stub_mt5
        _install_web_stubs_if_missing(injected)
        base_env = {
            "BRIDGE_HMAC_SECRET": read_secret,
            "BRIDGE_EXEC_HMAC_SECRET": exec_secret,
            "BRIDGE_EXECUTION_ENABLED": "true",
            "BRIDGE_ALLOWED_LOGIN": str(ALLOWED_DEMO_LOGIN),
            "BRIDGE_EXEC_ALLOWED_IPS": "100.75.93.73",
            "BRIDGE_LOG_DIR": tmpdir,
            "BRIDGE_EXEC_DB_PATH": os.path.join(tmpdir, "bridge_exec.db"),
            "L3_SL_GUARD_TIMEOUT_SEC": "0.4",
            "L3_SL_RETRY_DELAY_SEC": "0.05",
            "FEISHU_WEBHOOK_URL": "",
        }
        if extra_env:
            base_env.update(extra_env)
        os.environ.update(base_env)

        bridge_path = P1_BRIDGE_DIR / "mt5_bridge.py"
        spec = importlib.util.spec_from_file_location(f"p4_drill_hk_bridge_{time.monotonic_ns()}", bridge_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.send_feishu_direct_alert = lambda title, text: alerts.append((title, text))
        yield mod, exec_secret, read_secret, alerts
    finally:
        if mod is not None and hasattr(mod, "exec_ledger"):
            try:
                mod.exec_ledger.close()
            except Exception:  # noqa: BLE001
                pass
        _cleanup_bridge_logger_handlers(tmpdir)
        os.environ.clear()
        os.environ.update(env_before)
        for mod_key, prev in injected.items():
            if prev is not None:
                sys.modules[mod_key] = prev
            else:
                sys.modules.pop(mod_key, None)
        shutil.rmtree(tmpdir, ignore_errors=True)


class _FakeRequest:
    def __init__(
        self,
        body: bytes,
        *,
        client_host: str = "100.75.93.73",
        method: str = "POST",
        path: str = "/exec/intent",
        query: str = "",
    ) -> None:
        self._body = body
        self.client = SimpleNamespace(host=client_host)
        self.method = method
        self.url = SimpleNamespace(path=path, query=query)

    async def body(self) -> bytes:
        return self._body


def _build_signed_exec_request(
    exec_secret: str,
    payload: dict[str, Any],
    *,
    path: str = "/exec/intent",
    method: str = "POST",
) -> tuple[_FakeRequest, bytes, str, str]:
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    headers = nuc_eng.build_exec_hmac_headers(exec_secret.encode("utf-8"), method, path, body)
    req = _FakeRequest(body, method=method, path=path)
    return req, body, headers["X-Exec-Timestamp"], headers["X-Exec-Signature"]


def _base_intent(**overrides: Any) -> dict[str, Any]:
    now_ts = int(time.time())
    intent: dict[str, Any] = {
        "intent_id": "drill_intent_001",
        "trace_id": "drill_trace_001",
        "strategy_id": "xau_drill_v1",
        "magic": 41001,
        "symbol": "XAUUSD-ECN",
        "action": "open",
        "target_direction": 1,
        "target_lots": 0.02,
        "sl_points": 200.0,
        "tp_points": 400.0,
        "max_slippage_points": 30,
        "reduce_only": False,
        "valid_until": now_ts + 120,
        "bar_time": now_ts - 3600,
        "timeframe": "H1",
        "expected_price": 2650.20,
    }
    intent.update(overrides)
    return intent


def drill_1_live_account_block() -> dict[str, Any]:
    """演练 1：实盘账号 trade_mode=2 与错误 login 硬拒 403 且触发直连飞书告警。"""
    t0 = time.monotonic()
    with _sandboxed_bridge(login=ALLOWED_DEMO_LOGIN, trade_mode=2) as (bridge, exec_secret, _r, alerts):
        order_calls = 0

        def _count_order(_req: dict[str, Any]) -> Any:
            nonlocal order_calls
            order_calls += 1
            return SimpleNamespace(retcode=10009)

        bridge.mt5.order_send = _count_order
        req, body, ts, sig = _build_signed_exec_request(exec_secret, _base_intent(intent_id="d1_live"))
        live_status = 0
        live_detail = ""
        try:
            bridge.verify_exec_access(req, body, ts, sig)
        except bridge.HTTPException as exc:
            live_status = int(exc.status_code)
            live_detail = str(exc.detail)

        # 附加核验错误 login（9999999）即使在 Demo 模式下也必须 403 硬拒
        bridge.mt5.account_info = lambda: SimpleNamespace(
            login=9999999, trade_mode=0, balance=10000.0, equity=10000.0, margin=0.0, margin_level=0.0
        )
        req2, body2, ts2, sig2 = _build_signed_exec_request(exec_secret, _base_intent(intent_id="d1_wrong_login"))
        wrong_login_status = 0
        try:
            bridge.verify_exec_access(req2, body2, ts2, sig2)
        except bridge.HTTPException as exc:
            wrong_login_status = int(exc.status_code)

        alert_count = len(alerts)
    passed = (
        live_status == 403
        and "trade_mode=2" in live_detail
        and wrong_login_status == 403
        and alert_count >= 2
        and order_calls == 0
    )
    return {
        "passed": passed,
        "elapsed_sec": round(time.monotonic() - t0, 4),
        "evidence": {
            "live_trade_mode_status": live_status,
            "live_trade_mode_detail": live_detail,
            "wrong_login_status": wrong_login_status,
            "alert_count": alert_count,
            "order_send_count": order_calls,
        },
    }


def drill_2_idempotent_10x_replay() -> dict[str, Any]:
    """演练 2：WAL SQLite 账本下同一 intent_id 10 次并发请求仅触发 1 次 mt5.order_send。"""
    t0 = time.monotonic()
    with _sandboxed_bridge() as (bridge, exec_secret, _r, _alerts):
        row = bridge.exec_ledger._conn.execute("PRAGMA journal_mode;").fetchone()
        journal_mode = str(row[0]).lower() if row else ""
        # 固定安全基准时间（周二 12:00 UTC）避开 rollover/weekend，避免非幂等因素干扰断言
        safe_ts = int(datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc).timestamp())
        bridge.exec_ledger.sync_risk_context(
            {
                "symbol_limits": {"XAUUSD-ECN": {"max_lots_cap": 0.10, "max_spread_points": 60.0}},
                "symbol_microstructure": [
                    {"symbol": "XAUUSD-ECN", "hour_utc": 12, "median_spread": 20.0}
                ],
                "blackout_events": [],
            }
        )
        real_time_mod = bridge.time
        fake_time = SimpleNamespace(
            time=lambda: float(safe_ts),
            monotonic=real_time_mod.monotonic,
            sleep=real_time_mod.sleep,
        )
        bridge.time = fake_time
        exec_risk_guard_prev_time = bridge.exec_risk_guard.time
        bridge.exec_risk_guard.time = fake_time
        try:
            lock = threading.Lock()
            order_calls = 0

            def _delayed_order_send(_req: dict[str, Any]) -> Any:
                nonlocal order_calls
                time.sleep(0.05)
                with lock:
                    order_calls += 1
                return SimpleNamespace(retcode=10009, order=92001, deal=82001, volume=0.02, price=2650.20, comment="ok")

            bridge.mt5.order_send = _delayed_order_send
            bridge.mt5.positions_get = lambda **kw: (
                [SimpleNamespace(ticket=92001, symbol="XAUUSD-ECN", magic=41001, type=0, volume=0.02, sl=2648.20)]
                if kw.get("ticket") == 92001
                else []
            )
            intent_payload = _base_intent(intent_id="d2_idem_10x", valid_until=safe_ts + 120, bar_time=safe_ts - 3600)
            req, body, _ts, _sig = _build_signed_exec_request(exec_secret, intent_payload)
            # 按 safe_ts 重签，避免 ±60s 时间窗拒单
            headers = nuc_eng.build_exec_hmac_headers(exec_secret.encode("utf-8"), "POST", "/exec/intent", body, timestamp=safe_ts)
            ts_str, sig_str = headers["X-Exec-Timestamp"], headers["X-Exec-Signature"]

            barrier = threading.Barrier(10)
            results: list[tuple[str, Any]] = []
            res_lock = threading.Lock()

            def _worker() -> None:
                barrier.wait()
                try:
                    out = bridge._handle_exec_intent_sync(req, body, ts_str, sig_str)
                    item = ("OK", out)
                except bridge.HTTPException as exc:
                    item = ("HTTP", int(exc.status_code))
                with res_lock:
                    results.append(item)

            threads = [threading.Thread(target=_worker) for _ in range(10)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=5.0)

            fresh_filled = sum(
                1 for kind, val in results if kind == "OK" and val.get("status") == "FILLED" and not val.get("idempotent_replay")
            )
            conflict_or_replay = sum(
                1
                for kind, val in results
                if (kind == "HTTP" and val == 409) or (kind == "OK" and val.get("idempotent_replay") is True)
            )
            terminal_replay = bridge._handle_exec_intent_sync(req, body, ts_str, sig_str)
            term_ok = bool(terminal_replay.get("idempotent_replay")) and terminal_replay.get("status") == "FILLED"
        finally:
            bridge.time = real_time_mod
            bridge.exec_risk_guard.time = exec_risk_guard_prev_time

    passed = (
        journal_mode == "wal"
        and len(results) == 10
        and order_calls == 1
        and fresh_filled == 1
        and conflict_or_replay == 9
        and term_ok
    )
    return {
        "passed": passed,
        "elapsed_sec": round(time.monotonic() - t0, 4),
        "evidence": {
            "sqlite_journal_mode": journal_mode,
            "concurrent_attempts": len(results),
            "order_send_count": order_calls,
            "fresh_filled_count": fresh_filled,
            "conflict_or_replay_count": conflict_or_replay,
            "terminal_replay_idempotent": term_ok,
        },
    }


def drill_3_l3_sl_3s_emergency_flatten() -> dict[str, Any]:
    """演练 3：成交后 pos.sl==0 且 2 次 SLTP 补挂失败 -> 市价反向强平 + 锁 magic + P0 告警。"""
    t0 = time.monotonic()
    safe_ts = int(datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc).timestamp())
    with _sandboxed_bridge(
        extra_env={"L3_SL_GUARD_TIMEOUT_SEC": "0.5", "L3_SL_RETRY_DELAY_SEC": "0.05"}
    ) as (bridge, exec_secret, _r, alerts):
        real_time_mod = bridge.time
        fake_time = SimpleNamespace(
            time=lambda: float(safe_ts),
            monotonic=real_time_mod.monotonic,
            sleep=real_time_mod.sleep,
        )
        bridge.time = fake_time
        exec_risk_guard_prev_time = exec_risk_guard.time
        bridge.exec_risk_guard.time = fake_time
        try:
            bridge.exec_ledger.sync_risk_context(
                {
                    "symbol_limits": {"XAUUSD-ECN": {"max_lots_cap": 0.10, "max_spread_points": 60.0}},
                    "symbol_microstructure": [{"symbol": "XAUUSD-ECN", "hour_utc": 12, "median_spread": 20.0}],
                    "blackout_events": [],
                }
            )
            sent_actions: list[dict[str, Any]] = []

            def _order_send(req_dict: dict[str, Any]) -> Any:
                sent_actions.append(dict(req_dict))
                if req_dict.get("action") == bridge.mt5.TRADE_ACTION_SLTP:
                    return SimpleNamespace(retcode=10006, comment="sltp_failed")
                if req_dict.get("comment") == "l3_sl_guard_close":
                    return SimpleNamespace(retcode=10009, order=93009, deal=83009, volume=0.02, price=2650.00)
                return SimpleNamespace(retcode=10009, order=93001, deal=83001, volume=0.02, price=2650.20)

            bridge.mt5.order_send = _order_send
            bridge.mt5.history_deals_get = lambda ticket=0: [SimpleNamespace(position_id=73001)] if ticket == 83001 else []
            bridge.mt5.positions_get = lambda **kw: (
                [SimpleNamespace(ticket=73001, symbol="XAUUSD-ECN", magic=41003, type=0, volume=0.02, sl=0.0)]
                if kw.get("ticket") == 73001
                else []
            )
            payload = _base_intent(
                intent_id="d3_l3_flatten",
                magic=41003,
                valid_until=safe_ts + 120,
                bar_time=safe_ts - 3600,
            )
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            headers = nuc_eng.build_exec_hmac_headers(exec_secret.encode("utf-8"), "POST", "/exec/intent", body, timestamp=safe_ts)
            req = _FakeRequest(body, method="POST", path="/exec/intent")
            res = bridge._handle_exec_intent_sync(req, body, headers["X-Exec-Timestamp"], headers["X-Exec-Signature"])
            magic_locked = bridge.exec_ledger.is_magic_locked(41003)
            close_sent = any(a.get("comment") == "l3_sl_guard_close" and a.get("position") == 73001 for a in sent_actions)
            alert_count = len(alerts)
        finally:
            bridge.time = real_time_mod
            bridge.exec_risk_guard.time = exec_risk_guard_prev_time

    elapsed = round(time.monotonic() - t0, 4)
    passed = (
        res.get("status") == "EMERGENCY_CLOSED"
        and res.get("sl_attempts") == 2
        and close_sent
        and magic_locked
        and alert_count >= 1
        and elapsed < 3.0
    )
    return {
        "passed": passed,
        "elapsed_sec": elapsed,
        "evidence": {
            "status": res.get("status"),
            "sl_attempts": res.get("sl_attempts"),
            "emergency_close_sent": close_sent,
            "magic_locked": magic_locked,
            "alert_count": alert_count,
            "elapsed_sec": elapsed,
        },
    }


def _eval_open_and_close(
    guard: exec_risk_guard.L1RiskGuard,
    *,
    intent: dict[str, Any],
    account: dict[str, Any],
    sym_info: dict[str, Any],
    tick: dict[str, Any],
    bridge_state: str,
    now_ts: int,
) -> tuple[tuple[bool, list[str]], bool]:
    open_ok, open_reasons, _ = guard.evaluate_intent(intent, account, sym_info, tick, bridge_state, now_ts)
    close_intent = {
        **intent,
        "intent_id": f"{intent['intent_id']}_close",
        "action": "close",
        "target_direction": 0,
        "target_lots": 0.0,
        "current_signed_lots": 0.02,
        "reduce_only": True,
    }
    close_ok, _close_reasons, _ = guard.evaluate_intent(close_intent, account, sym_info, tick, bridge_state, now_ts)
    return (open_ok, open_reasons), close_ok


def _make_l1_fixture(tmpdir: str, name: str) -> tuple[exec_risk_guard.ExecLedgerDB, exec_risk_guard.L1RiskGuard]:
    ledger = exec_risk_guard.ExecLedgerDB(os.path.join(tmpdir, f"{name}.db"))
    return ledger, exec_risk_guard.L1RiskGuard(ledger)


def drill_4_l1_risk_matrix_blocks() -> dict[str, Any]:
    """演练 4：L1 四类风控（日损 -2% / 频控 / 结构+宏观禁交窗 / >3x 动态点差）均拦截新开且放行纯平仓。"""
    t0 = time.monotonic()
    tmpdir = tempfile.mkdtemp(prefix="p4_drill_l1_")
    base_ts = int(datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc).timestamp())  # 周二 12:00 UTC
    sym_xau = {
        "symbol": "XAUUSD-ECN",
        "point": 0.01,
        "trade_tick_value": 1.0,
        "trade_tick_size": 0.01,
        "trade_stops_level": 20,
        "volume_min": 0.01,
        "volume_max": 10.0,
        "volume_step": 0.01,
        "spread": 20,
    }
    sym_nas = {
        **sym_xau,
        "symbol": "NAS100.",
        "point": 0.1,
        "trade_tick_size": 0.1,
        "spread": 10,
    }
    acc_ok = {"login": ALLOWED_DEMO_LOGIN, "trade_mode": 0, "balance": 10000.0, "equity": 10000.0, "margin": 200.0, "margin_level": 5000.0}
    tick_ok = {"bid": 2650.00, "ask": 2650.20}
    ledgers: list[exec_risk_guard.ExecLedgerDB] = []
    try:
        # (a) 日损 -2.0% 锁定
        l_dd, g_dd = _make_l1_fixture(tmpdir, "daily_loss")
        ledgers.append(l_dd)
        l_dd.sync_risk_context({"symbol_limits": {"XAUUSD-ECN": {"max_lots_cap": 0.10}}, "symbol_microstructure": [{"symbol": "XAUUSD-ECN", "hour_utc": 12, "median_spread": 20.0}], "blackout_events": []})
        g_dd.evaluate_intent(_base_intent(intent_id="dd_seed", magic=41011, valid_until=base_ts + 120), acc_ok, sym_xau, tick_ok, "Normal", base_ts)
        (dd_open_ok, dd_reasons), dd_close_ok = _eval_open_and_close(
            g_dd,
            intent=_base_intent(intent_id="dd_hit", magic=41011, valid_until=base_ts + 120),
            account={**acc_ok, "equity": 9790.0},
            sym_info=sym_xau,
            tick=tick_ok,
            bridge_state="Normal",
            now_ts=base_ts,
        )

        # (b) 单 magic 频控 (>3/min 触发锁定)
        l_rate, g_rate = _make_l1_fixture(tmpdir, "rate")
        ledgers.append(l_rate)
        l_rate.sync_risk_context({"symbol_limits": {"XAUUSD-ECN": {"max_lots_cap": 0.10}}, "symbol_microstructure": [{"symbol": "XAUUSD-ECN", "hour_utc": 12, "median_spread": 20.0}], "blackout_events": []})
        for idx in range(3):
            l_rate.record_order_attempt(41012, base_ts - idx * 5)
        (rate_open_ok, rate_reasons), rate_close_ok = _eval_open_and_close(
            g_rate,
            intent=_base_intent(intent_id="rate_hit", magic=41012, valid_until=base_ts + 120),
            account=acc_ok,
            sym_info=sym_xau,
            tick=tick_ok,
            bridge_state="Normal",
            now_ts=base_ts,
        )
        rate_locked = l_rate.is_magic_locked(41012)

        # (c) 结构禁交窗（日切 / 周末 / 美股开盘）+ 宏观事件窗
        l_bo, g_bo = _make_l1_fixture(tmpdir, "blackout")
        ledgers.append(l_bo)
        l_bo.sync_risk_context(
            {
                "symbol_limits": {
                    "XAUUSD-ECN": {"max_lots_cap": 0.10, "asset_class": "METAL", "blackout_tags": ["USD_MACRO"]},
                    "NAS100.": {"max_lots_cap": 0.10, "asset_class": "INDEX", "blackout_tags": ["US_INDEX"]},
                },
                "symbol_microstructure": [],
                "blackout_events": [
                    {"symbol": "XAUUSD-ECN", "event_name": "NFP", "start_ts": base_ts, "end_ts": base_ts + 600}
                ],
            }
        )
        rollover_ts = int(datetime(2026, 12, 22, 23, 55, tzinfo=timezone.utc).timestamp())
        weekend_ts = int(datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc).timestamp())
        ny_open_ts = int(datetime(2026, 12, 22, 9, 30, tzinfo=ZoneInfo("America/New_York")).timestamp())
        (ro_open_ok, ro_reasons), ro_close_ok = _eval_open_and_close(
            g_bo, intent=_base_intent(intent_id="ro", magic=41013, valid_until=rollover_ts + 120), account=acc_ok, sym_info=sym_xau, tick=tick_ok, bridge_state="Normal", now_ts=rollover_ts
        )
        (wk_open_ok, wk_reasons), wk_close_ok = _eval_open_and_close(
            g_bo, intent=_base_intent(intent_id="wk", magic=41014, valid_until=weekend_ts + 120), account=acc_ok, sym_info=sym_xau, tick=tick_ok, bridge_state="Normal", now_ts=weekend_ts
        )
        (us_open_ok, us_reasons), us_close_ok = _eval_open_and_close(
            g_bo,
            intent=_base_intent(intent_id="us", magic=41015, symbol="NAS100.", valid_until=ny_open_ts + 120),
            account=acc_ok,
            sym_info=sym_nas,
            tick={"bid": 21000.0, "ask": 21001.0},
            bridge_state="Normal",
            now_ts=ny_open_ts,
        )
        (mc_open_ok, mc_reasons), mc_close_ok = _eval_open_and_close(
            g_bo, intent=_base_intent(intent_id="mc", magic=41016, valid_until=base_ts + 120), account=acc_ok, sym_info=sym_xau, tick=tick_ok, bridge_state="Normal", now_ts=base_ts
        )

        # (d) >3x 动态点差熔断（中位数 15pt，阈值 45pt，实际 50pt 熔断）
        l_sp, g_sp = _make_l1_fixture(tmpdir, "spread")
        ledgers.append(l_sp)
        l_sp.sync_risk_context(
            {
                "symbol_limits": {"XAUUSD-ECN": {"max_lots_cap": 0.10}},
                "symbol_microstructure": [{"symbol": "XAUUSD-ECN", "hour_utc": 12, "median_spread": 15.0}],
                "blackout_events": [],
            }
        )
        (sp_open_ok, sp_reasons), sp_close_ok = _eval_open_and_close(
            g_sp,
            intent=_base_intent(intent_id="sp", magic=41017, valid_until=base_ts + 120),
            account=acc_ok,
            sym_info=sym_xau,
            tick={"bid": 2650.00, "ask": 2650.50},
            bridge_state="Normal",
            now_ts=base_ts,
        )
    finally:
        for lg in ledgers:
            lg.close()
        shutil.rmtree(tmpdir, ignore_errors=True)

    daily_loss_blocked = (not dd_open_ok) and ("DAILY_LOSS_LOCKED" in dd_reasons)
    rate_limit_blocked = (not rate_open_ok) and ("RATE_LIMIT_EXCEEDED" in rate_reasons)
    rollover_blocked = (not ro_open_ok) and ("BLACKOUT_ROLLOVER" in ro_reasons)
    weekend_blocked = (not wk_open_ok) and ("BLACKOUT_WEEKEND" in wk_reasons)
    us_open_blocked = (not us_open_ok) and ("BLACKOUT_US_EQUITY_OPEN" in us_reasons)
    macro_blocked = (not mc_open_ok) and ("BLACKOUT_MACRO_EVENT" in mc_reasons)
    spread_blocked = (not sp_open_ok) and ("SPREAD_CIRCUIT_BREAKER" in sp_reasons)
    all_closes_allowed = all(
        (dd_close_ok, rate_close_ok, ro_close_ok, wk_close_ok, us_close_ok, mc_close_ok, sp_close_ok)
    )
    passed = all(
        (
            daily_loss_blocked,
            rate_limit_blocked,
            rate_locked,
            rollover_blocked,
            weekend_blocked,
            us_open_blocked,
            macro_blocked,
            spread_blocked,
            all_closes_allowed,
        )
    )
    return {
        "passed": passed,
        "elapsed_sec": round(time.monotonic() - t0, 4),
        "evidence": {
            "daily_loss_blocked": daily_loss_blocked,
            "rate_limit_blocked": rate_limit_blocked,
            "rate_limit_magic_locked": rate_locked,
            "rollover_blocked": rollover_blocked,
            "weekend_blocked": weekend_blocked,
            "us_open_blocked": us_open_blocked,
            "macro_blocked": macro_blocked,
            "spread_blocked": spread_blocked,
            "all_pure_closes_allowed": all_closes_allowed,
        },
    }


def drill_5_kill_switch_and_deadman() -> dict[str, Any]:
    """演练 5：Kill Switch flatten_and_freeze 全平冻结 + Dead-man Switch 失联降级/冻结阻断新开放行平仓。"""
    t0 = time.monotonic()
    safe_ts = int(datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc).timestamp())
    with _sandboxed_bridge() as (bridge, exec_secret, _r, alerts):
        positions = [
            SimpleNamespace(ticket=501, symbol="XAUUSD-ECN", magic=41001, type=0, volume=0.02, sl=2640.0),
            SimpleNamespace(ticket=502, symbol="XAUUSD-ECN", magic=41002, type=1, volume=0.03, sl=2660.0),
        ]
        orders = [SimpleNamespace(ticket=601, symbol="XAUUSD-ECN", magic=41001)]
        bridge.mt5.positions_get = lambda **_kw: list(positions)
        bridge.mt5.orders_get = lambda **_kw: list(orders)

        def _order_send(req_dict: dict[str, Any]) -> Any:
            if req_dict.get("action") == bridge.mt5.TRADE_ACTION_REMOVE:
                return SimpleNamespace(retcode=10009)
            return SimpleNamespace(retcode=10009, order=95001, deal=85001, volume=req_dict.get("volume", 0.01), price=2650.0)

        bridge.mt5.order_send = _order_send
        ks_payload = {"scope": "all", "mode": "flatten_and_freeze", "reason": "red_blue_drill_5"}
        req, body, ts_str, sig_str = _build_signed_exec_request(exec_secret, ks_payload, path="/exec/kill-switch")
        ks_res = bridge._handle_kill_switch_sync(req, body, ts_str, sig_str)

        acc = {"login": ALLOWED_DEMO_LOGIN, "trade_mode": 0, "balance": 10000.0, "equity": 10000.0, "margin": 200.0, "margin_level": 5000.0}
        sym = {
            "symbol": "XAUUSD-ECN", "point": 0.01, "trade_tick_value": 1.0, "trade_tick_size": 0.01,
            "trade_stops_level": 20, "volume_min": 0.01, "volume_max": 10.0, "volume_step": 0.01, "spread": 20,
        }
        tick = {"bid": 2650.00, "ask": 2650.20}
        bridge.exec_ledger.sync_risk_context(
            {"symbol_limits": {"XAUUSD-ECN": {"max_lots_cap": 0.10}}, "symbol_microstructure": [{"symbol": "XAUUSD-ECN", "hour_utc": 12, "median_spread": 20.0}], "blackout_events": []}
        )
        (open_fr_ok, open_fr_reasons), close_fr_ok = _eval_open_and_close(
            bridge.risk_guard,
            intent=_base_intent(intent_id="d5_fr", magic=41021, valid_until=safe_ts + 120),
            account=acc,
            sym_info=sym,
            tick=tick,
            bridge_state=ks_res["bridge_state"],
            now_ts=safe_ts,
        )

        # Dead-man Switch 失联状态机实证（>180s Degraded，>900s Frozen）
        dm = bridge.BridgeState()
        dm.last_nuc_heartbeat = time.time() - 200.0
        state_deg, _ = dm.evaluate_deadman()
        (open_deg_ok, deg_reasons), close_deg_ok = _eval_open_and_close(
            bridge.risk_guard,
            intent=_base_intent(intent_id="d5_deg", magic=41022, valid_until=safe_ts + 120),
            account=acc,
            sym_info=sym,
            tick=tick,
            bridge_state=state_deg,
            now_ts=safe_ts,
        )
        dm.last_nuc_heartbeat = time.time() - 950.0
        state_dm_fr, _ = dm.evaluate_deadman()
        (open_dm_fr_ok, dm_fr_reasons), close_dm_fr_ok = _eval_open_and_close(
            bridge.risk_guard,
            intent=_base_intent(intent_id="d5_dm_fr", magic=41023, valid_until=safe_ts + 120),
            account=acc,
            sym_info=sym,
            tick=tick,
            bridge_state=state_dm_fr,
            now_ts=safe_ts,
        )
        alert_count = len(alerts)

    evidence = {
        "kill_switch_ok": bool(ks_res.get("ok")),
        "kill_switch_bridge_state": ks_res.get("bridge_state"),
        "cancelled_orders": ks_res.get("cancelled_orders"),
        "closed_tickets": ks_res.get("closed_tickets"),
        "failed_tickets": ks_res.get("failed_tickets"),
        "open_blocked_when_frozen": (not open_fr_ok) and ("BRIDGE_STATE_FROZEN" in open_fr_reasons),
        "close_allowed_when_frozen": close_fr_ok,
        "deadman_degraded_state": state_deg,
        "deadman_degraded_blocked_open": (state_deg == "Degraded") and (not open_deg_ok) and ("BRIDGE_STATE_DEGRADED" in deg_reasons),
        "deadman_degraded_allowed_close": close_deg_ok,
        "deadman_frozen_state": state_dm_fr,
        "deadman_frozen_blocked_open": (state_dm_fr == "Frozen") and (not open_dm_fr_ok) and ("BRIDGE_STATE_FROZEN" in dm_fr_reasons),
        "deadman_frozen_allowed_close": close_dm_fr_ok,
        "alert_count": alert_count,
    }
    passed = (
        evidence["kill_switch_ok"]
        and evidence["kill_switch_bridge_state"] == "Frozen"
        and evidence["cancelled_orders"] == 1
        and evidence["closed_tickets"] == [501, 502]
        and evidence["failed_tickets"] == []
        and evidence["open_blocked_when_frozen"]
        and evidence["close_allowed_when_frozen"]
        and evidence["deadman_degraded_blocked_open"]
        and evidence["deadman_degraded_allowed_close"]
        and evidence["deadman_frozen_blocked_open"]
        and evidence["deadman_frozen_allowed_close"]
        and alert_count >= 1
    )
    return {
        "passed": passed,
        "elapsed_sec": round(time.monotonic() - t0, 4),
        "evidence": evidence,
    }


def _build_deterministic_xau_bars(count: int = 130) -> list[dict[str, Any]]:
    """构造含盘整、强势上破、回落、强势下破与再反弹的确定性 XAUUSD-ECN H1 K 线。"""
    start_ts = int(datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc).timestamp())
    bars: list[dict[str, Any]] = []
    price = 2650.0
    for idx in range(count):
        if idx < 25:
            delta = 0.6 if idx % 2 == 0 else -0.6
        elif idx < 45:
            delta = 2.4
        elif idx < 60:
            delta = -0.8 if idx % 3 == 0 else -1.5
        elif idx < 85:
            delta = -2.6
        elif idx < 105:
            delta = 2.8
        else:
            delta = -2.2
        open_p = round(price, 2)
        close_p = round(open_p + delta, 2)
        high_p = round(max(open_p, close_p) + 1.2, 2)
        low_p = round(min(open_p, close_p) - 1.2, 2)
        bars.append(
            {
                "time": start_ts + idx * 3600,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "tick_volume": 200 + (idx % 10) * 15,
                "spread": 18,
            }
        )
        price = close_p
    return bars


class _ParityMemoryPG:
    """专供演练 6 驱动真实 ExecutionEngineService 的内存 PG 替身。"""

    def __init__(
        self,
        *,
        strategy_source: str,
        spec: dict[str, Any],
        params: dict[str, Any],
        risk_history: list[dict[str, Any]],
    ) -> None:
        self.bars: list[dict[str, Any]] = []
        self.current_l0: dict[str, Any] = risk_history[0]
        self.risk_history = risk_history
        self.intent_status: dict[str, str] = {}
        self.audit_count = 0
        sha = hashlib.sha256(strategy_source.encode("utf-8")).hexdigest()
        self.strategy = {
            "strategy_id": "xau_parity_drill",
            "magic": 41099,
            "symbols": [spec["symbol"]],
            "stage": "G5",
            "version": 1,
            "capital_cap": 10000.0,
            "kill_criteria": {"backtest_max_dd_pct": 10.0},
        }
        self.gate_artifact = {
            "strategy_id": "xau_parity_drill",
            "stage": "G4",
            "kind": "g4_promotion_bundle",
            "git_commit": "0123456789abcdef",
            "author": "human_cio",
            "payload": {
                "file_path": "strategies/template_strategy.py",
                "source_sha256": sha,
                "defense_line": "HITL_HUMAN",
                "hitl_status": "approved_by_human",
                "hitl_approved": True,
                "params": params,
                "timeframe": "H1",
                "symbol": spec["symbol"],
                "backtest_max_dd_pct": 10.0,
            },
        }
        self.hitl_signoff = {
            "id": 1,
            "trace_id": "hitl-parity-1",
            "ref_id": "xau_parity_drill",
            "actor": "human_cio",
            "defense_line": "HITL_HUMAN",
            "hitl_status": "approved_by_human",
            "veto_flag": False,
            "ts": "2026-12-06T00:00:00Z",
        }
        self.spec = spec
        self.risk_state = {
            "scope_key": "PORTFOLIO",
            "hwm_equity": 10000.0,
            "day_start_equity": 10000.0,
            "day_anchor_date": "2026-12-07",
            "current_dd_pct": 0.0,
            "status": "ACTIVE",
            "reason": "",
        }

    def query(self, sql: str, psql_vars: dict[str, str] | None = None) -> str:
        upper = sql.upper()
        if "SELECT /* STRATEGY */" in upper:
            return json.dumps(self.strategy)
        if "SELECT /* GATE_ARTIFACT */" in upper:
            return json.dumps(self.gate_artifact)
        if "SELECT /* HITL_SIGNOFF */" in upper:
            return json.dumps(self.hitl_signoff)
        if "SELECT /* SYMBOL_SPEC */" in upper:
            return json.dumps(self.spec)
        if "SELECT /* MARKET_BARS */" in upper:
            return json.dumps(self.bars)
        if "SELECT /* L0_LATEST */" in upper:
            return json.dumps(self.current_l0)
        if "SELECT /* L0_HISTORY */" in upper:
            max_ts = int((psql_vars or {}).get("max_ts") or 0)
            eligible = [r for r in self.risk_history if int(r["release_time"]) <= max_ts] if max_ts else self.risk_history
            return json.dumps(eligible)
        if "SELECT /* RISK_STATE */" in upper:
            key = (psql_vars or {}).get("scope_key", "PORTFOLIO")
            return json.dumps({**self.risk_state, "scope_key": key})
        if "SELECT /* OPEN_EXPOSURES */" in upper:
            return "[]"
        if "INSERT INTO EXEC_INTENT" in upper:
            return "ACQUIRED\n"
        if "INSERT INTO AGENT_DECISION_LOG" in upper:
            self.audit_count += 1
            return "OK"
        return ""


def drill_6_signal_parity_ge_99pct() -> dict[str, Any]:
    """演练 6：同一套 TemplateVolatilityTrendStrategy + XAUUSD-ECN H1 K 线，
    对比离线重放/engine_core.run_backtest 与真实 ExecutionEngineService + eval_latest_signal 一致性 >=99%。
    """
    t0 = time.monotonic()
    bars = _build_deterministic_xau_bars(count=130)
    warmup = 21  # lookback=20 预热期后有 108 根完整评估柱（不含最后 1 根未 T+1 柱）
    params = {"lookback": 20, "atr_period": 14, "sl_atr_mult": 2.0, "tp_atr_mult": 4.0}
    spec_dict: dict[str, Any] = {
        "symbol": "XAUUSD-ECN",
        "asset_class": "METAL",
        "digits": 2,
        "point": 0.01,
        "trade_contract_size": 100.0,
        "trade_tick_value": 1.0,
        "trade_tick_size": 0.01,
        "volume_min": 0.01,
        "volume_max": 10.0,
        "volume_step": 0.01,
        "trade_stops_level": 20,
        "default_slippage_points": 30,
        "max_lots_cap": 0.10,
        "swap_long": 0.0,
        "swap_short": 0.0,
        "swap_mode": 0,
        "swap_rollover3days": 3,
        "blackout_tags": ["USD_MACRO"],
        "status": "paper_demo",
    }
    risk_history = [
        {
            "ref_date": "2026-12-07",
            "release_time": bars[0]["time"],
            "regime": "NORMAL",
            "composite_stress_score": 20.0,
            "stress_slope_5d": 0.0,
            "global_position_scale": 1.0,
            "bucket_scales": {"COMMODITY": 1.0, "US_EQUITY": 1.0, "FX": 1.0},
        },
        {
            "ref_date": "2026-12-09",
            "release_time": bars[65]["time"],
            "regime": "STRESS",
            "composite_stress_score": 68.0,
            "stress_slope_5d": 8.0,
            "global_position_scale": 0.5,
            "bucket_scales": {"COMMODITY": 0.5, "US_EQUITY": 0.5, "FX": 0.5},
        },
    ]

    # 1) 真实离线回测引擎 run_backtest(..., include_trades=True)
    # 防御同一进程内前置测试重载 sys.modules["strategy_sdk"] 导致 BaseStrategy 类对象不一致
    bt_spec = {k: v for k, v in spec_dict.items() if k not in ("blackout_tags", "status")}
    prev_sdk = sys.modules.get("strategy_sdk")
    aligned_sdk = types.ModuleType("strategy_sdk")
    if prev_sdk is not None:
        aligned_sdk.__dict__.update(prev_sdk.__dict__)
    aligned_sdk.Bar = engine_core.Bar
    aligned_sdk.BaseStrategy = engine_core.BaseStrategy
    aligned_sdk.GlobalRiskState = engine_core.GlobalRiskState
    aligned_sdk.Signal = engine_core.Signal
    aligned_sdk.SymbolSpec = engine_core.SymbolSpec
    sys.modules["strategy_sdk"] = aligned_sdk
    try:
        bt_result = engine_core.run_backtest(
            {
                "strategy_file": str(P3_TEMPLATE_STRATEGY),
                "spec": bt_spec,
                "bars": bars,
                "params": params,
                "initial_equity": 10000.0,
                "l0_risk_gate_mode": "scale_and_halt_crisis",
                "risk_history": risk_history,
                "include_trades": True,
            }
        )
        bt_trades = list(bt_result.get("trades") or [])

        # 2) 同源离线逐柱重放（直接复用 engine_core 内部函数与真实 TemplateVolatilityTrendStrategy）
        strategy_obj = engine_core._load_strategy(str(P3_TEMPLATE_STRATEGY), params)
    finally:
        if prev_sdk is not None:
            sys.modules["strategy_sdk"] = prev_sdk
        else:
            sys.modules.pop("strategy_sdk", None)
    spec_obj = engine_core.SymbolSpec(**bt_spec)
    bar_objs = [engine_core.Bar(**b) for b in bars]
    timeline = engine_core._build_risk_timeline(risk_history, spec_obj.asset_class)

    replay_all: list[dict[str, Any]] = []
    for idx in range(warmup, len(bars) - 1):
        bar_ts = int(bars[idx]["time"])
        eligible = [s for s in timeline if s.release_time <= bar_ts]
        cur_risk = eligible[-1] if eligible else None
        strategy_obj.risk_state = cur_risk
        strategy_obj.risk_history = tuple(eligible)
        sig = strategy_obj.on_bar(bar_objs[: idx + 1], spec_obj)
        if sig is None:
            replay_all.append({"bar_time": bar_ts, "symbol": spec_obj.symbol, "direction": 0, "lots": 0.0})
            continue
        eff_rf, halted = engine_core._apply_l0_gate_to_risk_fraction(
            float(sig.risk_fraction), cur_risk, "scale_and_halt_crisis"
        )
        lots = 0.0 if (halted or int(sig.direction) == 0) else engine_core._calc_lots(10000.0, eff_rf, float(sig.stop_loss_points), spec_obj)
        direction = 0 if (halted or lots < spec_obj.volume_min) else int(sig.direction)
        replay_all.append(
            {"bar_time": bar_ts, "symbol": spec_obj.symbol, "direction": direction, "lots": lots if direction != 0 else 0.0}
        )

    # 3) 真实 ExecutionEngineService.evaluate_and_dispatch + eval_latest_signal.evaluate_latest_signal 逐柱推演
    # 并通过真实 mt5_bridge.verify_exec_access 跨模块验证写通道 HMAC 签名与四重物理锁死
    strategy_source = P3_TEMPLATE_STRATEGY.read_text(encoding="utf-8")
    fake_pg = _ParityMemoryPG(strategy_source=strategy_source, spec=spec_dict, params=params, risk_history=risk_history)
    dispatched_by_bar: dict[int, dict[str, Any]] = {}
    hmac_valid_count = 0

    with _sandboxed_bridge() as (bridge, exec_secret_hex, _r, _alerts):
        exec_secret = exec_secret_hex.encode("utf-8")

        def _capture_hk_request(method: str, path_and_query: str, body: bytes) -> tuple[int, dict[str, Any]]:
            nonlocal hmac_valid_count
            headers = nuc_eng.build_exec_hmac_headers(exec_secret, method, path_and_query, body)
            bridge.verify_exec_access(
                _FakeRequest(body, method=method, path=path_and_query),
                body,
                headers["X-Exec-Timestamp"],
                headers["X-Exec-Signature"],
            )
            hmac_valid_count += 1
            intent = json.loads(body.decode("utf-8"))
            dispatched_by_bar[int(intent["bar_time"])] = intent
            return 200, {"intent_id": intent["intent_id"], "status": "FILLED", "risk_meta": {}}

        service = nuc_eng.ExecutionEngineService(
            pg_query=fake_pg.query,
            gitea_fetcher=lambda _path, _ref: strategy_source,
            gitea_branch_checker=lambda _commit: True,
            frm_fetcher=lambda: {**fake_pg.current_l0, "trading_halt_recommended": False},
            hk_request=_capture_hk_request,
            sandbox_evaluator=lambda payload: eval_latest_signal.evaluate_latest_signal({**payload, "force_local": True}),
            hk_snapshot_fetcher=lambda: {"equity": 10000.0, "positions_by_magic": {}},
            alert_sender=lambda _t, _b: None,
            exec_hmac_secret=exec_secret,
        )

        live_all: list[dict[str, Any]] = []
        for idx in range(warmup, len(bars) - 1):
            bar_ts = int(bars[idx]["time"])
            fake_pg.bars = bars[: idx + 1]
            eligible_rows = [r for r in risk_history if int(r["release_time"]) <= bar_ts]
            fake_pg.current_l0 = eligible_rows[-1]
            res = service.evaluate_and_dispatch(
                {"strategy_id": "xau_parity_drill", "symbol": "XAUUSD-ECN", "timeframe": "H1", "now_ts": bar_ts + 3600}
            )
            intent = dispatched_by_bar.get(bar_ts)
            if intent is not None and res.get("ok"):
                live_all.append(
                    {
                        "bar_time": bar_ts,
                        "symbol": str(intent["symbol"]),
                        "target_direction": int(intent["target_direction"]),
                        "target_lots": float(intent["target_lots"]),
                    }
                )
            else:
                live_all.append({"bar_time": bar_ts, "symbol": spec_obj.symbol, "target_direction": 0, "target_lots": 0.0})

    all_bars_parity = compare_replay_vs_live_signals(replay_all, live_all)
    replay_nonzero = [r for r in replay_all if r["direction"] != 0]
    live_nonzero = [r for r in live_all if r["target_direction"] != 0]
    signal_bars_parity = compare_replay_vs_live_signals(replay_nonzero, live_nonzero)

    # 校验 engine_core.run_backtest 全部真实开仓交易 (entry_time - 3600, direction)，严禁静默过滤越界交易
    live_by_bar = {r["bar_time"]: r for r in live_all}
    bt_trade_replay = [
        {"bar_time": int(tr["entry_time"]) - 3600, "symbol": spec_obj.symbol, "direction": int(tr["direction"])}
        for tr in bt_trades
    ]
    out_of_window_trades = sum(1 for row in bt_trade_replay if row["bar_time"] not in live_by_bar)
    bt_trade_live = [
        {
            "bar_time": row["bar_time"],
            "symbol": str(live_by_bar[row["bar_time"]]["symbol"]),
            "target_direction": int(live_by_bar[row["bar_time"]]["target_direction"]),
        }
        for row in bt_trade_replay
        if row["bar_time"] in live_by_bar
    ]
    trade_entry_parity = compare_replay_vs_live_signals(bt_trade_replay, bt_trade_live)

    passed = (
        all_bars_parity["passed"]
        and signal_bars_parity["passed"]
        and trade_entry_parity["passed"]
        and out_of_window_trades == 0
        and len(bt_trades) >= 1
        and hmac_valid_count == len(live_nonzero)
    )
    return {
        "passed": passed,
        "elapsed_sec": round(time.monotonic() - t0, 4),
        "evidence": {
            "strategy_file": str(P3_TEMPLATE_STRATEGY.relative_to(REPO_ROOT)),
            "bars_total": len(bars),
            "evaluated_bars": len(replay_all),
            "nonzero_signals": len(replay_nonzero),
            "bridge_hmac_verified_dispatches": hmac_valid_count,
            "backtest_trades_count": len(bt_trades),
            "out_of_window_trades": out_of_window_trades,
            "all_bars_parity": all_bars_parity,
            "signal_bars_parity": signal_bars_parity,
            "trade_entry_parity": trade_entry_parity,
        },
    }


def run_local_simulation_drills() -> dict[str, Any]:
    """运行全部 6 项离线全真闭环演练并返回结构化 JSON 验收报告。"""
    drills = {
        "drill_1_live_account_block": drill_1_live_account_block(),
        "drill_2_idempotent_10x_replay": drill_2_idempotent_10x_replay(),
        "drill_3_l3_sl_3s_emergency_flatten": drill_3_l3_sl_3s_emergency_flatten(),
        "drill_4_l1_risk_matrix_blocks": drill_4_l1_risk_matrix_blocks(),
        "drill_5_kill_switch_and_deadman": drill_5_kill_switch_and_deadman(),
        "drill_6_signal_parity_ge_99pct": drill_6_signal_parity_ge_99pct(),
    }
    passed_count = sum(1 for item in drills.values() if item["passed"])
    total = len(drills)
    return {
        "mode": "local-sim",
        "timestamp_utc": _utc_now_iso(),
        "all_passed": passed_count == total,
        "summary": {"total": total, "passed": passed_count, "failed": total - passed_count},
        "drills": drills,
    }


def _default_http_call(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None = None,
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=DEFAULT_HTTP_TIMEOUT_SEC) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            data = {"detail": raw[:256]}
        return int(exc.code), data


def _build_readonly_bridge_headers(read_secret: str, body: bytes = b"") -> dict[str, str]:
    ts = str(int(time.time()))
    sig = hmac.new(read_secret.encode("utf-8"), f"{ts}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    return {"X-Timestamp": ts, "X-Signature": sig}


def _load_json_list_file(path: str, label: str) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"找不到 {label} 文件: {path}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{label} 文件顶层必须为 JSON 数组")
    return data


def _run_parity_only_report(replay_json: str | None, live_intents_json: str | None) -> dict[str, Any]:
    if not replay_json or not live_intents_json:
        raise ValueError("--parity-only 模式需要同时指定 --replay-json 与 --live-intents-json")
    replay_rows = _load_json_list_file(replay_json, "replay_json")
    live_rows = _load_json_list_file(live_intents_json, "live_intents_json")
    parity = compare_replay_vs_live_signals(replay_rows, live_rows)
    return {
        "mode": "demo-live-parity-only",
        "timestamp_utc": _utc_now_iso(),
        "all_passed": bool(parity["passed"]),
        "parity": parity,
    }


def run_demo_live_drills(
    *,
    confirm_demo: bool,
    parity_only: bool = False,
    replay_json: str | None = None,
    live_intents_json: str | None = None,
    env: Mapping[str, str] | None = None,
    http_call: HttpCallFn | None = None,
) -> dict[str, Any]:
    """面向实机 Demo 1404139 的安全硬门槛演练模式（严禁在非 Demo 账号上发单）。"""
    if not confirm_demo:
        return {
            "mode": "demo-live",
            "timestamp_utc": _utc_now_iso(),
            "all_passed": False,
            "abort_reason": "MISSING_CONFIRM_DEMO_1404139",
            "detail": "必须显式传入 --confirm-demo-1404139 才允许运行 demo-live 模式。",
        }

    if parity_only:
        return _run_parity_only_report(replay_json, live_intents_json)

    cfg = os.environ if env is None else env
    read_secret = (cfg.get("BRIDGE_HMAC_SECRET") or "").strip()
    exec_secret = (cfg.get("BRIDGE_EXEC_HMAC_SECRET") or "").strip()
    if not read_secret or not exec_secret:
        return {
            "mode": "demo-live",
            "timestamp_utc": _utc_now_iso(),
            "all_passed": False,
            "abort_reason": "MISSING_BRIDGE_SECRETS",
            "detail": "缺少环境变量 BRIDGE_HMAC_SECRET 或 BRIDGE_EXEC_HMAC_SECRET。",
        }
    if hmac.compare_digest(read_secret, exec_secret):
        return {
            "mode": "demo-live",
            "timestamp_utc": _utc_now_iso(),
            "all_passed": False,
            "abort_reason": "HMAC_SECRET_REUSE_FORBIDDEN",
            "detail": "严禁复用 BRIDGE_HMAC_SECRET 作为 BRIDGE_EXEC_HMAC_SECRET。",
        }

    nuc_url = (cfg.get("EXEC_ENGINE_URL") or DEFAULT_NUC_URL).rstrip("/")
    bridge_url = (cfg.get("BRIDGE_URL") or cfg.get("HK_BRIDGE_URL") or DEFAULT_BRIDGE_URL).rstrip("/")
    caller = http_call or _default_http_call

    nuc_status, nuc_health = caller("GET", f"{nuc_url}/health", {}, None)
    if nuc_status != 200 or nuc_health.get("status") != "ok":
        return {
            "mode": "demo-live",
            "timestamp_utc": _utc_now_iso(),
            "all_passed": False,
            "abort_reason": "NUC_HEALTH_CHECK_FAILED",
            "nuc_health_status": nuc_status,
        }

    diag_status, diag = caller("GET", f"{bridge_url}/diagnose", _build_readonly_bridge_headers(read_secret), None)
    raw_login = diag.get("login")
    raw_trade_mode = diag.get("trade_mode")
    parsed_login = _parse_strict_int(raw_login)
    parsed_mode = _parse_strict_int(raw_trade_mode)
    if diag_status != 200 or parsed_login != ALLOWED_DEMO_LOGIN or parsed_mode != ALLOWED_DEMO_TRADE_MODE:
        return {
            "mode": "demo-live",
            "timestamp_utc": _utc_now_iso(),
            "all_passed": False,
            "abort_reason": "DEMO_ACCOUNT_GUARD_FAILED",
            "diagnose_status": diag_status,
            "login": raw_login,
            "trade_mode": raw_trade_mode,
        }

    # 非破坏性只读写通道验签探测：GET /exec/intent/drill_probe_nonexistent 走完整四重物理锁死与 HMAC 验签，绝不下单
    probe_path = "/exec/intent/drill_probe_nonexistent"
    probe_headers = nuc_eng.build_exec_hmac_headers(exec_secret.encode("utf-8"), "GET", probe_path, b"")
    probe_status, _probe_resp = caller("GET", f"{bridge_url}{probe_path}", probe_headers, None)
    if probe_status not in (200, 404):
        return {
            "mode": "demo-live",
            "timestamp_utc": _utc_now_iso(),
            "all_passed": False,
            "demo_guard_verified": True,
            "exec_channel_probe_passed": False,
            "abort_reason": "EXEC_CHANNEL_PROBE_FAILED",
            "exec_probe_status": probe_status,
            "login": ALLOWED_DEMO_LOGIN,
            "trade_mode": ALLOWED_DEMO_TRADE_MODE,
        }

    return {
        "mode": "demo-live",
        "timestamp_utc": _utc_now_iso(),
        "all_passed": True,
        "demo_guard_verified": True,
        "exec_channel_probe_passed": True,
        "exec_probe_status": probe_status,
        "login": ALLOWED_DEMO_LOGIN,
        "trade_mode": ALLOWED_DEMO_TRADE_MODE,
        "bridge_state": diag.get("bridge_state"),
        "note": "已完成 :8704/health、:8700/diagnose Demo 双锁核验与只读写签名探测；未自动发出破坏性强平订单。",
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="P4 四大红蓝演练套件与 >=99% 信号一致性校验器")
    parser.add_argument("--mode", choices=("local-sim", "demo-live"), default="local-sim", help="演练模式（默认 local-sim）")
    parser.add_argument("--confirm-demo-1404139", action="store_true", help="demo-live 模式强制安全确认开关")
    parser.add_argument("--parity-only", action="store_true", help="仅执行离线重放 vs 实盘意图一致性校验")
    parser.add_argument("--replay-json", default=None, help="离线重放信号 JSON 文件路径")
    parser.add_argument("--live-intents-json", default=None, help="实盘 exec_intent JSON 文件路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.mode == "local-sim":
        report = run_local_simulation_drills()
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        return 0 if report["all_passed"] else 1

    if not args.confirm_demo_1404139:
        sys.stderr.write("安全硬拒绝: --mode demo-live 必须显式传入 --confirm-demo-1404139。\n")
        return 2

    try:
        report = run_demo_live_drills(
            confirm_demo=True,
            parity_only=bool(args.parity_only),
            replay_json=args.replay_json,
            live_intents_json=args.live_intents_json,
        )
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"demo-live 演练失败: {exc}\n")
        return 1

    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
