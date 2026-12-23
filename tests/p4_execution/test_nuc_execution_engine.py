#!/usr/bin/env python3
"""P4 Task 4 单元测试：NUC :8704 同源信号执行引擎、L0/L2 组合风控、写签名与三向对账。"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import sys
import threading
import unittest
from unittest import mock
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
EXEC_DIR = REPO_ROOT / "p4_execution_engine"
BT_DIR = REPO_ROOT / "p3_research_pipeline" / "backtest_engine"

for p in (str(EXEC_DIR), str(BT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import eval_latest_signal  # noqa: E402
import nuc_execution_engine as eng  # noqa: E402


SAMPLE_STRATEGY_SOURCE = """
from strategy_sdk import BaseStrategy, Signal

class DemoCrossStrategy(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) < 2:
            return None
        last = history[-1]
        direction = int(self.params.get("direction", 1))
        if direction == 0:
            return Signal(direction=0, stop_loss_points=0.0, reason="flat_exit")
        sl_pts = float(self.params.get("sl_points", 250.0))
        tp_pts = float(self.params.get("tp_points", 500.0))
        rf = float(self.params.get("risk_fraction", 0.005))
        return Signal(
            direction=direction,
            stop_loss_points=sl_pts,
            take_profit_points=tp_pts,
            risk_fraction=rf,
            reason=f"close={last.close:.2f}_swap3={spec.swap_rollover3days}",
        )
"""

MALICIOUS_STRATEGY_SOURCE = """
import os
from strategy_sdk import BaseStrategy
class Evil(BaseStrategy):
    def on_bar(self, history, spec):
        os.system("id")
        return None
