"""Task 2 TDD 集成测试：验证 P3.6 L0 全球风险 PIT 过滤与 P3.7 动态选标 (WF-11) 在回测引擎中的无损合龙。"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKTEST_DIR = REPO_ROOT / "p3_research_pipeline" / "backtest_engine"


def _load_module(name: str, path: pathlib.Path, extra_env: dict[str, str] | None = None) -> types.ModuleType:
    old_env = dict(os.environ)
    old_path = list(sys.path)
    try:
        sys.path.insert(0, str(BACKTEST_DIR))
        if extra_env:
            os.environ.update(extra_env)
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        sys.path[:] = old_path


class _FakeHTTPResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class TestBacktestL0AndUniverseMerge(unittest.TestCase):
    def test_engine_core_injects_pit_risk_without_lookahead_and_halts_crisis(self) -> None:
        sdk = _load_module("test_merged_sdk", BACKTEST_DIR / "strategy_sdk.py")
        self.assertTrue(hasattr(sdk, "GlobalRiskState"), "strategy_sdk 缺少 P3.6 GlobalRiskState")

        # 构造 40 根日频 K 线：前 20 根 NORMAL，后 20 根 CRISIS
        base_ts = 1700000000
        bars = [
            {
                "time": base_ts + i * 86400,
                "open": 2000.0 + i * 2.0,
                "high": 2010.0 + i * 2.0,
                "low": 1995.0 + i * 2.0,
                "close": 2002.0 + i * 2.0,
                "tick_volume": 1000,
                "spread": 15,
            }
            for i in range(40)
        ]
        # 严格 PIT 风险序列：第 0 天 NORMAL，第 15 天 CRISIS，第 99 天（未来）CRISIS
        risk_rows = [
            {
                "ref_date": "2023-11-14",
                "release_time": base_ts,
                "regime": "NORMAL",
                "composite_stress_score": 20.0,
                "stress_slope_5d": 0.0,
                "global_position_scale": 1.0,
                "bucket_scales": {"COMMODITY": 1.0},
            },
            {
                "ref_date": "2023-11-29",
                "release_time": base_ts + 15 * 86400,
                "regime": "CRISIS",
                "composite_stress_score": 85.0,
                "stress_slope_5d": 12.0,
                "global_position_scale": 0.0,
                "bucket_scales": {"COMMODITY": 0.0},
            },
        ]

        strat_code = """
from strategy_sdk import BaseStrategy, Signal

class ProbeStrategy(BaseStrategy):
    def on_bar(self, history, spec):
        idx = len(history) - 1
        # 断言绝对零前视：bar 14 绝不能看到 bar 15 才发布的 CRISIS
        if idx < 15 and self.risk_state is not None:
            assert self.risk_state.regime == "NORMAL", f"前视泄露: idx={idx} got {self.risk_state.regime}"
        # 在 idx=2 (NORMAL) 发出开多信号，idx=6 平仓；在 idx=20 (CRISIS) 再次发出开多信号
        if idx in (2, 20):
            return Signal(direction=1, stop_loss_points=1000.0, take_profit_points=2000.0, risk_fraction=0.005)
        if idx == 6:
            return Signal(direction=0, stop_loss_points=100.0)
        return None
