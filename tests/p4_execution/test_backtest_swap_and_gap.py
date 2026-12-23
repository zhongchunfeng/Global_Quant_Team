"""P4 Task 1 TDD 单元测试：回测引擎 Swap 隔夜掉期、周三 3 倍日切与跳空穿仓滑点模型。"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import pathlib
import sys
import tempfile
import types
import unittest
from datetime import datetime, timezone
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKTEST_DIR = REPO_ROOT / "p3_research_pipeline" / "backtest_engine"


def _load_bt_module(
    name: str,
    filename: str,
    extra_env: dict[str, str] | None = None,
) -> types.ModuleType:
    """独立加载回测目录模块并避免污染全局 sys.path 与环境变量。"""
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


def _utc_ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


def _base_spec_dict() -> dict[str, object]:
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
    }


def _write_temp_strategy(code: str) -> tuple[tempfile.TemporaryDirectory[str], str]:
    tmpdir = tempfile.TemporaryDirectory()
    path = pathlib.Path(tmpdir.name) / "tmp_strategy.py"
    path.write_text(code, encoding="utf-8")
    return tmpdir, str(path)


class TestBacktestSwapAndGap(unittest.TestCase):
    def setUp(self) -> None:
        self.sdk = _load_bt_module("strategy_sdk", "strategy_sdk.py")
        self.engine = _load_bt_module("test_p4_engine_core", "engine_core.py")

    def test_rollover_skips_weekend_and_applies_wednesday_triple(self) -> None:
        # 2026-01-09 为周五，2026-01-12 为周一；2026-01-07 为周三，2026-01-08 为周四
        fri_20 = _utc_ts(2026, 1, 9, 20)
        mon_01 = _utc_ts(2026, 1, 12, 1)
        self.assertEqual(self.engine.compute_rollover_multipliers(fri_20, mon_01, 21, 3), (1, 1))

        wed_20 = _utc_ts(2026, 1, 7, 20)
        thu_01 = _utc_ts(2026, 1, 8, 1)
        self.assertEqual(self.engine.compute_rollover_multipliers(wed_20, thu_01, 21, 3), (1, 3))

        sat_01 = _utc_ts(2026, 1, 10, 1)
        sun_23 = _utc_ts(2026, 1, 11, 23)
        self.assertEqual(self.engine.compute_rollover_multipliers(sat_01, sun_23, 21, 3), (0, 0))

        # 左开右闭：周三 21:00 -> 周四 21:00 仅计周四日切
        wed_21 = _utc_ts(2026, 1, 7, 21)
        thu_21 = _utc_ts(2026, 1, 8, 21)
        self.assertEqual(self.engine.compute_rollover_multipliers(wed_21, thu_21, 21, 3), (1, 1))

        # 完整一周：周一 20:00 -> 下周一 20:00（5 个工作日日切，含周三 3 倍 => 1+1+3+1+1 = 7）
        mon_prev_20 = _utc_ts(2026, 1, 5, 20)
        mon_next_20 = _utc_ts(2026, 1, 12, 20)
        self.assertEqual(self.engine.compute_rollover_multipliers(mon_prev_20, mon_next_20, 21, 3), (5, 7))

        # 非正向时间区间返回 (0, 0)
        self.assertEqual(self.engine.compute_rollover_multipliers(thu_01, wed_20, 21, 3), (0, 0))

        # 非法 rollover_hour_utc 抛出 ValueError
        with self.assertRaises(ValueError):
            self.engine.compute_rollover_multipliers(wed_20, thu_01, 24, 3)

    def test_swap_mode_points_and_interest_and_unknown_fail_closed(self) -> None:
        base = _base_spec_dict()

        spec_disabled = self.sdk.SymbolSpec(**base, swap_long=-50.0, swap_short=20.0, swap_mode=0)
        self.assertEqual(self.engine.calc_swap_usd(1, 0.5, 2600.0, spec_disabled, 3), (0.0, False))

        spec_points = self.sdk.SymbolSpec(**base, swap_long=-25.0, swap_short=10.0, swap_mode=1)
        swap_long_usd, fb_long = self.engine.calc_swap_usd(1, 0.1, 2600.0, spec_points, 3)
        self.assertFalse(fb_long)
        self.assertAlmostEqual(swap_long_usd, -7.5, places=6)

        swap_short_usd, fb_short = self.engine.calc_swap_usd(-1, 0.2, 2600.0, spec_points, 1)
        self.assertFalse(fb_short)
        self.assertAlmostEqual(swap_short_usd, 2.0, places=6)

        spec_currency = self.sdk.SymbolSpec(**base, swap_long=-12.5, swap_short=4.0, swap_mode=2)
        swap_cur_usd, fb_cur = self.engine.calc_swap_usd(1, 0.2, 2600.0, spec_currency, 3)
        self.assertFalse(fb_cur)
        self.assertAlmostEqual(swap_cur_usd, -7.5, places=6)

        # 年化百分比 / 360：2000 * 100 * 1.0 * (-3.6 / 100) / 360 = -20.0
        for mode in (5, 6):
            spec_int = self.sdk.SymbolSpec(**base, swap_long=-3.6, swap_short=1.8, swap_mode=mode)
            swap_int_usd, fb_int = self.engine.calc_swap_usd(1, 1.0, 2000.0, spec_int, 1)
            self.assertFalse(fb_int)
            self.assertAlmostEqual(swap_int_usd, -20.0, places=6)

        # 未知模式 Fail-Closed：即使配置为正数也必须给出负向保守惩罚并标记 fallback=True
        spec_unknown = self.sdk.SymbolSpec(**base, swap_long=10.0, swap_short=-10.0, swap_mode=99)
        pen_pos, fb_pos = self.engine.calc_swap_usd(1, 0.2, 2600.0, spec_unknown, 3)
        self.assertTrue(fb_pos)
        self.assertLess(pen_pos, 0.0)
        self.assertAlmostEqual(pen_pos, -6.0, places=6)

        spec_unknown_zero = self.sdk.SymbolSpec(**base, swap_long=0.0, swap_short=0.0, swap_mode=99)
        pen_zero, fb_zero = self.engine.calc_swap_usd(1, 0.2, 2600.0, spec_unknown_zero, 2)
        self.assertTrue(fb_zero)
        self.assertAlmostEqual(pen_zero, -0.4, places=6)

    def test_gap_stop_loss_fills_at_bar_open_with_2x_slippage(self) -> None:
        # 构造 32 根 H1 K 线：第 24 根在周五 UTC 20:00 收盘后发出多单信号，
        # 第 25 根周五 UTC 21:00 开盘成交（entry_exec = 2605.0 + 0.10 = 2605.10, sl = 2600.0），
        # 第 26 根跨周末到周一 UTC 01:00 跳空低开 2580.0。
        start_ts = _utc_ts(2026, 1, 8, 20)
        bars: list[dict[str, object]] = []
        for i in range(26):
            ts = start_ts + i * 3600
            bars.append({
                "time": ts,
                "open": 2605.0,
                "high": 2607.0,
                "low": 2603.0,
                "close": 2605.0,
                "tick_volume": 500,
                "spread": 0,
            })
        # 周一跳空低开 2580.0
        mon_ts = _utc_ts(2026, 1, 12, 1)
        for j in range(6):
            bars.append({
                "time": mon_ts + j * 3600,
                "open": 2580.0,
                "high": 2584.0,
                "low": 2578.0,
                "close": 2582.0,
                "tick_volume": 500,
                "spread": 0,
            })

        prev_bar = self.sdk.Bar(**bars[25])
        gap_bar = self.sdk.Bar(**bars[26])
        normal_bar = self.sdk.Bar(**bars[24])
        spec = self.sdk.SymbolSpec(**_base_spec_dict())
        self.assertTrue(self.engine.is_gap_bar(prev_bar, gap_bar, 3600, spec))
        self.assertFalse(self.engine.is_gap_bar(normal_bar, prev_bar, 3600, spec))

        strategy_code = """
