"""Task 3 TDD 测试：HK 执行桥四重物理锁死、SQLite WAL 幂等、L1/L3 硬风控与 Kill Switch。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
EXEC_SECRET = "e" * 64
READ_SECRET = "r" * 64


def _make_stub_mt5() -> types.ModuleType:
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
        login=1404139,
        server="VTMarkets-Demo",
        trade_mode=0,
        balance=10000.0,
        equity=10000.0,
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


def _load_bridge_with_stubs(tmpdir: str, extra_env: dict[str, str]) -> types.ModuleType:
    stub_mt5 = _make_stub_mt5()
    old_env = dict(os.environ)
    injected: dict[str, types.ModuleType | None] = {"MetaTrader5": sys.modules.get("MetaTrader5")}
    try:
        os.environ.update(extra_env)
        sys.modules["MetaTrader5"] = stub_mt5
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

        bridge_path = REPO_ROOT / "p1_hk_bridge" / "mt5_bridge.py"
        spec = importlib.util.spec_from_file_location(f"test_hk_bridge_{int(time.time() * 1e6)}", bridge_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        for mod_key, prev in injected.items():
            if prev is not None:
                sys.modules[mod_key] = prev
            else:
                sys.modules.pop(mod_key, None)


def _load_guard_module() -> types.ModuleType:
    guard_path = REPO_ROOT / "p1_hk_bridge" / "exec_risk_guard.py"
    spec = importlib.util.spec_from_file_location("test_exec_risk_guard_mod", guard_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sign_exec(
    body: bytes,
    secret: str = EXEC_SECRET,
    ts: int | None = None,
    method: str = "POST",
    path_and_query: str = "/exec/intent",
) -> tuple[str, str]:
    ts_str = str(int(time.time()) if ts is None else ts)
    signing_bytes = f"{ts_str}.{method.upper()}.{path_and_query}.".encode("utf-8") + body
    sig = hmac.new(secret.encode("utf-8"), signing_bytes, hashlib.sha256).hexdigest()
    return ts_str, sig


class _FakeRequest:
    def __init__(
        self,
        body: bytes,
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


def _base_intent(**overrides: object) -> dict[str, object]:
    now_ts = int(datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc).timestamp())
    data: dict[str, object] = {
        "intent_id": "intent_001",
        "trace_id": "trace_001",
        "strategy_id": "xau_donchian_v2",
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
    data.update(overrides)
    return data


def _base_symbol_info(**overrides: object) -> dict[str, object]:
    info: dict[str, object] = {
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
    info.update(overrides)
    return info


def _base_account(**overrides: object) -> dict[str, object]:
    acc: dict[str, object] = {
        "login": 1404139,
        "trade_mode": 0,
        "balance": 10000.0,
        "equity": 10000.0,
        "margin": 200.0,
        "margin_level": 5000.0,
    }
    acc.update(overrides)
    return acc


def _base_tick(**overrides: object) -> dict[str, object]:
    t: dict[str, object] = {"bid": 2650.00, "ask": 2650.20}
    t.update(overrides)
    return t


class TestL1RiskGuardAndLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.guard_mod = _load_guard_module()
        self.db_path = os.path.join(self._tmpdir.name, "bridge_exec.db")
        self.ledger = self.guard_mod.ExecLedgerDB(self.db_path)
        self.guard = self.guard_mod.L1RiskGuard(self.ledger)
        self.safe_ts = int(datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc).timestamp())  # 周二 12:00 UTC / 07:00 EST
        self.ledger.sync_risk_context(
            {
                "symbol_registry": [
                    {
                        "symbol": "XAUUSD-ECN",
                        "asset_class": "METAL",
                        "max_lots_cap": 0.10,
                        "default_slippage_points": 30,
                        "blackout_tags": ["USD", "GOLD", "FOMC"],
                    },
                    {
                        "symbol": "NAS100.",
                        "asset_class": "INDEX",
                        "max_lots_cap": 0.50,
                        "default_slippage_points": 50,
                        "blackout_tags": ["USD", "EQUITY"],
                    },
                    {
                        "symbol": "EURUSD-ECN",
                        "asset_class": "FX",
                        "max_lots_cap": 0.50,
                        "default_slippage_points": 20,
                        "blackout_tags": ["USD", "EUR"],
                    },
                ],
                "symbol_microstructure": [
                    {"symbol": "XAUUSD-ECN", "hour_utc": 12, "median_spread_points": 15.0},
                    {"symbol": "EURUSD-ECN", "hour_utc": 12, "median_spread_points": 0.0},  # 空/0 基线测试
                ],
                "blackout_events": [
                    {
                        "title": "FOMC Rate Decision",
                        "start_ts": int(datetime(2026, 12, 22, 19, 0, tzinfo=timezone.utc).timestamp()),
                        "tags": ["USD", "FOMC"],
                    }
                ],
            }
        )

    def tearDown(self) -> None:
        self.ledger.close()
        self._tmpdir.cleanup()

    def test_sqlite_wal_and_chmod_600_and_strict_idempotency(self) -> None:
        mode = os.stat(self.db_path).st_mode & 0o777
        self.assertEqual(mode, 0o600)
        jm = self.ledger._conn.execute("PRAGMA journal_mode;").fetchone()[0]
        sync_mode = self.ledger._conn.execute("PRAGMA synchronous;").fetchone()[0]
        self.assertEqual(str(jm).lower(), "wal")
        self.assertEqual(int(sync_mode), 2)  # 2 == FULL
        status, prev = self.ledger.try_acquire_intent("id-1", {"a": 1})
        self.assertEqual(status, "ACQUIRED")
        self.assertIsNone(prev)

        status2, prev2 = self.ledger.try_acquire_intent("id-1", {"a": 1})
        self.assertEqual(status2, "IN_FLIGHT")
        self.assertIsNone(prev2)

        self.ledger.finalize_intent("id-1", "FILLED", {"order_ticket": 123, "exec_price": 2650.2})
        status3, prev3 = self.ledger.try_acquire_intent("id-1", {"a": 1})
        self.assertEqual(status3, "TERMINAL")
        self.assertEqual(prev3["order_ticket"], 123)

        rec = self.ledger.get_intent("id-1")
        self.assertEqual(rec["status"], "FILLED")

    def test_deadman_blocks_open_and_reversal_but_allows_pure_close(self) -> None:
        for state in ("Degraded", "Frozen"):
            ok, reasons, _ = self.guard.evaluate_intent(
                _base_intent(), _base_account(), _base_symbol_info(), _base_tick(), state, self.safe_ts
            )
            self.assertFalse(ok)
            self.assertTrue(any(state.upper() in r for r in reasons))

            # 纯平仓逃生放行
            ok_close, reasons_close, meta = self.guard.evaluate_intent(
                _base_intent(action="close", target_direction=0, target_lots=0.0, reduce_only=True, current_signed_lots=0.04),
                _base_account(),
                _base_symbol_info(),
                _base_tick(),
                state,
                self.safe_ts,
            )
            self.assertTrue(ok_close, f"{state} 应放行纯平仓: {reasons_close}")
            self.assertTrue(meta["is_pure_reduction"])

            # 纯同向减仓逃生放行
            ok_red, reasons_red, _ = self.guard.evaluate_intent(
                _base_intent(action="reduce", target_direction=1, target_lots=0.02, reduce_only=True, current_signed_lots=0.05),
                _base_account(),
                _base_symbol_info(),
                _base_tick(),
                state,
                self.safe_ts,
            )
            self.assertTrue(ok_red, f"{state} 应放行纯减仓: {reasons_red}")

            # 反手开新仓必须拦截
            ok_rev, reasons_rev, _ = self.guard.evaluate_intent(
                _base_intent(action="reverse", target_direction=-1, target_lots=0.02, reduce_only=False, current_signed_lots=0.02),
                _base_account(),
                _base_symbol_info(),
                _base_tick(),
                state,
                self.safe_ts,
            )
            self.assertFalse(ok_rev)
            self.assertTrue(any(state.upper() in r for r in reasons_rev))

            # reduce_only=True 伪装反手同样必须拦截
            ok_fake_rev, reasons_fake_rev, _ = self.guard.evaluate_intent(
                _base_intent(action="reverse", target_direction=-1, target_lots=0.02, reduce_only=True, current_signed_lots=0.02),
                _base_account(),
                _base_symbol_info(),
                _base_tick(),
                state,
                self.safe_ts,
            )
            self.assertFalse(ok_fake_rev)
            self.assertIn("REDUCE_ONLY_VIOLATION", reasons_fake_rev)

    def test_ttl_risk_lots_daily_loss_and_margin_checks(self) -> None:
        # TTL 过期
        ok, reasons, meta = self.guard.evaluate_intent(
            _base_intent(valid_until=self.safe_ts - 1),
            _base_account(),
            _base_symbol_info(),
            _base_tick(),
            "Normal",
            self.safe_ts,
        )
        self.assertFalse(ok)
        self.assertIn("INTENT_EXPIRED", reasons)
        self.assertTrue(meta.get("expired"))

        # 单笔风险 > 0.5% (10000 * 0.5% = 50 USD; 0.04 lots * 1500 pts * 1.0 = 60 USD > 50)
        ok, reasons, risk_meta = self.guard.evaluate_intent(
            _base_intent(target_lots=0.04, sl_points=1500.0),
            _base_account(),
            _base_symbol_info(),
            _base_tick(),
            "Normal",
            self.safe_ts,
        )
        self.assertFalse(ok)
        self.assertIn("SINGLE_TRADE_RISK_EXCEEDED", reasons)
        self.assertAlmostEqual(risk_meta["risk_usd"], 60.0)
        self.assertAlmostEqual(risk_meta["max_risk_usd"], 50.0)

        # 手数 > max_lots_cap (0.10)
        ok, reasons, _ = self.guard.evaluate_intent(
            _base_intent(target_lots=0.12, sl_points=20.0),
            _base_account(),
            _base_symbol_info(),
            _base_tick(),
            "Normal",
            self.safe_ts,
        )
        self.assertFalse(ok)
        self.assertIn("MAX_LOTS_CAP_EXCEEDED", reasons)

        # margin_level < 300% 禁开但放行纯平仓
        ok, reasons, _ = self.guard.evaluate_intent(
            _base_intent(), _base_account(margin=1000.0, margin_level=280.0), _base_symbol_info(), _base_tick(), "Normal", self.safe_ts
        )
        self.assertFalse(ok)
        self.assertIn("MARGIN_LEVEL_LOW", reasons)

        ok_close, _, _ = self.guard.evaluate_intent(
            _base_intent(action="close", target_direction=0, target_lots=0.0, reduce_only=True, current_signed_lots=0.02),
            _base_account(margin=1000.0, margin_level=280.0),
            _base_symbol_info(),
            _base_tick(),
            "Normal",
            self.safe_ts,
        )
        self.assertTrue(ok_close)

        # 日内亏损触及 -2.0% 自动锁定拒单
        day_key = datetime.fromtimestamp(self.safe_ts, tz=timezone.utc).strftime("%Y-%m-%d")
        dd, locked, _ = self.ledger.update_daily_equity(day_key, 10000.0)
        self.assertEqual(dd, 0.0)
        self.assertFalse(locked)
        ok, reasons, _ = self.guard.evaluate_intent(
            _base_intent(), _base_account(equity=9790.0), _base_symbol_info(), _base_tick(), "Normal", self.safe_ts
        )
        self.assertFalse(ok)
        self.assertIn("DAILY_LOSS_LOCKED", reasons)

        # 净值回升也不能自动解锁日损锁，必须人工解锁
        ok_after, reasons_after, _ = self.guard.evaluate_intent(
            _base_intent(), _base_account(equity=10050.0), _base_symbol_info(), _base_tick(), "Normal", self.safe_ts
        )
        self.assertFalse(ok_after)
        self.assertIn("DAILY_LOSS_LOCKED", reasons_after)
        self.ledger.unlock_daily_loss(day_key)
        ok_unlocked, _, _ = self.guard.evaluate_intent(
            _base_intent(), _base_account(equity=10050.0), _base_symbol_info(), _base_tick(), "Normal", self.safe_ts
        )
        self.assertTrue(ok_unlocked)

    def test_spread_circuit_breaker_and_zero_median_fallback(self) -> None:
        # XAU 基线中位数 15 pts，3x = 45 pts；点差 46 pts 拒单
        ok, reasons, _ = self.guard.evaluate_intent(
            _base_intent(), _base_account(), _base_symbol_info(), _base_tick(bid=2650.00, ask=2650.46), "Normal", self.safe_ts
        )
        self.assertFalse(ok)
        self.assertIn("SPREAD_CIRCUIT_BREAKER", reasons)

        # EURUSD 基线中位数为 0.0，绝不除零崩溃也不放行超高点差（退化到保守硬上限 50 pts）
        eur_info = _base_symbol_info(symbol="EURUSD-ECN", point=0.00001, trade_tick_size=0.00001, trade_stops_level=5)
        ok_eur_hi, reasons_eur_hi, meta_eur = self.guard.evaluate_intent(
            _base_intent(symbol="EURUSD-ECN", sl_points=100.0),
            _base_account(),
            eur_info,
            _base_tick(bid=1.08500, ask=1.08560),  # 60 pts > 50 pts 保守兜底
            "Normal",
            self.safe_ts,
        )
        self.assertFalse(ok_eur_hi)
        self.assertIn("SPREAD_CIRCUIT_BREAKER", reasons_eur_hi)
        self.assertEqual(meta_eur.get("spread_limit_source"), "hard_cap_fallback")

        # 正常点差 10 pts 可放行
        ok_eur_ok, reasons_eur_ok, _ = self.guard.evaluate_intent(
            _base_intent(symbol="EURUSD-ECN", sl_points=100.0),
            _base_account(),
            eur_info,
            _base_tick(bid=1.08500, ask=1.08510),
            "Normal",
            self.safe_ts,
        )
        self.assertTrue(ok_eur_ok, f"EURUSD 正常点差应放行: {reasons_eur_ok}")

    def test_rate_limit_locks_magic_per_min_and_per_day(self) -> None:
        for i in range(3):
            self.ledger.record_order_attempt(41001, self.safe_ts - 10 + i)
        ok, reasons, _ = self.guard.evaluate_intent(
            _base_intent(magic=41001), _base_account(), _base_symbol_info(), _base_tick(), "Normal", self.safe_ts
        )
        self.assertFalse(ok)
        self.assertIn("RATE_LIMIT_EXCEEDED", reasons)
        self.assertTrue(self.ledger.is_magic_locked(41001))

        # 单日 > 30/day 锁定
        for i in range(30):
            self.ledger.record_order_attempt(41002, self.safe_ts - 3600 - i * 60)
        ok2, reasons2, _ = self.guard.evaluate_intent(
            _base_intent(magic=41002), _base_account(), _base_symbol_info(), _base_tick(), "Normal", self.safe_ts
        )
        self.assertFalse(ok2)
        self.assertIn("RATE_LIMIT_EXCEEDED", reasons2)
        self.assertTrue(self.ledger.is_magic_locked(41002))

    def test_structural_and_macro_blackout_windows_block_open_and_reversal_allow_close(self) -> None:
        rollover_ts = int(datetime(2026, 12, 22, 23, 55, tzinfo=timezone.utc).timestamp())
        weekend_fri_ts = int(datetime(2026, 12, 25, 21, 45, tzinfo=timezone.utc).timestamp())  # 周五 16:45 EST
        weekend_sun_ts = int(datetime(2026, 12, 27, 22, 15, tzinfo=timezone.utc).timestamp())  # 周日 17:15 EST
        us_open_est_ts = int(datetime(2026, 12, 22, 14, 30, tzinfo=timezone.utc).timestamp())  # 冬令时 09:30 EST
        us_open_edt_ts = int(datetime(2026, 7, 14, 13, 30, tzinfo=timezone.utc).timestamp())   # 夏令时 09:30 EDT
        macro_ts = int(datetime(2026, 12, 22, 18, 50, tzinfo=timezone.utc).timestamp())        # FOMC 前 10m

        cases = [
            ("XAUUSD-ECN", rollover_ts, "BLACKOUT_ROLLOVER"),
            ("XAUUSD-ECN", weekend_fri_ts, "BLACKOUT_WEEKEND"),
            ("XAUUSD-ECN", weekend_sun_ts, "BLACKOUT_WEEKEND"),
            ("NAS100.", us_open_est_ts, "BLACKOUT_US_EQUITY_OPEN"),
            ("NAS100.", us_open_edt_ts, "BLACKOUT_US_EQUITY_OPEN"),
            ("XAUUSD-ECN", macro_ts, "BLACKOUT_MACRO_EVENT"),
        ]
        for sym, ts, expected_reason in cases:
            info = _base_symbol_info(symbol=sym)
            ok, reasons, _ = self.guard.evaluate_intent(
                _base_intent(symbol=sym, valid_until=ts + 120), _base_account(), info, _base_tick(), "Normal", ts
            )
            self.assertFalse(ok, f"{sym} @ {ts} 应被拦截")
            self.assertIn(expected_reason, reasons)

            # 反手开新仓也必须被拦截
            ok_rev, reasons_rev, _ = self.guard.evaluate_intent(
                _base_intent(symbol=sym, action="reverse", target_direction=-1, target_lots=0.02, reduce_only=False, current_signed_lots=0.02, valid_until=ts + 120),
                _base_account(),
                info,
                _base_tick(),
                "Normal",
                ts,
            )
            self.assertFalse(ok_rev)
            self.assertIn(expected_reason, reasons_rev)

            # 纯平仓放行
            ok_close, reasons_close, _ = self.guard.evaluate_intent(
                _base_intent(symbol=sym, action="close", target_direction=0, target_lots=0.0, reduce_only=True, current_signed_lots=0.02, valid_until=ts + 120),
                _base_account(),
                info,
                _base_tick(),
                "Normal",
                ts,
            )
            self.assertTrue(ok_close, f"{sym} @ {ts} 纯平仓应放行: {reasons_close}")

    def test_select_margin_deleveraging_candidates_ordering_and_step_floor(self) -> None:
        positions = [
            {"ticket": 1, "symbol": "EURUSD-ECN", "volume": 0.10, "volume_step": 0.01, "volume_min": 0.01, "profit": 50.0, "swap": 0.0},
            {"ticket": 2, "symbol": "XAUUSD-ECN", "volume": 0.03, "volume_step": 0.01, "volume_min": 0.01, "profit": -100.0, "swap": 0.0},
            {"ticket": 3, "symbol": "NAS100.", "volume": 0.01, "volume_step": 0.01, "volume_min": 0.01, "profit": -100.0, "swap": 0.0},
            {"ticket": 4, "symbol": "GBPUSD-ECN", "volume": 0.05, "volume_step": 0.01, "volume_min": 0.01, "profit": -200.0, "swap": -10.0},
        ]
        spreads = {
            "EURUSD-ECN": 0.0001,
            "XAUUSD-ECN": 0.0008,
            "NAS100.": 0.0002,
            "GBPUSD-ECN": 0.0003,
        }
        ranked = self.guard.select_margin_deleveraging_candidates(positions, spreads)
        self.assertEqual([p["ticket"] for p in ranked], [4, 3, 2, 1])
        self.assertAlmostEqual(ranked[0]["reduce_volume"], 0.02)  # 0.05 * 0.5 -> floor 0.02
        self.assertFalse(ranked[0]["close_full"])
        self.assertAlmostEqual(ranked[1]["reduce_volume"], 0.01)  # 0.01 * 0.5 < vmin -> 全平
        self.assertTrue(ranked[1]["close_full"])
        self.assertAlmostEqual(ranked[2]["reduce_volume"], 0.01)  # 0.03 * 0.5 -> floor 0.01
        self.assertFalse(ranked[2]["close_full"])

    def test_ny_tzdata_missing_fail_closed_for_open_allows_close(self) -> None:
        from zoneinfo import ZoneInfoNotFoundError

        self.guard_mod.get_ny_tz.cache_clear()
        try:
            with mock.patch.object(self.guard_mod, "ZoneInfo", side_effect=ZoneInfoNotFoundError("no tzdata")):
                with self.assertRaises(RuntimeError):
                    self.guard_mod.get_ny_tz()
                ok_open, reasons_open, _ = self.guard.evaluate_intent(
                    _base_intent(), _base_account(), _base_symbol_info(), _base_tick(), "Normal", self.safe_ts
                )
                self.assertFalse(ok_open)
                self.assertIn("NY_TZDATA_MISSING", reasons_open)

                ok_close, reasons_close, _ = self.guard.evaluate_intent(
                    _base_intent(action="close", target_direction=0, target_lots=0.0, reduce_only=True, current_signed_lots=0.02),
                    _base_account(),
                    _base_symbol_info(),
                    _base_tick(),
                    "Normal",
                    self.safe_ts,
                )
                self.assertTrue(ok_close, f"缺 tzdata 时纯平仓仍应逃生: {reasons_close}")
        finally:
            self.guard_mod.get_ny_tz.cache_clear()

    def test_non_finite_values_blocked_in_l1_guard(self) -> None:
        cases = [
            (_base_intent(sl_points=float("nan")), _base_account(), _base_symbol_info(), _base_tick(), "INVALID_SL_TP"),
            (_base_intent(sl_points=float("inf")), _base_account(), _base_symbol_info(), _base_tick(), "INVALID_SL_TP"),
            (_base_intent(tp_points=float("nan")), _base_account(), _base_symbol_info(), _base_tick(), "INVALID_SL_TP"),
            (_base_intent(target_lots=float("nan")), _base_account(), _base_symbol_info(), _base_tick(), "INVALID_VOLUME_FIELDS"),
            (_base_intent(), _base_account(equity=float("nan")), _base_symbol_info(), _base_tick(), "INVALID_EQUITY"),
            (_base_intent(), _base_account(margin_level=float("nan")), _base_symbol_info(), _base_tick(), "INVALID_MARGIN"),
            (_base_intent(), _base_account(), _base_symbol_info(), _base_tick(ask=float("inf")), "INVALID_TICK"),
            (_base_intent(), _base_account(), _base_symbol_info(trade_tick_value=float("nan")), _base_tick(), "SYMBOL_RISK_SPEC_INVALID"),
        ]
        for intent, acc, info, tick, expected in cases:
            ok, reasons, _ = self.guard.evaluate_intent(intent, acc, info, tick, "Normal", self.safe_ts)
            self.assertFalse(ok, f"期望拦截 {expected}, 实际放行")
            self.assertIn(expected, reasons)

    def test_manual_daily_loss_lock_not_overwritten_on_first_equity_update(self) -> None:
        day_key = "2026-12-22"
        self.ledger.set_daily_loss_lock(day_key, "manual_cio_halt")
        dd, locked, reason = self.ledger.update_daily_equity(day_key, 10000.0)
        self.assertEqual(dd, 0.0)
        self.assertTrue(locked)
        self.assertEqual(reason, "manual_cio_halt")

    def test_blackout_events_supports_singular_symbol_iso_ts_and_skips_bad_entry(self) -> None:
        self.ledger.sync_risk_context(
            {
                "blackout_events": [
                    {"title": "broken", "start_ts": "not-a-timestamp", "symbol": "XAUUSD-ECN"},
                    {
                        "title": "ISO Gold Event",
                        "start_ts": "2026-12-22T12:05:00Z",
                        "end_ts": "2026-12-22T12:15:00+00:00",
                        "symbol": "XAUUSD-ECN",
                    },
                ]
            }
        )
        ok_xau, reasons_xau, _ = self.guard.evaluate_intent(
            _base_intent(symbol="XAUUSD-ECN"), _base_account(), _base_symbol_info(), _base_tick(), "Normal", self.safe_ts
        )
        self.assertFalse(ok_xau)
        self.assertIn("BLACKOUT_MACRO_EVENT", reasons_xau)

        # 不匹配单数 symbol 的其他品种正常放行，且不被非法记录炸毁
        eur_info = _base_symbol_info(symbol="EURUSD-ECN", point=0.00001, trade_tick_size=0.00001, trade_stops_level=5)
        ok_eur, reasons_eur, _ = self.guard.evaluate_intent(
            _base_intent(symbol="EURUSD-ECN", sl_points=100.0),
            _base_account(),
            eur_info,
            _base_tick(bid=1.08500, ask=1.08510),
            "Normal",
            self.safe_ts,
        )
        self.assertTrue(ok_eur, f"非目标品种不应被单数 symbol 黑窗拦截: {reasons_eur}")


class TestHKBridgeExecEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.bridge = _load_bridge_with_stubs(
            self._tmpdir.name,
            {
                "BRIDGE_LOG_DIR": self._tmpdir.name,
                "BRIDGE_HMAC_SECRET": READ_SECRET,
                "BRIDGE_EXECUTION_ENABLED": "true",
                "BRIDGE_EXEC_HMAC_SECRET": EXEC_SECRET,
                "BRIDGE_ALLOWED_LOGIN": "1404139",
                "BRIDGE_EXEC_ALLOWED_IPS": "100.75.93.73",
                "BRIDGE_EXEC_DB_PATH": os.path.join(self._tmpdir.name, "bridge_exec.db"),
                "L3_SL_GUARD_TIMEOUT_SEC": "0.5",
                "L3_SL_RETRY_DELAY_SEC": "0.05",
                "MARGIN_DELEVERAGE_RECHECK_SEC": "0.01",
            },
        )
        self.safe_ts = int(datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc).timestamp())

    def tearDown(self) -> None:
        self.bridge.exec_ledger.close()
        self._tmpdir.cleanup()

    def _run_intent(self, payload: dict[str, object], client_ip: str = "100.75.93.73", secret: str = EXEC_SECRET, ts: int | None = None) -> dict[str, object]:
        body = json.dumps(payload).encode("utf-8")
        ts_str, sig = _sign_exec(body, secret=secret, ts=ts)
        handler = self.bridge.app.routes[("POST", "/exec/intent")]
        return asyncio.run(handler(_FakeRequest(body, client_host=client_ip), x_exec_timestamp=ts_str, x_exec_signature=sig))

    def test_four_physical_locks_reject_unauthorized_or_real_account(self) -> None:
        body = json.dumps(_base_intent(valid_until=int(time.time()) + 60)).encode("utf-8")
        ts_ok, sig_ok = _sign_exec(body)

        # 1) 开关锁关闭 -> 403
        with mock.patch.object(self.bridge, "EXECUTION_ENABLED", False):
            with self.assertRaises(Exception) as ctx:
                asyncio.run(
                    self.bridge.app.routes[("POST", "/exec/intent")](
                        _FakeRequest(body), x_exec_timestamp=ts_ok, x_exec_signature=sig_ok
                    )
                )
            self.assertEqual(ctx.exception.status_code, 403)

        # 2) 非白名单 IP -> 403
        with self.assertRaises(Exception) as ctx:
            self._run_intent(_base_intent(valid_until=int(time.time()) + 60), client_ip="10.0.0.99")
        self.assertEqual(ctx.exception.status_code, 403)

        # 3) 错误写签名（如误用只读密钥） -> 401
        with self.assertRaises(Exception) as ctx:
            self._run_intent(_base_intent(valid_until=int(time.time()) + 60), secret=READ_SECRET)
        self.assertEqual(ctx.exception.status_code, 401)

        # 4) 时间戳超 60s -> 401
        with self.assertRaises(Exception) as ctx:
            self._run_intent(_base_intent(valid_until=int(time.time()) + 60), ts=int(time.time()) - 90)
        self.assertEqual(ctx.exception.status_code, 401)

        # 5) trade_mode != 0 (实盘账号) -> 403 + 飞书告警
        with (
            mock.patch.object(self.bridge.mt5, "account_info", return_value=SimpleNamespace(login=1404139, trade_mode=2, equity=10000.0, margin=0.0, margin_level=0.0)),
            mock.patch.object(self.bridge, "send_feishu_direct_alert") as alert_mock,
        ):
            with self.assertRaises(Exception) as ctx:
                self._run_intent(_base_intent(valid_until=int(time.time()) + 60))
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertTrue(alert_mock.called)

        # 6) login != 1404139 -> 403 + 飞书告警
        with (
            mock.patch.object(self.bridge.mt5, "account_info", return_value=SimpleNamespace(login=9999999, trade_mode=0, equity=10000.0, margin=0.0, margin_level=0.0)),
            mock.patch.object(self.bridge, "send_feishu_direct_alert") as alert_mock,
        ):
            with self.assertRaises(Exception) as ctx:
                self._run_intent(_base_intent(valid_until=int(time.time()) + 60))
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertTrue(alert_mock.called)

    def test_idempotent_replay_and_in_flight_conflict(self) -> None:
        intent = _base_intent(intent_id="idem_001", valid_until=self.safe_ts + 120)
        order_calls: list[dict[str, object]] = []

        def fake_send(req: dict[str, object]) -> SimpleNamespace:
            order_calls.append(req)
            return SimpleNamespace(retcode=10009, order=55555, deal=66666, volume=0.02, price=2650.20, comment="done")

        def fake_positions(**kw: object) -> list[SimpleNamespace]:
            if kw.get("ticket") == 55555:
                return [SimpleNamespace(ticket=55555, symbol="XAUUSD-ECN", magic=41001, type=0, volume=0.02, sl=2648.20, tp=2654.20)]
            return []

        with (
            mock.patch.object(self.bridge.time, "time", return_value=float(self.safe_ts)),
            mock.patch.object(self.bridge.mt5, "order_send", side_effect=fake_send),
            mock.patch.object(self.bridge.mt5, "positions_get", side_effect=fake_positions),
        ):
            res1 = self._run_intent(intent)
            res2 = self._run_intent(intent)

        self.assertEqual(res1["status"], "FILLED")
        self.assertEqual(len(order_calls), 1)
        self.assertTrue(res2.get("idempotent_replay"))
        self.assertEqual(res2["order_ticket"], 55555)

        # IN_FLIGHT 并发重放 -> 409
        self.bridge.exec_ledger.try_acquire_intent("inflight_001", {"intent_id": "inflight_001"})
        with mock.patch.object(self.bridge.time, "time", return_value=float(self.safe_ts)):
            with self.assertRaises(Exception) as ctx:
                self._run_intent(_base_intent(intent_id="inflight_001", valid_until=self.safe_ts + 120))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_l3_sl_guard_emergency_closes_and_locks_magic_on_sltp_failure(self) -> None:
        intent = _base_intent(intent_id="l3_fail_001", magic=42001, valid_until=self.safe_ts + 120)
        sent_actions: list[dict[str, object]] = []

        def fake_send(req: dict[str, object]) -> SimpleNamespace:
            sent_actions.append(req)
            if req.get("action") == self.bridge.mt5.TRADE_ACTION_SLTP:
                return SimpleNamespace(retcode=10006, order=0, deal=0, volume=0.0, price=0.0, comment="sltp rejected")
            if req.get("position") == 77777:
                return SimpleNamespace(retcode=10009, order=77799, deal=77800, volume=0.02, price=2650.00, comment="emergency close")
            return SimpleNamespace(retcode=10009, order=77777, deal=77778, volume=0.02, price=2650.20, comment="opened")

        def fake_positions(**kw: object) -> list[SimpleNamespace]:
            if kw.get("ticket") == 77777:
                # 模拟券商吞掉 SL，pos.sl 始终为 0
                return [SimpleNamespace(ticket=77777, symbol="XAUUSD-ECN", magic=42001, type=0, volume=0.02, sl=0.0, tp=0.0)]
            return []

        with (
            mock.patch.object(self.bridge.time, "time", return_value=float(self.safe_ts)),
            mock.patch.object(self.bridge.mt5, "order_send", side_effect=fake_send),
            mock.patch.object(self.bridge.mt5, "positions_get", side_effect=fake_positions),
            mock.patch.object(self.bridge, "send_feishu_direct_alert") as alert_mock,
        ):
            res = self._run_intent(intent)

        self.assertEqual(res["status"], "EMERGENCY_CLOSED")
        self.assertTrue(self.bridge.exec_ledger.is_magic_locked(42001))
        self.assertTrue(alert_mock.called)
        sltp_calls = [a for a in sent_actions if a.get("action") == self.bridge.mt5.TRADE_ACTION_SLTP]
        close_calls = [a for a in sent_actions if a.get("position") == 77777 and a.get("action") == self.bridge.mt5.TRADE_ACTION_DEAL]
        self.assertEqual(len(sltp_calls), 2)
        self.assertEqual(len(close_calls), 1)
        self.assertEqual(close_calls[0]["type"], self.bridge.mt5.ORDER_TYPE_SELL)

    def test_kill_switch_freeze_only_and_flatten_and_freeze(self) -> None:
        orders = [SimpleNamespace(ticket=11, magic=41001, symbol="XAUUSD-ECN")]
        positions = [
            SimpleNamespace(ticket=21, magic=41001, symbol="XAUUSD-ECN", type=0, volume=0.02, sl=2640.0, tp=2660.0),
            SimpleNamespace(ticket=22, magic=41002, symbol="NAS100.", type=1, volume=0.05, sl=21000.0, tp=20000.0),
        ]
        sent: list[dict[str, object]] = []

        def fake_send(req: dict[str, object]) -> SimpleNamespace:
            sent.append(req)
            return SimpleNamespace(retcode=10009, order=999, deal=888, volume=req.get("volume", 0.0), price=2650.0, comment="ok")

        # 1) freeze_only: 撤挂单 + 冻结，不平仓
        payload_freeze = json.dumps({"scope": "all", "mode": "freeze_only", "reason": "test"}).encode("utf-8")
        ts1, sig1 = _sign_exec(payload_freeze, method="POST", path_and_query="/exec/kill-switch")
        with (
            mock.patch.object(self.bridge.mt5, "orders_get", return_value=orders),
            mock.patch.object(self.bridge.mt5, "positions_get", return_value=positions),
            mock.patch.object(self.bridge.mt5, "order_send", side_effect=fake_send),
            mock.patch.object(self.bridge, "send_feishu_direct_alert"),
        ):
            res_freeze = asyncio.run(
                self.bridge.app.routes[("POST", "/exec/kill-switch")](
                    _FakeRequest(payload_freeze, method="POST", path="/exec/kill-switch"),
                    x_exec_timestamp=ts1,
                    x_exec_signature=sig1,
                )
            )
        self.assertEqual(res_freeze["bridge_state"], "Frozen")
        self.assertEqual(res_freeze["cancelled_orders"], 1)
        self.assertEqual(len(res_freeze["closed_tickets"]), 0)

        # 解锁后再测 flatten_and_freeze
        unlock_body = json.dumps({"unlock_bridge": True, "reason": "reset"}).encode("utf-8")
        tsu, sigu = _sign_exec(unlock_body, method="POST", path_and_query="/exec/admin/unlock")
        asyncio.run(
            self.bridge.app.routes[("POST", "/exec/admin/unlock")](
                _FakeRequest(unlock_body, method="POST", path="/exec/admin/unlock"),
                x_exec_timestamp=tsu,
                x_exec_signature=sigu,
            )
        )

        sent.clear()
        payload_flat = json.dumps({"scope": "all", "mode": "flatten_and_freeze", "reason": "emergency"}).encode("utf-8")
        ts2, sig2 = _sign_exec(payload_flat, method="POST", path_and_query="/exec/kill-switch")
        with (
            mock.patch.object(self.bridge.mt5, "orders_get", return_value=orders),
            mock.patch.object(self.bridge.mt5, "positions_get", return_value=positions),
            mock.patch.object(self.bridge.mt5, "order_send", side_effect=fake_send),
            mock.patch.object(self.bridge, "send_feishu_direct_alert"),
        ):
            res_flat = asyncio.run(
                self.bridge.app.routes[("POST", "/exec/kill-switch")](
                    _FakeRequest(payload_flat, method="POST", path="/exec/kill-switch"),
                    x_exec_timestamp=ts2,
                    x_exec_signature=sig2,
                )
            )
        self.assertEqual(res_flat["bridge_state"], "Frozen")
        self.assertEqual(res_flat["cancelled_orders"], 1)
        self.assertEqual(sorted(res_flat["closed_tickets"]), [21, 22])

    def test_watchdog_margin_deleveraging_below_150_pct(self) -> None:
        positions = [
            SimpleNamespace(ticket=31, magic=41001, symbol="XAUUSD-ECN", type=0, volume=0.04, profit=-400.0, swap=0.0),
            SimpleNamespace(ticket=32, magic=41002, symbol="EURUSD-ECN", type=0, volume=0.04, profit=-100.0, swap=0.0),
        ]
        acc_seq = [
            SimpleNamespace(login=1404139, trade_mode=0, equity=1000.0, margin=800.0, margin_level=125.0),
            SimpleNamespace(login=1404139, trade_mode=0, equity=1000.0, margin=500.0, margin_level=200.0),  # 强减一笔后恢复
        ]
        sent: list[dict[str, object]] = []

        def fake_send(req: dict[str, object]) -> SimpleNamespace:
            sent.append(req)
            return SimpleNamespace(retcode=10009, order=901, deal=902, volume=req["volume"], price=2640.0, comment="delev")

        with (
            mock.patch.object(self.bridge.mt5, "account_info", side_effect=acc_seq),
            mock.patch.object(self.bridge.mt5, "positions_get", return_value=positions),
            mock.patch.object(self.bridge.mt5, "order_send", side_effect=fake_send),
            mock.patch.object(self.bridge, "send_feishu_direct_alert") as alert_mock,
        ):
            res = self.bridge.check_and_run_margin_deleveraging()

        self.assertTrue(res["triggered"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["position"], 31)  # 亏损最大优先强减
        self.assertAlmostEqual(sent[0]["volume"], 0.02)
        self.assertEqual(self.bridge.bridge_state.state, "Frozen")
        self.assertTrue(alert_mock.called)

    def test_sync_context_get_intent_and_deals_endpoints(self) -> None:
        sync_body = json.dumps({"symbol_registry": [{"symbol": "XAUUSD-ECN", "max_lots_cap": 0.08}]}).encode("utf-8")
        ts1, sig1 = _sign_exec(sync_body, method="POST", path_and_query="/exec/sync-risk-context")
        res_sync = asyncio.run(
            self.bridge.app.routes[("POST", "/exec/sync-risk-context")](
                _FakeRequest(sync_body, method="POST", path="/exec/sync-risk-context"),
                x_exec_timestamp=ts1,
                x_exec_signature=sig1,
            )
        )
        self.assertEqual(res_sync["synced"]["symbol_limits"], 1)

        self.bridge.exec_ledger.try_acquire_intent("get_001", {"intent_id": "get_001"})
        self.bridge.exec_ledger.finalize_intent("get_001", "REJECTED", {"reasons": ["TEST"]})
        ts2, sig2 = _sign_exec(b"", method="GET", path_and_query="/exec/intent/get_001")
        res_get = self.bridge.app.routes[("GET", "/exec/intent/{intent_id}")](
            intent_id="get_001",
            request=_FakeRequest(b"", method="GET", path="/exec/intent/get_001"),
            x_exec_timestamp=ts2,
            x_exec_signature=sig2,
        )
        self.assertEqual(res_get["status"], "REJECTED")

        fake_deal = SimpleNamespace(
            ticket=501,
            order=401,
            position_id=401,
            magic=41001,
            symbol="XAUUSD-ECN",
            type=0,
            entry=0,
            volume=0.02,
            price=2650.25,
            profit=0.0,
            swap=0.0,
            commission=-0.14,
            time=self.safe_ts,
            comment="p4",
        )
        query_str = f"from_ts={self.safe_ts - 60}&to_ts={self.safe_ts + 60}"
        ts3, sig3 = _sign_exec(b"", method="GET", path_and_query=f"/exec/deals?{query_str}")
        with mock.patch.object(self.bridge.mt5, "history_deals_get", return_value=[fake_deal]):
            res_deals = self.bridge.app.routes[("GET", "/exec/deals")](
                request=_FakeRequest(b"", method="GET", path="/exec/deals", query=query_str),
                from_ts=self.safe_ts - 60,
                to_ts=self.safe_ts + 60,
                x_exec_timestamp=ts3,
                x_exec_signature=sig3,
            )
        self.assertEqual(res_deals["count"], 1)
        self.assertEqual(res_deals["deals"][0]["ticket"], 501)

    def test_admin_unfreeze_blocked_when_exec_enabled_or_manual_frozen(self) -> None:
        ts_ro = str(int(time.time()))
        sig_ro = hmac.new(READ_SECRET.encode("utf-8"), f"{ts_ro}.".encode("utf-8"), hashlib.sha256).hexdigest()
        req = _FakeRequest(b"", method="POST", path="/admin/unfreeze")
        unfreeze_fn = self.bridge.app.routes[("POST", "/admin/unfreeze")]

        # 1) EXECUTION_ENABLED=true -> 403
        with self.assertRaises(Exception) as ctx:
            asyncio.run(unfreeze_fn(req, x_timestamp=ts_ro, x_signature=sig_ro))
        self.assertEqual(ctx.exception.status_code, 403)

        # 2) 非执行模式但手动冻结 -> 403
        with mock.patch.object(self.bridge, "EXECUTION_ENABLED", False):
            self.bridge.bridge_state.force_freeze("kill_switch")
            with self.assertRaises(Exception) as ctx2:
                asyncio.run(unfreeze_fn(req, x_timestamp=ts_ro, x_signature=sig_ro))
            self.assertEqual(ctx2.exception.status_code, 403)

            # 3) 非执行模式且仅 Dead-man 自动 Frozen -> 兼容放行
            self.bridge.bridge_state.manual_frozen = False
            self.bridge.bridge_state.state = "Frozen"
            res = asyncio.run(unfreeze_fn(req, x_timestamp=ts_ro, x_signature=sig_ro))
            self.assertEqual(res["bridge_state"], "Normal")

    def test_exec_secret_reuse_rejected_in_verify_and_lifespan(self) -> None:
        with mock.patch.object(self.bridge, "EXEC_HMAC_SECRET", READ_SECRET.encode("utf-8")):
            with self.assertRaises(Exception) as ctx:
                self._run_intent(_base_intent(valid_until=int(time.time()) + 60), secret=READ_SECRET)
            self.assertEqual(ctx.exception.status_code, 403)

            async def _enter_lifespan() -> None:
                async with self.bridge.lifespan(self.bridge.app):
                    pass

            with self.assertRaises(RuntimeError):
                asyncio.run(_enter_lifespan())

    def test_json_nan_and_infinity_rejected_with_400(self) -> None:
        for raw_text in (
            '{"intent_id":"nan_1","magic":41001,"symbol":"XAUUSD-ECN","valid_until":9999999999,"sl_points":NaN}',
            '{"intent_id":"inf_1","magic":41001,"symbol":"XAUUSD-ECN","valid_until":9999999999,"sl_points":Infinity}',
            '{"intent_id":"ninf_1","magic":41001,"symbol":"XAUUSD-ECN","valid_until":9999999999,"target_lots":-Infinity}',
        ):
            raw = raw_text.encode("utf-8")
            ts_str, sig = _sign_exec(raw, method="POST", path_and_query="/exec/intent")
            with self.assertRaises(Exception) as ctx:
                asyncio.run(
                    self.bridge.app.routes[("POST", "/exec/intent")](
                        _FakeRequest(raw, method="POST", path="/exec/intent"),
                        x_exec_timestamp=ts_str,
                        x_exec_signature=sig,
                    )
                )
            self.assertEqual(ctx.exception.status_code, 400)

    def test_l3_uses_deal_position_id_and_marks_emergency_close_failed(self) -> None:
        intent = _base_intent(intent_id="l3_close_fail_001", magic=42009, valid_until=self.safe_ts + 120)
        queried_tickets: list[object] = []

        def fake_send(req: dict[str, object]) -> SimpleNamespace:
            if req.get("action") == self.bridge.mt5.TRADE_ACTION_SLTP:
                return SimpleNamespace(retcode=10006, order=0, deal=0, volume=0.0, price=0.0, comment="sltp fail")
            if req.get("position") == 99111:
                return SimpleNamespace(retcode=10006, order=0, deal=0, volume=0.0, price=0.0, comment="close fail")
            return SimpleNamespace(retcode=10009, order=77001, deal=88001, volume=0.02, price=2650.20, comment="opened")

        def fake_history(**kw: object) -> list[SimpleNamespace]:
            if kw.get("ticket") == 88001:
                return [SimpleNamespace(position_id=99111)]
            return []

        def fake_positions(**kw: object) -> list[SimpleNamespace]:
            queried_tickets.append(kw.get("ticket"))
            if kw.get("ticket") == 99111:
                return [SimpleNamespace(ticket=99111, symbol="XAUUSD-ECN", magic=42009, type=0, volume=0.02, sl=0.0, tp=0.0)]
            return []

        with (
            mock.patch.object(self.bridge.time, "time", return_value=float(self.safe_ts)),
            mock.patch.object(self.bridge.mt5, "order_send", side_effect=fake_send),
            mock.patch.object(self.bridge.mt5, "history_deals_get", side_effect=fake_history),
            mock.patch.object(self.bridge.mt5, "positions_get", side_effect=fake_positions),
            mock.patch.object(self.bridge, "send_feishu_direct_alert") as alert_mock,
        ):
            res = self._run_intent(intent)

        self.assertEqual(res["position_ticket"], 99111)
        self.assertIn(99111, queried_tickets)
        self.assertEqual(res["status"], "EMERGENCY_CLOSE_FAILED")
        self.assertTrue(self.bridge.exec_ledger.is_magic_locked(42009))
        self.assertTrue(alert_mock.called)
        self.assertIn("裸奔", alert_mock.call_args[0][0])

    def test_reversal_partial_close_and_open_failure_never_lie_rejected(self) -> None:
        # 1) 反手平仓 DONE_PARTIAL（只平了 0.01/0.02）绝不反向开新仓
        existing = [SimpleNamespace(ticket=601, symbol="XAUUSD-ECN", magic=41001, type=0, volume=0.02, sl=2640.0, tp=2660.0)]
        sent: list[dict[str, object]] = []

        def fake_partial_send(req: dict[str, object]) -> SimpleNamespace:
            sent.append(req)
            return SimpleNamespace(retcode=10010, order=602, deal=603, volume=0.01, price=2650.0, comment="partial")

        with (
            mock.patch.object(self.bridge.time, "time", return_value=float(self.safe_ts)),
            mock.patch.object(self.bridge.mt5, "positions_get", return_value=existing),
            mock.patch.object(self.bridge.mt5, "order_send", side_effect=fake_partial_send),
        ):
            res = self._run_intent(
                _base_intent(intent_id="rev_part_001", action="reverse", target_direction=-1, target_lots=0.02, valid_until=self.safe_ts + 120)
            )
        self.assertEqual(res["status"], "PARTIAL")
        self.assertEqual(len(sent), 1)  # 仅发了平仓，严禁继续开反向单

        # 2) 反手平仓全成，但新开单拒单 -> 必须升级 PARTIAL 且重拉了 fresh_tick
        sent.clear()
        tick_calls = 0

        def fake_tick(_sym: str) -> SimpleNamespace:
            nonlocal tick_calls
            tick_calls += 1
            return SimpleNamespace(bid=2650.00, ask=2650.20, time=self.safe_ts)

        def fake_close_ok_open_fail(req: dict[str, object]) -> SimpleNamespace:
            sent.append(req)
            if req.get("position") == 601:
                return SimpleNamespace(retcode=10009, order=610, deal=611, volume=0.02, price=2650.0, comment="flat")
            return SimpleNamespace(retcode=10006, order=0, deal=0, volume=0.0, price=0.0, comment="open rejected")

        with (
            mock.patch.object(self.bridge.time, "time", return_value=float(self.safe_ts)),
            mock.patch.object(self.bridge.mt5, "positions_get", return_value=existing),
            mock.patch.object(self.bridge.mt5, "symbol_info_tick", side_effect=fake_tick),
            mock.patch.object(self.bridge.mt5, "order_send", side_effect=fake_close_ok_open_fail),
        ):
            res2 = self._run_intent(
                _base_intent(intent_id="rev_open_fail_001", action="reverse", target_direction=-1, target_lots=0.02, valid_until=self.safe_ts + 120)
            )
        self.assertEqual(res2["status"], "PARTIAL")
        self.assertTrue(res2.get("open_rejected"))
        self.assertGreaterEqual(tick_calls, 2)  # 至少执行前一次 + 平仓后重拉一次

    def test_post_order_exception_never_records_rejected(self) -> None:
        intent = _base_intent(intent_id="post_exc_001", magic=43001, valid_until=self.safe_ts + 120)

        def fake_send(_req: dict[str, object]) -> SimpleNamespace:
            return SimpleNamespace(retcode=10009, order=701, deal=702, volume=0.02, price=2650.2, comment="ok")

        def boom_positions(**kw: object) -> list[SimpleNamespace]:
            if kw.get("ticket") == 701:
                raise RuntimeError("ipc dropped after fill")
            return []

        with (
            mock.patch.object(self.bridge.time, "time", return_value=float(self.safe_ts)),
            mock.patch.object(self.bridge.mt5, "order_send", side_effect=fake_send),
            mock.patch.object(self.bridge.mt5, "positions_get", side_effect=boom_positions),
            mock.patch.object(self.bridge, "send_feishu_direct_alert") as alert_mock,
        ):
            res = self._run_intent(intent)

        self.assertEqual(res["status"], "PARTIAL")
        self.assertTrue(res["order_filled"])
        self.assertTrue(self.bridge.exec_ledger.is_magic_locked(43001))
        self.assertTrue(alert_mock.called)
        stored = self.bridge.exec_ledger.get_intent("post_exc_001")
        self.assertEqual(stored["status"], "PARTIAL")

    def test_hmac_binds_method_path_and_query_blocks_cross_endpoint_replay(self) -> None:
        # 1) 签发给 /exec/sync-risk-context 的签名重放到 /exec/intent -> 401
        body = json.dumps(_base_intent(valid_until=int(time.time()) + 60)).encode("utf-8")
        ts_str, wrong_path_sig = _sign_exec(body, method="POST", path_and_query="/exec/sync-risk-context")
        with self.assertRaises(Exception) as ctx:
            asyncio.run(
                self.bridge.app.routes[("POST", "/exec/intent")](
                    _FakeRequest(body, method="POST", path="/exec/intent"),
                    x_exec_timestamp=ts_str,
                    x_exec_signature=wrong_path_sig,
                )
            )
        self.assertEqual(ctx.exception.status_code, 401)

        # 2) 篡改 GET /exec/deals query 参数 -> 401
        ts_q, sig_q = _sign_exec(b"", method="GET", path_and_query="/exec/deals?from_ts=100&to_ts=200")
        with self.assertRaises(Exception) as ctx2:
            self.bridge.app.routes[("GET", "/exec/deals")](
                request=_FakeRequest(b"", method="GET", path="/exec/deals", query="from_ts=1&to_ts=999"),
                from_ts=1,
                to_ts=999,
                x_exec_timestamp=ts_q,
                x_exec_signature=sig_q,
            )
        self.assertEqual(ctx2.exception.status_code, 401)

    def test_async_exec_endpoints_offload_to_thread(self) -> None:
        called_fns: list[str] = []
        real_to_thread = asyncio.to_thread

        async def spy_to_thread(fn: object, *args: object, **kwargs: object) -> object:
            called_fns.append(getattr(fn, "__name__", str(fn)))
            return await real_to_thread(fn, *args, **kwargs)  # type: ignore[arg-type]

        sync_body = json.dumps({"symbol_registry": []}).encode("utf-8")
        ts1, sig1 = _sign_exec(sync_body, method="POST", path_and_query="/exec/sync-risk-context")
        with mock.patch.object(self.bridge.asyncio, "to_thread", side_effect=spy_to_thread):
            asyncio.run(
                self.bridge.app.routes[("POST", "/exec/sync-risk-context")](
                    _FakeRequest(sync_body, method="POST", path="/exec/sync-risk-context"),
                    x_exec_timestamp=ts1,
                    x_exec_signature=sig1,
                )
            )
        self.assertIn("_handle_sync_risk_context_sync", called_fns)

    def test_kill_switch_flatten_failed_tickets_returns_ok_false_and_alerts_p0(self) -> None:
        positions = [
            SimpleNamespace(ticket=21, magic=41001, symbol="XAUUSD-ECN", type=0, volume=0.02, sl=2640.0, tp=2660.0),
            SimpleNamespace(ticket=22, magic=41002, symbol="NAS100.", type=1, volume=0.05, sl=21000.0, tp=20000.0),
        ]

        def fake_send(req: dict[str, object]) -> SimpleNamespace:
            if req.get("position") == 22:
                return SimpleNamespace(retcode=10006, order=0, deal=0, volume=0.0, price=0.0, comment="rejected")
            return SimpleNamespace(retcode=10009, order=999, deal=888, volume=req.get("volume", 0.0), price=2650.0, comment="ok")

        payload_flat = json.dumps({"scope": "all", "mode": "flatten_and_freeze", "reason": "partial_fail"}).encode("utf-8")
        ts, sig = _sign_exec(payload_flat, method="POST", path_and_query="/exec/kill-switch")
        with (
            mock.patch.object(self.bridge.mt5, "orders_get", return_value=[]),
            mock.patch.object(self.bridge.mt5, "positions_get", return_value=positions),
            mock.patch.object(self.bridge.mt5, "order_send", side_effect=fake_send),
            mock.patch.object(self.bridge, "send_feishu_direct_alert") as alert_mock,
        ):
            res = asyncio.run(
                self.bridge.app.routes[("POST", "/exec/kill-switch")](
                    _FakeRequest(payload_flat, method="POST", path="/exec/kill-switch"),
                    x_exec_timestamp=ts,
                    x_exec_signature=sig,
                )
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["closed_tickets"], [21])
        self.assertEqual(res["failed_tickets"], [22])
        self.assertTrue(alert_mock.called)
        self.assertIn("22", alert_mock.call_args[0][1])
        self.assertIn("失败", alert_mock.call_args[0][0])

    def test_l3_close_failed_alerts_and_sets_ctx_even_if_lock_magic_raises(self) -> None:
        intent = _base_intent(intent_id="l3_sqlite_err_01", magic=42010, valid_until=self.safe_ts + 120)

        def fake_send(req: dict[str, object]) -> SimpleNamespace:
            if req.get("action") == self.bridge.mt5.TRADE_ACTION_SLTP:
                return SimpleNamespace(retcode=10006, order=0, deal=0, volume=0.0, price=0.0, comment="sltp fail")
            if req.get("position") == 99222:
                return SimpleNamespace(retcode=10006, order=0, deal=0, volume=0.0, price=0.0, comment="close fail")
            return SimpleNamespace(retcode=10009, order=77002, deal=88002, volume=0.02, price=2650.20, comment="opened")

        def fake_positions(**kw: object) -> list[SimpleNamespace]:
            if kw.get("ticket") == 99222:
                return [SimpleNamespace(ticket=99222, symbol="XAUUSD-ECN", magic=42010, type=0, volume=0.02, sl=0.0, tp=0.0)]
            return []

        with (
            mock.patch.object(self.bridge.time, "time", return_value=float(self.safe_ts)),
            mock.patch.object(self.bridge.mt5, "order_send", side_effect=fake_send),
            mock.patch.object(self.bridge.mt5, "history_deals_get", return_value=[SimpleNamespace(position_id=99222)]),
            mock.patch.object(self.bridge.mt5, "positions_get", side_effect=fake_positions),
            mock.patch.object(self.bridge.exec_ledger, "lock_magic", side_effect=RuntimeError("sqlite disk I/O error")),
            mock.patch.object(self.bridge, "send_feishu_direct_alert") as alert_mock,
        ):
            res = self._run_intent(intent)

        self.assertEqual(res["status"], "EMERGENCY_CLOSE_FAILED")
        self.assertTrue(alert_mock.called)
        self.assertIn("裸奔", alert_mock.call_args[0][0])

    def test_verify_exec_access_and_deleveraging_fail_closed_on_none_account_fields(self) -> None:
        bad_accounts = [
            SimpleNamespace(login=None, trade_mode=0, balance=10000.0, equity=10000.0, margin=500.0, margin_level=100.0),
            SimpleNamespace(login=1404139, trade_mode=None, balance=10000.0, equity=10000.0, margin=500.0, margin_level=100.0),
            SimpleNamespace(login=True, trade_mode=0, balance=10000.0, equity=10000.0, margin=500.0, margin_level=100.0),
        ]
        for bad_acc in bad_accounts:
            ts, sig = _sign_exec(b"", method="GET", path_and_query="/exec/deals?from_ts=0&to_ts=1")
            with (
                mock.patch.object(self.bridge.mt5, "account_info", return_value=bad_acc),
                mock.patch.object(self.bridge, "send_feishu_direct_alert") as alert_mock,
            ):
                with self.assertRaises(Exception) as ctx:
                    self.bridge.app.routes[("GET", "/exec/deals")](
                        request=_FakeRequest(b"", method="GET", path="/exec/deals", query="from_ts=0&to_ts=1"),
                        from_ts=0,
                        to_ts=1,
                        x_exec_timestamp=ts,
                        x_exec_signature=sig,
                    )
                self.assertEqual(ctx.exception.status_code, 403)
                self.assertTrue(alert_mock.called)

                delev_res = self.bridge.check_and_run_margin_deleveraging()
                self.assertFalse(delev_res["triggered"])
                self.assertEqual(delev_res["reason"], "demo_lock_mismatch")

    def test_open_order_comment_propagates_intent_id_matching_reconcile_regex(self) -> None:
        import re

        deal_intent_re = re.compile(r"int(?:ent)?:([A-Za-z0-9_-]{6,64})")
        long_id = "abcdef1234567890abcdef12999999"
        intent = _base_intent(intent_id=long_id, magic=41001, valid_until=self.safe_ts + 120)
        sent_reqs: list[dict[str, object]] = []

        def fake_send(req: dict[str, object]) -> SimpleNamespace:
            sent_reqs.append(req)
            return SimpleNamespace(retcode=10009, order=55555, deal=55556, volume=0.02, price=2650.2, comment="ok")

        def fake_positions(**kw: object) -> list[SimpleNamespace]:
            if kw.get("ticket") == 55555:
                return [SimpleNamespace(ticket=55555, symbol="XAUUSD-ECN", magic=41001, type=0, volume=0.02, sl=2640.0, tp=2660.0)]
            return []

        with (
            mock.patch.object(self.bridge.time, "time", return_value=float(self.safe_ts)),
            mock.patch.object(self.bridge.mt5, "order_send", side_effect=fake_send),
            mock.patch.object(self.bridge.mt5, "positions_get", side_effect=fake_positions),
        ):
            res = self._run_intent(intent)

        self.assertEqual(res["status"], "FILLED")
        self.assertEqual(len(sent_reqs), 1)
        comment = str(sent_reqs[0]["comment"])
        self.assertEqual(comment, f"int:{long_id[:24]}")
        self.assertLessEqual(len(comment), 31)
        matched = deal_intent_re.search(comment)
        self.assertIsNotNone(matched)
        assert matched is not None
        self.assertEqual(matched.group(1), long_id[:24])


if __name__ == "__main__":
    unittest.main()
