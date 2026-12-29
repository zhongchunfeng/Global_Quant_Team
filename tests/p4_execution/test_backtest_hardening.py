"""Task 1 & Task 2 单元测试：回测引擎机构级归因加固与 OOS 物理隔离/门禁防绕过。"""

from __future__ import annotations

import base64
import http.client
import importlib.util
import json
import logging
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from typing import Any
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKTEST_DIR = REPO_ROOT / "p3_research_pipeline" / "backtest_engine"


def _load_bt_module(
    name: str,
    filename: str,
    extra_env: dict[str, str] | None = None,
) -> types.ModuleType:
    """独立加载回测目录模块并还原 sys.path 与环境变量。"""
    old_env = dict(os.environ)
    old_path = list(sys.path)
    try:
        sys.path.insert(0, str(BACKTEST_DIR))
        if extra_env:
            os.environ.update(extra_env)
        spec = importlib.util.spec_from_file_location(name, BACKTEST_DIR / filename)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        sys.path[:] = old_path


def _utc_ts(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


def _base_spec_dict() -> dict[str, Any]:
    return {
        "symbol": "XAUUSD",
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
        "default_slippage_points": 10,
        "max_lots_cap": 1.0,
        "swap_long": -15.0,
        "swap_short": 8.0,
        "swap_mode": 1,
        "swap_rollover3days": 3,
    }


def _write_temp_strategy(code: str) -> tuple[tempfile.TemporaryDirectory[str], str]:
    tmpdir = tempfile.TemporaryDirectory()
    path = pathlib.Path(tmpdir.name) / "tmp_strategy.py"
    path.write_text(code, encoding="utf-8")
    return tmpdir, str(path)


def _make_bars(count: int, step_sec: int = 3600, start_ts: int = 1700000000) -> list[dict[str, Any]]:
    return [
        {
            "time": start_ts + i * step_sec,
            "open": 2500.0 + (i % 10) * 0.5,
            "high": 2503.0 + (i % 10) * 0.5,
            "low": 2498.0 + (i % 10) * 0.5,
            "close": 2501.0 + (i % 10) * 0.5,
            "tick_volume": 1000,
            "spread": 10,
        }
        for i in range(count)
    ]


class TestEngineCoreHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.sdk = _load_bt_module("strategy_sdk", "strategy_sdk.py")
        self.engine = _load_bt_module("test_hardening_engine_core", "engine_core.py")

    def test_regime_breakdown_zero_reconciliation_diff_and_no_private_trade_fields(self) -> None:
        # 构造 24 笔跨越 NORMAL / FRAGILE / STRESS / UNKNOWN 的交易，且每笔价格与点差产生小数尾差
        start_ts = _utc_ts(2026, 1, 5, 0)
        bars: list[dict[str, Any]] = []
        for i in range(96):
            base = 2500.0 + i * 0.137
            bars.append({
                "time": start_ts + i * 3600 * 6,
                "open": base,
                "high": base + 3.0,
                "low": base - 3.0,
                "close": base + 0.091,
                "tick_volume": 1000,
                "spread": 13,
            })

        risk_rows = [
            {
                "ref_date": "2026-01-06",
                "release_time": bars[12]["time"],
                "regime": "NORMAL",
                "composite_stress_score": 15.0,
                "stress_slope_5d": 0.0,
                "global_position_scale": 1.0,
                "bucket_scales": {"COMMODITY": 1.0},
            },
            {
                "ref_date": "2026-01-12",
                "release_time": bars[36]["time"],
                "regime": "FRAGILE",
                "composite_stress_score": 45.0,
                "stress_slope_5d": 4.0,
                "global_position_scale": 0.75,
                "bucket_scales": {"COMMODITY": 0.75},
            },
            {
                "ref_date": "2026-01-18",
                "release_time": bars[60]["time"],
                "regime": "STRESS",
                "composite_stress_score": 65.0,
                "stress_slope_5d": 6.0,
                "global_position_scale": 0.5,
                "bucket_scales": {"COMMODITY": 0.5},
            },
        ]

        strat_code = """
from strategy_sdk import BaseStrategy, Signal

class FrequentFlip(BaseStrategy):
    def on_bar(self, history, spec):
        idx = len(history) - 1
        if idx % 3 == 0:
            direction = 1 if (idx // 3) % 2 == 0 else -1
            return Signal(direction=direction, stop_loss_points=1234.0, take_profit_points=0.0, risk_fraction=0.005)
        if idx % 3 == 2:
            return Signal(direction=0, stop_loss_points=100.0, reason="flat")
        return None
"""
        spec_dict = dict(
            _base_spec_dict(),
            trade_tick_value=1.0333,
            swap_long=-17.37,
            swap_short=9.13,
            swap_mode=1,
        )
        tmpdir, strat_path = _write_temp_strategy(strat_code)
        try:
            res = self.engine.run_backtest({
                "strategy_file": strat_path,
                "spec": spec_dict,
                "bars": bars,
                "initial_equity": 100000.0,
                "n_trials": 1,
                "min_trades": 1,
                "risk_history": risk_rows,
                "l0_risk_gate_mode": "scale_only",
                "include_trades": True,
            })
        finally:
            tmpdir.cleanup()

        self.assertGreaterEqual(res["trades_count"], 20)
        self.assertGreaterEqual(len(res["regime_breakdown"]), 3)
        regime_net_sum = round(
            sum(v["net_profit_usd"] for v in res["regime_breakdown"].values()), 2
        )
        self.assertLessEqual(abs(regime_net_sum - res["net_profit"]), 0.02)
        self.assertAlmostEqual(regime_net_sum, res["net_profit"], places=2)
        self.assertLessEqual(
            abs((res["gross_profit"] - res["total_cost_usd"]) - res["net_profit"]),
            0.02,
        )
        # 严格禁止对外 trades 暴露任何内部 _ 临时字段
        for tr in res["trades"]:
            self.assertFalse(any(k.startswith("_") for k in tr), f"暴露内部字段: {tr.keys()}")

    def test_l0_gate_active_and_risk_coverage_semantics(self) -> None:
        base_ts = _utc_ts(2026, 1, 5, 0)
        bars = _make_bars(40, step_sec=86400, start_ts=base_ts)
        risk_rows = [
            {
                "ref_date": "2026-01-05",
                "release_time": base_ts,
                "regime": "NORMAL",
                "composite_stress_score": 20.0,
                "stress_slope_5d": 0.0,
                "global_position_scale": 1.0,
                "bucket_scales": {"COMMODITY": 1.0},
            }
        ]
        strat_code = """
from strategy_sdk import BaseStrategy

class IdleStrat(BaseStrategy):
    def on_bar(self, history, spec):
        return None
"""
        tmpdir, strat_path = _write_temp_strategy(strat_code)
        try:
            res_off = self.engine.run_backtest({
                "strategy_file": strat_path,
                "spec": _base_spec_dict(),
                "bars": bars,
                "risk_history": risk_rows,
                "l0_risk_gate_mode": "off",
            })
            res_active = self.engine.run_backtest({
                "strategy_file": strat_path,
                "spec": _base_spec_dict(),
                "bars": bars,
                "risk_history": risk_rows,
                "l0_risk_gate_mode": "scale_and_halt_crisis",
            })
            res_active_empty = self.engine.run_backtest({
                "strategy_file": strat_path,
                "spec": _base_spec_dict(),
                "bars": bars,
                "risk_history": [],
                "l0_risk_gate_mode": "scale_and_halt_crisis",
            })
        finally:
            tmpdir.cleanup()

        self.assertFalse(res_off["l0_gate_active"])
        self.assertEqual(res_off["risk_coverage_pct"], 0.0)
        self.assertEqual(res_off["risk_history_coverage_pct"], 100.0)

        self.assertTrue(res_active["l0_gate_active"])
        self.assertEqual(res_active["risk_coverage_pct"], 100.0)
        self.assertEqual(res_active["risk_history_coverage_pct"], 100.0)

        self.assertTrue(res_active_empty["l0_gate_active"])
        self.assertEqual(res_active_empty["risk_coverage_pct"], 0.0)
        self.assertEqual(res_active_empty["risk_history_coverage_pct"], 0.0)

    def test_institutional_metrics_attribution_and_protocol(self) -> None:
        # 构造 40 根日频数据：先下跌造成 10 天水下，再单边上涨，涵盖多空交易 + 隔夜 Swap
        base_ts = _utc_ts(2026, 1, 5, 20)
        bars: list[dict[str, Any]] = []
        price = 2500.0
        for i in range(40):
            if 2 <= i <= 11:
                price -= 2.0  # 连续下跌，触发水下期
            elif i >= 12:
                price += 5.0  # 单边上涨，收复失地并创净值新高
            bars.append({
                "time": base_ts + i * 86400,
                "open": price,
                "high": price + 3.0,
                "low": price - 3.0,
                "close": price + 1.0,
                "tick_volume": 1000,
                "spread": 10,
            })

        strat_code = """
from strategy_sdk import BaseStrategy, Signal

class LongAndShortStrat(BaseStrategy):
    def on_bar(self, history, spec):
        idx = len(history) - 1
        # 第 1 笔做多亏损（下跌段）
        if idx == 1:
            return Signal(direction=1, stop_loss_points=2500.0, take_profit_points=0.0, risk_fraction=0.005)
        if idx == 6:
            return Signal(direction=0, stop_loss_points=100.0, reason="cut_loss")
        # 第 2 笔做空盈利并跨夜赚正 Swap（继续下跌段）
        if idx == 7:
            return Signal(direction=-1, stop_loss_points=2500.0, take_profit_points=0.0, risk_fraction=0.005)
        if idx == 11:
            return Signal(direction=0, stop_loss_points=100.0, reason="cover_short")
        # 第 3 笔做多大幅盈利（上涨段），把净值拉出水面
        if idx == 13:
            return Signal(direction=1, stop_loss_points=2500.0, take_profit_points=0.0, risk_fraction=0.005)
        if idx == 28:
            return Signal(direction=0, stop_loss_points=100.0, reason="take_win")
        return None
"""
        spec_dict = _base_spec_dict()
        tmpdir, strat_path = _write_temp_strategy(strat_code)
        try:
            res = self.engine.run_backtest({
                "strategy_file": strat_path,
                "spec": spec_dict,
                "bars": bars,
                "initial_equity": 100000.0,
                "n_trials": 5,
                "min_trades": 1,
                "include_trades": True,
            })
        finally:
            tmpdir.cleanup()

        # 1. r_multiple_summary
        r_sum = res["r_multiple_summary"]
        self.assertEqual(r_sum["trades_with_risk"], 3)
        for key in ("mean_r", "median_r", "p10_r", "p90_r", "max_r", "min_r", "profit_factor", "payoff_ratio"):
            self.assertIsNotNone(r_sum[key], f"{key} 不应为 None")
        self.assertGreater(r_sum["max_r"], r_sum["min_r"])
        self.assertGreater(r_sum["profit_factor"], 1.0)
        self.assertGreater(r_sum["avg_win_usd"], 0.0)
        self.assertLess(r_sum["avg_loss_usd"], 0.0)
        self.assertGreater(r_sum["payoff_ratio"], 0.0)
        self.assertGreaterEqual(r_sum["max_single_trade_profit_share_pct"], 0.0)
        self.assertLessEqual(r_sum["max_single_trade_profit_share_pct"], 100.0)
        self.assertGreaterEqual(r_sum["top5_profit_share_pct"], r_sum["max_single_trade_profit_share_pct"])
        self.assertGreaterEqual(r_sum["max_underwater_days"], 5.0)

        # 校验零风险笔安全跳过及无亏损笔 profit_factor=None
        edge_summary = self.engine._compute_r_multiple_summary(
            [
                {"net_usd_exact": 100.0, "r_multiple": 2.0},
                {"net_usd_exact": 50.0, "r_multiple": None},
            ],
            max_underwater_days=0.0,
        )
        self.assertEqual(edge_summary["trades_with_risk"], 1)
        self.assertEqual(edge_summary["mean_r"], 2.0)
        self.assertIsNone(edge_summary["profit_factor"])
        self.assertIsNone(edge_summary["payoff_ratio"])

        # 2. long_short_breakdown（空单正 swap 体现为 swap_cost_usd < 0）
        ls = res["long_short_breakdown"]
        self.assertEqual(ls["long"]["trades"], 2)
        self.assertEqual(ls["short"]["trades"], 1)
        self.assertGreater(ls["long"]["swap_cost_usd"], 0.0)
        self.assertLess(ls["short"]["swap_cost_usd"], 0.0)
        self.assertAlmostEqual(
            ls["long"]["swap_cost_usd"] + ls["short"]["swap_cost_usd"],
            res["swap_cost_usd"],
            places=2,
        )

        # 3. buy_and_hold_benchmark
        bh = res["buy_and_hold_benchmark"]
        self.assertAlmostEqual(bh["start_price"], bars[0]["open"], places=4)
        self.assertAlmostEqual(bh["end_price"], bars[-1]["close"], places=4)
        expected_bh_ret = round(((bars[-1]["close"] - bars[0]["open"]) / bars[0]["open"]) * 100.0, 2)
        self.assertAlmostEqual(bh["net_return_pct"], expected_bh_ret, places=2)
        self.assertGreater(bh["max_dd_pct"], 0.0)
        self.assertAlmostEqual(
            bh["excess_return_pct"],
            round(res["net_return_pct"] - bh["net_return_pct"], 2),
            places=2,
        )

        # 4. swap_spec_snapshot
        snap = res["swap_spec_snapshot"]
        self.assertEqual(snap["swap_long"], spec_dict["swap_long"])
        self.assertEqual(snap["swap_short"], spec_dict["swap_short"])
        self.assertEqual(snap["swap_mode"], spec_dict["swap_mode"])
        self.assertEqual(snap["swap_rollover3days"], spec_dict["swap_rollover3days"])
        self.assertEqual(snap["default_slippage_points"], spec_dict["default_slippage_points"])
        self.assertEqual(snap["max_lots_cap"], spec_dict["max_lots_cap"])

        # 5. execution_protocol
        self.assertEqual(
            res["execution_protocol"],
            {
                "lookahead_guard": "strict_bar_by_bar_closed_history_slice",
                "entry_fill_rule": "next_bar_open_plus_half_spread_and_slippage",
                "intrabar_sl_tp_priority": "stop_loss_before_take_profit_conservative",
                "gap_stop_priority": "overnight_gap_stop_checked_before_new_signal",
                "l0_pit_rule": "release_time_lte_bar_time_strict_causal",
                "data_source_clock": "utc_epoch_seconds",
            },
        )

    def test_gap_through_sl_loss_and_extra_slippage_split(self) -> None:
        # 复用跳空穿仓场景：周五开多 entry_exec=2605.10, sl=2600.00，周一低开 2580.00
        start_ts = _utc_ts(2026, 1, 8, 20)
        base_bars = [
            {
                "time": start_ts + i * 3600,
                "open": 2605.0,
                "high": 2607.0,
                "low": 2603.0,
                "close": 2605.0,
                "tick_volume": 500,
                "spread": 0,
            }
            for i in range(26)
        ]
        mon_ts = _utc_ts(2026, 1, 12, 1)
        bars_down = list(base_bars) + [
            {
                "time": mon_ts + j * 3600,
                "open": 2580.0,
                "high": 2582.0,
                "low": 2578.0,
                "close": 2581.0,
                "tick_volume": 500,
                "spread": 0,
            }
            for j in range(6)
        ]
        bars_up = list(base_bars) + [
            {
                "time": mon_ts + j * 3600,
                "open": 2630.0,
                "high": 2632.0,
                "low": 2628.0,
                "close": 2629.0,
                "tick_volume": 500,
                "spread": 0,
            }
            for j in range(6)
        ]
        spec_no_swap = dict(_base_spec_dict(), swap_mode=0)

        strat_long = """
from strategy_sdk import BaseStrategy, Signal

class LongGap(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) == 25:
            return Signal(direction=1, stop_loss_points=510.0, take_profit_points=0.0, risk_fraction=0.005)
        return None
"""
        strat_short = """
from strategy_sdk import BaseStrategy, Signal

class ShortGap(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) == 25:
            return Signal(direction=-1, stop_loss_points=510.0, take_profit_points=0.0, risk_fraction=0.005)
        return None
"""
        d1, p1 = _write_temp_strategy(strat_long)
        d2, p2 = _write_temp_strategy(strat_short)
        try:
            res_long = self.engine.run_backtest({
                "strategy_file": p1,
                "spec": spec_no_swap,
                "bars": bars_down,
                "initial_equity": 10000.0,
                "min_trades": 1,
            })
            res_short = self.engine.run_backtest({
                "strategy_file": p2,
                "spec": spec_no_swap,
                "bars": bars_up,
                "initial_equity": 10000.0,
                "min_trades": 1,
            })
        finally:
            d1.cleanup()
            d2.cleanup()

        # 多头：sl = 2600.0, bar.open = 2580.0, lots = 0.09 => 纯缺口穿仓亏损 = 2000 * 1.0 * 0.09 = 180.00
        self.assertEqual(res_long["gap_stop_count"], 1)
        self.assertAlmostEqual(res_long["gap_through_sl_loss_usd"], 180.0, places=2)
        self.assertAlmostEqual(res_long["gap_extra_slippage_usd"], 0.90, places=2)
        self.assertEqual(res_long["gap_extra_slippage_usd"], res_long["gap_slippage_cost_usd"])
        self.assertLessEqual(
            abs((res_long["initial_equity"] + res_long["gross_profit"] - res_long["total_cost_usd"]) - res_long["final_equity"]),
            0.02,
        )

        # 空头：entry_exec = 2604.90, sl = 2610.0, bar.open = 2630.0, lots = 0.09 => 2000 * 1.0 * 0.09 = 180.00
        self.assertEqual(res_short["gap_stop_count"], 1)
        self.assertAlmostEqual(res_short["gap_through_sl_loss_usd"], 180.0, places=2)
        self.assertAlmostEqual(res_short["gap_extra_slippage_usd"], 0.90, places=2)

    def test_lowercase_and_unknown_regimes_fold_cleanly_with_zero_reconciliation_diff(self) -> None:
        start_ts = _utc_ts(2026, 2, 1, 0)
        bars: list[dict[str, Any]] = []
        for i in range(80):
            base = 2500.0 + i * 0.23
            bars.append({
                "time": start_ts + i * 3600 * 6,
                "open": base,
                "high": base + 3.0,
                "low": base - 3.0,
                "close": base + 0.17,
                "tick_volume": 1000,
                "spread": 11,
            })

        risk_rows = [
            {
                "ref_date": "2026-02-02",
                "release_time": bars[6]["time"],
                "regime": " normal ",
                "global_position_scale": 1.0,
                "bucket_scales": {"COMMODITY": 1.0},
            },
            {
                "ref_date": "2026-02-08",
                "release_time": bars[26]["time"],
                "regime": "meltdown_custom",
                "global_position_scale": 0.6,
                "bucket_scales": {"COMMODITY": 0.6},
            },
            {
                "ref_date": "2026-02-14",
                "release_time": bars[50]["time"],
                "regime": "  Crisis  ",
                "global_position_scale": 0.5,
                "bucket_scales": {"COMMODITY": 0.5},
            },
        ]
        strat_code = """
from strategy_sdk import BaseStrategy, Signal

class FrequentFlipLower(BaseStrategy):
    def on_bar(self, history, spec):
        idx = len(history) - 1
        if idx % 3 == 0:
            direction = 1 if (idx // 3) % 2 == 0 else -1
            return Signal(direction=direction, stop_loss_points=1000.0, take_profit_points=0.0, risk_fraction=0.005)
        if idx % 3 == 2:
            return Signal(direction=0, stop_loss_points=100.0, reason="flat")
        return None
"""
        tmpdir, strat_path = _write_temp_strategy(strat_code)
        try:
            res = self.engine.run_backtest({
                "strategy_file": strat_path,
                "spec": _base_spec_dict(),
                "bars": bars,
                "initial_equity": 100000.0,
                "n_trials": 1,
                "min_trades": 1,
                "risk_history": risk_rows,
                "l0_risk_gate_mode": "scale_only",
                "include_trades": True,
            })
        finally:
            tmpdir.cleanup()

        breakdown = res["regime_breakdown"]
        self.assertTrue(set(breakdown.keys()).issubset(set(self.engine.REGIME_NAMES)))
        self.assertIn("NORMAL", breakdown)
        self.assertIn("UNKNOWN", breakdown)
        self.assertIn("CRISIS", breakdown)
        self.assertNotIn("meltdown_custom", breakdown)
        self.assertNotIn(" normal ", breakdown)
        self.assertEqual(
            sum(v["trades_count"] for v in breakdown.values()),
            res["trades_count"],
        )
        regime_net_sum = round(sum(v["net_profit_usd"] for v in breakdown.values()), 2)
        self.assertAlmostEqual(regime_net_sum, res["net_profit"], places=2)

    def test_max_consecutive_losses_and_run_backtest_preconditions(self) -> None:
        # 校验 _compute_r_multiple_summary 按平仓顺序统计最长连续亏损笔数
        records = [
            {"net_usd_exact": -10.0, "r_multiple": -0.5},
            {"net_usd_exact": -20.0, "r_multiple": -1.0},
            {"net_usd_exact": 0.0, "r_multiple": 0.0},
            {"net_usd_exact": -5.0, "r_multiple": -0.2},
            {"net_usd_exact": -8.0, "r_multiple": -0.3},
            {"net_usd_exact": -12.0, "r_multiple": -0.6},
            {"net_usd_exact": 50.0, "r_multiple": 2.0},
            {"net_usd_exact": -3.0, "r_multiple": -0.1},
        ]
        summary = self.engine._compute_r_multiple_summary(records, max_underwater_days=3.5)
        self.assertEqual(summary["max_consecutive_losses"], 3)

        all_wins = self.engine._compute_r_multiple_summary(
            [{"net_usd_exact": 25.0, "r_multiple": 1.0}], max_underwater_days=0.0
        )
        self.assertEqual(all_wins["max_consecutive_losses"], 0)

        # 校验 run_backtest 入口对 initial_equity / spec.point / spec.trade_tick_size 的严格校验
        strat_code = """
from strategy_sdk import BaseStrategy
class Noop(BaseStrategy):
    def on_bar(self, history, spec):
        return None
"""
        tmpdir, strat_path = _write_temp_strategy(strat_code)
        bars = _make_bars(40)
        try:
            for bad_eq in (0.0, -100.0, float("nan"), float("inf"), True):
                with self.assertRaises(ValueError):
                    self.engine.run_backtest({
                        "strategy_file": strat_path,
                        "spec": _base_spec_dict(),
                        "bars": bars,
                        "initial_equity": bad_eq,
                    })
            for bad_point in (0.0, -0.01):
                spec_bad = dict(_base_spec_dict(), point=bad_point)
                with self.assertRaises(ValueError):
                    self.engine.run_backtest({
                        "strategy_file": strat_path,
                        "spec": spec_bad,
                        "bars": bars,
                        "initial_equity": 10000.0,
                    })
            for bad_tick in (0.0, -0.01):
                spec_bad = dict(_base_spec_dict(), trade_tick_size=bad_tick)
                with self.assertRaises(ValueError):
                    self.engine.run_backtest({
                        "strategy_file": strat_path,
                        "spec": spec_bad,
                        "bars": bars,
                        "initial_equity": 10000.0,
                    })
        finally:
            tmpdir.cleanup()


class TestOosServiceAndSandboxHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.auth_token = "bt_hardening_token_9876543210"
        qlog = logging.getLogger("quant_backtest_service")
        before = list(qlog.handlers)
        self.svc = _load_bt_module(
            "test_hardening_oos_service",
            "oos_backtest_service.py",
            extra_env={
                "BACKTEST_LOG_DIR": self._tmpdir.name,
                "BACKTEST_AUTH_TOKEN": self.auth_token,
            },
        )
        self._added_handlers = [h for h in qlog.handlers if h not in before]

    def tearDown(self) -> None:
        qlog = logging.getLogger("quant_backtest_service")
        for h in self._added_handlers:
            qlog.removeHandler(h)
            h.close()
        self._tmpdir.cleanup()

    def _start_server(self) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.svc.BacktestHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address
        return server, thread, f"http://{host}:{port}"

    def _http_json(
        self,
        url: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        headers = {"Authorization": f"Bearer {self.auth_token}"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8"))
            finally:
                exc.close()

    def test_split_is_oos_with_meta_purge_embargo_and_small_sample_fallback(self) -> None:
        cases = [
            ("M15", 900, 1600, 288, 72.0),
            ("H1", 3600, 1000, 72, 72.0),
            ("H4", 14400, 500, 18, 72.0),
            ("D1", 86400, 200, 5, 120.0),
            ("M5", 300, 500, 24, 2.0),
        ]
        for tf, step_sec, total, exp_embargo, exp_hours in cases:
            bars = _make_bars(total, step_sec=step_sec)
            is_bars, oos_bars, meta = self.svc.split_is_oos_with_meta(bars, timeframe=tf)
            self.assertEqual(meta["timeframe"], tf)
            self.assertEqual(meta["total_bars"], total)
            self.assertEqual(meta["embargo_bars"], exp_embargo, f"{tf} embargo 不匹配")
            self.assertAlmostEqual(meta["embargo_hours"], exp_hours, places=2)
            self.assertEqual(meta["is_bars_count"] + meta["embargo_bars"] + meta["oos_bars_count"], total)
            self.assertEqual(len(is_bars), meta["is_bars_count"])
            self.assertEqual(len(oos_bars), meta["oos_bars_count"])
            self.assertLess(is_bars[-1]["time"], oos_bars[0]["time"])
            # 确认中间 embargo 根物理丢弃
            cut = int(total * self.svc.IS_RATIO)
            self.assertEqual(oos_bars[0]["time"], bars[cut + exp_embargo]["time"])

        # 小样本降级：120 根 M15 => cut=84, oos_avail=36 <= 288+5 => actual_embargo = 36 // 3 = 12
        small_m15 = _make_bars(120, step_sec=900)
        is_s, oos_s, meta_s = self.svc.split_is_oos_with_meta(small_m15, timeframe="M15")
        self.assertEqual(meta_s["embargo_bars"], 12)
        self.assertEqual(len(is_s), 84)
        self.assertEqual(len(oos_s), 24)

        # 环境变量覆盖 OOS_EMBARGO_BARS
        with mock.patch.dict(os.environ, {"OOS_EMBARGO_BARS": "15"}):
            _, _, meta_env = self.svc.split_is_oos_with_meta(_make_bars(500), timeframe="H1")
            self.assertEqual(meta_env["embargo_bars"], 15)

        # 兼容包装 split_is_oos 返回 2 元组
        is_compat, oos_compat = self.svc.split_is_oos(_make_bars(200), timeframe="D1")
        self.assertEqual(len(is_compat), 140)
        self.assertEqual(len(oos_compat), 55)

    def test_data_is_bars_never_leaks_oos_metadata(self) -> None:
        bars = _make_bars(500, step_sec=3600)
        server, thread, base_url = self._start_server()
        try:
            with (
                mock.patch.object(self.svc, "fetch_symbol_spec", return_value=_base_spec_dict()),
                mock.patch.object(self.svc, "fetch_market_bars", return_value=bars),
                mock.patch.object(self.svc, "fetch_global_risk_history", return_value=[]),
            ):
                status, body = self._http_json(f"{base_url}/data/is_bars?symbol=XAUUSD&timeframe=H1")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(status, 200)
        self.assertIn("split_meta", body)
        split_meta = body["split_meta"]
        expected_is_keys = {
            "timeframe",
            "is_bars_count",
            "embargo_bars",
            "embargo_hours",
            "is_ratio",
            "is_start_ts",
            "is_end_ts",
        }
        self.assertEqual(set(split_meta.keys()), expected_is_keys)
        for forbidden in ("oos_start_ts", "oos_end_ts", "oos_bars_count", "total_bars"):
            self.assertNotIn(forbidden, split_meta)
        self.assertEqual(split_meta["embargo_bars"], 72)

    def test_evaluate_oos_defaults_trials_dsr_gate_anti_bypass_and_eval_id(self) -> None:
        bars = _make_bars(600, step_sec=3600)
        sample_protocol = {
            "lookahead_guard": "strict_bar_by_bar_closed_history_slice",
            "entry_fill_rule": "next_bar_open_plus_half_spread_and_slippage",
            "intrabar_sl_tp_priority": "stop_loss_before_take_profit_conservative",
            "gap_stop_priority": "overnight_gap_stop_checked_before_new_signal",
            "l0_pit_rule": "release_time_lte_bar_time_strict_causal",
            "data_source_clock": "utc_epoch_seconds",
        }
        sandbox_calls: list[dict[str, Any]] = []

        def fake_sandbox(**kwargs: Any) -> dict[str, Any]:
            sandbox_calls.append(kwargs)
            is_first = len(sandbox_calls) % 2 == 1
            if is_first:
                return {
                    "audit_passed": True,
                    "violations": [],
                    "metrics": {
                        "trades_count": 45,
                        "sharpe_annual": 2.0,
                        "max_drawdown_pct": 5.0,
                        "deflated_sharpe_prob": 0.91,
                        "execution_protocol": sample_protocol,
                        "trades": [{"reason": "take_profit"}],
                    },
                }
            # OOS 故意设置低 DSR (0.35 < 0.50) 触发 DSR 门禁拒绝
            return {
                "audit_passed": True,
                "violations": [],
                "metrics": {
                    "trades_count": 25,
                    "sharpe_annual": 1.4,
                    "max_drawdown_pct": 6.5,
                    "deflated_sharpe_prob": 0.35,
                    "execution_protocol": sample_protocol,
                    "trades": [{"reason": "stop_loss"}],
                },
            }

        psql_calls: list[tuple[str, dict[str, str] | None]] = []

        def fake_psql(sql: str, psql_vars: dict[str, str] | None = None) -> str:
            psql_calls.append((sql, psql_vars))
            return "42\nINSERT 0 1"

        server, thread, base_url = self._start_server()
        try:
            with (
                mock.patch.object(self.svc, "fetch_symbol_spec", return_value=_base_spec_dict()),
                mock.patch.object(self.svc, "fetch_market_bars", return_value=bars),
                mock.patch.object(self.svc, "fetch_global_risk_history", return_value=[]),
                mock.patch.object(self.svc, "get_oos_counts", return_value=(0, 4)),
                mock.patch.object(self.svc, "execute_in_sandbox", side_effect=fake_sandbox),
                mock.patch.object(self.svc, "_psql_query", side_effect=fake_psql),
            ):
                # 1. 非法 is_trials_count 强校验返回 400
                for bad_val in (0, -3, 10001, True, "50", 1.5):
                    code_bad, _ = self._http_json(
                        f"{base_url}/evaluate/oos",
                        method="POST",
                        payload={
                            "symbol": "XAUUSD",
                            "timeframe": "H1",
                            "strategy_id": "strat_alpha",
                            "strategy_source": "class S: pass",
                            "is_trials_count": bad_val,
                        },
                    )
                    self.assertEqual(code_bad, 400, f"非法 is_trials_count={bad_val!r} 未返回 400")

                # 2. 正常请求（不传 initial_equity / l0_risk_gate_mode，并恶意传 embargo_bars=0 企图绕过）
                code, body = self._http_json(
                    f"{base_url}/evaluate/oos",
                    method="POST",
                    payload={
                        "symbol": "XAUUSD",
                        "timeframe": "H1",
                        "strategy_id": "strat_alpha",
                        "git_commit": "deadbeef",
                        "strategy_source": "class S: pass",
                        "is_trials_count": 50,
                        "embargo_bars": 0,
                    },
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(code, 200)
        # 默认对齐实盘 100k + scale_and_halt_crisis，且 IS/OOS 均收到 effective_n_trials=50
        self.assertEqual(len(sandbox_calls), 2)
        for call_kw in sandbox_calls:
            self.assertEqual(call_kw["initial_equity"], 100000.0)
            self.assertEqual(call_kw["l0_risk_gate_mode"], "scale_and_halt_crisis")
            self.assertEqual(call_kw["n_trials"], 50)
        # 防绕过：H1 强制执行 72 根隔离带，不受请求体 embargo_bars=0 影响
        self.assertEqual(body["split_meta"]["embargo_bars"], 72)
        self.assertEqual(body["gate_policy"]["embargo_bars_enforced"], 72)
        self.assertEqual(body["gate_policy"]["institutional_oos_trades_reference"], 100)
        self.assertEqual(body["gate_policy"]["default_initial_equity"], 100000.0)
        self.assertEqual(body["gate_policy"]["default_l0_risk_gate_mode"], "scale_and_halt_crisis")
        self.assertEqual(body["gate_policy"]["min_oos_dsr_prob"], 0.50)

        # DSR 门禁生效且区分 IS/OOS DSR
        self.assertFalse(body["passed"])
        self.assertTrue(any("Deflated Sharpe" in r for r in body["gate_reasons"]))
        self.assertEqual(body["is_trials_count"], 50)
        self.assertEqual(body["effective_n_trials"], 50)
        self.assertEqual(body["is_deflated_sharpe_prob"], 0.91)
        self.assertEqual(body["oos_deflated_sharpe_prob"], 0.35)
        self.assertEqual(body["deflated_sharpe_prob"], 0.35)
        self.assertEqual(body["execution_protocol"], sample_protocol)

        # log_oos_eval RETURNING id 真实回传 oos_eval_id 且 detail JSONB 完整落库并剥离 trades
        self.assertEqual(body["oos_eval_id"], 42)
        self.assertEqual(len(psql_calls), 1)
        insert_sql, insert_vars = psql_calls[0]
        self.assertIn("RETURNING id", insert_sql)
        assert insert_vars is not None
        stored_detail = json.loads(base64.b64decode(insert_vars["detail_b64"]).decode("utf-8"))
        for key in (
            "split_meta",
            "gate_policy",
            "is_trials_count",
            "effective_n_trials",
            "is_deflated_sharpe_prob",
            "oos_deflated_sharpe_prob",
            "execution_protocol",
        ):
            self.assertIn(key, stored_detail)
        self.assertNotIn("trades", stored_detail["is_metrics"])
        self.assertNotIn("trades", stored_detail["oos_metrics"])

    def test_sandbox_runner_defaults_and_passthrough(self) -> None:
        runner = _load_bt_module("test_hardening_sandbox_runner", "sandbox_runner.py")
        captured_input: dict[str, Any] = {}

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            # 从 -v <tmpdir>:/work:ro 参数反查 job_input.json
            vol_idx = cmd.index("-v") + 1
            host_dir = cmd[vol_idx].split(":", 1)[0]
            with open(os.path.join(host_dir, "job_input.json"), encoding="utf-8") as fh:
                captured_input.update(json.load(fh))
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")

        strat_src = """
from strategy_sdk import BaseStrategy

class Dummy(BaseStrategy):
    def on_bar(self, history, spec):
        return None
"""
        fake_risk = [{"ref_date": "2026-01-01", "release_time": 1700000000, "regime": "NORMAL"}]
        with mock.patch.object(runner.subprocess, "run", side_effect=fake_run):
            res = runner.execute_in_sandbox(
                strategy_source=strat_src,
                spec=_base_spec_dict(),
                bars=_make_bars(40),
                n_trials=17,
                global_risk_history=fake_risk,
            )

        self.assertTrue(res["audit_passed"])
        self.assertEqual(captured_input["initial_equity"], 100000.0)
        self.assertEqual(captured_input["l0_risk_gate_mode"], "scale_and_halt_crisis")
        self.assertEqual(captured_input["min_trades"], 30)
        self.assertEqual(captured_input["n_trials"], 17)
        self.assertEqual(captured_input["risk_history"], fake_risk)

    def test_evaluate_is_defaults_and_no_oos_metadata_leak(self) -> None:
        bars = _make_bars(500, step_sec=3600)
        captured_calls: list[dict[str, Any]] = []

        def fake_sandbox(**kwargs: Any) -> dict[str, Any]:
            captured_calls.append(kwargs)
            return {
                "audit_passed": True,
                "violations": [],
                "metrics": {"trades_count": 35, "sharpe_annual": 1.6, "deflated_sharpe_prob": 0.78},
            }

        server, thread, base_url = self._start_server()
        try:
            with (
                mock.patch.object(self.svc, "fetch_symbol_spec", return_value=_base_spec_dict()),
                mock.patch.object(self.svc, "fetch_market_bars", return_value=bars),
                mock.patch.object(self.svc, "fetch_global_risk_history", return_value=[]),
                mock.patch.object(self.svc, "execute_in_sandbox", side_effect=fake_sandbox),
            ):
                code, body = self._http_json(
                    f"{base_url}/evaluate/is",
                    method="POST",
                    payload={
                        "symbol": "XAUUSD",
                        "timeframe": "H1",
                        "strategy_source": "class S: pass",
                        "is_trials_count": 12,
                    },
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(code, 200)
        self.assertEqual(len(captured_calls), 1)
        self.assertEqual(captured_calls[0]["initial_equity"], 100000.0)
        self.assertEqual(captured_calls[0]["l0_risk_gate_mode"], "scale_and_halt_crisis")
        self.assertEqual(captured_calls[0]["n_trials"], 12)
        self.assertEqual(body["is_trials_count"], 12)
        self.assertEqual(body["effective_n_trials"], 12)
        for forbidden in ("oos_start_ts", "oos_end_ts", "oos_bars_count", "total_bars"):
            self.assertNotIn(forbidden, body["split_meta"])

    def test_evaluate_oos_pass_path_and_all_gate_rejection_reasons(self) -> None:
        bars = _make_bars(600, step_sec=3600)
        sandbox_calls: list[dict[str, Any]] = []

        def fake_sandbox_pass(**kwargs: Any) -> dict[str, Any]:
            sandbox_calls.append(kwargs)
            is_first = len(sandbox_calls) % 2 == 1
            if is_first:
                return {
                    "audit_passed": True,
                    "violations": [],
                    "metrics": {
                        "trades_count": 40,
                        "sharpe_annual": 2.0,
                        "max_drawdown_pct": 6.0,
                        "deflated_sharpe_prob": 0.92,
                        "execution_protocol": {"data_source_clock": "utc_epoch_seconds"},
                    },
                }
            return {
                "audit_passed": True,
                "violations": [],
                "metrics": {
                    "trades_count": 25,
                    "sharpe_annual": 1.3,
                    "max_drawdown_pct": 9.5,
                    "deflated_sharpe_prob": 0.72,
                    "execution_protocol": {"data_source_clock": "utc_epoch_seconds"},
                },
            }

        server, thread, base_url = self._start_server()
        try:
            with (
                mock.patch.object(self.svc, "fetch_symbol_spec", return_value=_base_spec_dict()),
                mock.patch.object(self.svc, "fetch_market_bars", return_value=bars),
                mock.patch.object(self.svc, "fetch_global_risk_history", return_value=[]),
                mock.patch.object(self.svc, "get_oos_counts", return_value=(1, 14)),
                mock.patch.object(self.svc, "execute_in_sandbox", side_effect=fake_sandbox_pass),
                mock.patch.object(self.svc, "_psql_query", return_value="99"),
            ):
                # total_trials=14 -> total_trials+1=15 > is_trials_count=3 => effective_n_trials=15
                code, body = self._http_json(
                    f"{base_url}/evaluate/oos",
                    method="POST",
                    payload={
                        "symbol": "XAUUSD",
                        "timeframe": "H1",
                        "strategy_id": "strat_beta",
                        "git_commit": "cafebabe",
                        "strategy_source": "class S: pass",
                        "is_trials_count": 3,
                        "l0_risk_gate_mode": "off",
                        "initial_equity": 50000.0,
                    },
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(code, 200)
        self.assertTrue(body["passed"])
        self.assertEqual(body["gate_reasons"], [])
        self.assertEqual(body["oos_eval_id"], 99)
        self.assertEqual(body["effective_n_trials"], 15)
        self.assertEqual(sandbox_calls[0]["initial_equity"], 50000.0)
        self.assertEqual(sandbox_calls[0]["l0_risk_gate_mode"], "off")
        self.assertEqual(sandbox_calls[0]["n_trials"], 15)
        self.assertEqual(sandbox_calls[1]["n_trials"], 15)

        # 直接验证 _evaluate_oos_gate 同时捕获所有失败维度
        policy = self.svc._build_gate_policy(72)
        passed, reasons, _ratio = self.svc._evaluate_oos_gate(
            {"trades_count": 10, "sharpe_annual": 1.0, "max_drawdown_pct": 4.0, "deflated_sharpe_prob": 0.6},
            {"trades_count": 8, "sharpe_annual": 0.2, "max_drawdown_pct": 18.5, "deflated_sharpe_prob": 0.2},
            policy,
        )
        self.assertFalse(passed)
        self.assertEqual(len(reasons), 5)

    def test_json_body_size_limit_negative_length_git_commit_validation_and_secret_redaction(self) -> None:
        bars = _make_bars(600, step_sec=3600)
        server, thread, base_url = self._start_server()
        host, port = server.server_address
        secret_gitea = "GITEA_SUPER_SECRET_TOKEN_12345"
        secret_frm = "FRM_SUPER_SECRET_TOKEN_67890"
        log_records: list[str] = []

        class _MemHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                log_records.append(record.getMessage())

        qlog = logging.getLogger("quant_backtest_service")
        mem_h = _MemHandler()
        qlog.addHandler(mem_h)
        try:
            # 1. 超过 2 MiB 的 JSON 请求体必须返回 413（仅发请求头即被立即拒绝，防止内存 DoS）
            conn = http.client.HTTPConnection(host, port, timeout=10)
            try:
                conn.putrequest("POST", "/evaluate/is")
                conn.putheader("Authorization", f"Bearer {self.auth_token}")
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(self.svc.MAX_JSON_BODY_BYTES + 16))
                conn.endheaders()
                resp_413 = conn.getresponse()
                body_413 = json.loads(resp_413.read().decode("utf-8"))
            finally:
                conn.close()
            self.assertEqual(resp_413.status, 413)
            self.assertIn("超限", body_413["detail"])

            # 2. 负 Content-Length 返回 400
            conn2 = http.client.HTTPConnection(host, port, timeout=10)
            try:
                conn2.putrequest("POST", "/evaluate/is")
                conn2.putheader("Authorization", f"Bearer {self.auth_token}")
                conn2.putheader("Content-Type", "application/json")
                conn2.putheader("Content-Length", "-5")
                conn2.endheaders()
                resp_neg = conn2.getresponse()
                body_neg = json.loads(resp_neg.read().decode("utf-8"))
            finally:
                conn2.close()
            self.assertEqual(resp_neg.status, 400)
            self.assertIn("负数", body_neg["detail"])

            # 3. /evaluate/oos 非法 git_commit 返回 400
            with (
                mock.patch.object(self.svc, "fetch_symbol_spec", return_value=_base_spec_dict()),
                mock.patch.object(self.svc, "fetch_market_bars", return_value=bars),
                mock.patch.object(self.svc, "fetch_global_risk_history", return_value=[]),
            ):
                for bad_commit in ("", "bad/commit", "bad commit", "a" * 65, "HEAD;rm -rf"):
                    code_c, body_c = self._http_json(
                        f"{base_url}/evaluate/oos",
                        method="POST",
                        payload={
                            "symbol": "XAUUSD",
                            "timeframe": "H1",
                            "strategy_id": "strat_git_check",
                            "git_commit": bad_commit,
                            "strategy_source": "class S: pass",
                        },
                    )
                    self.assertEqual(code_c, 400, f"git_commit={bad_commit!r} 应被拒绝")
                    self.assertIn("git_commit", body_c["detail"])

            # 4. 异常日志与客户端 detail 脱敏（绝不泄露任何已知 Token）
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "GITEA_TOKEN": secret_gitea,
                        "FRM_QUANT_SERVICE_TOKEN": secret_frm,
                    },
                    clear=False,
                ),
                mock.patch.object(
                    self.svc,
                    "fetch_symbol_spec",
                    side_effect=RuntimeError(
                        f"upstream err auth={self.auth_token} gitea={secret_gitea} frm={secret_frm}"
                    ),
                ),
            ):
                code_err, body_err = self._http_json(
                    f"{base_url}/evaluate/is",
                    method="POST",
                    payload={
                        "symbol": "XAUUSD",
                        "timeframe": "H1",
                        "strategy_source": "class S: pass",
                    },
                )
            self.assertEqual(code_err, 400)
            for sec in (self.auth_token, secret_gitea, secret_frm):
                self.assertNotIn(sec, body_err["detail"])
                self.assertFalse(any(sec in msg for msg in log_records), f"日志泄露明文凭据: {sec}")
            self.assertIn("[REDACTED]", body_err["detail"])
        finally:
            qlog.removeHandler(mem_h)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