from strategy_sdk import BaseStrategy, Signal

class EnterOnceLong(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) == 25:
            return Signal(direction=1, stop_loss_points=510.0, take_profit_points=2000.0, risk_fraction=0.005)
        return None
"""
        tmpdir, strat_path = _write_temp_strategy(strategy_code)
        try:
            result = self.engine.run_backtest({
                "strategy_file": strat_path,
                "spec": _base_spec_dict(),
                "bars": bars,
                "initial_equity": 10000.0,
                "n_trials": 1,
                "min_trades": 1,
                "include_trades": True,
            })
        finally:
            tmpdir.cleanup()

        self.assertGreaterEqual(result["gap_stop_count"], 1)
        self.assertEqual(result["trades_count"], 1)
        trade = result["trades"][0]
        self.assertEqual(trade["reason"], "stop_loss_gap")
        self.assertAlmostEqual(trade["exit_price_raw"], 2580.0, places=4)

        # 验证 2× 滑点：spread=0, slippage=0.10, lots 向下取整后：
        # risk=50, sl=510*1=510 => floor(50/510/0.01)*0.01 = 0.09 lots
        lots = trade["lots"]
        self.assertAlmostEqual(lots, 0.09, places=4)
        # 毛亏 = (2580 - 2605) * 100 * 0.09 = -225.0
        # 开仓滑点 = 0.10 * 100 * 0.09 = 0.90；平仓 2× 滑点 = 0.20 * 100 * 0.09 = 1.80
        # 常规点差滑点 = 0.90 + 0.90 = 1.80；额外跳空滑点 = 0.90
        self.assertAlmostEqual(trade["gross_usd"], -225.0, places=2)
        self.assertAlmostEqual(result["spread_slippage_cost_usd"], 1.80, places=2)
        self.assertAlmostEqual(result["gap_slippage_cost_usd"], 0.90, places=2)
        self.assertAlmostEqual(trade["net_usd"], -227.70, places=2)

    def test_equity_accounting_identity_with_swap_and_gap(self) -> None:
        # 构造跨周三 3 倍掉期 + 周末跳空穿仓 SL + 周一跳空 TP 的完整样本
        start_ts = _utc_ts(2026, 1, 7, 15)  # 周三 UTC 15:00
        bars: list[dict[str, object]] = []
        # 周三 15:00..23:00 共 9 根 + 周四 00:00..23:00 共 24 根 + 周五 00:00..20:00 共 21 根
        cur_ts = start_ts
        fri_20 = _utc_ts(2026, 1, 9, 20)
        while cur_ts <= fri_20:
            bars.append({
                "time": cur_ts,
                "open": 2600.0,
                "high": 2602.0,
                "low": 2598.0,
                "close": 2600.0,
                "tick_volume": 1000,
                "spread": 10,
            })
            cur_ts += 3600
        # 跳空低开穿过 SL（同时可触发空头跳空 TP 测试）
        mon_01 = _utc_ts(2026, 1, 12, 1)
        for j in range(10):
            bars.append({
                "time": mon_01 + j * 3600,
                "open": 2580.0,
                "high": 2583.0,
                "low": 2578.0,
                "close": 2581.0,
                "tick_volume": 1000,
                "spread": 10,
            })

        # 场景 A：多头持仓跨周三(3x)+周四(1x)+周五(1x) = 3晚/mult=5，负 swap 净支出 + 跳空 SL
        strat_long = """
