"""Task 4 TDD 测试：Mac 确定性 5 维选标打分、双层风控粒度、相关性与 Gemini Neon 别名防污染。"""

from __future__ import annotations

import math
import pathlib
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
MAC_KIT_DIR = REPO_ROOT / "p3_research_pipeline" / "mac_dev_kit"
if str(MAC_KIT_DIR) not in sys.path:
    sys.path.insert(0, str(MAC_KIT_DIR))


def _make_bars(closes: list[float], spread: int = 10, start_ts: int = 1750000000, vol: int = 2000) -> list[dict[str, float | int]]:
    bars: list[dict[str, float | int]] = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i > 0 else c
        h = max(o, c) * 1.005
        l = min(o, c) * 0.995
        bars.append(
            {
                "time": start_ts + i * 86400,
                "open": round(o, 5),
                "high": round(h, 5),
                "low": round(l, 5),
                "close": round(c, 5),
                "tick_volume": vol,
                "spread": spread,
            }
        )
    return bars


class TestUniverseScoringAndSelector(unittest.TestCase):
    def test_granularity_nas100_passes_100k_with_small_account_warning(self) -> None:
        import universe_scoring as us

        nas_spec = {
            "symbol": "NAS100.",
            "volume_min": 0.1,
            "trade_tick_value": 0.01,
            "trade_tick_size": 0.01,
            "point": 0.01,
        }
        res = us.evaluate_granularity(nas_spec, atr14_d1=300.0, reference_equity=100000.0, small_account_equity=10000.0)
        self.assertTrue(res["hard_pass"])
        self.assertTrue(res["small_account_warning"])
        self.assertAlmostEqual(res["min_lot_risk_usd"], 75.0, places=2)

        huge_spec = {
            "symbol": "HUGE_IDX",
            "volume_min": 1.0,
            "trade_tick_value": 1.0,
            "trade_tick_size": 0.01,
            "point": 0.01,
        }
        res_fail = us.evaluate_granularity(huge_spec, atr14_d1=10.0, reference_equity=100000.0, small_account_equity=10000.0)
        # 2.5 * 10 * 1.0 * (1.0 / 0.01) = 2500 > 500
        self.assertFalse(res_fail["hard_pass"])
        self.assertIn("GRANULARITY_FAIL", res_fail["reason"])

    def test_hard_filters_reject_stale_quotes_short_history_and_high_spread(self) -> None:
        import universe_scoring as us

        now_ts = 1797000000
        good_closes = [1.10 + 0.002 * math.sin(i / 5.0) + 0.0005 * i for i in range(160)]
        catalog = [
            {
                "symbol": "STALE_FX",
                "inferred_asset_class": "FX",
                "point": 0.00001,
                "trade_tick_value": 1.0,
                "trade_tick_size": 0.00001,
                "volume_min": 0.01,
                "spread": 8,
                "swap_long": -1.0,
                "swap_short": 0.5,
                "bid": 1.1,
                "ask": 1.10008,
                "tick_time": now_ts - 80 * 3600,
            },
            {
                "symbol": "SHORT_HIST",
                "inferred_asset_class": "FX",
                "point": 0.00001,
                "trade_tick_value": 1.0,
                "trade_tick_size": 0.00001,
                "volume_min": 0.01,
                "spread": 8,
                "swap_long": -1.0,
                "swap_short": 0.5,
                "bid": 1.1,
                "ask": 1.10008,
                "tick_time": now_ts - 60,
            },
            {
                "symbol": "HIGH_SPREAD",
                "inferred_asset_class": "FX",
                "point": 0.00001,
                "trade_tick_value": 1.0,
                "trade_tick_size": 0.00001,
                "volume_min": 0.01,
                "spread": 5000,  # 0.05 >> 15% ATR
                "swap_long": -1.0,
                "swap_short": 0.5,
                "bid": 1.1,
                "ask": 1.15,
                "tick_time": now_ts - 60,
            },
        ]
        bars = {
            "STALE_FX": _make_bars(good_closes),
            "SHORT_HIST": _make_bars(good_closes[:80]),
            "HIGH_SPREAD": _make_bars(good_closes, spread=5000),
        }
        out = us.score_universe_candidates(catalog, bars, active_symbols=[], now_ts=now_ts)
        self.assertEqual(len(out["shortlist"]), 0)
        rej = {r["symbol"]: r["reason"] for r in out["rejected"]}
        self.assertIn("STALE_QUOTE", rej["STALE_FX"])
        self.assertIn("INSUFFICIENT_HISTORY", rej["SHORT_HIST"])
        self.assertIn("HIGH_SPREAD_FRICTION", rej["HIGH_SPREAD"])

    def test_correlation_penalizes_collinear_assets_and_rewards_orthogonal(self) -> None:
        import universe_scoring as us

        now_ts = 1797000000
        xau = [2000.0 + 15.0 * math.sin(i / 4.0) + 2.0 * i for i in range(180)]
        collinear = [30.0 + 0.225 * math.sin(i / 4.0) + 0.03 * i for i in range(180)]
        orthogonal = [100.0 + 2.0 * math.cos(i / 2.3) + 1.5 * math.sin(i * 1.7) for i in range(180)]

        spec_base = {
            "inferred_asset_class": "FX",
            "point": 0.001,
            "trade_tick_value": 0.1,
            "trade_tick_size": 0.001,
            "volume_min": 0.01,
            "spread": 10,
            "swap_long": -1.0,
            "swap_short": -1.0,
            "bid": 100.0,
            "ask": 100.01,
            "tick_time": now_ts - 30,
        }
        catalog = [
            {**spec_base, "symbol": "COLLIN_SYM", "bid": 30.0, "ask": 30.01},
            {**spec_base, "symbol": "ORTHO_SYM", "bid": 100.0, "ask": 100.01},
        ]
        bars = {
            "XAUUSD-ECN": _make_bars(xau),
            "COLLIN_SYM": _make_bars(collinear),
            "ORTHO_SYM": _make_bars(orthogonal),
        }
        out = us.score_universe_candidates(catalog, bars, active_symbols=["XAUUSD-ECN"], now_ts=now_ts)
        scores = {row["symbol"]: row for row in out["shortlist"]}
        self.assertGreater(scores["COLLIN_SYM"]["max_abs_corr"], 0.8)
        self.assertLess(scores["ORTHO_SYM"]["max_abs_corr"], 0.35)
        self.assertGreater(scores["ORTHO_SYM"]["subscores"]["correlation"], scores["COLLIN_SYM"]["subscores"]["correlation"])

    def test_rank_active_pool_for_strategy_distinguishes_trend_vs_mean_reversion(self) -> None:
        import universe_scoring as us

        trend_prices = [100.0 + 1.2 * i for i in range(140)]
        chop_prices = [100.0 + (2.0 if i % 2 == 0 else -2.0) for i in range(140)]
        specs = [
            {"symbol": "TREND_SYM", "asset_class": "METAL"},
            {"symbol": "CHOP_SYM", "asset_class": "FX"},
        ]
        bars = {
            "TREND_SYM": _make_bars(trend_prices),
            "CHOP_SYM": _make_bars(chop_prices),
        }
        trend_rank = us.rank_active_pool_for_strategy(specs, bars, style="trend")
        mr_rank = us.rank_active_pool_for_strategy(specs, bars, style="mean_reversion")
        self.assertEqual(trend_rank[0]["symbol"], "TREND_SYM")
        self.assertEqual(mr_rank[0]["symbol"], "CHOP_SYM")

    def test_resolve_mac_model_identity_blocks_role_alias_pollution(self) -> None:
        import mac_universe_selector as sel

        self.assertEqual(sel.resolve_mac_model_identity("researcher", "researcher"), ("google-oauth", "gemini-4-neon"))
        self.assertEqual(sel.resolve_mac_model_identity("constructor", None), ("google-oauth", "gemini-4-neon"))
        self.assertEqual(sel.resolve_mac_model_identity("researcher", "gemini-4-neon-exp"), ("google-oauth", "gemini-4-neon-exp"))
        self.assertEqual(sel.resolve_mac_model_identity("quantdev", "quantdev"), ("omlx-local", "Qwen4-35B-A3B-4bit"))

    def test_sanitize_llm_proposal_rejects_hallucinated_symbols(self) -> None:
        import mac_universe_selector as sel

        shortlist_set = {"EURUSD-ECN", "USOUSD"}
        raw_items = [
            {"symbol": "EURUSD-ECN", "action": "onboard", "blackout_tags": ["USD_MACRO", "EUR_MACRO"]},
            {"symbol": "FAKE_COIN_999", "action": "onboard", "blackout_tags": ["CRYPTO"]},
        ]
        cleaned = sel.sanitize_proposed_symbols(raw_items, allowed_onboard=shortlist_set, active_symbols={"XAUUSD-ECN"}, max_new=4, pool_cap_remaining=10)
        self.assertEqual([x["symbol"] for x in cleaned], ["EURUSD-ECN"])

    def test_tick_time_zero_rejected_as_stale_and_prefilter_drops_stale(self) -> None:
        import mac_universe_selector as sel
        import universe_scoring as us

        now_ts = 1797000000
        good_closes = [1.10 + 0.001 * i for i in range(150)]
        stale_zero = {
            "symbol": "ZERO_TICK",
            "inferred_asset_class": "FX",
            "point": 0.00001,
            "trade_tick_value": 1.0,
            "trade_tick_size": 0.00001,
            "volume_min": 0.01,
            "spread": 5,
            "bid": 1.1,
            "ask": 1.10005,
            "tick_time": 0,
        }
        out = us.score_universe_candidates([stale_zero], {"ZERO_TICK": _make_bars(good_closes)}, active_symbols=[], now_ts=now_ts)
        self.assertEqual(len(out["shortlist"]), 0)
        self.assertIn("STALE_QUOTE", out["rejected"][0]["reason"])

        pre = sel._pre_filter_catalog_for_snapshot([stale_zero], active_set=set(), limit=25, now_ts=now_ts)
        self.assertEqual(pre, [])
        self.assertEqual(sel.derive_action_type([{"action": "retire"}]), "retire")
        self.assertEqual(sel.derive_action_type([{"action": "onboard"}, {"action": "retire"}]), "rebalance_pool")


if __name__ == "__main__":
    unittest.main()