"""
        spec_dict = {
            "symbol": "XAUUSD-ECN",
            "asset_class": "METAL",
            "digits": 2,
            "point": 0.01,
            "trade_contract_size": 100.0,
            "trade_tick_value": 1.0,
            "trade_tick_size": 0.01,
            "volume_min": 0.01,
            "volume_max": 100.0,
            "volume_step": 0.01,
            "trade_stops_level": 20,
            "default_slippage_points": 30,
            "max_lots_cap": 0.10,
        }
        with tempfile.TemporaryDirectory() as tmp:
            sp = pathlib.Path(tmp) / "probe.py"
            sp.write_text(strat_code, encoding="utf-8")
            eng = _load_module("test_merged_engine", BACKTEST_DIR / "engine_core.py")
            res_off = eng.run_backtest(
                {
                    "strategy_file": str(sp),
                    "params": {},
                    "spec": spec_dict,
                    "bars": bars,
                    "initial_equity": 10000.0,
                    "n_trials": 1,
                    "min_trades": 1,
                    "risk_history": risk_rows,
                    "l0_risk_gate_mode": "off",
                }
            )
            res_l0 = eng.run_backtest(
                {
                    "strategy_file": str(sp),
                    "params": {},
                    "spec": spec_dict,
                    "bars": bars,
                    "initial_equity": 10000.0,
                    "n_trials": 1,
                    "min_trades": 1,
                    "risk_history": risk_rows,
                    "l0_risk_gate_mode": "scale_and_halt_crisis",
                }
            )
        self.assertEqual(res_off["trades_count"], 2)
        self.assertEqual(res_l0["trades_count"], 1, "CRISIS 时段开仓应被 L0 风险总闸拦截")
        self.assertEqual(res_l0["l0_filtered_signals"], 1)
        self.assertIn("NORMAL", res_l0["regime_breakdown"])
        self.assertIn("CRISIS", res_l0["regime_breakdown"])

    def test_oos_service_merges_l0_risk_truncation_and_wf11_proxy_with_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = _load_module(
                "test_merged_oos_svc",
                BACKTEST_DIR / "oos_backtest_service.py",
                extra_env={
                    "BACKTEST_LOG_DIR": tmp,
                    "BACKTEST_AUTH_TOKEN": "bt_test_token_1234567890",
                    "RELAY_AUTH_TOKEN": "relay_test_token_1234567890",
                    "N8N_BASE_URL": "http://127.0.0.1:5678",
                    "WF11_WEBHOOK_TOKEN": "wf11_secret_token",
                },
            )
            # 1. 验证 P3.6 fetch_global_risk_history 存在且支持 max_release_ts 截断
            self.assertTrue(hasattr(svc, "fetch_global_risk_history"))
            seen_sql: list[tuple[str, dict[str, str] | None]] = []

            def _fake_psql(sql: str, psql_vars: dict[str, str] | None = None) -> str:
                seen_sql.append((sql, psql_vars))
                return "[]"

            with mock.patch.object(svc, "_psql_query", side_effect=_fake_psql):
                rows = svc.fetch_global_risk_history(max_release_ts=1750000000)
            self.assertEqual(rows, [])
            self.assertEqual(seen_sql[0][1]["max_ts"], "1750000000")

            # 2. 验证 P3.7 forward_universe_proposal 指向 WF-11 且发送 X-WF11-Token
            payload = {
                "proposal_id": "univ_20261222_150000",
                "action_type": "onboard",
                "proposed_symbols": [{"symbol": "EURUSD-ECN", "action": "onboard"}],
            }
            captured_reqs: list[object] = []

            def _fake_open(req: object, timeout: int = 30) -> _FakeHTTPResponse:
                captured_reqs.append(req)
                return _FakeHTTPResponse(200, b'{"ok": true}')

            with mock.patch.object(svc.urllib.request, "urlopen", side_effect=_fake_open):
                code, body = svc.forward_universe_proposal(payload)
            self.assertEqual(code, 200)
            self.assertTrue(body["ok"])
            req0 = captured_reqs[0]
            self.assertEqual(getattr(req0, "full_url"), "http://127.0.0.1:5678/webhook/wf11/universe-propose")
            self.assertEqual(req0.get_header("X-wf11-token"), "wf11_secret_token")

            # 3. 验证向下兼容旧环境变量 WF10_WEBHOOK_TOKEN
            svc_legacy = _load_module(
                "test_merged_oos_svc_legacy",
                BACKTEST_DIR / "oos_backtest_service.py",
                extra_env={
                    "BACKTEST_LOG_DIR": tmp,
                    "BACKTEST_AUTH_TOKEN": "bt_test_token_1234567890",
                    "N8N_BASE_URL": "http://127.0.0.1:5678",
                    "WF11_WEBHOOK_TOKEN": "",
                    "WF10_WEBHOOK_TOKEN": "legacy_wf10_token",
                },
            )
            captured_legacy: list[object] = []

            def _fake_open_legacy(req: object, timeout: int = 30) -> _FakeHTTPResponse:
                captured_legacy.append(req)
                return _FakeHTTPResponse(200, b'{"ok": true}')

            with mock.patch.object(svc_legacy.urllib.request, "urlopen", side_effect=_fake_open_legacy):
                svc_legacy.forward_universe_proposal(payload)
            self.assertEqual(captured_legacy[0].get_header("X-wf11-token"), "legacy_wf10_token")


if __name__ == "__main__":
    unittest.main()