from strategy_sdk import BaseStrategy, Signal

class HoldLongThroughWeekend(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) == 2:
            return Signal(direction=1, stop_loss_points=500.0, take_profit_points=2000.0, risk_fraction=0.005)
        return None
"""
        tmpdir_l, path_l = _write_temp_strategy(strat_long)
        # 场景 B：空头持仓跨周末，正 swap 净赚息 + 周一跳空低开直接击穿 TP
        strat_short = """
from strategy_sdk import BaseStrategy, Signal

class HoldShortToGapTP(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) == 2:
            return Signal(direction=-1, stop_loss_points=500.0, take_profit_points=1000.0, risk_fraction=0.005)
        return None
"""
        tmpdir_s, path_s = _write_temp_strategy(strat_short)
        try:
            spec_neg = dict(_base_spec_dict(), swap_long=-20.0, swap_short=15.0, swap_mode=1, swap_rollover3days=3)
            res_neg = self.engine.run_backtest({
                "strategy_file": path_l,
                "spec": spec_neg,
                "bars": bars,
                "initial_equity": 10000.0,
                "n_trials": 1,
                "min_trades": 1,
            })

            res_pos = self.engine.run_backtest({
                "strategy_file": path_s,
                "spec": spec_neg,
                "bars": bars,
                "initial_equity": 10000.0,
                "n_trials": 1,
                "min_trades": 1,
                "include_trades": True,
            })

            spec_unk = dict(_base_spec_dict(), swap_long=5.0, swap_short=5.0, swap_mode=99, swap_rollover3days=3)
            res_unk = self.engine.run_backtest({
                "strategy_file": path_l,
                "spec": spec_unk,
                "bars": bars,
                "initial_equity": 10000.0,
                "n_trials": 1,
                "min_trades": 1,
            })
        finally:
            tmpdir_l.cleanup()
            tmpdir_s.cleanup()

        # 负 swap 场景断言
        self.assertGreater(res_neg["rollover_nights"], 0)
        self.assertGreater(res_neg["swap_cost_usd"], 0.0)
        self.assertGreaterEqual(res_neg["gap_stop_count"], 1)
        self.assertEqual(res_neg["swap_warnings"], [])
        self.assertLessEqual(
            abs(
                res_neg["total_cost_usd"]
                - (
                    res_neg["spread_slippage_cost_usd"]
                    + res_neg["gap_slippage_cost_usd"]
                    + res_neg["swap_cost_usd"]
                )
            ),
            0.02,
        )
        self.assertLessEqual(
            abs((res_neg["initial_equity"] + res_neg["gross_profit"] - res_neg["total_cost_usd"]) - res_neg["final_equity"]),
            0.02,
        )

        # 正 swap + 跳空 TP 场景断言
        self.assertLess(res_pos["swap_cost_usd"], 0.0)
        self.assertEqual(res_pos["trades"][0]["reason"], "take_profit_gap")
        self.assertAlmostEqual(res_pos["trades"][0]["exit_price_raw"], 2580.0, places=4)
        self.assertLessEqual(
            abs((res_pos["initial_equity"] + res_pos["gross_profit"] - res_pos["total_cost_usd"]) - res_pos["final_equity"]),
            0.02,
        )

        # 未知 swap_mode 告警与 Fail-Closed 惩罚断言
        self.assertTrue(res_unk["swap_warnings"])
        self.assertGreater(res_unk["swap_cost_usd"], 0.0)
        self.assertLessEqual(
            abs((res_unk["initial_equity"] + res_unk["gross_profit"] - res_unk["total_cost_usd"]) - res_unk["final_equity"]),
            0.02,
        )

    def test_legacy_symbol_spec_without_swap_fields_remains_compatible(self) -> None:
        legacy_spec_dict = _base_spec_dict()
        legacy_spec_dict.pop("asset_class")
        legacy_spec = self.sdk.SymbolSpec(**legacy_spec_dict)
        self.assertEqual(legacy_spec.swap_long, 0.0)
        self.assertEqual(legacy_spec.swap_short, 0.0)
        self.assertEqual(legacy_spec.swap_mode, 0)
        self.assertEqual(legacy_spec.swap_rollover3days, 3)

        base_ts = _utc_ts(2026, 1, 5, 0)
        bars = [
            {
                "time": base_ts + i * 86400,
                "open": 2500.0 + i,
                "high": 2505.0 + i,
                "low": 2498.0 + i,
                "close": 2501.0 + i,
                "tick_volume": 800,
                "spread": 10,
            }
            for i in range(35)
        ]
        strategy_code = """
