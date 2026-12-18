"""Task 3 TDD 测试：NUC :8702 选标目录缓存、70% IS 强制截断、OpenBB 静默降级与 WF-10 提案代理。"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
import urllib.error
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKTEST_DIR = REPO_ROOT / "p3_research_pipeline" / "backtest_engine"


def _load_oos_service(log_dir: str) -> types.ModuleType:
    old_env = dict(os.environ)
    old_path = list(sys.path)
    try:
        sys.path.insert(0, str(BACKTEST_DIR))
        os.environ.update(
            {
                "BACKTEST_LOG_DIR": log_dir,
                "BACKTEST_AUTH_TOKEN": "bt_test_token_1234567890",
                "RELAY_BASE_URL": "http://172.17.0.1:8701",
                "RELAY_AUTH_TOKEN": "relay_test_token_1234567890",
                "N8N_BASE_URL": "http://127.0.0.1:5678",
                "OPENBB_MACRO_BASE_URL": "http://127.0.0.1:8090",
                "OPENBB_MACRO_ENDPOINTS_JSON": json.dumps({"vix": "/api/v1/macro/vix"}),
                "OPENBB_TIMEOUT_SEC": "1",
            }
        )
        spec = importlib.util.spec_from_file_location(
            "test_oos_backtest_service_mod",
            BACKTEST_DIR / "oos_backtest_service.py",
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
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


class TestOosUniverseEndpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.svc = _load_oos_service(cls._tmpdir.name)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def test_is_snapshot_truncates_unregistered_symbol_to_70_percent(self) -> None:
        fn = getattr(self.svc, "fetch_universe_is_snapshot")
        raw_bars = [
            {"time": 1700000000 + i * 86400, "open": 100.0 + i, "high": 102.0 + i, "low": 99.0 + i, "close": 101.0 + i, "tick_volume": 1000, "spread": 10}
            for i in range(200)
        ]
        relay_resp = json.dumps({"symbol": "EURUSD-ECN", "timeframe": "D1", "count": 200, "rates": raw_bars}).encode("utf-8")

        with (
            mock.patch.object(self.svc, "fetch_market_bars", return_value=[]),
            mock.patch.object(self.svc.urllib.request, "urlopen", return_value=_FakeHTTPResponse(200, relay_resp)),
        ):
            res = fn("EURUSD-ECN", timeframe="D1", count=200)

        self.assertEqual(res["source"], "hk_relay_is_truncated")
        self.assertEqual(res["total_raw_count"], 200)
        self.assertEqual(res["count"], 140)
        self.assertEqual(len(res["bars"]), 140)
        self.assertEqual(res["bars"][-1]["time"], raw_bars[139]["time"])
        # 确保后 30% OOS 绝不出现在返回值中
        oos_times = {b["time"] for b in raw_bars[140:]}
        returned_times = {b["time"] for b in res["bars"]}
        self.assertTrue(oos_times.isdisjoint(returned_times))

        with self.assertRaises(ValueError):
            fn("EURUSD-ECN", timeframe="M15", count=200)

    def test_catalog_uses_15m_ttl_cache_and_supports_refresh(self) -> None:
        fn = getattr(self.svc, "fetch_universe_catalog")
        self.svc._CATALOG_CACHE.clear()
        catalog_payload = json.dumps({"count": 1, "filtered_asset_classes": ["FX"], "symbols": [{"symbol": "EURUSD-ECN"}]}).encode("utf-8")

        with (
            mock.patch.object(self.svc, "_psql_query", return_value='[{"symbol":"XAUUSD-ECN","status":"paper_demo"}]'),
            mock.patch.object(self.svc.urllib.request, "urlopen", return_value=_FakeHTTPResponse(200, catalog_payload)) as m_open,
        ):
            r1 = fn(refresh=False, asset_classes="FX")
            r2 = fn(refresh=False, asset_classes="FX")
            r3 = fn(refresh=True, asset_classes="FX")

        self.assertEqual(m_open.call_count, 2)
        self.assertFalse(r1["cached"])
        self.assertTrue(r2["cached"])
        self.assertFalse(r3["cached"])
        self.assertEqual(r1["current_registry"][0]["symbol"], "XAUUSD-ECN")

    def test_macro_context_degrades_gracefully_when_openbb_timeout_or_invalid(self) -> None:
        fn = getattr(self.svc, "fetch_macro_context")
        db_macro = json.dumps([{"series_id": "CPI", "actual": 2.9}])
        db_blackouts = json.dumps([{"symbol": "XAUUSD-ECN", "event_name": "FOMC"}])

        with (
            mock.patch.object(self.svc, "_psql_query", side_effect=[db_macro, db_blackouts]),
            mock.patch.object(self.svc.urllib.request, "urlopen", side_effect=urllib.error.URLError("timed out")),
        ):
            res = fn()

        self.assertEqual(res["macro_source_mode"], "mt5_only_fallback")
        self.assertEqual(res["openbb_status"], "degraded_fallback")
        self.assertEqual(len(res["db_macro_indicators"]), 1)
        self.assertEqual(len(res["recent_blackouts"]), 1)

    def test_forward_universe_proposal_validates_payload_and_proxies_locally(self) -> None:
        fn = getattr(self.svc, "forward_universe_proposal")
        with self.assertRaises(ValueError):
            fn({"proposal_id": "univ_1", "action_type": "invalid", "proposed_symbols": []})

        valid_payload = {
            "proposal_id": "univ_20261218_230000",
            "trace_id": "trace_univ_001",
            "action_type": "onboard",
            "proposed_by": "mac_selector+researcher+constructor",
            "model_provider": "google-oauth",
            "model_id": "gemini-4-neon",
            "macro_source_mode": "mt5_only_fallback",
            "proposed_symbols": [{"symbol": "EURUSD-ECN", "action": "onboard"}],
            "research_rationale": "降低与黄金和纳指的相关性",
        }
        captured_urls: list[str] = []

        def _fake_urlopen(req: object, timeout: int = 30) -> _FakeHTTPResponse:
            captured_urls.append(getattr(req, "full_url"))
            return _FakeHTTPResponse(200, json.dumps({"ok": True, "proposal_id": valid_payload["proposal_id"]}).encode("utf-8"))

        with mock.patch.object(self.svc.urllib.request, "urlopen", side_effect=_fake_urlopen):
            code, body = fn(valid_payload)

        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(captured_urls, ["http://127.0.0.1:5678/webhook/wf10/universe-propose"])


if __name__ == "__main__":
    unittest.main()