"""


def _sample_spec(
    symbol: str = "XAUUSD-ECN",
    asset_class: str = "METAL",
    status: str = "paper_demo",
    blackout_tags: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "asset_class": asset_class,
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
        "swap_long": -12.5,
        "swap_short": 4.2,
        "swap_mode": 1,
        "swap_rollover3days": 3,
        "blackout_tags": blackout_tags if blackout_tags is not None else ["USD_MACRO", "DAILY_ROLLOVER", "WEEKEND_GAP"],
        "status": status,
    }


def _sample_bars(count: int = 5, start_ts: int = 1_760_000_000, step: int = 3600) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for i in range(count):
        base = 2650.0 + i * 1.5
        rows.append(
            {
                "time": start_ts + i * step,
                "open": base,
                "high": base + 2.0,
                "low": base - 1.0,
                "close": base + 1.0,
                "tick_volume": 100 + i * 10,
                "spread": 18,
            }
        )
    return rows


def _make_gate_artifact(
    source: str,
    *,
    hitl_approved: bool = True,
    defense_line: str = "HITL_HUMAN",
    hitl_status: str = "approved_by_human",
    source_sha256: str | None = None,
    git_commit: str = "abc123def456",
    file_path: str = "strategies/demo_xau.py",
    backtest_max_dd_pct: float = 2.0,
) -> dict[str, Any]:
    digest = source_sha256 if source_sha256 is not None else hashlib.sha256(source.encode("utf-8")).hexdigest()
    return {
        "strategy_id": "xau_demo_v1",
        "stage": "G4",
        "kind": "g4_promotion_bundle",
        "git_commit": git_commit,
        "author": "cio",
        "payload": {
            "file_path": file_path,
            "source_sha256": digest,
            "defense_line": defense_line if hitl_approved else "L1_RESEARCH",
            "hitl_status": hitl_status if hitl_approved else "pending_human",
            "hitl_approved": hitl_approved,
            "params": {"direction": 1, "sl_points": 250.0, "tp_points": 500.0, "risk_fraction": 0.005},
            "timeframe": "H1",
            "symbol": "XAUUSD-ECN",
            "backtest_max_dd_pct": backtest_max_dd_pct,
        },
    }


class FakePG:
    """记录全部 SQL 并在内存模拟查询结果的假 PG 执行器。"""

    def __init__(self) -> None:
        self.sql_log: list[tuple[str, dict[str, str] | None]] = []
        self.strategy: dict[str, Any] = {
            "strategy_id": "xau_demo_v1",
            "magic": 41001,
            "symbols": ["XAUUSD-ECN"],
            "stage": "G5",
            "version": 1,
            "capital_cap": 10000.0,
            "kill_criteria": {"backtest_max_dd_pct": 2.0},
        }
        self.gate_artifact: dict[str, Any] | None = _make_gate_artifact(SAMPLE_STRATEGY_SOURCE)
        self.hitl_signoff: dict[str, Any] | None = {
            "id": 101,
            "trace_id": "hitl-tr-1",
            "ref_id": "xau_demo_v1",
            "actor": "human_cio",
            "defense_line": "HITL_HUMAN",
            "hitl_status": "approved_by_human",
            "veto_flag": False,
            "ts": "2026-12-22T10:00:00Z",
        }
        self.symbol_spec: dict[str, Any] = _sample_spec()
        self.bars: list[dict[str, Any]] = _sample_bars(count=5, start_ts=1_760_000_000, step=3600)
        self.pg_risk_row: dict[str, Any] | None = {
            "ref_date": "2026-12-22",
            "release_time": 1_760_000_000,
            "regime": "NORMAL",
            "composite_stress_score": 25.0,
            "stress_slope_5d": 0.5,
            "global_position_scale": 1.0,
            "bucket_scales": {"COMMODITY": 1.0, "US_EQUITY": 1.0, "FX": 1.0},
        }
        self.portfolio_state: dict[str, Any] | None = {
            "scope_key": "PORTFOLIO",
            "hwm_equity": 10000.0,
            "day_start_equity": 10000.0,
            "day_anchor_date": "2026-12-23",
            "current_dd_pct": 0.0,
            "status": "ACTIVE",
            "reason": "",
        }
        self.strategy_state: dict[str, Any] | None = {
            "scope_key": "STRAT:xau_demo_v1",
            "hwm_equity": 10000.0,
            "day_start_equity": 10000.0,
            "day_anchor_date": "2026-12-23",
            "current_dd_pct": 0.0,
            "status": "ACTIVE",
            "reason": "",
        }
        self.open_exposures: list[dict[str, Any]] = []
        self.all_symbols: list[dict[str, Any]] = [self.symbol_spec]
        self.microstructure_rows: list[dict[str, Any]] = [
            {"symbol": "XAUUSD-ECN", "hour_utc": 10, "window_days": 30, "median_spread": 18.0, "p95_spread": 28.0}
        ]
        self.blackout_events: list[dict[str, Any]] = [
            {"event_id": "evt1", "symbol": "XAUUSD-ECN", "event_name": "NFP", "impact": "HIGH", "start_ts": 1_760_020_000, "end_ts": 1_760_023_600}
        ]
        self.expected_positions: list[dict[str, Any]] = []
        self.dangling_intents: list[dict[str, Any]] = []
        self.intent_price_map: list[dict[str, Any]] = []
        self.strategy_magic_map: list[dict[str, Any]] = [
            {"strategy_id": "xau_demo_v1", "magic": 41001, "stage": "G5", "symbol": "XAUUSD-ECN"}
        ]

    def query(self, sql: str, psql_vars: dict[str, str] | None = None) -> str:
        self.sql_log.append((sql, psql_vars))
        upper = sql.upper()
        if "SELECT /* STRATEGY */" in upper:
            return json.dumps(self.strategy) if self.strategy else ""
        if "SELECT /* GATE_ARTIFACT */" in upper:
            return json.dumps(self.gate_artifact) if self.gate_artifact else ""
        if "SELECT /* HITL_SIGNOFF */" in upper:
            return json.dumps(self.hitl_signoff) if self.hitl_signoff else ""
        if "SELECT /* SYMBOL_SPEC */" in upper:
            return json.dumps(self.symbol_spec) if self.symbol_spec else ""
        if "SELECT /* MARKET_BARS */" in upper:
            return json.dumps(self.bars)
        if "SELECT /* L0_LATEST */" in upper:
            return json.dumps(self.pg_risk_row) if self.pg_risk_row else ""
        if "SELECT /* L0_HISTORY */" in upper:
            return json.dumps([self.pg_risk_row] if self.pg_risk_row else [])
        if "SELECT /* RISK_STATE */" in upper:
            key = (psql_vars or {}).get("scope_key", "")
            if key == "PORTFOLIO":
                return json.dumps(self.portfolio_state) if self.portfolio_state else ""
            return json.dumps(self.strategy_state) if self.strategy_state else ""
        if "SELECT /* OPEN_EXPOSURES */" in upper:
            return json.dumps(self.open_exposures)
        if "SELECT /* SYNC_SYMBOLS */" in upper:
            return json.dumps(self.all_symbols)
        if "SELECT /* SYNC_MICRO */" in upper:
            return json.dumps(self.microstructure_rows)
        if "SELECT /* SYNC_BLACKOUT */" in upper:
            return json.dumps(self.blackout_events)
        if "SELECT /* REFRESH_MICROSTRUCTURE */" in upper or "INSERT INTO SYMBOL_MICROSTRUCTURE" in upper:
            return "12"
        if "SELECT /* EXPECTED_POSITIONS */" in upper:
            return json.dumps(self.expected_positions)
        if "SELECT /* DANGLING_INTENTS */" in upper:
            return json.dumps(self.dangling_intents)
        if "SELECT /* INTENT_PRICES */" in upper:
            return json.dumps(self.intent_price_map)
        if "SELECT /* STRATEGY_MAGIC_MAP */" in upper:
            return json.dumps(self.strategy_magic_map)
        if "SELECT /* ALL_SYMBOL_POINTS */" in upper:
            return json.dumps([{"symbol": s["symbol"], "point": s["point"]} for s in self.all_symbols])
        return "1"


class TestCoreHelpersAndEvaluator(unittest.TestCase):
    def test_filter_closed_bars_excludes_forming_bar(self) -> None:
        # start=1000, step=900 (M15): 柱 1000(收1900), 1900(收2800), 2800(收3700)
        bars = [
            {"time": 1000, "open": 1, "high": 2, "low": 1, "close": 1.5, "tick_volume": 10, "spread": 1},
            {"time": 2800, "open": 2, "high": 3, "low": 2, "close": 2.5, "tick_volume": 10, "spread": 1},
            {"time": 1900, "open": 1.5, "high": 2.5, "low": 1.5, "close": 2.0, "tick_volume": 10, "spread": 1},
        ]
        # now_ts = 2800: 1000+900<=2800, 1900+900<=2800, 2800+900>2800 (未收盘剔除)
        closed = eng.filter_closed_bars(bars, "M15", now_ts=2800)
        self.assertEqual([b["time"] for b in closed], [1000, 1900])

        # now_ts = 3699: 2800 仍差 1 秒才收盘
        closed2 = eng.filter_closed_bars(bars, "M15", now_ts=3699)
        self.assertEqual([b["time"] for b in closed2], [1000, 1900])

        # now_ts = 3700: 2800 恰好收盘
        closed3 = eng.filter_closed_bars(bars, "M15", now_ts=3700)
        self.assertEqual([b["time"] for b in closed3], [1000, 1900, 2800])

    def test_deterministic_intent_id_24_hex(self) -> None:
        id1 = eng.build_deterministic_intent_id("xau_demo_v1", 41001, "XAUUSD-ECN", "H1", 1760014400, "open", 1, 0.02)
        id2 = eng.build_deterministic_intent_id("xau_demo_v1", 41001, "XAUUSD-ECN", "H1", 1760014400, "open", 1, 0.02)
        id3 = eng.build_deterministic_intent_id("xau_demo_v1", 41001, "XAUUSD-ECN", "H1", 1760018000, "open", 1, 0.02)
        self.assertEqual(id1, id2)
        self.assertNotEqual(id1, id3)
        self.assertEqual(len(id1), 24)
        self.assertTrue(all(ch in "0123456789abcdef" for ch in id1))

    def test_eval_latest_signal_parity_and_ast_block(self) -> None:
        bars = _sample_bars(count=4, start_ts=1_760_000_000, step=3600)
        risk_history = [
            {
                "ref_date": "2026-12-22",
                "release_time": 1_759_999_000,
                "regime": "STRESS",
                "composite_stress_score": 68.0,
                "stress_slope_5d": 4.2,
                "global_position_scale": 0.5,
                "bucket_scales": {"COMMODITY": 0.5},
            }
        ]
        res = eval_latest_signal.evaluate_latest_signal(
            {
                "strategy_source": SAMPLE_STRATEGY_SOURCE,
                "spec": _sample_spec(),
                "bars": bars,
                "params": {"direction": 1, "sl_points": 250.0, "tp_points": 500.0, "risk_fraction": 0.005},
                "initial_equity": 10000.0,
                "risk_history": risk_history,
                "l0_risk_gate_mode": "scale_and_halt_crisis",
                "allow_local_fallback": True,
            }
        )
        self.assertTrue(res["audit_passed"])
        sig = res["signal"]
        self.assertIsNotNone(sig)
        self.assertEqual(sig["direction"], 1)
        self.assertEqual(sig["bar_time"], bars[-1]["time"])
        self.assertEqual(sig["expected_price"], bars[-1]["close"])
        self.assertIn("swap3=3", sig["reason"])
        # 10000 * 0.005 * 0.5 / (250 * 1.0) = 0.10 lot
        self.assertAlmostEqual(res["effective_risk_fraction"], 0.0025, places=6)
        self.assertAlmostEqual(res["suggested_lots"], 0.10, places=4)

        # AST 审计拒绝危险代码
        bad = eval_latest_signal.evaluate_latest_signal(
            {
                "strategy_source": MALICIOUS_STRATEGY_SOURCE,
                "spec": _sample_spec(),
                "bars": bars,
                "allow_local_fallback": True,
            }
        )
        self.assertFalse(bad["audit_passed"])
        self.assertIsNone(bad["signal"])
        self.assertTrue(len(bad["violations"]) > 0)

    def test_hmac_signing_uses_exec_secret_only_and_exact_payload(self) -> None:
        exec_secret = b"exec-only-secret-0123456789"
        body = b'{"intent_id":"abc"}'
        headers = eng.build_exec_hmac_headers(
            exec_secret=exec_secret,
            method="post",
            path_and_query="/exec/intent",
            body=body,
            timestamp=1_760_000_123,
        )
        expected_raw = b"1760000123.POST./exec/intent." + body
        expected_sig = hmac.new(exec_secret, expected_raw, hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-Exec-Timestamp"], "1760000123")
        self.assertEqual(headers["X-Exec-Signature"], expected_sig)

        # 若环境变量试图让 BRIDGE_EXEC_HMAC_SECRET 复用 BRIDGE_HMAC_SECRET，必须硬拒
        old_ro = os.environ.get("BRIDGE_HMAC_SECRET")
        old_ex = os.environ.get("BRIDGE_EXEC_HMAC_SECRET")
        try:
            os.environ["BRIDGE_HMAC_SECRET"] = "same-secret"
            os.environ["BRIDGE_EXEC_HMAC_SECRET"] = "same-secret"
            with self.assertRaises(ValueError):
                eng.load_exec_hmac_secret()
        finally:
            if old_ro is None:
                os.environ.pop("BRIDGE_HMAC_SECRET", None)
            else:
                os.environ["BRIDGE_HMAC_SECRET"] = old_ro
            if old_ex is None:
                os.environ.pop("BRIDGE_EXEC_HMAC_SECRET", None)
            else:
                os.environ["BRIDGE_EXEC_HMAC_SECRET"] = old_ex

    def test_strict_json_rejects_nan_and_infinity(self) -> None:
        with self.assertRaises(ValueError):
            eng.parse_json_strict('{"lots": NaN}')
        with self.assertRaises(ValueError):
            eng.parse_json_strict('{"lots": Infinity}')


class TestExecutionEngineService(unittest.TestCase):
    def _build_service(
        self,
        pg: FakePG,
        *,
        source: str = SAMPLE_STRATEGY_SOURCE,
        frm_resp: dict[str, Any] | Exception | None = None,
        hk_handler: Any = None,
        snapshot: dict[str, Any] | None = None,
        now_ts: int = 1_760_018_050,
    ) -> tuple[eng.ExecutionEngineService, list[tuple[str, str, bytes]], list[tuple[str, str]]]:
        hk_calls: list[tuple[str, str, bytes]] = []
        alerts: list[tuple[str, str]] = []

        def _hk_request(method: str, path_and_query: str, body: bytes) -> tuple[int, dict[str, Any]]:
            hk_calls.append((method, path_and_query, body))
            if hk_handler is not None:
                return hk_handler(method, path_and_query, body)
            if path_and_query.startswith("/exec/intent"):
                return 200, {"intent_id": "mock", "status": "FILLED", "order_ticket": 1001}
            if path_and_query.startswith("/exec/sync-risk-context"):
                return 200, {"ok": True, "synced": {"symbol_limits": 1, "symbol_microstructure": 1, "blackout_events": 1}}
            if path_and_query.startswith("/exec/kill-switch"):
                return 200, {"ok": True, "bridge_state": "Frozen"}
            if path_and_query.startswith("/exec/admin/unlock"):
                return 200, {"ok": True, "bridge_state": "Normal"}
            return 200, {"ok": True}

        def _frm_fetch() -> dict[str, Any]:
            if isinstance(frm_resp, Exception):
                raise frm_resp
            if frm_resp is not None:
                return frm_resp
            return {
                "regime": "NORMAL",
                "composite_stress_score": 25.0,
                "stress_slope_5d": 0.5,
                "global_position_scale": 1.0,
                "trading_halt_recommended": False,
                "bucket_risk_gates": [
                    {"bucket": "COMMODITY", "bucket_position_scale": 1.0},
                    {"bucket": "US_EQUITY", "bucket_position_scale": 1.0},
                    {"bucket": "FX", "bucket_position_scale": 1.0},
                ],
                "release_time": now_ts - 60,
            }

        snap_data = snapshot or {
            "equity": 10000.0,
            "balance": 10000.0,
            "margin_level": 1200.0,
            "bridge_state": "Normal",
            "positions_by_magic": {},
        }

        svc = eng.ExecutionEngineService(
            pg_query=pg.query,
            gitea_fetcher=lambda _path, _ref: source,
            gitea_branch_checker=lambda _commit: True,
            frm_fetcher=_frm_fetch,
            hk_request=_hk_request,
            sandbox_evaluator=lambda payload: eval_latest_signal.evaluate_latest_signal(
                {**payload, "allow_local_fallback": True}
            ),
            hk_snapshot_fetcher=lambda: snap_data,
            alert_sender=lambda title, body: alerts.append((title, body)),
            clock=lambda: now_ts,
            exec_hmac_secret=b"unit-test-exec-hmac-key",
        )
        return svc, hk_calls, alerts

    def test_gitea_sha256_mismatch_blocks_execution_and_audits(self) -> None:
        pg = FakePG()
        pg.gate_artifact = _make_gate_artifact(SAMPLE_STRATEGY_SOURCE, source_sha256="0" * 64)
        svc, hk_calls, _ = self._build_service(pg)

        res = svc.evaluate_and_dispatch({"strategy_id": "xau_demo_v1", "trace_id": "tr-sha"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "SOURCE_SHA256_MISMATCH")
        self.assertEqual(len(hk_calls), 0)
        all_sql = "\n".join(sql for sql, _ in pg.sql_log)
        self.assertIn("audit_log", all_sql)
        self.assertIn("agent_decision_log", all_sql)
        self.assertIn("OPS_EXEC", all_sql)
        self.assertIn("TIER_3_SYSTEM_LOG", all_sql)

    def test_l2_blocks_non_g5_missing_hitl_and_research_only_symbol(self) -> None:
        cases = [
            ("non_g5", {"stage": "G4"}, _make_gate_artifact(SAMPLE_STRATEGY_SOURCE), _sample_spec(), "approved", "STRATEGY_STAGE_NOT_G5"),
            ("no_hitl", {"stage": "G5"}, _make_gate_artifact(SAMPLE_STRATEGY_SOURCE, hitl_approved=True), _sample_spec(), "missing", "MISSING_HITL_SIGN_OFF"),
            ("revoked_hitl", {"stage": "G5"}, _make_gate_artifact(SAMPLE_STRATEGY_SOURCE, hitl_approved=True), _sample_spec(), "rejected", "MISSING_HITL_SIGN_OFF"),
            ("research_only", {"stage": "G5"}, _make_gate_artifact(SAMPLE_STRATEGY_SOURCE), _sample_spec(status="research_only"), "approved", "SYMBOL_NOT_TRADEABLE"),
        ]
        for label, strat_patch, ga, spec, hitl_mode, expected_code in cases:
            with self.subTest(label=label):
                pg = FakePG()
                pg.strategy.update(strat_patch)
                pg.gate_artifact = ga
                pg.symbol_spec = spec
                if hitl_mode == "missing":
                    pg.hitl_signoff = None
                elif hitl_mode == "rejected":
                    pg.hitl_signoff = {
                        "id": 102,
                        "trace_id": "hitl-tr-2",
                        "ref_id": "xau_demo_v1",
                        "actor": "human_cio",
                        "defense_line": "HITL_HUMAN",
                        "hitl_status": "rejected_by_human",
                        "veto_flag": True,
                        "ts": "2026-12-23T01:00:00Z",
                    }
                svc, hk_calls, _ = self._build_service(pg)
                res = svc.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
                self.assertFalse(res["ok"])
                self.assertIn(expected_code, res.get("reasons", []))
                self.assertEqual(len(hk_calls), 0)
                if hitl_mode in ("missing", "rejected"):
                    self.assertTrue(any("agent_decision_log" in sql and "human_cio" in sql for sql, _ in pg.sql_log))

    def test_l0_scales_lots_halts_new_and_reverse_on_crisis_allows_reduce_only_and_falls_back_to_pg(self) -> None:
        # 1) 6桶列表缩放 (STRESS, COMMODITY=0.5)
        pg = FakePG()
        svc, hk_calls, _ = self._build_service(
            pg,
            frm_resp={
                "regime": "STRESS",
                "global_position_scale": 0.8,
                "trading_halt_recommended": False,
                "bucket_risk_gates": [{"bucket": "COMMODITY", "bucket_position_scale": 0.5}],
            },
        )
        res = svc.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertTrue(res["ok"])
        self.assertEqual(len(hk_calls), 1)
        sent = json.loads(hk_calls[0][2].decode("utf-8"))
        # 10000 * 0.005 * min(0.8, 0.5) / (250 * 1.0) = 0.10 (正合 max_lots_cap)
        self.assertAlmostEqual(sent["target_lots"], 0.10, places=4)
        self.assertFalse(sent["reduce_only"])

        # 2) CRISIS 或 trading_halt_recommended=True 阻断新开
        for label, resp in [
            ("crisis", {"regime": "CRISIS", "global_position_scale": 0.0, "trading_halt_recommended": False, "bucket_risk_gates": []}),
            ("halt_flag", {"regime": "STRESS", "global_position_scale": 0.5, "trading_halt_recommended": True, "bucket_risk_gates": []}),
        ]:
            with self.subTest(label=label):
                pg2 = FakePG()
                svc2, hk_calls2, _ = self._build_service(pg2, frm_resp=resp)
                r2 = svc2.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
                self.assertFalse(r2["ok"])
                self.assertEqual(r2["reason"], "L0_HALT_BLOCKED")
                self.assertEqual(len(hk_calls2), 0)

        # 3) CRISIS 下阻断反手（当前多仓 0.05，信号空方向 -1）
        pg_rev = FakePG()
        pg_rev.gate_artifact = _make_gate_artifact(SAMPLE_STRATEGY_SOURCE)
        pg_rev.gate_artifact["payload"]["params"]["direction"] = -1
        svc_rev, hk_calls_rev, _ = self._build_service(
            pg_rev,
            frm_resp={"regime": "CRISIS", "global_position_scale": 0.0, "trading_halt_recommended": True, "bucket_risk_gates": []},
            snapshot={
                "equity": 10000.0,
                "positions_by_magic": {"41001": [{"ticket": 77, "symbol": "XAUUSD-ECN", "type": "BUY", "volume": 0.05, "sl": 2640.0}]},
            },
        )
        r_rev = svc_rev.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertFalse(r_rev["ok"])
        self.assertEqual(r_rev["reason"], "L0_HALT_BLOCKED")
        self.assertEqual(len(hk_calls_rev), 0)

        # 4) CRISIS 下放行 reduce_only=True 纯平仓（direction=0）
        pg_flat = FakePG()
        pg_flat.gate_artifact = _make_gate_artifact(SAMPLE_STRATEGY_SOURCE)
        pg_flat.gate_artifact["payload"]["params"]["direction"] = 0
        svc_flat, hk_calls_flat, _ = self._build_service(
            pg_flat,
            frm_resp={"regime": "CRISIS", "global_position_scale": 0.0, "trading_halt_recommended": True, "bucket_risk_gates": []},
            snapshot={
                "equity": 10000.0,
                "positions_by_magic": {"41001": [{"ticket": 78, "symbol": "XAUUSD-ECN", "type": "BUY", "volume": 0.05, "sl": 2640.0}]},
            },
        )
        r_flat = svc_flat.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertTrue(r_flat["ok"])
        self.assertEqual(len(hk_calls_flat), 1)
        sent_flat = json.loads(hk_calls_flat[0][2].decode("utf-8"))
        self.assertTrue(sent_flat["reduce_only"])
        self.assertEqual(sent_flat["target_direction"], 0)

        # 5) FRM :8703 超时降级读取 PG global_risk_regime_history 最新行
        pg_fb = FakePG()
        pg_fb.pg_risk_row = {
            "ref_date": "2026-12-22",
            "release_time": 1_760_000_000,
            "regime": "FRAGILE",
            "composite_stress_score": 48.0,
            "stress_slope_5d": 1.2,
            "global_position_scale": 0.8,
            "bucket_scales": {"COMMODITY": 0.4},
        }
        svc_fb, hk_calls_fb, _ = self._build_service(pg_fb, frm_resp=TimeoutError("FRM :8703 timeout"))
        r_fb = svc_fb.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertTrue(r_fb["ok"])
        self.assertEqual(r_fb["l0_source"], "pg_fallback")
        # 10000 * 0.005 * 0.4 / 250 = 0.08 lot
        sent_fb = json.loads(hk_calls_fb[0][2].decode("utf-8"))
        self.assertAlmostEqual(sent_fb["target_lots"], 0.08, places=4)

    def test_l2_drawdown_freeze_only_strategy_pause_exposure_caps_and_advisory_lock(self) -> None:
        guard = eng.L2PortfolioRiskGuard()
        base_strat = {"strategy_id": "xau_demo_v1", "magic": 41001, "stage": "G5"}
        base_ga = _make_gate_artifact(SAMPLE_STRATEGY_SOURCE)
        base_spec = _sample_spec()

        # -4.0% 预警但放行
        ok_w, reasons_w, meta_w = guard.evaluate(
            strategy=base_strat,
            gate_artifact=base_ga,
            symbol_spec=base_spec,
            action="open",
            reduce_only=False,
            candidate_risk_pct=0.5,
            target_direction=1,
            portfolio_state={"status": "ACTIVE", "current_dd_pct": -4.2, "hwm_equity": 10000.0},
            strategy_state={"status": "ACTIVE", "current_dd_pct": -1.0},
            open_exposures=[],
            backtest_max_dd_pct=2.0,
            equity=9580.0,
        )
        self.assertTrue(ok_w)
        self.assertIn("PORTFOLIO_DD_WARN", meta_w["warnings"])
        self.assertEqual(reasons_w, [])

        # -6.0% 默认动作 freeze_only（绝不 flatten_and_freeze）
        pg_dd = FakePG()
        pg_dd.portfolio_state = {"scope_key": "PORTFOLIO", "hwm_equity": 10000.0, "current_dd_pct": -6.1, "status": "ACTIVE"}
        svc_dd, hk_calls_dd, alerts_dd = self._build_service(pg_dd, snapshot={"equity": 9390.0, "positions_by_magic": {}})
        r_dd = svc_dd.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertFalse(r_dd["ok"])
        self.assertEqual(len(hk_calls_dd), 1)
        self.assertEqual(hk_calls_dd[0][1], "/exec/kill-switch")
        ks_body = json.loads(hk_calls_dd[0][2].decode("utf-8"))
        self.assertEqual(ks_body["mode"], "freeze_only")
        self.assertNotEqual(ks_body["mode"], "flatten_and_freeze")
        self.assertTrue(any("FROZEN" in sql for sql, _ in pg_dd.sql_log))
        self.assertTrue(len(alerts_dd) >= 1)

        # 单策略回撤超 1.5x 回测 MaxDD (1.5 * 1.2 = 1.8%) 或 3.0% 置 PAUSED
        pg_sp = FakePG()
        pg_sp.strategy_state = {"scope_key": "STRAT:xau_demo_v1", "hwm_equity": 10000.0, "current_dd_pct": -2.0, "status": "ACTIVE"}
        pg_sp.gate_artifact = _make_gate_artifact(SAMPLE_STRATEGY_SOURCE, backtest_max_dd_pct=1.2)
        svc_sp, hk_calls_sp, _ = self._build_service(pg_sp)
        r_sp = svc_sp.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertFalse(r_sp["ok"])
        self.assertIn("STRATEGY_DD_BREACH", r_sp["reasons"])
        self.assertEqual(len(hk_calls_sp), 0)
        self.assertTrue(any("PAUSED" in sql for sql, _ in pg_sp.sql_log))

        # 同向宏观敞口超 1.0% 拒单
        ok_corr, reasons_corr, _ = guard.evaluate(
            strategy=base_strat,
            gate_artifact=base_ga,
            symbol_spec=_sample_spec(symbol="NAS100.", asset_class="INDEX", blackout_tags=["USD_MACRO", "US_OPEN"]),
            action="open",
            reduce_only=False,
            candidate_risk_pct=0.5,
            target_direction=1,
            portfolio_state={"status": "ACTIVE", "current_dd_pct": 0.0, "hwm_equity": 10000.0},
            strategy_state={"status": "ACTIVE", "current_dd_pct": 0.0},
            open_exposures=[
                {"strategy_id": "other", "symbol": "XAUUSD-ECN", "direction": 1, "risk_pct": 0.6, "blackout_tags": ["USD_MACRO", "DAILY_ROLLOVER"], "asset_class": "METAL"}
            ],
            backtest_max_dd_pct=3.0,
            equity=10000.0,
        )
        self.assertFalse(ok_corr)
        self.assertIn("CORRELATED_MACRO_RISK_CAP_EXCEEDED", reasons_corr)

        # 总在场超 2.5% 拒单
        ok_tot, reasons_tot, _ = guard.evaluate(
            strategy=base_strat,
            gate_artifact=base_ga,
            symbol_spec=_sample_spec(symbol="EURUSD", asset_class="FX", blackout_tags=["ECB_MACRO"]),
            action="open",
            reduce_only=False,
            candidate_risk_pct=0.5,
            target_direction=-1,
            portfolio_state={"status": "ACTIVE", "current_dd_pct": 0.0, "hwm_equity": 10000.0},
            strategy_state={"status": "ACTIVE", "current_dd_pct": 0.0},
            open_exposures=[
                {"strategy_id": "a", "symbol": "XAUUSD-ECN", "direction": 1, "risk_pct": 1.1, "blackout_tags": ["USD_MACRO"], "asset_class": "METAL"},
                {"strategy_id": "b", "symbol": "WTI", "direction": 1, "risk_pct": 1.0, "blackout_tags": ["OPEC"], "asset_class": "ENERGY"},
            ],
            backtest_max_dd_pct=3.0,
            equity=10000.0,
        )
        self.assertFalse(ok_tot)
        self.assertIn("TOTAL_RISK_CAP_EXCEEDED", reasons_tot)

        # 正常提交阶段 SQL 必须包含 pg_advisory_xact_lock(9041003) 与锁内敞口上限校验 SQL
        pg_ok = FakePG()
        svc_ok, _, _ = self._build_service(pg_ok)
        r_ok = svc_ok.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertTrue(r_ok["ok"])
        self.assertTrue(any("pg_advisory_xact_lock(9041003)" in sql for sql, _ in pg_ok.sql_log))
        self.assertTrue(any("BLOCKED_CONCURRENT_CAP" in sql for sql, _ in pg_ok.sql_log))
        self.assertTrue(any("SELECT /* L0_HISTORY */" in sql for sql, _ in pg_ok.sql_log))

    def test_concurrent_lock_cap_block_and_terminal_idempotent_skip(self) -> None:
        pg_block = FakePG()
        orig_query = pg_block.query

        def _cap_block_query(sql: str, psql_vars: dict[str, str] | None = None) -> str:
            res = orig_query(sql, psql_vars)
            if "pg_advisory_xact_lock(9041003)" in sql:
                return "BLOCKED_CONCURRENT_CAP"
            return res

        pg_block.query = _cap_block_query  # type: ignore[method-assign]
        svc_b, hk_calls_b, _ = self._build_service(pg_block)
        rb = svc_b.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertFalse(rb["ok"])
        self.assertEqual(rb["reason"], "CONCURRENT_EXPOSURE_CAP_EXCEEDED")
        self.assertEqual(len(hk_calls_b), 0)

        pg_done = FakePG()
        orig_done_query = pg_done.query

        def _done_query(sql: str, psql_vars: dict[str, str] | None = None) -> str:
            res = orig_done_query(sql, psql_vars)
            if "pg_advisory_xact_lock(9041003)" in sql:
                return "filled"
            return res

        pg_done.query = _done_query  # type: ignore[method-assign]
        svc_d, hk_calls_d, _ = self._build_service(pg_done)
        rd = svc_d.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertTrue(rd["ok"])
        self.assertTrue(rd.get("idempotent_replay"))
        self.assertEqual(len(hk_calls_d), 0)

    def test_emergency_close_failed_maps_to_reconcile_mismatch_and_alerts(self) -> None:
        pg = FakePG()

        def _hk(_method: str, path: str, _body: bytes) -> tuple[int, dict[str, Any]]:
            if path == "/exec/intent":
                return 200, {"intent_id": "x", "status": "EMERGENCY_CLOSE_FAILED", "reasons": ["SL_CLOSE_FAILED"]}
            return 200, {"ok": True}

        svc, _, alerts = self._build_service(pg, hk_handler=_hk)
        res = svc.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "reconcile_mismatch")
        self.assertEqual(res["hk_status"], "EMERGENCY_CLOSE_FAILED")
        all_sql = "\n".join(sql for sql, _ in pg.sql_log)
        self.assertIn("reconcile_mismatch", all_sql)
        self.assertIn("INSERT INTO reconcile_audit", all_sql)
        self.assertNotIn("'emergency_close_failed'", all_sql.lower())
        self.assertTrue(len(alerts) >= 1)

    def test_sync_risk_context_refreshes_30d_m15_microstructure_and_pushes_to_hk(self) -> None:
        pg = FakePG()
        svc, hk_calls, _ = self._build_service(pg)
        res = svc.sync_risk_context()
        self.assertTrue(res["ok"])
        all_sql = "\n".join(sql for sql, _ in pg.sql_log)
        self.assertIn("WITH u AS (", all_sql)
        self.assertNotIn("FROM (\n  INSERT INTO symbol_microstructure", all_sql)
        self.assertIn("symbol_microstructure", all_sql)
        self.assertIn("M15", all_sql)
        self.assertIn("30 days", all_sql)
        self.assertIn("percentile_cont(0.5)", all_sql)
        self.assertIn("ON CONFLICT (symbol, hour_utc, window_days) DO UPDATE", all_sql)

        self.assertEqual(len(hk_calls), 1)
        self.assertEqual(hk_calls[0][0], "POST")
        self.assertEqual(hk_calls[0][1], "/exec/sync-risk-context")
        pushed = json.loads(hk_calls[0][2].decode("utf-8"))
        self.assertEqual(len(pushed["symbol_registry"]), 1)
        self.assertEqual(len(pushed["symbol_microstructure"]), 1)
        self.assertEqual(len(pushed["blackout_events"]), 1)

    def test_reconcile_detects_naked_sl_orphan_dangling_and_records_tca_slippage(self) -> None:
        pg = FakePG()
        pg.expected_positions = [
            {"strategy_id": "xau_demo_v1", "magic": 41001, "symbol": "XAUUSD-ECN", "expected_signed_lots": 0.02}
        ]
        pg.dangling_intents = [
            {"intent_id": "stale_intent_001", "strategy_id": "xau_demo_v1", "magic": 41001, "symbol": "XAUUSD-ECN", "created_ts": 1_760_017_800}
        ]
        pg.intent_price_map = [
            {"intent_id": "int_fill_1", "strategy_id": "xau_demo_v1", "expected_price": 2650.00}
        ]
        pg.strategy_magic_map = [
            {"strategy_id": "xau_demo_v1", "magic": 41001, "stage": "G5", "symbol": "XAUUSD-ECN"}
        ]

        def _hk(method: str, path: str, _body: bytes) -> tuple[int, dict[str, Any]]:
            if method == "GET" and path.startswith("/exec/deals"):
                return 200, {
                    "deals": [
                        {
                            "ticket": 90001,
                            "order": 80001,
                            "position_id": 70001,
                            "magic": 41001,
                            "symbol": "XAUUSD-ECN",
                            "type": 0,  # BUY
                            "entry": 0,
                            "volume": 0.02,
                            "price": 2650.25,
                            "profit": 0.0,
                            "swap": -0.35,
                            "commission": -0.14,
                            "time": 1_760_018_000,
                            "comment": "int:int_fill_1",
                        }
                    ]
                }
            if method == "GET" and path == "/exec/intent/stale_intent_001":
                return 200, {"intent_id": "stale_intent_001", "status": "FILLED", "order_ticket": 80002}
            if method == "POST" and path == "/exec/kill-switch":
                return 200, {"ok": True}
            return 200, {"ok": True}

        snapshot = {
            "equity": 9950.0,
            "balance": 10000.0,
            "margin_level": 900.0,
            "bridge_state": "Normal",
            "positions_by_magic": {
                "41001": [{"ticket": 70001, "symbol": "XAUUSD-ECN", "type": "BUY", "volume": 0.02, "sl": 0.0, "tp": 2660.0}],
                "99999": [{"ticket": 70002, "symbol": "XAUUSD-ECN", "type": "SELL", "volume": 0.01, "sl": 2665.0, "tp": 2640.0}],
            },
        }
        svc, hk_calls, alerts = self._build_service(pg, hk_handler=_hk, snapshot=snapshot)
        res = svc.reconcile()
        self.assertTrue(res["ok"])
        self.assertEqual(res["naked_sl_count"], 1)
        self.assertEqual(res["orphan_count"], 1)
        self.assertGreaterEqual(res["drift_count"], 1)
        self.assertEqual(res["deals_ingested"], 1)
        self.assertEqual(res["resolved_dangling"], 1)
        self.assertAlmostEqual(res["tca_deals"][0]["slippage_points"], 25.0, places=2)

        # 验证 SQL 包含只追加 execution_deals、reconcile_audit 和悬空意图收敛
        all_sql = "\n".join(sql for sql, _ in pg.sql_log)
        self.assertIn("INSERT INTO execution_deals", all_sql)
        self.assertIn("ON CONFLICT (deal_ticket) DO NOTHING", all_sql)
        self.assertIn("INSERT INTO reconcile_audit", all_sql)
        self.assertIn("stale_intent_001", all_sql)
        # 裸奔 SL 自动触发 HK 冻结该 magic (mode=freeze_only) + P0 告警
        ks_calls = [c for c in hk_calls if c[1] == "/exec/kill-switch"]
        self.assertTrue(len(ks_calls) >= 1)
        ks_body = json.loads(ks_calls[0][2].decode("utf-8"))
        self.assertEqual(ks_body["scope"], "magic")
        self.assertEqual(ks_body["magic"], 41001)
        self.assertEqual(ks_body["mode"], "freeze_only")
        self.assertTrue(len(alerts) >= 1)

    def test_kill_switch_and_unlock_audit_as_hitl_human(self) -> None:
        pg = FakePG()
        svc, hk_calls, _ = self._build_service(pg)
        ks = svc.kill_switch({"scope": "all", "mode": "freeze_only", "reason": "cio_drill", "operator": "cio"})
        self.assertTrue(ks["ok"])
        un = svc.unlock({"unlock_bridge": True, "reason": "drill_done", "operator": "cio"})
        self.assertTrue(un["ok"])
        self.assertEqual(hk_calls[0][1], "/exec/kill-switch")
        self.assertEqual(hk_calls[1][1], "/exec/admin/unlock")
        all_sql = "\n".join(sql for sql, _ in pg.sql_log)
        self.assertGreaterEqual(all_sql.count("HITL_HUMAN"), 2)

    def test_psql_begin_commit_parsing_active_open_cte_and_dangling_pending(self) -> None:
        self.assertEqual(eng._parse_persist_gate("BEGIN\nDO\nACQUIRED\nCOMMIT\n"), "ACQUIRED")
        self.assertEqual(eng._parse_persist_gate("BEGIN\nDO\nBLOCKED_CONCURRENT_CAP\nCOMMIT\n"), "BLOCKED_CONCURRENT_CAP")
        self.assertEqual(eng._parse_persist_gate("BEGIN\nDO\nTERMINAL:filled\nCOMMIT\n"), "TERMINAL:filled")
        self.assertEqual(eng._parse_persist_gate("BEGIN\nDO\nINSERT 0 1\nCOMMIT\n"), "BLOCKED_CONCURRENT_CAP")

        pg = FakePG()
        orig_q = pg.query

        def _psql_wrapped(sql: str, psql_vars: dict[str, str] | None = None) -> str:
            res = orig_q(sql, psql_vars)
            if "pg_advisory_xact_lock(9041003)" in sql:
                return "BEGIN\nDO\nACQUIRED\nCOMMIT"
            return res

        pg.query = _psql_wrapped  # type: ignore[method-assign]
        svc, hk_calls, _ = self._build_service(pg)
        out = svc.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertTrue(out["ok"])
        self.assertEqual(len(hk_calls), 1)
        lock_sql = next(sql for sql, _ in pg.sql_log if "pg_advisory_xact_lock(9041003)" in sql)
        self.assertIn("latest_filled AS (", lock_sql)
        self.assertIn("active_open AS (", lock_sql)
        self.assertIn("ORDER BY ei.strategy_id, ei.magic, ei.symbol, ei.bar_time DESC, ei.updated_at DESC", lock_sql)
        self.assertIn("'sent',", lock_sql)
        self.assertNotIn("promoted AS (", lock_sql)
        self.assertIn("WHERE NOT (strategy_id = 'xau_demo_v1' AND magic = 41001 AND symbol = 'XAUUSD-ECN')", lock_sql)

        # reconcile 同时覆盖 status IN ('pending', 'sent') 与 bar_time DESC 排序
        pg2 = FakePG()
        svc2, _, _ = self._build_service(pg2)
        svc2.reconcile()
        rec_sql = "\n".join(sql for sql, _ in pg2.sql_log)
        self.assertIn("WHERE status IN ('pending', 'sent')", rec_sql)
        self.assertIn("ORDER BY magic, symbol, bar_time DESC, updated_at DESC", rec_sql)

    def test_crisis_allows_same_direction_reduce(self) -> None:
        pg = FakePG()
        # base_risk=0.0025 => 10000*0.0025/250 = 0.10 lot；当前持多 0.20 => 同向纯减仓 reduce (0.10 < 0.20)
        pg.gate_artifact = _make_gate_artifact(SAMPLE_STRATEGY_SOURCE)
        pg.gate_artifact["payload"]["params"]["risk_fraction"] = 0.0025
        pg.symbol_spec["max_lots_cap"] = 0.50
        svc, hk_calls, _ = self._build_service(
            pg,
            frm_resp={"regime": "CRISIS", "global_position_scale": 0.0, "trading_halt_recommended": True, "bucket_risk_gates": []},
            snapshot={
                "equity": 10000.0,
                "positions_by_magic": {"41001": [{"ticket": 88, "symbol": "XAUUSD-ECN", "type": "BUY", "volume": 0.20, "sl": 2640.0}]},
            },
        )
        res = svc.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "reduce")
        self.assertEqual(len(hk_calls), 1)
        sent = json.loads(hk_calls[0][2].decode("utf-8"))
        self.assertTrue(sent["reduce_only"])
        self.assertEqual(sent["action"], "reduce")
        self.assertAlmostEqual(sent["target_lots"], 0.10, places=4)
        # reduce 后剩余 0.10 手风险必须真实落库进 l2_meta.candidate_risk_pct（0.10*250/10000*100 = 0.25%）
        self.assertAlmostEqual(res["l2_meta"]["candidate_risk_pct"], 0.25, places=4)

    def test_raw_lots_below_min_blocked_never_implicit_flatten(self) -> None:
        pg = FakePG()
        pg.gate_artifact = _make_gate_artifact(SAMPLE_STRATEGY_SOURCE)
        pg.gate_artifact["payload"]["params"]["risk_fraction"] = 0.0001
        pg.symbol_spec["max_lots_cap"] = 0.50
        svc, hk_calls, _ = self._build_service(
            pg,
            frm_resp={"regime": "CRISIS", "global_position_scale": 0.0, "trading_halt_recommended": True, "bucket_risk_gates": []},
            snapshot={
                "equity": 1000.0,
                "positions_by_magic": {"41001": [{"ticket": 89, "symbol": "XAUUSD-ECN", "type": "BUY", "volume": 0.20, "sl": 2640.0}]},
            },
        )
        res = svc.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "LOTS_BELOW_MIN")
        self.assertEqual(len(hk_calls), 0)

    def test_stress_scale_triggers_reduce_and_active_open_retains_reduce_exposure(self) -> None:
        for label, cur_vol in [("from_equal_010", 0.10), ("from_larger_020", 0.20)]:
            with self.subTest(label=label):
                pg = FakePG()
                # equity=10000, risk=0.005, sl=250 => raw=0.20 (被 max_lots_cap=0.10 限顶)
                # STRESS scale=0.5 => eff=0.0025 => 10000*0.0025/250 = 0.10；这里设 max_lots_cap=0.50, sl=500 => raw=0.10, scaled=0.05!
                pg.gate_artifact = _make_gate_artifact(SAMPLE_STRATEGY_SOURCE)
                pg.gate_artifact["payload"]["params"]["risk_fraction"] = 0.005
                pg.gate_artifact["payload"]["params"]["sl_points"] = 500.0
                pg.symbol_spec["max_lots_cap"] = 0.50
                svc, hk_calls, _ = self._build_service(
                    pg,
                    frm_resp={
                        "regime": "STRESS",
                        "global_position_scale": 0.5,
                        "trading_halt_recommended": False,
                        "bucket_risk_gates": [{"bucket": "COMMODITY", "bucket_position_scale": 0.5}],
                    },
                    snapshot={
                        "equity": 10000.0,
                        "positions_by_magic": {"41001": [{"ticket": 90, "symbol": "XAUUSD-ECN", "type": "BUY", "volume": cur_vol, "sl": 2640.0}]},
                    },
                )
                res = svc.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
                self.assertTrue(res["ok"])
                self.assertEqual(res["action"], "reduce")
                self.assertEqual(len(hk_calls), 1)
                sent = json.loads(hk_calls[0][2].decode("utf-8"))
                self.assertTrue(sent["reduce_only"])
                self.assertAlmostEqual(sent["target_lots"], 0.05, places=4)
                # 剩余 0.05 手 * 500 点 * 1.0 / 10000 * 100 = 0.25%
                self.assertAlmostEqual(res["l2_meta"]["candidate_risk_pct"], 0.25, places=4)
                open_sql = next(sql for sql, _ in pg.sql_log if "SELECT /* OPEN_EXPOSURES */" in sql)
                self.assertIn("action IN ('open', 'add', 'reverse', 'reduce')", open_sql)

        # 验证非 reduce_only 开仓路径的锁内 cap_check_sql 也包含 'reduce'
        pg_open = FakePG()
        svc_open, _, _ = self._build_service(pg_open)
        svc_open.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        lock_sql = next(sql for sql, _ in pg_open.sql_log if "pg_advisory_xact_lock(9041003)" in sql)
        self.assertIn("action IN ('open', 'add', 'reverse', 'reduce')", lock_sql)
        self.assertIn("ei.action IN ('open', 'add', 'reverse', 'reduce')", lock_sql)

    def test_tca_matches_intent_by_order_ticket_and_deal_ticket(self) -> None:
        pg = FakePG()
        pg.intent_price_map = [
            {"intent_id": "int_by_order", "strategy_id": "xau_demo_v1", "expected_price": 2650.00, "order_ticket": "81001", "deal_ticket": None},
            {"intent_id": "int_by_deal", "strategy_id": "xau_demo_v1", "expected_price": 2660.00, "order_ticket": None, "deal_ticket": "91002"},
        ]

        def _hk(method: str, path: str, _body: bytes) -> tuple[int, dict[str, Any]]:
            if method == "GET" and path.startswith("/exec/deals"):
                return 200, {
                    "deals": [
                        {"ticket": 91001, "order": 81001, "position_id": 71001, "magic": 41001, "symbol": "XAUUSD-ECN", "type": 0, "entry": 0, "volume": 0.02, "price": 2650.15, "profit": 0.0, "swap": 0.0, "commission": 0.0, "time": 1_760_018_000, "comment": "mt5_auto"},
                        {"ticket": 91002, "order": 81099, "position_id": 71002, "magic": 41001, "symbol": "XAUUSD-ECN", "type": 1, "entry": 1, "volume": 0.02, "price": 2659.80, "profit": 0.0, "swap": 0.0, "commission": 0.0, "time": 1_760_018_010, "comment": ""},
                    ]
                }
            return 200, {"ok": True}

        svc, _, _ = self._build_service(pg, hk_handler=_hk)
        res = svc.reconcile()
        self.assertEqual(res["deals_ingested"], 2)
        by_ticket = {d["deal_ticket"]: d for d in res["tca_deals"]}
        self.assertEqual(by_ticket[91001]["intent_id"], "int_by_order")
        self.assertAlmostEqual(by_ticket[91001]["slippage_points"], 15.0, places=2)
        self.assertEqual(by_ticket[91002]["intent_id"], "int_by_deal")
        self.assertAlmostEqual(by_ticket[91002]["slippage_points"], 20.0, places=2)

    def test_hk_dispatch_exception_keeps_sent_and_returns_502(self) -> None:
        pg = FakePG()

        def _boom(_method: str, path: str, _body: bytes) -> tuple[int, dict[str, Any]]:
            if path == "/exec/intent":
                raise TimeoutError("hk read timeout")
            return 200, {"ok": True}

        svc, _, alerts = self._build_service(pg, hk_handler=_boom)
        server = eng.create_http_server("127.0.0.1", 0, service=svc, auth_token="tok-502")
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "POST",
                "/exec/evaluate-and-dispatch",
                body=json.dumps({"strategy_id": "xau_demo_v1"}).encode("utf-8"),
                headers={"Authorization": "Bearer tok-502", "Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(resp.status, 502)
        self.assertFalse(body["ok"])
        self.assertEqual(body["status"], "sent")
        self.assertEqual(body["reason"], "HK_DISPATCH_ERROR")
        self.assertTrue(len(alerts) >= 1)
        all_sql = "\n".join(sql for sql, _ in pg.sql_log)
        self.assertIn(b"hk_dispatch_exception".hex(), all_sql)
        self.assertIn("HK_DISPATCH_ERROR:TimeoutError".encode("utf-8").hex(), all_sql)
        self.assertNotIn("SET status = 'rejected'", all_sql)

    def test_gitea_non_main_commit_blocked_and_add_retains_cross_symbol_exposure(self) -> None:
        pg = FakePG()
        svc, hk_calls, alerts = self._build_service(pg)
        svc._gitea_branch_checker = lambda _commit: False  # type: ignore[attr-defined]
        res = svc.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "COMMIT_NOT_IN_MAIN")
        self.assertEqual(len(hk_calls), 0)
        self.assertTrue(len(alerts) >= 1)

        # action='add' 时仅排除同 (strategy_id, magic, symbol) 旧仓位，保留同策略在其他 symbol 上的敞口
        guard = eng.L2PortfolioRiskGuard()
        ok_add, reasons_add, meta_add = guard.evaluate(
            strategy={"strategy_id": "xau_demo_v1", "magic": 41001, "stage": "G5"},
            gate_artifact=_make_gate_artifact(SAMPLE_STRATEGY_SOURCE),
            symbol_spec=_sample_spec(symbol="XAUUSD-ECN", asset_class="METAL", blackout_tags=["USD_MACRO"]),
            action="add",
            reduce_only=False,
            candidate_risk_pct=0.6,
            target_direction=1,
            portfolio_state={"status": "ACTIVE", "current_dd_pct": 0.0, "hwm_equity": 10000.0},
            strategy_state={"status": "ACTIVE", "current_dd_pct": 0.0},
            open_exposures=[
                # 同 (strategy_id, magic, symbol)：会被本次 0.6% 目标总敞口替换，不双算
                {"strategy_id": "xau_demo_v1", "magic": 41001, "symbol": "XAUUSD-ECN", "direction": 1, "risk_pct": 0.3, "blackout_tags": ["USD_MACRO"], "asset_class": "METAL"},
                # 同 strategy_id 但另一品种 NAS100.：必须保留累加 -> 0.5% + 0.6% = 1.1% > 1.0%！
                {"strategy_id": "xau_demo_v1", "magic": 41001, "symbol": "NAS100.", "direction": 1, "risk_pct": 0.5, "blackout_tags": ["USD_MACRO"], "asset_class": "INDEX"},
            ],
            backtest_max_dd_pct=3.0,
            equity=10000.0,
        )
        self.assertFalse(ok_add)
        self.assertIn("CORRELATED_MACRO_RISK_CAP_EXCEEDED", reasons_add)
        self.assertAlmostEqual(meta_add["correlated_macro_risk_after_pct"], 1.1, places=4)

    def test_security_hardening_script_env_and_default_pg_user(self) -> None:
        script_text = (EXEC_DIR / "install_execution_engine.sh").read_text(encoding="utf-8")
        self.assertIn("PG_USER=quant_app", script_text)
        self.assertIn("RELAY_AUTH_TOKEN=", script_text)
        self.assertIn("SANDBOX_TMP_BASE=${SANDBOX_TMP_DIR}", script_text)
        self.assertIn("ReadWritePaths=${LOG_DIR} ${SANDBOX_TMP_DIR}", script_text)
        self.assertIn("chown root:root \"${ENV_FILE}\"", script_text)
        self.assertIn("install -m 600 -o root -g root", script_text)
        active_lines = [ln.strip() for ln in script_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        self.assertNotIn("PrivateTmp=true", active_lines)

        eval_text = (EXEC_DIR / "eval_latest_signal.py").read_text(encoding="utf-8")
        self.assertIn("SANDBOX_TMP_BASE", eval_text)

        eng_text = (EXEC_DIR / "nuc_execution_engine.py").read_text(encoding="utf-8")
        self.assertNotIn("POSTGRES_USER", eng_text.split("printenv")[1] if "printenv" in eng_text else "")
        self.assertNotIn('printenv", "POSTGRES_USER', eng_text)
        self.assertIn('os.environ.get("PG_USER", "quant_app")', eng_text)
        self.assertIn('"-q"', eng_text)
        self.assertIn("RELAY_AUTH_TOKEN", eng_text)


class TestHTTPServerAndConfig(unittest.TestCase):
    def test_port_8703_forbidden(self) -> None:
        with self.assertRaises(ValueError):
            eng.validate_service_config(bind_host="172.17.0.1", port=8703, auth_token="tok", exec_secret=b"abc")

    def test_http_health_and_bearer_auth(self) -> None:
        pg = FakePG()
        svc = eng.ExecutionEngineService(
            pg_query=pg.query,
            gitea_fetcher=lambda _p, _r: SAMPLE_STRATEGY_SOURCE,
            gitea_branch_checker=lambda _c: True,
            frm_fetcher=lambda: {"regime": "NORMAL", "global_position_scale": 1.0, "trading_halt_recommended": False, "bucket_risk_gates": []},
            hk_request=lambda _m, _p, _b: (200, {"ok": True}),
            sandbox_evaluator=lambda payload: eval_latest_signal.evaluate_latest_signal({**payload, "allow_local_fallback": True}),
            hk_snapshot_fetcher=lambda: {"equity": 10000.0, "positions_by_magic": {}},
            alert_sender=lambda _t, _b: None,
            clock=lambda: 1_760_018_050,
            exec_hmac_secret=b"http-test-secret",
        )
        server = eng.create_http_server("127.0.0.1", 0, service=svc, auth_token="secret-bearer")
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["status"], "ok")

            # 无 token 必须 401
            conn.request("POST", "/exec/reconcile", body=b"{}")
            resp2 = conn.getresponse()
            resp2.read()
            self.assertEqual(resp2.status, 401)

            # 正确 token 放行
            conn.request(
                "POST",
                "/exec/sync-risk-context",
                body=b"{}",
                headers={"Authorization": "Bearer secret-bearer", "Content-Type": "application/json"},
            )
            resp3 = conn.getresponse()
            body3 = json.loads(resp3.read().decode("utf-8"))
            self.assertEqual(resp3.status, 200)
            self.assertTrue(body3["ok"])
            conn.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_kill_switch_and_unlock_http_return_non_2xx_on_failure(self) -> None:
        pg = FakePG()
        svc = eng.ExecutionEngineService(
            pg_query=pg.query,
            gitea_fetcher=lambda _p, _r: SAMPLE_STRATEGY_SOURCE,
            gitea_branch_checker=lambda _c: True,
            frm_fetcher=lambda: {"regime": "NORMAL", "global_position_scale": 1.0, "trading_halt_recommended": False, "bucket_risk_gates": []},
            hk_request=lambda _m, path, _b: (
                (200, {"ok": True, "failed_tickets": [22]})
                if path == "/exec/kill-switch"
                else (403, {"ok": False, "detail": "forbidden"})
            ),
            sandbox_evaluator=lambda payload: eval_latest_signal.evaluate_latest_signal({**payload, "allow_local_fallback": True}),
            hk_snapshot_fetcher=lambda: {"equity": 10000.0, "positions_by_magic": {}},
            alert_sender=lambda _t, _b: None,
            clock=lambda: 1_760_018_050,
            exec_hmac_secret=b"http-test-secret",
        )
        server = eng.create_http_server("127.0.0.1", 0, service=svc, auth_token="secret-bearer")
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            headers = {"Authorization": "Bearer secret-bearer", "Content-Type": "application/json"}
            conn.request("POST", "/exec/kill-switch", body=json.dumps({"scope": "all", "mode": "flatten_and_freeze", "reason": "drill"}), headers=headers)
            resp_ks = conn.getresponse()
            body_ks = json.loads(resp_ks.read().decode("utf-8"))
            self.assertEqual(resp_ks.status, 502)
            self.assertFalse(body_ks["ok"])
            self.assertEqual(body_ks["failed_tickets"], [22])

            conn.request("POST", "/exec/unlock", body=json.dumps({"unlock_bridge": True, "reason": "drill"}), headers=headers)
            resp_un = conn.getresponse()
            body_un = json.loads(resp_un.read().decode("utf-8"))
            self.assertEqual(resp_un.status, 403)
            self.assertFalse(body_un["ok"])
            conn.close()
        finally:
            server.shutdown()
            server.server_close()


class TestFinalReviewFixes(unittest.TestCase):
    def _build_service(
        self,
        pg: FakePG,
        *,
        hk_handler: object | None = None,
        snapshot: dict[str, object] | None = None,
    ) -> tuple[eng.ExecutionEngineService, list[tuple[str, str, bytes]], list[tuple[str, str]]]:
        hk_calls: list[tuple[str, str, bytes]] = []
        alerts: list[tuple[str, str]] = []

        def _hk(method: str, path: str, body: bytes) -> tuple[int, dict[str, object]]:
            hk_calls.append((method, path, body))
            if hk_handler is not None:
                return hk_handler(method, path, body)  # type: ignore[operator]
            if path.startswith("/exec/deals"):
                return 200, {"deals": []}
            return 200, {"ok": True, "status": "FILLED"}

        svc = eng.ExecutionEngineService(
            pg_query=pg.query,
            gitea_fetcher=lambda _p, _r: SAMPLE_STRATEGY_SOURCE,
            gitea_branch_checker=lambda _c: True,
            frm_fetcher=lambda: {"regime": "NORMAL", "global_position_scale": 1.0, "trading_halt_recommended": False, "bucket_risk_gates": []},
            hk_request=_hk,
            sandbox_evaluator=lambda payload: eval_latest_signal.evaluate_latest_signal({**payload, "allow_local_fallback": True}),
            hk_snapshot_fetcher=lambda: snapshot or {"equity": 10000.0, "positions_by_magic": {}},
            alert_sender=lambda t, b: alerts.append((t, b)),
            clock=lambda: 1_760_018_050,
            exec_hmac_secret=b"final-fix-secret",
        )
        return svc, hk_calls, alerts

    def test_emergency_closed_zeroes_expected_position_and_exposure_sql(self) -> None:
        pg = FakePG()
        pg.expected_positions = [{"strategy_id": "STRAT_A", "magic": 41001, "symbol": "XAUUSD-ECN", "expected_signed_lots": 0.0}]
        svc, _hk, _alerts = self._build_service(pg, snapshot={"equity": 10000.0, "positions_by_magic": {}})
        rec = svc.reconcile(1_760_018_050)
        self.assertEqual(rec["drift_count"], 0)
        rec_sql = next(sql for sql, _ in pg.sql_log if "/* EXPECTED_POSITIONS */" in sql)
        self.assertIn("WHERE status IN ('filled', 'partial', 'emergency_closed')", rec_sql)
        self.assertIn("WHEN status = 'emergency_closed' THEN 0::numeric", rec_sql)

        svc.evaluate_and_dispatch({"strategy_id": "xau_demo_v1"})
        open_sql = next(sql for sql, _ in pg.sql_log if "/* OPEN_EXPOSURES */" in sql)
        self.assertIn("WHERE ei.status IN ('filled', 'partial', 'emergency_closed')", open_sql)
        self.assertIn("status <> 'emergency_closed'", open_sql)
        lock_sql = next(sql for sql, _ in pg.sql_log if "pg_advisory_xact_lock(9041003)" in sql)
        self.assertIn("WHERE ei.status IN ('filled', 'partial', 'emergency_closed')", lock_sql)
        self.assertIn("status <> 'emergency_closed'", lock_sql)

    def test_auto_freeze_verifies_hk_ok_and_records_freeze_failed(self) -> None:
        pg = FakePG()
        pg.portfolio_state["hwm_equity"] = 10000.0
        svc, _hk, alerts = self._build_service(
            pg,
            hk_handler=lambda _m, path, _b: (502, {"ok": False, "error": "hk down"}) if path == "/exec/kill-switch" else (200, {"deals": []}),
            snapshot={
                "equity": 9300.0,
                "positions_by_magic": {"41001": [{"ticket": 10, "symbol": "XAUUSD-ECN", "type": 0, "volume": 0.02, "sl": 0.0}]},
            },
        )
        # 1) reconcile: 裸奔单 + 回撤触线均因 HK 失败记录 freeze_failed:* 并升级 P0
        rec = svc.reconcile(1_760_018_050)
        self.assertTrue(any(a.startswith("freeze_failed:magic:41001:502") for a in rec["auto_actions"]))
        self.assertTrue(any(a.startswith("freeze_failed:portfolio:502") for a in rec["auto_actions"]))
        self.assertFalse(any(a in ("hk_freeze_magic:41001", "portfolio_freeze_only") for a in rec["auto_actions"]))
        self.assertTrue(any("裸奔单自动冻结失败" in t for t, _ in alerts))
        self.assertTrue(any("回撤触线自动冻结失败" in t for t, _ in alerts))

        # 2) L2 -6% 冻结失败：不得谎报“已撤挂单禁开新仓”，审计 action 为 freeze_failed:portfolio_l2_dd:502
        alerts.clear()
        pg.sql_log.clear()
        svc._apply_l2_freeze_actions(
            strategy_id="STRAT_A",
            magic=41001,
            trace_id="tr-l2-fail",
            l2_meta={"recommended_action": "freeze_only", "portfolio_dd_pct": -6.5},
            reasons=["PORTFOLIO_MAX_DD_BREACH"],
        )
        self.assertTrue(any("自动冻结失败" in t for t, _ in alerts))
        self.assertFalse(any("已撤挂单禁开新仓" in b for _, b in alerts))
        all_sql = "\n".join(sql for sql, _ in pg.sql_log)
        self.assertIn("freeze_failed:portfolio_l2_dd:502".encode("utf-8").hex(), all_sql)

    def test_gate_artifact_query_filters_source_sha256(self) -> None:
        pg = FakePG()
        svc, _hk, _alerts = self._build_service(pg)
        bars = _sample_bars(count=30, start_ts=1_760_000_000)
        svc.evaluate_and_dispatch({"strategy_id": "xau_demo_v1", "bars": bars, "now_ts": 1_760_018_050})
        ga_sql = next(sql for sql, _ in pg.sql_log if "/* GATE_ARTIFACT */" in sql)
        self.assertIn("stage = 'G4' AND (payload ? 'source_sha256')", ga_sql)

    def test_kill_switch_failed_tickets_sets_ok_false_and_alerts_p0(self) -> None:
        pg = FakePG()
        svc, _hk, alerts = self._build_service(
            pg,
            hk_handler=lambda _m, _p, _b: (200, {"ok": True, "failed_tickets": [77, 88]}),
        )
        res = svc.kill_switch({"scope": "all", "mode": "flatten_and_freeze", "reason": "drill", "operator": "cio"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["failed_tickets"], [77, 88])
        self.assertTrue(any("强平失败" in t and "77" in b for t, b in alerts))

    def test_frm_quant_service_token_priority_and_hk_default_url(self) -> None:
        captured_headers: dict[str, str] = {}

        class _DummyResp:
            status = 200

            def __enter__(self) -> "_DummyResp":
                return self

            def __exit__(self, *_a: object) -> bool:
                return False

            def read(self) -> bytes:
                return b'{"regime":"NORMAL"}'

        def _fake_urlopen(req: object, timeout: int = 0) -> _DummyResp:
            captured_headers.clear()
            captured_headers.update(dict(getattr(req, "headers", {})))
            captured_headers["_url"] = str(getattr(req, "full_url", ""))
            return _DummyResp()

        with (
            mock.patch.dict(os.environ, {"FRM_QUANT_SERVICE_TOKEN": "new-tok", "FRM_SERVICE_TOKEN": "old-tok"}, clear=False),
            mock.patch.object(eng.urllib.request, "urlopen", side_effect=_fake_urlopen),
        ):
            eng._default_frm_fetcher()
        self.assertEqual(captured_headers.get("X-frm-service-token"), "new-tok")

        with (
            mock.patch.dict(os.environ, {"FRM_QUANT_SERVICE_TOKEN": "", "FRM_SERVICE_TOKEN": "old-tok"}, clear=False),
            mock.patch.object(eng.urllib.request, "urlopen", side_effect=_fake_urlopen),
        ):
            eng._default_frm_fetcher()
        self.assertEqual(captured_headers.get("X-frm-service-token"), "old-tok")

        env_clean = {k: v for k, v in os.environ.items() if k != "HK_BRIDGE_URL"}
        with (
            mock.patch.dict(os.environ, env_clean, clear=True),
            mock.patch.object(eng.urllib.request, "urlopen", side_effect=_fake_urlopen),
        ):
            sender = eng._default_hk_request_factory(b"sec")
            sender("GET", "/exec/deals?from_ts=0&to_ts=1", b"")
        self.assertTrue(captured_headers["_url"].startswith("http://100.84.210.46:8700/exec/deals"))

        script_text = (EXEC_DIR / "install_execution_engine.sh").read_text(encoding="utf-8")
        self.assertIn("HK_BRIDGE_URL=http://100.84.210.46:8700", script_text)
        self.assertIn("FRM_QUANT_SERVICE_TOKEN=", script_text)
        self.assertNotIn("100.64.0.1", script_text)


if __name__ == "__main__":
    unittest.main()
