"""Task 2 TDD 测试：HK 执行桥 /symbols/catalog 与 NUC 中继白名单校验。"""

from __future__ import annotations

import importlib.util
import io
import os
import pathlib
import sys
import tempfile
import types
import unittest
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load_module_with_stubs(module_name: str, file_path: pathlib.Path, extra_env: dict[str, str] | None = None) -> types.ModuleType:
    stub_mt5 = types.ModuleType("MetaTrader5")
    stub_mt5.TIMEFRAME_M1 = 1
    stub_mt5.TIMEFRAME_M5 = 5
    stub_mt5.TIMEFRAME_M15 = 15
    stub_mt5.TIMEFRAME_H1 = 16385
    stub_mt5.TIMEFRAME_H4 = 16388
    stub_mt5.TIMEFRAME_D1 = 16408
    stub_mt5.SYMBOL_TRADE_MODE_FULL = 4
    stub_mt5.last_error = lambda: (0, "OK")
    stub_mt5.terminal_info = lambda: SimpleNamespace(connected=True)
    stub_mt5.account_info = lambda: SimpleNamespace(login=1404139, server="VTMarkets-Demo", trade_mode=0)
    stub_mt5.symbols_get = lambda: []
    stub_mt5.symbol_select = lambda _sym, _en: True
    stub_mt5.symbol_info_tick = lambda _sym: SimpleNamespace(bid=1.0, ask=1.001, time=1797000000)

    old_env = dict(os.environ)
    injected: dict[str, types.ModuleType | None] = {"MetaTrader5": sys.modules.get("MetaTrader5")}
    try:
        if extra_env:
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

        spec = importlib.util.spec_from_file_location(module_name, file_path)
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


class TestBridgeAndRelayCatalog(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.bridge = _load_module_with_stubs(
            "test_mt5_bridge_mod",
            REPO_ROOT / "p1_hk_bridge" / "mt5_bridge.py",
            {"BRIDGE_LOG_DIR": cls._tmpdir.name, "BRIDGE_HMAC_SECRET": "a" * 64},
        )
        cls.relay = _load_module_with_stubs(
            "test_nuc_relay_mod",
            REPO_ROOT / "p2_n8n_workflows" / "nuc_bridge_relay.py",
            {
                "RELAY_LOG_DIR": cls._tmpdir.name,
                "BRIDGE_HMAC_SECRET": "a" * 64,
                "RELAY_AUTH_TOKEN": "test_relay_token_123456",
            },
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def test_infer_asset_class_maps_mt5_paths_and_prefixes(self) -> None:
        fn = getattr(self.bridge, "infer_asset_class")
        self.assertEqual(fn("XAUUSD-ECN", "Metals\\ECN"), "METAL")
        self.assertEqual(fn("EURUSD-ECN", "Forex\\Major"), "FX")
        self.assertEqual(fn("NAS100.", "Indices\\US"), "INDEX")
        self.assertEqual(fn("USOUSD", "Energies\\Oil"), "ENERGY")
        self.assertEqual(fn("BTCUSD", "Crypto\\Major"), "CRYPTO")
        self.assertEqual(fn("AAPL.US", "Stocks\\US"), "OTHER")

    def test_build_symbols_catalog_filters_disabled_and_by_asset_class(self) -> None:
        fn = getattr(self.bridge, "build_symbols_catalog")
        fake_symbols = [
            SimpleNamespace(
                name="EURUSD-ECN",
                description="Euro vs US Dollar",
                path="Forex\\Major",
                trade_mode=4,
                visible=True,
                digits=5,
                point=0.00001,
                trade_contract_size=100000.0,
                trade_tick_value=1.0,
                trade_tick_size=0.00001,
                volume_min=0.01,
                volume_max=100.0,
                volume_step=0.01,
                filling_mode=2,
                trade_stops_level=0,
                spread=8,
                spread_float=True,
                swap_long=-4.2,
                swap_short=1.5,
                swap_mode=1,
                swap_rollover3days=3,
            ),
            SimpleNamespace(
                name="BTCUSD",
                description="Bitcoin",
                path="Crypto\\Major",
                trade_mode=4,
                visible=True,
                digits=2,
                point=0.01,
                trade_contract_size=1.0,
                trade_tick_value=0.01,
                trade_tick_size=0.01,
                volume_min=0.01,
                volume_max=10.0,
                volume_step=0.01,
                filling_mode=2,
                trade_stops_level=50,
                spread=180,
                spread_float=True,
                swap_long=-20.0,
                swap_short=-20.0,
                swap_mode=2,
                swap_rollover3days=3,
            ),
            SimpleNamespace(
                name="XAGUSD-CLOSEONLY",
                description="Silver Close Only",
                path="Metals\\Spot",
                trade_mode=3,  # 非 FULL，应过滤
                visible=True,
                digits=3,
                point=0.001,
                trade_contract_size=5000.0,
                trade_tick_value=5.0,
                trade_tick_size=0.001,
                volume_min=0.01,
                volume_max=50.0,
                volume_step=0.01,
                filling_mode=2,
                trade_stops_level=10,
                spread=20,
                spread_float=True,
                swap_long=-1.0,
                swap_short=-1.0,
                swap_mode=1,
                swap_rollover3days=3,
            ),
        ]
        with (
            mock.patch.object(self.bridge.mt5, "symbols_get", return_value=fake_symbols),
            mock.patch.object(self.bridge.mt5, "terminal_info", return_value=SimpleNamespace(connected=True)),
            mock.patch.object(self.bridge.mt5, "symbol_info_tick", return_value=SimpleNamespace(bid=1.085, ask=1.08508, time=1797000000)),
        ):
            res = fn(asset_classes={"FX", "METAL", "INDEX", "ENERGY"})

        self.assertEqual(res["count"], 1)
        self.assertEqual(len(res["symbols"]), 1)
        row = res["symbols"][0]
        self.assertEqual(row["symbol"], "EURUSD-ECN")
        self.assertEqual(row["inferred_asset_class"], "FX")
        self.assertEqual(row["swap_long"], -4.2)
        self.assertEqual(row["swap_short"], 1.5)
        self.assertEqual(row["bid"], 1.085)

    def test_relay_catalog_query_validation(self) -> None:
        handler = object.__new__(self.relay.RelayHandler)
        handler.headers = {"Authorization": f"Bearer {self.relay.RELAY_AUTH_TOKEN}"}
        sent: list[tuple[int, object]] = []
        forwarded: list[tuple[str, str]] = []
        handler._send_json = lambda code, payload: sent.append((code, payload))  # type: ignore[method-assign]
        handler._forward = lambda method, target, body=b"": forwarded.append((method, target))  # type: ignore[method-assign]

        handler.path = "/symbols/catalog?asset_classes=FX,METAL,INDEX,ENERGY"
        handler.do_GET()
        self.assertEqual(forwarded, [("GET", "/symbols/catalog?asset_classes=FX%2CMETAL%2CINDEX%2CENERGY")])
        self.assertEqual(sent, [])

        forwarded.clear()
        handler.path = "/symbols/catalog?asset_classes=FX;DROP"
        handler.do_GET()
        self.assertEqual(forwarded, [])
        self.assertEqual(sent[0][0], 400)


if __name__ == "__main__":
    unittest.main()
