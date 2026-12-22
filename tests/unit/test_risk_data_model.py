"""TDD 单元测试：GlobalRiskModelV1 统一风险数据模型、十席共享/差异化投影、跨期 Diff 与 SQL CISA 红线。"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
P36_DIR = REPO_ROOT / "p3_6_global_risk_layer"


def _sample_snapshot() -> dict[str, Any]:
    return {
        "meta": {
            "snapshot_hash": "891ad1040bb93358",
            "updated_at": "2026-12-22T07:00:00Z",
            "data_mode": "LIVE_KEYLESS_GLOBAL",
            "data_trust_status": "VERIFIED_LIVE",
            "provider_summary": {"prices": "yfinance", "macro": "FRED"},
            "row_count_prices": 1799,
            "row_count_macro": 1820,
            "start_date": "2019-10-24",
            "end_date": "2026-12-21",
            "lineage": [
                {
                    "source_name": "Yahoo Finance Global ETF",
                    "category": "PRICES",
                    "status": "OK",
                    "series_count": 24,
                    "latest_date": "2026-12-21",
                    "latency_ms": 420.5,
                    "detail": "24 vertices synced",
                },
                {
                    "source_name": "FRED Macro",
                    "category": "MACRO",
                    "status": "DEGRADED",
                    "series_count": 15,
                    "latest_date": "2026-12-20",
                    "latency_ms": 1150.0,
                    "detail": "1 series lagged",
                },
            ],
        },
        "regime_banner": {
            "regime": "FRAGILE",
            "composite_stress_score": 46.6,
            "stress_slope_5d": -13.8,
            "data_trust_status": "VERIFIED_LIVE",
            "headline_summary": "结构脆弱态：表观波动受控但 G4 利差、期权左尾偏度或局部信用存在分化摩擦。",
            "spy_garch_evt_es_975_pct": 4.68,
            "absorption_ratio_pct": 86.1,
            "hy_oas_pct": 3.65,
            "spread_10y_2y_bps": 42.0,
            "fed_net_liquidity_bn": 5899.7,
            "vix_level": 16.93,
            "vix_term_ratio": 0.854,
            "skew_level": 147.0,
            "move_level": 87.0,
            "nfci_index": -0.41,
            "carry_unwind_score": 13.0,
        },
        "tail_risks": [
            {
                "symbol": "SPY",
                "name": "US S&P 500 Large Cap",
                "category": "US_EQUITY",
                "liquidity_horizon_days": 10,
                "cond_volatility_1d": 0.0156,
                "ewma_var_975": 0.031,
                "ewma_es_975": 0.0383,
                "garch_evt_var_975": 0.037,
                "garch_evt_es_975": 0.0468,
                "tail_gap_bps": 85.0,
                "es_to_var_ratio": 1.26,
                "frtb_lh_es_975": 0.148,
                "gpd_xi": 0.088,
                "model_status": "ACTIVE",
            },
            {
                "symbol": "BIZD",
                "name": "US Private Credit / BDC Proxy",
                "category": "GLOBAL_CREDIT",
                "liquidity_horizon_days": 120,
                "cond_volatility_1d": 0.0112,
                "ewma_var_975": 0.021,
                "ewma_es_975": 0.0255,
                "garch_evt_var_975": 0.029,
                "garch_evt_es_975": 0.0342,
                "tail_gap_bps": 87.0,
                "es_to_var_ratio": 1.18,
                "frtb_lh_es_975": 0.371,
                "gpd_xi": 0.241,
                "model_status": "ACTIVE",
            },
        ],
        "stylized_facts": [
            {
                "symbol": "SPY",
                "ann_volatility": 0.184,
                "skewness": -0.55,
                "excess_kurtosis": 13.6,
                "hill_tail_index": 2.22,
                "leverage_corr": -0.17,
                "abs_return_autocorr_lag1": 0.31,
                "worst_1d_loss": -0.109,
            },
            {
                "symbol": "BIZD",
                "ann_volatility": 0.165,
                "skewness": -1.42,
                "excess_kurtosis": 22.8,
                "hill_tail_index": 2.05,
                "leverage_corr": -0.22,
                "abs_return_autocorr_lag1": 0.38,
                "worst_1d_loss": -0.145,
            },
        ],
        "contagion": {
            "symbols": ["SPY", "BIZD"],
            "shrinkage_delta": 0.041,
            "sample_condition_number": 98.4,
            "shrunk_condition_number": 31.2,
            "shrunk_corr_matrix": [[1.0, 0.62], [0.62, 1.0]],
            "tail_dep_matrix": [[1.0, 0.44], [0.44, 1.0]],
            "estimated_t_dof": 5.4,
            "absorption_ratio_current": 0.861,
            "absorption_ratio_zscore": 1.12,
            "absorption_history_dates": ["2026-12-19", "2026-12-21"],
            "absorption_history_values": [0.842, 0.861],
            "key_contagion_pairs": [
                {
                    "pair": "SPY / BIZD",
                    "asset_a": "SPY",
                    "asset_b": "BIZD",
                    "linear_corr": 0.62,
                    "tail_dep_lambda": 0.44,
                    "contagion_spread": 0.18,
                }
            ],
        },
        "credit_liquidity": {
            "yield_curve_tenors": ["2Y", "10Y"],
            "yield_curve_current": [4.12, 4.54],
            "yield_curve_1m_ago": [4.25, 4.48],
            "spread_10y_2y_bps": 42.0,
            "spread_10y_3m_bps": 18.0,
            "sofr_effr_spread_bps": 4.0,
            "ig_oas_pct": 0.89,
            "hy_oas_pct": 3.65,
            "eu_hy_oas_pct": 3.41,
            "hy_ig_decompression_pct": 2.76,
            "fed_net_liquidity_bn": 5899.7,
            "fed_net_liq_4w_change_pct": -1.24,
            "fed_cb_swaps_mn": 120.0,
            "btp_bund_spread_bps": 118.0,
            "us_jp_10y_spread_bps": 325.0,
            "vix_current": 16.93,
            "vix3m_current": 19.82,
            "vix_term_ratio": 0.854,
            "skew_current": 147.0,
            "move_current": 87.0,
            "ovx_current": 34.2,
            "carry_unwind_stress_score": 13.0,
            "simm_margin_squeeze_score": 31.5,
            "wrong_way_risk_corr_60d": 0.28,
            "global_sovereign_10y": [{"country": "US", "tenor": "10Y", "yield_pct": 4.54, "spread_vs_us10y_bps": 0.0}],
            "merton_sectors": [
                {
                    "symbol": "KRE",
                    "sector_name": "US Regional Banks",
                    "equity_vol_ann": 0.34,
                    "implied_asset_vol": 0.11,
                    "distance_to_default": 2.18,
                    "implied_pd_1y_pct": 1.46,
                    "dd_1y_change": -0.35,
                    "warning_level": "WATCH",
                }
            ],
            "history_dates": ["2026-12-19", "2026-12-21"],
            "net_liq_history_bn": [5950.0, 5899.7],
            "hy_oas_history_pct": [3.58, 3.65],
            "kre_dd_history": [2.25, 2.18],
        },
        "default_portfolio": {
            "frtb_risk": {
                "es_1d_ewma_975": 0.019,
                "es_1d_garch_evt_975": 0.024,
                "es_10d_unadjusted_975": 0.076,
                "es_frtb_lh_adjusted_975": 0.112,
                "liquidity_multiplier": 1.47,
                "sum_standalone_es_1d": 0.036,
                "diversification_benefit_pct": 33.3,
            },
            "cvar_optimization": {
                "symbols": ["SPY", "BIZD"],
                "input_weights": {"SPY": 0.7, "BIZD": 0.3},
                "optimal_weights": {"SPY": 0.85, "BIZD": 0.15},
                "current_var_975": 0.021,
                "optimal_var_975": 0.017,
                "current_cvar_975": 0.028,
                "optimal_cvar_975": 0.022,
                "cvar_reduction_pct": 21.4,
                "current_ann_vol": 0.15,
                "optimal_ann_vol": 0.12,
                "raw_sharpe": 1.15,
                "deflated_sharpe_prob": 0.82,
                "stress_replays": [
                    {
                        "scenario_id": "covid_2020",
                        "scenario_name": "2020 COVID Shock",
                        "description": "Global dash for cash",
                        "current_cum_return_pct": -22.5,
                        "optimized_cum_return_pct": -14.1,
                        "current_max_drawdown_pct": -26.8,
                        "optimized_max_drawdown_pct": -17.3,
                    }
                ],
                "hypothetical_outcomes": [
                    {
                        "shock_id": "jpy_carry_unwind",
                        "shock_name": "日债套息踩踏",
                        "description": "BOJ hike shock",
                        "current_pnl_pct": -6.8,
                        "optimized_pnl_pct": -3.9,
                        "improvement_pct": 2.9,
                    }
                ],
            },
            "sr26_2_backtest": {
                "window_days": 250,
                "confidence_level": 0.99,
                "ewma_breaches": 6,
                "ewma_kupiec_pvalue": 0.04,
                "ewma_traffic_light": "YELLOW",
                "garch_evt_breaches": 2,
                "garch_evt_kupiec_pvalue": 0.74,
                "garch_evt_traffic_light": "GREEN",
                "dates": ["2026-12-19", "2026-12-21"],
                "realized_pnl_pct": [-0.4, 0.3],
                "ewma_var_threshold_pct": [-1.8, -1.9],
                "evt_var_threshold_pct": [-2.3, -2.4],
            },
        },
        "data_quality": [
            {
                "symbol": "SPY",
                "observations": 1799,
                "stale_zero_return_days": 0,
                "nmrf_warning": False,
                "glitches_repaired": 0,
                "max_drawdown_1d": -0.109,
            },
            {
                "symbol": "BIZD",
                "observations": 1799,
                "stale_zero_return_days": 5,
                "nmrf_warning": True,
                "glitches_repaired": 1,
                "max_drawdown_1d": -0.145,
            },
        ],
    }


def _sample_risk_gate() -> dict[str, Any]:
    return {
        "schema_version": "2.1.0",
        "generated_at": "2026-12-22T07:00:05Z",
        "snapshot_hash": "891ad1040bb93358",
        "data_trust_status": "VERIFIED_LIVE",
        "regime": "FRAGILE",
        "composite_stress_score": 46.6,
        "stress_slope_5d": -13.8,
        "global_position_scale": 0.8,
        "trading_halt_recommended": False,
        "halt_reasons": [],
        "bucket_risk_gates": [
            {
                "bucket": "US_EQUITY",
                "asset_count": 7,
                "representative_symbols": ["SPY", "QQQ", "IWM", "XLF"],
                "avg_es_1d_pct": 4.2,
                "max_es_1d_pct": 5.5,
                "max_gpd_xi": 0.14,
                "bucket_position_scale": 0.8,
                "bucket_halt_recommended": False,
            },
            {
                "bucket": "GLOBAL_CREDIT",
                "asset_count": 5,
                "representative_symbols": ["LQD", "HYG", "BIZD"],
                "avg_es_1d_pct": 2.9,
                "max_es_1d_pct": 3.42,
                "max_gpd_xi": 0.241,
                "bucket_position_scale": 0.5,
                "bucket_halt_recommended": False,
            },
        ],
        "symbol_overrides": [
            {
                "mt5_symbol": "NAS100.",
                "asset_class": "US_EQUITY",
                "proxy_symbol": "QQQ",
                "garch_evt_es_1d_pct": 5.1,
                "gpd_xi": 0.11,
                "contagion_pair": "QQQ/TLT",
                "contagion_tail_lambda": 0.29,
                "lot_scale_factor": 0.8,
                "symbol_halt_recommended": False,
            }
        ],
    }


def _sample_watchlist() -> list[dict[str, Any]]:
    return [
        {
            "symbol": "ORCL",
            "company_name": "Oracle Corp",
            "sector": "AI_INFRA",
            "status": "OK",
            "status_reason": "",
            "filing_end_date": "2026-08-31",
            "share_price": 175.2,
            "market_cap_bn": 486.0,
            "short_term_debt_bn": 12.1,
            "long_term_debt_bn": 84.5,
            "operating_lease_debt_bn": 19.8,
            "total_broad_debt_bn": 116.4,
            "free_cash_flow_bn": 9.4,
            "fcf_to_debt_pct": 8.08,
            "interest_coverage": 4.6,
            "hist_vol_ann": 0.36,
            "cboe_atm_iv": 0.41,
            "cboe_put_skew_25d": 0.08,
            "jump_distance_to_default": 3.4,
            "pd_5y_pct": 4.25,
            "synthetic_5y_cds_bps": 165.0,
            "implied_rating": "BBB-",
            "data_source": "SEC_EDGAR_XBRL",
        }
    ]


def _sample_models() -> list[dict[str, Any]]:
    return [
        {
            "model_id": "M01_GARCH_EVT",
            "title": "GARCH(1,1)-EVT Tail Risk",
            "reference_file": "tail_risk.md",
            "tier": "TIER_1",
            "status": "VALIDATED",
            "assumptions_and_limits": "Requires >= 30 tail exceedances",
            "markdown_body": "# GARCH-EVT",
        }
    ]


def _sample_security() -> dict[str, Any]:
    return {
        "runtime_uid": 10001,
        "non_root_compliant": True,
        "config_readonly_verified": True,
        "fred_key_configured": True,
        "sec_user_agent_configured": True,
        "write_token_enabled": True,
        "quant_service_token_enabled": True,
        "openbb_v5_providers": ["yfinance", "fred"],
        "data_trust_status": "VERIFIED_LIVE",
        "snapshot_hash": "891ad1040bb93358",
        "lineage": _sample_snapshot()["meta"]["lineage"],
        "recent_audit_events": [
            {
                "ts": "2026-12-22T07:00:00Z",
                "severity": "INFO",
                "category": "SYSTEM",
                "event": "SNAPSHOT_BUILT",
                "message": "Built snapshot",
                "metadata": {},
            }
        ],
    }


def _load_risk_model_module() -> Any:
    mod_path = P36_DIR / "risk_data_model.py"
    spec = importlib.util.spec_from_file_location("risk_data_model", mod_path)
    assert spec and spec.loader, f"模块缺失: {mod_path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules["risk_data_model"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestRiskDataModel(unittest.TestCase):
    def test_normalize_merges_vertices_kpis_and_shared_core(self) -> None:
        mod = _load_risk_model_module()
        model = mod.normalize_risk_terminal_payload(
            snapshot=_sample_snapshot(),
            risk_gate=_sample_risk_gate(),
            watchlist=_sample_watchlist(),
            models=_sample_models(),
            security=_sample_security(),
            source="FRM_LIVE_8703",
        )
        self.assertEqual(model["schema_version"], "risk_model_v1")
        self.assertEqual(model["shared_core"]["regime"], "FRAGILE")
        self.assertAlmostEqual(model["shared_core"]["global_position_scale"], 0.8)
        self.assertEqual(len(model["kpi_8"]), 8)
        self.assertEqual(len(model["vertices"]), 2)
        spy = next(v for v in model["vertices"] if v["symbol"] == "SPY")
        self.assertAlmostEqual(spy["garch_evt_es_pct"], 4.68, places=2)
        self.assertAlmostEqual(spy["hill_tail_index"], 2.22, places=2)
        self.assertEqual(spy["nmrf_warning"], False)

        bizd = next(v for v in model["vertices"] if v["symbol"] == "BIZD")
        self.assertEqual(bizd["nmrf_warning"], True)
        self.assertEqual(bizd["asset_bucket"], "GLOBAL_CREDIT")

    def test_all_ten_seats_share_core_and_have_distinct_slices(self) -> None:
        mod = _load_risk_model_module()
        model = mod.normalize_risk_terminal_payload(
            snapshot=_sample_snapshot(),
            risk_gate=_sample_risk_gate(),
            watchlist=_sample_watchlist(),
            models=_sample_models(),
            security=_sample_security(),
            source="FRM_LIVE_8703",
        )
        all_seats = mod.build_all_seat_projections(
            model,
            history_meta={"total_days": 1799, "normal_days": 1100, "fragile_days": 450, "stress_days": 200, "crisis_days": 49},
        )
        expected_seats = {
            "researcher",
            "constructor",
            "quantdev",
            "macro",
            "validator",
            "risk",
            "pm",
            "compliance",
            "cio-advisor",
            "sre",
        }
        self.assertEqual(set(all_seats["seats"].keys()), expected_seats)
        self.assertGreaterEqual(len(all_seats["coverage_matrix"]), 8)

        # 所有 10 席必须共享完全一致的 snapshot_hash 与 regime
        for seat_id, proj in all_seats["seats"].items():
            self.assertEqual(proj["shared_core"]["snapshot_hash"], "891ad1040bb93358", seat_id)
            self.assertEqual(proj["shared_core"]["regime"], "FRAGILE", seat_id)
            self.assertEqual(proj["api_endpoint"], f"/api/risk-model/seat/{seat_id}")
            self.assertTrue(proj["seat_slice"], f"{seat_id} 缺少专属分析切片")

        # 核验关键席位的差异化专属字段
        self.assertIn("tail_gap_leaders", all_seats["seats"]["validator"]["seat_slice"])
        self.assertIn("sr26_2_backtest", all_seats["seats"]["validator"]["seat_slice"])
        self.assertIn("top_contagion_pairs", all_seats["seats"]["constructor"]["seat_slice"])
        self.assertIn("credit_watchlist_high_risk", all_seats["seats"]["risk"]["seat_slice"])
        self.assertIn("liquidity_plumbing", all_seats["seats"]["macro"]["seat_slice"])
        self.assertIn("lineage_health", all_seats["seats"]["sre"]["seat_slice"])
        self.assertIn("non_root_compliant", all_seats["seats"]["compliance"]["seat_slice"]["security_posture"])
        self.assertIn("hypothetical_shocks", all_seats["seats"]["cio-advisor"]["seat_slice"])
        self.assertIn("symbol_overrides", all_seats["seats"]["quantdev"]["seat_slice"])

        with self.assertRaises(KeyError):
            mod.build_seat_projection(model, "unknown_seat")

    def test_snapshot_diff_and_vertex_rows_extraction(self) -> None:
        mod = _load_risk_model_module()
        snap_a = _sample_snapshot()
        snap_b = _sample_snapshot()
        snap_b["meta"]["snapshot_hash"] = "aaaa1111bbbb2222"
        snap_b["regime_banner"]["regime"] = "STRESS"
        snap_b["regime_banner"]["composite_stress_score"] = 61.2
        snap_b["tail_risks"][0]["garch_evt_es_975"] = 0.0615

        gate_a = _sample_risk_gate()
        gate_b = _sample_risk_gate()
        gate_b["regime"] = "STRESS"
        gate_b["composite_stress_score"] = 61.2
        gate_b["global_position_scale"] = 0.5
        gate_b["bucket_risk_gates"][0]["bucket_position_scale"] = 0.5

        m_a = mod.normalize_risk_terminal_payload(snap_a, gate_a, _sample_watchlist(), _sample_models(), _sample_security())
        m_b = mod.normalize_risk_terminal_payload(snap_b, gate_b, _sample_watchlist(), _sample_models(), _sample_security())

        diff = mod.diff_model_snapshots(m_a, m_b)
        self.assertTrue(diff["regime_changed"])
        self.assertEqual(diff["left_regime"], "FRAGILE")
        self.assertEqual(diff["right_regime"], "STRESS")
        self.assertAlmostEqual(diff["stress_score_delta"], 14.6, places=2)
        self.assertAlmostEqual(diff["position_scale_delta"], -0.3, places=2)
        self.assertEqual(diff["vertex_es_deltas"][0]["symbol"], "SPY")
        self.assertGreater(diff["vertex_es_deltas"][0]["es_delta_pct"], 1.4)

        v_rows = mod.extract_vertex_history_rows(m_a, ref_date="2026-12-21")
        self.assertEqual(len(v_rows), 2)
        self.assertEqual(v_rows[0]["ref_date"], "2026-12-21")
        self.assertEqual(v_rows[0]["snapshot_hash"], "891ad1040bb93358")

    def test_sql_init_enforces_cisa_append_only_on_model_snapshots(self) -> None:
        sql_text = (P36_DIR / "01_init_p3_6_global_risk_tables.sql").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS global_risk_model_snapshots", sql_text)
        self.assertIn("CREATE TABLE IF NOT EXISTS global_risk_vertex_history", sql_text)
        self.assertIn("REVOKE UPDATE, DELETE, TRUNCATE ON global_risk_model_snapshots FROM quant_app", sql_text)
        self.assertIn("global_risk_model_snapshots", sql_text.split("DO $$")[1])


if __name__ == "__main__":
    unittest.main()