from strategy_sdk import BaseStrategy, Signal

class LegacyStrat(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) == 5:
            return Signal(direction=1, stop_loss_points=300.0, take_profit_points=600.0, risk_fraction=0.005)
        return None
"""
        tmpdir, strat_path = _write_temp_strategy(strategy_code)
        try:
            result = self.engine.run_backtest({
                "strategy_file": strat_path,
                "spec": legacy_spec_dict,
                "bars": bars,
                "initial_equity": 10000.0,
                "n_trials": 1,
                "min_trades": 1,
            })
        finally:
            tmpdir.cleanup()

        self.assertEqual(result["swap_cost_usd"], 0.0)
        self.assertEqual(result["swap_warnings"], [])
        self.assertLessEqual(
            abs((result["initial_equity"] + result["gross_profit"] - result["total_cost_usd"]) - result["final_equity"]),
            0.02,
        )

    def _load_oos_service_isolated(self, log_dir: str) -> tuple[types.ModuleType, list[logging.Handler]]:
        qlog = logging.getLogger("quant_backtest_service")
        before = list(qlog.handlers)
        mod = _load_bt_module(
            "test_p4_oos_service",
            "oos_backtest_service.py",
            extra_env={"BACKTEST_LOG_DIR": log_dir},
        )
        added = [h for h in qlog.handlers if h not in before]
        return mod, added

    @staticmethod
    def _cleanup_oos_handlers(handlers: list[logging.Handler]) -> None:
        qlog = logging.getLogger("quant_backtest_service")
        for h in handlers:
            qlog.removeHandler(h)
            h.close()

    def test_fetch_symbol_spec_sql_selects_swap_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            oos_service, added_handlers = self._load_oos_service_isolated(tmp)
            try:
                captured: list[str] = []
                fake_row = dict(_base_spec_dict(), swap_long=-18.5, swap_short=6.2, swap_mode=1, swap_rollover3days=3)

                def fake_psql(sql: str, psql_vars: dict[str, str] | None = None) -> str:
                    captured.append(sql)
                    return json.dumps(fake_row)

                with mock.patch.object(oos_service, "_psql_query", side_effect=fake_psql):
                    spec = oos_service.fetch_symbol_spec("XAUUSD")
            finally:
                self._cleanup_oos_handlers(added_handlers)

        self.assertEqual(len(captured), 1)
        sql = captured[0]
        self.assertIn("COALESCE(swap_long, 0)::float8 AS swap_long", sql)
        self.assertIn("COALESCE(swap_short, 0)::float8 AS swap_short", sql)
        self.assertIn("COALESCE(swap_mode, 0) AS swap_mode", sql)
        self.assertIn("COALESCE(swap_rollover3days, 3) AS swap_rollover3days", sql)
        self.assertEqual(spec["swap_mode"], 1)

    def test_reverse_on_gap_bar_does_not_flag_new_position_as_gap_stop(self) -> None:
        start_ts = _utc_ts(2026, 1, 8, 20)
        bars: list[dict[str, object]] = [
            {
                "time": start_ts + i * 3600,
                "open": 2600.0,
                "high": 2602.0,
                "low": 2598.0,
                "close": 2600.0,
                "tick_volume": 500,
                "spread": 0,
            }
            for i in range(26)
        ]
        # 周一跳空低开至 2580.0 且点差扩大至 40（半点差 0.20 + 滑点 0.10 = 0.30），
        # 新空单 entry_exec = 2579.70, sl = 2579.90 < bar.open(2580.0)；
        # 若误沿用旧 carried_over=True，新空单会在开仓同柱被误判为 stop_loss_gap。
        mon_ts = _utc_ts(2026, 1, 12, 1)
        bars.append({
            "time": mon_ts,
            "open": 2580.0,
            "high": 2590.0,
            "low": 2579.0,
            "close": 2585.0,
            "tick_volume": 500,
            "spread": 40,
        })
        for j in range(1, 6):
            bars.append({
                "time": mon_ts + j * 3600,
                "open": 2585.0,
                "high": 2586.0,
                "low": 2583.0,
                "close": 2584.0,
                "tick_volume": 500,
                "spread": 0,
            })

        strategy_code = """
