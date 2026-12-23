#!/usr/bin/env python3
"""P4 Task 7 单元测试：四大红蓝演练套件、>=99% 信号一致性校验器与 demo-live 硬门槛。"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DRILL_SCRIPT = REPO_ROOT / "p4_execution_engine" / "03_p4_drill_suite.py"


def _load_drill_module() -> types.ModuleType:
    if not DRILL_SCRIPT.is_file():
        raise FileNotFoundError(f"缺少演练脚本: {DRILL_SCRIPT}")
    spec = importlib.util.spec_from_file_location("p4_drill_suite_mod", DRILL_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSignalParityComparator(unittest.TestCase):
    """校验 compare_replay_vs_live_signals 阈值边界与 Fail-Closed 行为。"""

    def setUp(self) -> None:
        self.mod = _load_drill_module()

    def test_98_of_100_fails_and_99_of_100_passes(self) -> None:
        replay = [
            {
                "bar_time": 1_760_000_000 + i * 3600,
                "symbol": "XAUUSD-ECN",
                "timeframe": "H1",
                "direction": 1 if i % 2 == 0 else -1,
                "lots": 0.02,
            }
            for i in range(100)
        ]
        live_98 = [
            {
                "bar_time": row["bar_time"],
                "symbol": "XAUUSD-ECN",
                "timeframe": "H1",
                "target_direction": (-row["direction"] if idx in (10, 55) else row["direction"]),
                "target_lots": 0.02,
            }
            for idx, row in enumerate(replay)
        ]
        res_98 = self.mod.compare_replay_vs_live_signals(replay, live_98)
        self.assertEqual(res_98["total"], 100)
        self.assertEqual(res_98["matched"], 98)
        self.assertAlmostEqual(res_98["match_rate"], 0.98, places=6)
        self.assertFalse(res_98["passed"])
        self.assertEqual(len(res_98["mismatches"]), 2)

        live_99 = [
            {
                "bar_time": row["bar_time"],
                "symbol": "XAUUSD-ECN",
                "timeframe": "H1",
                "target_direction": (-row["direction"] if idx == 42 else row["direction"]),
                "target_lots": 0.02,
            }
            for idx, row in enumerate(replay)
        ]
        res_99 = self.mod.compare_replay_vs_live_signals(replay, live_99)
        self.assertEqual(res_99["total"], 100)
        self.assertEqual(res_99["matched"], 99)
        self.assertAlmostEqual(res_99["match_rate"], 0.99, places=6)
        self.assertTrue(res_99["passed"])
        self.assertEqual(len(res_99["mismatches"]), 1)

    def test_empty_inputs_and_missing_or_lot_mismatch_fail_closed(self) -> None:
        empty_res = self.mod.compare_replay_vs_live_signals([], [])
        self.assertEqual(empty_res["total"], 0)
        self.assertEqual(empty_res["match_rate"], 0.0)
        self.assertFalse(empty_res["passed"])

        replay = [
            {"bar_time": 1000, "symbol": "XAUUSD-ECN", "direction": 1, "lots": 0.02},
            {"bar_time": 2000, "symbol": "XAUUSD-ECN", "direction": -1, "lots": 0.03},
        ]
        live = [
            {"bar_time": 1000, "symbol": "XAUUSD-ECN", "target_direction": 1, "target_lots": 0.05},
            {"bar_time": 3000, "symbol": "XAUUSD-ECN", "target_direction": 1, "target_lots": 0.01},
        ]
        res = self.mod.compare_replay_vs_live_signals(replay, live)
        self.assertEqual(res["total"], 3)
        self.assertEqual(res["matched"], 0)
        self.assertFalse(res["passed"])
        self.assertEqual(len(res["mismatches"]), 3)


class TestLocalSimulationDrills(unittest.TestCase):
    """端到端运行 6 项离线全真闭环演练并验证无全局状态污染。"""

    def test_run_local_simulation_drills_all_six_pass_and_clean_env(self) -> None:
        mod = _load_drill_module()
        env_before = dict(os.environ)
        mods_before = {
            k: sys.modules.get(k) for k in ("MetaTrader5", "fastapi", "pydantic")
        }

        report = mod.run_local_simulation_drills()

        self.assertEqual(dict(os.environ), env_before)
        for key, prev in mods_before.items():
            self.assertIs(sys.modules.get(key), prev, f"sys.modules[{key!r}] 未恢复")

        self.assertTrue(report["all_passed"], f"演练未全通过: {json.dumps(report, ensure_ascii=False)}")
        self.assertEqual(report["summary"]["total"], 6)
        self.assertEqual(report["summary"]["passed"], 6)

        drills = report["drills"]
        expected_keys = (
            "drill_1_live_account_block",
            "drill_2_idempotent_10x_replay",
            "drill_3_l3_sl_3s_emergency_flatten",
            "drill_4_l1_risk_matrix_blocks",
            "drill_5_kill_switch_and_deadman",
            "drill_6_signal_parity_ge_99pct",
        )
        for key in expected_keys:
            self.assertIn(key, drills)
            self.assertTrue(drills[key]["passed"], f"{key} 失败: {drills[key]}")

        d1 = drills["drill_1_live_account_block"]["evidence"]
        self.assertEqual(d1["live_trade_mode_status"], 403)
        self.assertEqual(d1["wrong_login_status"], 403)
        self.assertGreaterEqual(d1["alert_count"], 2)
        self.assertEqual(d1["order_send_count"], 0)

        d2 = drills["drill_2_idempotent_10x_replay"]["evidence"]
        self.assertEqual(d2["sqlite_journal_mode"], "wal")
        self.assertEqual(d2["concurrent_attempts"], 10)
        self.assertEqual(d2["order_send_count"], 1)
        self.assertEqual(d2["fresh_filled_count"], 1)
        self.assertEqual(d2["conflict_or_replay_count"], 9)
        self.assertTrue(d2["terminal_replay_idempotent"])

        d3 = drills["drill_3_l3_sl_3s_emergency_flatten"]["evidence"]
        self.assertEqual(d3["status"], "EMERGENCY_CLOSED")
        self.assertEqual(d3["sl_attempts"], 2)
        self.assertTrue(d3["magic_locked"])
        self.assertGreaterEqual(d3["alert_count"], 1)
        self.assertLess(d3["elapsed_sec"], 3.0)

        d4 = drills["drill_4_l1_risk_matrix_blocks"]["evidence"]
        for check_name in (
            "daily_loss_blocked",
            "rate_limit_blocked",
            "rate_limit_magic_locked",
            "rollover_blocked",
            "weekend_blocked",
            "us_open_blocked",
            "macro_blocked",
            "spread_blocked",
        ):
            self.assertTrue(d4[check_name], f"L1 检查项失败: {check_name} -> {d4}")
        self.assertTrue(d4["all_pure_closes_allowed"])

        d5 = drills["drill_5_kill_switch_and_deadman"]["evidence"]
        self.assertEqual(d5["kill_switch_bridge_state"], "Frozen")
        self.assertEqual(d5["cancelled_orders"], 1)
        self.assertEqual(d5["closed_tickets"], [501, 502])
        self.assertTrue(d5["open_blocked_when_frozen"])
        self.assertTrue(d5["close_allowed_when_frozen"])
        self.assertTrue(d5["deadman_degraded_blocked_open"])
        self.assertTrue(d5["deadman_degraded_allowed_close"])
        self.assertTrue(d5["deadman_frozen_blocked_open"])
        self.assertTrue(d5["deadman_frozen_allowed_close"])

        d6 = drills["drill_6_signal_parity_ge_99pct"]["evidence"]
        self.assertGreaterEqual(d6["all_bars_parity"]["total"], 100)
        self.assertGreaterEqual(d6["all_bars_parity"]["match_rate"], 0.99)
        self.assertTrue(d6["all_bars_parity"]["passed"])
        self.assertGreaterEqual(d6["signal_bars_parity"]["total"], 5)
        self.assertGreaterEqual(d6["signal_bars_parity"]["match_rate"], 0.99)
        self.assertTrue(d6["signal_bars_parity"]["passed"])
        self.assertGreaterEqual(d6["backtest_trades_count"], 1)
        self.assertTrue(d6["trade_entry_parity"]["passed"])


class TestDemoLiveSafetyGatesAndCLI(unittest.TestCase):
    """验证 --mode demo-live 安全硬门槛与 --parity-only 模式。"""

    def test_demo_live_without_confirm_flag_exits_nonzero(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(DRILL_SCRIPT), "--mode", "demo-live"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--confirm-demo-1404139", proc.stderr + proc.stdout)

    def test_demo_live_aborts_immediately_on_non_demo_account(self) -> None:
        mod = _load_drill_module()
        calls: list[tuple[str, str]] = []

        def fake_http(method: str, url: str, _headers: dict[str, str], _body: bytes | None) -> tuple[int, dict[str, Any]]:
            calls.append((method, url))
            if url.endswith(":8704/health"):
                return 200, {"status": "ok"}
            if "/diagnose" in url:
                return 200, {"ok": True, "login": 1404139, "trade_mode": 2, "bridge_state": "Normal"}
            raise AssertionError(f"非 Demo 账号硬拒前严禁调用写接口: {method} {url}")

        env = {
            "BRIDGE_HMAC_SECRET": "r" * 64,
            "BRIDGE_EXEC_HMAC_SECRET": "e" * 64,
            "EXEC_AUTH_TOKEN": "t" * 32,
            "BRIDGE_URL": "http://127.0.0.1:8702",
            "EXEC_ENGINE_URL": "http://127.0.0.1:8704",
        }
        res = mod.run_demo_live_drills(confirm_demo=True, env=env, http_call=fake_http)
        self.assertFalse(res["all_passed"])
        self.assertEqual(res["abort_reason"], "DEMO_ACCOUNT_GUARD_FAILED")
        self.assertTrue(all(method == "GET" for method, _ in calls))

    def test_demo_live_parity_only_from_json_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            replay_path = Path(tmpdir) / "replay.json"
            live_path = Path(tmpdir) / "live.json"
            rows = [
                {"bar_time": 1_760_000_000 + i * 3600, "symbol": "XAUUSD-ECN", "direction": 1, "lots": 0.02}
                for i in range(100)
            ]
            replay_path.write_text(json.dumps(rows), encoding="utf-8")
            live_path.write_text(
                json.dumps(
                    [
                        {"bar_time": r["bar_time"], "symbol": r["symbol"], "target_direction": 1, "target_lots": 0.02}
                        for r in rows
                    ]
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    str(DRILL_SCRIPT),
                    "--mode",
                    "demo-live",
                    "--confirm-demo-1404139",
                    "--parity-only",
                    "--replay-json",
                    str(replay_path),
                    "--live-intents-json",
                    str(live_path),
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["all_passed"])
            self.assertEqual(payload["parity"]["match_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