from strategy_sdk import BaseStrategy, Signal

class ReverseOnGap(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) == 20:
            return Signal(direction=1, stop_loss_points=5000.0, take_profit_points=0.0, risk_fraction=0.005)
        if len(history) == 26:
            return Signal(direction=-1, stop_loss_points=20.0, take_profit_points=0.0, risk_fraction=0.005)
        return None
"""
        tmpdir, strat_path = _write_temp_strategy(strategy_code)
        try:
            res = self.engine.run_backtest({
                "strategy_file": strat_path,
                "spec": _base_spec_dict(),
                "bars": bars,
                "initial_equity": 10000.0,
                "n_trials": 1,
                "min_trades": 1,
                "include_trades": True,
            })
        finally:
            tmpdir.cleanup()

        self.assertEqual(res["gap_stop_count"], 0)
        self.assertEqual(res["gap_slippage_cost_usd"], 0.0)
        reasons = [t["reason"] for t in res["trades"]]
        self.assertEqual(reasons, ["reverse", "stop_loss"])
        self.assertEqual(res["trades"][1]["gap_slippage_usd"], 0.0)

    def test_gap_stop_loss_takes_priority_over_pending_signal_and_covers_short_gap_sl(self) -> None:
        start_ts = _utc_ts(2026, 1, 8, 20)
        base_bars: list[dict[str, object]] = [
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
                "open": 2625.0,
                "high": 2627.0,
                "low": 2623.0,
                "close": 2624.0,
                "tick_volume": 500,
                "spread": 0,
            }
            for j in range(6)
        ]

        strat_exit = """
from strategy_sdk import BaseStrategy, Signal

class ExitOnGap(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) == 20:
            return Signal(direction=1, stop_loss_points=510.0, take_profit_points=0.0, risk_fraction=0.005)
        if len(history) == 26:
            return Signal(direction=0, stop_loss_points=0.0, reason="signal_exit")
        return None
"""
        strat_rev = """
from strategy_sdk import BaseStrategy, Signal

class ReverseOnSlGap(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) == 20:
            return Signal(direction=1, stop_loss_points=510.0, take_profit_points=0.0, risk_fraction=0.005)
        if len(history) == 26:
            return Signal(direction=-1, stop_loss_points=500.0, take_profit_points=0.0, risk_fraction=0.005)
        return None
"""
        strat_short = """
from strategy_sdk import BaseStrategy, Signal

class ShortGapSl(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) == 20:
            return Signal(direction=-1, stop_loss_points=510.0, take_profit_points=0.0, risk_fraction=0.005)
        return None
"""
        d1, p1 = _write_temp_strategy(strat_exit)
        d2, p2 = _write_temp_strategy(strat_rev)
        d3, p3 = _write_temp_strategy(strat_short)
        try:
            res_exit = self.engine.run_backtest({
                "strategy_file": p1,
                "spec": _base_spec_dict(),
                "bars": bars_down,
                "initial_equity": 10000.0,
                "n_trials": 1,
                "min_trades": 1,
                "include_trades": True,
            })
            res_rev = self.engine.run_backtest({
                "strategy_file": p2,
                "spec": _base_spec_dict(),
                "bars": bars_down,
                "initial_equity": 10000.0,
                "n_trials": 1,
                "min_trades": 1,
                "include_trades": True,
            })
            res_short = self.engine.run_backtest({
                "strategy_file": p3,
                "spec": _base_spec_dict(),
                "bars": bars_up,
                "initial_equity": 10000.0,
                "n_trials": 1,
                "min_trades": 1,
                "include_trades": True,
            })
        finally:
            d1.cleanup()
            d2.cleanup()
            d3.cleanup()

        # 子场景 A：signal_exit 遇到跳空穿仓 SL，必须优先按 stop_loss_gap（2× 滑点）结算
        self.assertEqual(res_exit["gap_stop_count"], 1)
        self.assertEqual(res_exit["trades_count"], 1)
        self.assertEqual(res_exit["trades"][0]["reason"], "stop_loss_gap")
        self.assertAlmostEqual(res_exit["trades"][0]["exit_price_raw"], 2580.0, places=4)
        self.assertGreater(res_exit["gap_slippage_cost_usd"], 0.0)

        # 子场景 B：reverse 遇到跳空穿仓 SL，老多单先 stop_loss_gap，新空单正常继续持有至收盘强平
        self.assertEqual(res_rev["gap_stop_count"], 1)
        self.assertEqual([t["reason"] for t in res_rev["trades"]], ["stop_loss_gap", "end_of_test"])
        self.assertGreater(res_rev["trades"][0]["gap_slippage_usd"], 0.0)
        self.assertEqual(res_rev["trades"][1]["gap_slippage_usd"], 0.0)

        # 子场景 C：空头隔夜跳空高开穿仓 SL，触发 stop_loss_gap 与 2× 滑点
        self.assertEqual(res_short["gap_stop_count"], 1)
        self.assertEqual(res_short["trades"][0]["reason"], "stop_loss_gap")
        self.assertAlmostEqual(res_short["trades"][0]["exit_price_raw"], 2625.0, places=4)
        self.assertGreater(res_short["gap_slippage_cost_usd"], 0.0)

    def test_default_result_and_log_oos_eval_strip_trades(self) -> None:
        import base64

        base_ts = _utc_ts(2026, 1, 5, 0)
        bars = [
            {
                "time": base_ts + i * 86400,
                "open": 2500.0 + i,
                "high": 2505.0 + i,
                "low": 2498.0 + i,
                "close": 2501.0 + i,
                "tick_volume": 800,
                "spread": 10,
            }
            for i in range(35)
        ]
        strategy_code = """
from strategy_sdk import BaseStrategy, Signal

class SimpleTrade(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) == 5:
            return Signal(direction=1, stop_loss_points=300.0, take_profit_points=600.0, risk_fraction=0.005)
        return None
"""
        tmpdir, strat_path = _write_temp_strategy(strategy_code)
        try:
            default_res = self.engine.run_backtest({
                "strategy_file": strat_path,
                "spec": _base_spec_dict(),
                "bars": bars,
                "initial_equity": 10000.0,
                "n_trials": 1,
                "min_trades": 1,
            })
            with_trades = self.engine.run_backtest({
                "strategy_file": strat_path,
                "spec": _base_spec_dict(),
                "bars": bars,
                "initial_equity": 10000.0,
                "n_trials": 1,
                "min_trades": 1,
                "include_trades": True,
            })
        finally:
            tmpdir.cleanup()

        self.assertNotIn("trades", default_res)
        self.assertIn("trades", with_trades)
        self.assertEqual(default_res["trades_count"], len(with_trades["trades"]))

        with tempfile.TemporaryDirectory() as tmp:
            oos_service, added_handlers = self._load_oos_service_isolated(tmp)
            try:
                captured_vars: list[dict[str, str]] = []

                def fake_psql(sql: str, psql_vars: dict[str, str] | None = None) -> str:
                    if psql_vars:
                        captured_vars.append(psql_vars)
                    return ""

                raw_detail = {
                    "stage": "OOS_GATE",
                    "trades": [{"reason": "stop_loss"}],
                    "is_metrics": {"sharpe_annual": 1.2, "trades": [{"reason": "take_profit"}]},
                    "oos_metrics": {"sharpe_annual": 0.9, "trades": [{"reason": "stop_loss_gap"}]},
                }
                with mock.patch.object(oos_service, "_psql_query", side_effect=fake_psql):
                    oos_service.log_oos_eval("strat_x", "abc123", 1.2, 0.9, 0.75, 0.8, True, raw_detail)
            finally:
                self._cleanup_oos_handlers(added_handlers)

        self.assertEqual(len(captured_vars), 1)
        stored = json.loads(base64.b64decode(captured_vars[0]["detail_b64"]).decode("utf-8"))
        self.assertNotIn("trades", stored)
        self.assertNotIn("trades", stored["is_metrics"])
        self.assertNotIn("trades", stored["oos_metrics"])
        self.assertEqual(stored["is_metrics"]["sharpe_annual"], 1.2)
        self.assertEqual(stored["oos_metrics"]["sharpe_annual"], 0.9)


if __name__ == "__main__":
    unittest.main()
