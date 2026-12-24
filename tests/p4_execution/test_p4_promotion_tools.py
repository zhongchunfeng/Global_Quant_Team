"""P4 推广与运维三件套单元测试（纯标准库 unittest）：
1. p3_5_aaia_blackbox/02_record_cio_signoff.py（向后兼容 + G4 供应链指纹绑定 + strategy 原子更新）
2. p4_execution_engine/04_sync_symbol_swaps.py（HK /symbols/catalog 真实掉期同步 + 单事务审计）
3. p4_execution_engine/05_run_g0_g4_promotion.py（IS 预检 + Gitea 幂等同步 + WF-05/WF-06 推进 + CIO 命令生成）
"""

from __future__ import annotations

import ast
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import re
import shlex
import stat
import sys
import tempfile
import types
import unittest
import urllib.error
from typing import Any
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SIGNOFF_PATH = REPO_ROOT / "p3_5_aaia_blackbox" / "02_record_cio_signoff.py"
SYNC_SWAPS_PATH = REPO_ROOT / "p4_execution_engine" / "04_sync_symbol_swaps.py"
PROMOTION_PATH = REPO_ROOT / "p4_execution_engine" / "05_run_g0_g4_promotion.py"
P3_BASELINE_PATH = REPO_ROOT / "p3_research_pipeline" / "05_test_baseline_g0_g4.py"
HEX_DECODE_RE = re.compile(r"decode\('([0-9a-fA-F]+)',\s*'hex'\)")


def _load_module(mod_name: str, file_path: pathlib.Path) -> types.ModuleType:
    if not file_path.exists():
        raise FileNotFoundError(f"缺少目标脚本: {file_path}")
    spec = importlib.util.spec_from_file_location(mod_name, file_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _decode_sql_hex_payloads(sql: str) -> list[str]:
    return [bytes.fromhex(m.group(1)).decode("utf-8") for m in HEX_DECODE_RE.finditer(sql)]


def _max_control_depth(node: ast.AST, depth: int = 0) -> int:
    control_types = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)
    best = depth
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        next_depth = depth + 1 if isinstance(child, control_types) else depth
        best = max(best, _max_control_depth(child, next_depth))
    return best


class _FakeHTTPResponse:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _make_http_error(url: str, code: int, body: Any) -> urllib.error.HTTPError:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if not isinstance(body, str) else body.encode("utf-8")
    return urllib.error.HTTPError(url, code, f"HTTP {code}", hdrs=None, fp=io.BytesIO(raw))


def _sample_signoff_ctx(
    *,
    symbols: list[str] | None = None,
    ic_count: int = 4,
    veto: bool = False,
    wf06_trace: str = "wf06_trace_20261224",
) -> dict[str, Any]:
    ic_rows = [
        {"id": i + 1, "actor": f"seat_{i}", "veto_flag": (veto and i == 1)}
        for i in range(ic_count)
    ]
    return {
        "strategy": {
            "strategy_id": "xau_donchian_1700000000",
            "symbols": ["XAUUSD-ECN"] if symbols is None else symbols,
            "stage": "G4",
            "magic": None,
        },
        "latest_wf06_trace_id": wf06_trace,
        "ic_rows": ic_rows,
        "latest_oos": {"oos_sharpe": 1.65},
    }


class TestScriptStandardsAndPermissions(unittest.TestCase):
    def test_scripts_stdlib_only_executable_and_low_nesting(self) -> None:
        for path in (SYNC_SWAPS_PATH, PROMOTION_PATH):
            mode = os.stat(path).st_mode
            self.assertTrue(bool(mode & stat.S_IXUSR), f"{path} 必须具备可执行权限")

        stdlib_names = set(sys.stdlib_module_names) | {"__future__"}
        for path in (SIGNOFF_PATH, SYNC_SWAPS_PATH, PROMOTION_PATH):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".")[0]
                        self.assertIn(root, stdlib_names, f"{path.name} 引入了非标准库: {root}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    root = node.module.split(".")[0]
                    self.assertIn(root, stdlib_names, f"{path.name} 引入了非标准库: {root}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    depth = _max_control_depth(node)
                    self.assertLessEqual(depth, 3, f"{path.name}:{node.name} 嵌套深度 {depth} > 3")


class TestCioSignoffEnhancements(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module("p35_record_cio_signoff", SIGNOFF_PATH)

    def test_backward_compatible_cli_and_record_signoff_without_new_args(self) -> None:
        ctx = _sample_signoff_ctx()
        captured_sql: list[str] = []

        def fake_psql(_container: str, _user: str, sql: str) -> dict[str, Any]:
            captured_sql.append(sql)
            return {
                "decision_log_id": 101,
                "ts": "2026-12-24T08:00:00Z",
                "trace_id": "wf06_trace_20261224",
                "hitl_status": "approved_by_human",
                "prev_hash": "000000000000",
                "record_hash": "abcdef123456",
                "audit_id": 202,
                "promoted_to_g5": True,
                "g4_bundle_written": False,
                "magic": 202600,
            }

        buf = io.StringIO()
        with (
            mock.patch.object(self.mod, "get_pg_user", return_value="quant_app"),
            mock.patch.object(self.mod, "fetch_strategy_context", return_value=ctx),
            mock.patch.object(self.mod, "run_psql_json", side_effect=fake_psql),
            contextlib.redirect_stdout(buf),
        ):
            rc = self.mod.main([
                "--strategy-id", "xau_donchian_1700000000",
                "--decision", "approve",
                "--reason", "旧版 Web 控制台兼容调用测试",
                "--capital-cap", "10000",
                "--promote-g5",
            ])

        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["promoted_to_g5"])
        self.assertFalse(out["g4_bundle_written"])
        self.assertEqual(out["magic"], 202600)
        self.assertEqual(len(captured_sql), 1)
        sql = captured_sql[0]
        self.assertNotIn("g4_promotion_bundle", sql)
        self.assertIn("'g4_bundle_written', false", sql)
        self.assertIn("SET stage = 'G5', capital_cap = 10000.0, updated_at = now()", sql)
        self.assertIn("RETURNING stage, magic", sql)

    def test_promote_g5_with_g4_bundle_magic_and_backtest_dd_sql_contract(self) -> None:
        ctx = _sample_signoff_ctx(symbols=["XAUUSD-ECN"])
        captured_sql: list[str] = []
        upper_sha = "A" * 64
        commit40 = "0123456789abcdef0123456789abcdef01234567"

        def fake_psql(_container: str, _user: str, sql: str) -> dict[str, Any]:
            captured_sql.append(sql)
            return {
                "decision_log_id": 102,
                "ts": "2026-12-24T08:05:00Z",
                "trace_id": "wf06_trace_20261224",
                "hitl_status": "approved_by_human",
                "prev_hash": "abcdef123456",
                "record_hash": "123456abcdef",
                "audit_id": 203,
                "promoted_to_g5": True,
                "g4_bundle_written": True,
                "magic": 202601,
            }

        buf = io.StringIO()
        with (
            mock.patch.object(self.mod, "get_pg_user", return_value="quant_app"),
            mock.patch.object(self.mod, "fetch_strategy_context", return_value=ctx),
            mock.patch.object(self.mod, "run_psql_json", side_effect=fake_psql),
            contextlib.redirect_stdout(buf),
        ):
            rc = self.mod.main([
                "--strategy-id", "xau_donchian_1700000000",
                "--decision", "approve",
                "--reason", "CIO复核无误并绑定G4供应链指纹",
                "--capital-cap", "15000",
                "--promote-g5",
                "--file-path", "strategies/xau_donchian_h1.py",
                "--git-commit", commit40,
                "--source-sha256", upper_sha,
                "--timeframe", "H1",
                "--params-json", '{"lookback": 48, "atr_period": 14}',
                "--magic", "202601",
                "--backtest-max-dd", "8.45",
            ])

        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["g4_bundle_written"])
        self.assertEqual(out["magic"], 202601)

        sql = captured_sql[0]
        self.assertIn("g4b AS (", sql)
        self.assertIn("INSERT INTO gate_artifact (strategy_id, stage, kind, git_commit, author, payload)", sql)
        self.assertIn("ON CONFLICT (strategy_id, stage, kind) DO UPDATE", sql)
        self.assertIn("RETURNING kind", sql)
        self.assertIn("'g4_bundle_written', (SELECT kind FROM g4b) = 'g4_promotion_bundle'", sql)
        self.assertIn("magic = 202601", sql)
        self.assertIn("kill_criteria = COALESCE(kill_criteria, '{}'::jsonb) || convert_from(decode(", sql)

        decoded = _decode_sql_hex_payloads(sql)
        json_objs = []
        for item in decoded:
            try:
                parsed = json.loads(item)
                if isinstance(parsed, dict):
                    json_objs.append(parsed)
            except json.JSONDecodeError:
                pass

        g4_payload = next(obj for obj in json_objs if "source_sha256" in obj and "hitl_approved" in obj)
        self.assertEqual(g4_payload["file_path"], "strategies/xau_donchian_h1.py")
        self.assertEqual(g4_payload["source_sha256"], "a" * 64)
        self.assertEqual(g4_payload["symbol"], "XAUUSD-ECN")
        self.assertEqual(g4_payload["timeframe"], "H1")
        self.assertEqual(g4_payload["params"], {"lookback": 48, "atr_period": 14})
        self.assertEqual(g4_payload["defense_line"], "HITL_HUMAN")
        self.assertEqual(g4_payload["hitl_status"], "approved_by_human")
        self.assertTrue(g4_payload["hitl_approved"])
        self.assertEqual(g4_payload["linked_wf06_trace_id"], "wf06_trace_20261224")
        self.assertEqual(g4_payload["backtest_max_dd_pct"], 8.45)

        kill_patch = next(obj for obj in json_objs if obj == {"backtest_max_dd_pct": 8.45})
        self.assertEqual(kill_patch["backtest_max_dd_pct"], 8.45)

    def test_sql_injection_payload_is_strictly_hex_encoded(self) -> None:
        ctx = _sample_signoff_ctx()
        captured_sql: list[str] = []

        with mock.patch.object(
            self.mod, "run_psql_json", side_effect=lambda _c, _u, s: captured_sql.append(s) or {"ok": True}
        ):
            self.mod.record_signoff(
                container="n8n_postgres",
                pg_user="quant_app",
                strategy_id="xau_inj'; DROP TABLE strategy; --",
                decision="approve",
                reason="reason'; DELETE FROM audit_log; --",
                trace_id="",
                capital_cap=5000.0,
                promote_g5=True,
                override_veto=False,
                ctx=ctx,
                file_path="strategies/xau.py",
                git_commit="abcdef1234",
                source_sha256="b" * 64,
                symbol="XAUUSD-ECN",
                timeframe="H1",
                params={"note": "'; TRUNCATE strategy; --"},
                magic=202602,
                backtest_max_dd=6.5,
            )

        sql = captured_sql[0]
        self.assertNotIn("DROP TABLE", sql)
        self.assertNotIn("DELETE FROM audit_log", sql)
        self.assertNotIn("TRUNCATE strategy", sql)

    def test_strict_validation_rejects_malformed_inputs(self) -> None:
        ctx = _sample_signoff_ctx()
        valid_kwargs: dict[str, Any] = {
            "container": "n8n_postgres",
            "pg_user": "quant_app",
            "strategy_id": "xau_donchian_1",
            "decision": "approve",
            "reason": "CIO 完整复核通过",
            "trace_id": "",
            "capital_cap": 10000.0,
            "promote_g5": True,
            "override_veto": False,
            "ctx": ctx,
            "file_path": "strategies/xau.py",
            "git_commit": "abcdef1",
            "source_sha256": "c" * 64,
            "symbol": "XAUUSD-ECN",
            "timeframe": "H1",
            "params": {"lookback": 48},
            "magic": 202601,
            "backtest_max_dd": 9.5,
        }

        invalid_cases: list[tuple[str, dict[str, Any]]] = [
            ("zero_cap", {"capital_cap": 0.0}),
            ("neg_cap", {"capital_cap": -1.0}),
            ("nan_cap", {"capital_cap": float("nan")}),
            ("inf_cap", {"capital_cap": float("inf")}),
            ("bool_cap", {"capital_cap": True}),
            ("partial_bundle_only_path", {"git_commit": None, "source_sha256": None}),
            ("partial_bundle_missing_sha", {"source_sha256": None}),
            ("bundle_without_promote_g5", {"promote_g5": False}),
            ("short_commit", {"git_commit": "abc123"}),
            ("non_hex_commit", {"git_commit": "zzzzzzz"}),
            ("short_sha", {"source_sha256": "a" * 63}),
            ("non_hex_sha", {"source_sha256": "g" * 64}),
            ("empty_file_path", {"file_path": ""}),
            ("leading_slash_path", {"file_path": "/etc/passwd"}),
            ("traversal_path", {"file_path": "strategies/../secret.py"}),
            ("bad_char_path", {"file_path": "strategies/a b.py"}),
            ("bad_symbol", {"symbol": "XAUUSD;DROP"}),
            ("bad_timeframe", {"timeframe": "W1"}),
            ("lowercase_timeframe", {"timeframe": "h1"}),
            ("magic_zero", {"magic": 0}),
            ("magic_overflow", {"magic": 2147483648}),
            ("magic_bool", {"magic": True}),
            ("dd_zero", {"backtest_max_dd": 0.0}),
            ("dd_over_100", {"backtest_max_dd": 100.01}),
            ("dd_nan", {"backtest_max_dd": float("nan")}),
            ("dd_bool", {"backtest_max_dd": True}),
            ("params_not_dict", {"params": [1, 2]}),  # type: ignore[dict-item]
        ]

        for label, overrides in invalid_cases:
            with self.subTest(case=label):
                case_kwargs = dict(valid_kwargs)
                case_kwargs.update(overrides)
                with mock.patch.object(self.mod, "run_psql_json") as mock_psql:
                    with self.assertRaises(ValueError):
                        self.mod.record_signoff(**case_kwargs)
                    mock_psql.assert_not_called()

        for bad_json in ("not-json", "[1, 2, 3]", '{"x": NaN}', '{"x": Infinity}'):
            with self.subTest(bad_params_json=bad_json):
                with self.assertRaises(ValueError):
                    self.mod.parse_params_json(bad_json)

    def test_veto_and_incomplete_ic_still_blocked_without_override(self) -> None:
        veto_ctx = _sample_signoff_ctx(veto=True)
        with self.assertRaisesRegex(ValueError, "veto_flag=true"):
            self.mod.record_signoff(
                container="n8n_postgres",
                pg_user="quant_app",
                strategy_id="xau_1",
                decision="approve",
                reason="尝试绕过二防否决",
                trace_id="",
                capital_cap=None,
                promote_g5=True,
                override_veto=False,
                ctx=veto_ctx,
            )

        incomplete_ctx = _sample_signoff_ctx(ic_count=2)
        with self.assertRaisesRegex(ValueError, "四席评审记录"):
            self.mod.record_signoff(
                container="n8n_postgres",
                pg_user="quant_app",
                strategy_id="xau_1",
                decision="approve",
                reason="尝试绕过不完整投委会",
                trace_id="",
                capital_cap=None,
                promote_g5=True,
                override_veto=False,
                ctx=incomplete_ctx,
            )

    def test_reject_without_promote_and_bundle_without_backtest_dd(self) -> None:
        ctx = _sample_signoff_ctx()
        captured: list[str] = []

        with mock.patch.object(
            self.mod, "run_psql_json", side_effect=lambda _c, _u, s: captured.append(s) or {"magic": None}
        ):
            self.mod.record_signoff(
                container="n8n_postgres",
                pg_user="quant_app",
                strategy_id="xau_rej",
                decision="reject",
                reason="收益风险比不足，驳回准入",
                trace_id="",
                capital_cap=None,
                promote_g5=False,
                override_veto=False,
                ctx=ctx,
            )
            self.mod.record_signoff(
                container="n8n_postgres",
                pg_user="quant_app",
                strategy_id="xau_no_dd",
                decision="approve",
                reason="仅绑定指纹与magic不传回撤上限",
                trace_id="",
                capital_cap=8000.0,
                promote_g5=True,
                override_veto=False,
                ctx=ctx,
                file_path="strategies/xau.py",
                git_commit="1234567",
                source_sha256="d" * 64,
                symbol="XAUUSD-ECN",
                timeframe="H4",
                params={"lookback": 72},
                magic=202699,
                backtest_max_dd=None,
            )

        self.assertNotIn("prom AS (", captured[0])
        self.assertIn("SELECT magic FROM strategy WHERE strategy_id", captured[0])
        self.assertNotIn("kill_criteria =", captured[1])
        decoded = _decode_sql_hex_payloads(captured[1])
        g4_payload = next(
            json.loads(x) for x in decoded if x.startswith("{") and "hitl_approved" in x
        )
        self.assertNotIn("backtest_max_dd_pct", g4_payload)
        self.assertEqual(g4_payload["timeframe"], "H4")

    def test_g4_bundle_requires_magic_or_existing_strategy_magic(self) -> None:
        ctx_no_magic = _sample_signoff_ctx()
        ctx_no_magic["strategy"]["magic"] = None
        with mock.patch.object(self.mod, "run_psql_json") as mock_psql:
            with self.assertRaisesRegex(ValueError, "必须提供 --magic"):
                self.mod.record_signoff(
                    container="n8n_postgres",
                    pg_user="quant_app",
                    strategy_id="xau_missing_magic",
                    decision="approve",
                    reason="缺失 magic 推进 G5 应被拦截",
                    trace_id="",
                    capital_cap=10000.0,
                    promote_g5=True,
                    override_veto=False,
                    ctx=ctx_no_magic,
                    file_path="strategies/xau.py",
                    git_commit="1234567",
                    source_sha256="e" * 64,
                    symbol="XAUUSD-ECN",
                    timeframe="H1",
                    params={"lookback": 48},
                    magic=None,
                )
            mock_psql.assert_not_called()

        ctx_has_magic = _sample_signoff_ctx()
        ctx_has_magic["strategy"]["magic"] = 202688
        with mock.patch.object(self.mod, "run_psql_json", return_value={"g4_bundle_written": True, "magic": 202688}) as mock_psql:
            out = self.mod.record_signoff(
                container="n8n_postgres",
                pg_user="quant_app",
                strategy_id="xau_existing_magic",
                decision="approve",
                reason="复用策略表已有 magic 推进 G5",
                trace_id="",
                capital_cap=10000.0,
                promote_g5=True,
                override_veto=False,
                ctx=ctx_has_magic,
                file_path="strategies/xau.py",
                git_commit="1234567",
                source_sha256="e" * 64,
                symbol="XAUUSD-ECN",
                timeframe="H1",
                params={"lookback": 48},
                magic=None,
            )
            mock_psql.assert_called_once()
            self.assertEqual(out["magic"], 202688)


class TestSyncSymbolSwaps(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module("p4_sync_symbol_swaps", SYNC_SWAPS_PATH)

    def test_dry_run_computes_diff_without_db_write_and_never_leaks_token(self) -> None:
        secret = "SUPER_SECRET_RELAY_TOKEN_987654321"
        registered = [
            {"symbol": "XAUUSD-ECN", "swap_long": 0.0, "swap_short": 0.0, "swap_mode": 0, "swap_rollover3days": 3},
            {"symbol": "NAS100.", "swap_long": -2.5, "swap_short": 1.0, "swap_mode": 1, "swap_rollover3days": 5},
            {"symbol": "EURUSD-ECN", "swap_long": -1.0, "swap_short": 0.2, "swap_mode": 0, "swap_rollover3days": 3},
        ]
        catalog_resp = {
            "count": 2,
            "symbols": [
                {"symbol": "XAUUSD-ECN", "swap_long": -28.4, "swap_short": 12.1, "swap_mode": 0, "swap_rollover3days": 3},
                {"symbol": "NAS100.", "swap_long": -2.5, "swap_short": 1.0, "swap_mode": 1, "swap_rollover3days": 5},
            ],
        }

        seen_reqs: list[tuple[str, dict[str, str]]] = []
        psql_calls: list[str] = []

        def fake_urlopen(req: Any, timeout: int = 30) -> _FakeHTTPResponse:
            seen_reqs.append((req.full_url, dict(req.header_items())))
            return _FakeHTTPResponse(catalog_resp)

        def fake_psql(_c: str, _u: str, sql: str) -> Any:
            psql_calls.append(sql)
            return registered

        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"RELAY_AUTH_TOKEN": secret}, clear=False),
            mock.patch.object(self.mod, "get_pg_user", return_value="quant_app"),
            mock.patch.object(self.mod, "run_psql_json", side_effect=fake_psql),
            mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen),
            contextlib.redirect_stdout(buf),
        ):
            rc = self.mod.main(["--dry-run"])

        self.assertEqual(rc, 0)
        raw_out = buf.getvalue()
        self.assertNotIn(secret, raw_out)
        out = json.loads(raw_out)
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["registered_count"], 3)
        self.assertEqual(out["matched_count"], 2)
        self.assertEqual(out["changed_count"], 1)
        self.assertEqual(out["updated_count"], 0)
        self.assertEqual(out["missing_in_catalog"], ["EURUSD-ECN"])
        self.assertEqual(out["unchanged"], ["NAS100."])
        self.assertEqual(out["changes"][0]["symbol"], "XAUUSD-ECN")
        self.assertEqual(out["changes"][0]["after"]["swap_long"], -28.4)
        self.assertEqual(len(psql_calls), 1)
        self.assertNotIn("UPDATE", psql_calls[0])
        self.assertEqual(seen_reqs[0][1].get("Authorization"), f"Bearer {secret}")
        self.assertIn("/symbols/catalog?asset_classes=FX%2CMETAL%2CINDEX%2CENERGY", seen_reqs[0][0])

    def test_apply_updates_symbol_registry_and_writes_audit_log_in_single_txn(self) -> None:
        secret = "RELAY_SECRET_APPLY_XYZ"
        registered = [
            {"symbol": "XAUUSD-ECN", "swap_long": None, "swap_short": None, "swap_mode": 0, "swap_rollover3days": 3},
        ]
        catalog_resp = {
            "symbols": [
                {"symbol": "XAUUSD-ECN", "swap_long": -31.5, "swap_short": 14.2, "swap_mode": 0, "swap_rollover3days": 3},
            ],
        }
        psql_calls: list[str] = []

        def fake_psql(_c: str, _u: str, sql: str) -> Any:
            psql_calls.append(sql)
            if len(psql_calls) == 1:
                return registered
            return {"updated_symbols": ["XAUUSD-ECN"], "updated_count": 1, "audit_id": 77, "ts": "2026-12-24T08:10:00Z"}

        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"RELAY_AUTH_TOKEN": secret}, clear=False),
            mock.patch.object(self.mod, "get_pg_user", return_value="quant_app"),
            mock.patch.object(self.mod, "run_psql_json", side_effect=fake_psql),
            mock.patch.object(self.mod.urllib.request, "urlopen", return_value=_FakeHTTPResponse(catalog_resp)),
            contextlib.redirect_stdout(buf),
        ):
            rc = self.mod.main(["--relay-url", "http://172.17.0.1:8701", "--asset-classes", "METAL"])

        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["updated_count"], 1)
        self.assertEqual(out["audit_id"], 77)
        self.assertEqual(len(psql_calls), 2)

        update_sql = psql_calls[1]
        self.assertIn("UPDATE symbol_registry AS sr", update_sql)
        self.assertIn("updated_at = now()", update_sql)
        self.assertIn("INSERT INTO audit_log (actor, action, strategy_id, detail)", update_sql)
        self.assertIn("'ops_sync_swaps'", update_sql)
        self.assertIn("'SYNC_SYMBOL_SWAPS'", update_sql)
        self.assertIn("NULL", update_sql)

        decoded = [json.loads(item) for item in _decode_sql_hex_payloads(update_sql)]
        self.assertEqual(decoded[0], [{
            "symbol": "XAUUSD-ECN",
            "swap_long": -31.5,
            "swap_short": 14.2,
            "swap_mode": 0,
            "swap_rollover3days": 3,
        }])
        self.assertEqual(decoded[1]["changed_count"], 1)
        self.assertNotIn(secret, json.dumps(decoded))

    def test_dirty_catalog_swap_values_fail_closed_without_write(self) -> None:
        bad_entries: list[tuple[str, dict[str, Any]]] = [
            ("swap_long_nan", {"swap_long": float("nan"), "swap_short": 1.0, "swap_mode": 0, "swap_rollover3days": 3}),
            ("swap_short_inf", {"swap_long": -1.0, "swap_short": float("inf"), "swap_mode": 0, "swap_rollover3days": 3}),
            ("swap_long_bool", {"swap_long": True, "swap_short": 1.0, "swap_mode": 0, "swap_rollover3days": 3}),
            ("swap_mode_neg", {"swap_long": -1.0, "swap_short": 1.0, "swap_mode": -1, "swap_rollover3days": 3}),
            ("swap_mode_float", {"swap_long": -1.0, "swap_short": 1.0, "swap_mode": 1.5, "swap_rollover3days": 3}),
            ("swap_mode_bool", {"swap_long": -1.0, "swap_short": 1.0, "swap_mode": False, "swap_rollover3days": 3}),
            ("rollover_neg", {"swap_long": -1.0, "swap_short": 1.0, "swap_mode": 0, "swap_rollover3days": -1}),
            ("rollover_7", {"swap_long": -1.0, "swap_short": 1.0, "swap_mode": 0, "swap_rollover3days": 7}),
            ("rollover_bool", {"swap_long": -1.0, "swap_short": 1.0, "swap_mode": 0, "swap_rollover3days": True}),
        ]
        for label, entry in bad_entries:
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    self.mod.validate_swap_entry("XAUUSD-ECN", entry)

    def test_token_loading_env_file_and_error_redaction(self) -> None:
        secret = "ENV_FILE_SECRET_TOKEN_ABC"
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
            tf.write(f"# comment\nexport RELAY_AUTH_TOKEN='{secret}'\n")
            env_path = tf.name
        try:
            with mock.patch.dict(os.environ, {"RELAY_AUTH_TOKEN": ""}, clear=False):
                self.assertEqual(self.mod.load_relay_token(env_path), secret)
        finally:
            os.unlink(env_path)

        err = _make_http_error("http://172.17.0.1:8701/symbols/catalog", 401, f"bad token {secret}")
        with mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(RuntimeError) as ctx:
                self.mod.fetch_catalog("http://172.17.0.1:8701", "METAL", secret)
            self.assertNotIn(secret, str(ctx.exception))
            self.assertIn("[REDACTED]", str(ctx.exception))

        with self.assertRaises(ValueError):
            self.mod.validate_asset_classes("METAL,INVALID")
        with self.assertRaises(ValueError):
            self.mod.validate_relay_url("ftp://172.17.0.1:8701")

    def test_idempotent_noop_and_direct_pg_host_mode(self) -> None:
        registered = [
            {"symbol": "XAUUSD-ECN", "swap_long": -28.4, "swap_short": 12.1, "swap_mode": 0, "swap_rollover3days": 3},
        ]
        catalog = [
            {"symbol": "XAUUSD-ECN", "swap_long": -28.4, "swap_short": 12.1, "swap_mode": 0, "swap_rollover3days": 3},
        ]
        diff = self.mod.compute_swap_diff(registered, catalog)
        self.assertEqual(diff["changed_count"], 0)
        self.assertEqual(diff["unchanged"], ["XAUUSD-ECN"])
        sql = self.mod.build_sync_sql(diff, relay_url="http://172.17.0.1:8701", asset_classes="METAL")
        decoded = [json.loads(item) for item in _decode_sql_hex_payloads(sql)]
        self.assertEqual(decoded[0], [])

        fake_proc = mock.Mock(stdout='{"ok": true}')
        with (
            mock.patch.dict(
                os.environ,
                {"QUANT_PG_HOST": "n8n_postgres", "QUANT_PG_PORT": "5432", "QUANT_PG_USER": "quant_app"},
                clear=False,
            ),
            mock.patch.object(self.mod.subprocess, "run", return_value=fake_proc) as mock_run,
        ):
            self.assertEqual(self.mod.get_pg_user("n8n_postgres"), "quant_app")
            self.assertEqual(self.mod.run_psql_json("n8n_postgres", "quant_app", "SELECT 1;"), {"ok": True})
            cmd = mock_run.call_args.args[0]
            self.assertEqual(cmd[0], "psql")
            self.assertIn("n8n_postgres", cmd)

    def test_get_pg_user_enforces_least_privilege_without_superuser_probe(self) -> None:
        with (
            mock.patch.dict(os.environ, {"QUANT_PG_HOST": "", "QUANT_PG_USER": ""}, clear=False),
            mock.patch.object(self.mod.subprocess, "run") as mock_run,
        ):
            self.assertEqual(self.mod.get_pg_user("n8n_postgres"), "quant_app")
            mock_run.assert_not_called()

        with (
            mock.patch.dict(os.environ, {"QUANT_PG_HOST": "", "QUANT_PG_USER": "  "}, clear=False),
            mock.patch.object(self.mod.subprocess, "run") as mock_run,
        ):
            self.assertEqual(self.mod.get_pg_user("n8n_postgres"), "quant_app")
            mock_run.assert_not_called()

        with (
            mock.patch.dict(os.environ, {"QUANT_PG_HOST": "", "QUANT_PG_USER": "quant_ro_custom"}, clear=False),
            mock.patch.object(self.mod.subprocess, "run") as mock_run,
        ):
            self.assertEqual(self.mod.get_pg_user("n8n_postgres"), "quant_ro_custom")
            mock_run.assert_not_called()


class TestRunG0G4Promotion(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module("p4_run_g0_g4_promotion", PROMOTION_PATH)
        self.p3_mod = _load_module("p3_baseline_ref", P3_BASELINE_PATH)
        self.signoff_mod = _load_module("p35_signoff_ref", SIGNOFF_PATH)

    def test_default_source_matches_p3_baseline_and_external_file(self) -> None:
        self.assertEqual(self.mod.BASELINE_CODE, self.p3_mod.BASELINE_CODE)
        self.assertEqual(self.mod.load_strategy_source(None), self.p3_mod.BASELINE_CODE)

        with tempfile.NamedTemporaryFile("w", suffix=".py", encoding="utf-8", delete=False) as tf:
            tf.write("class CustomStrategy:\n    pass\n")
            custom_path = tf.name
        try:
            self.assertIn("CustomStrategy", self.mod.load_strategy_source(custom_path))
        finally:
            os.unlink(custom_path)

        with self.assertRaises(ValueError):
            self.mod.load_strategy_source("/nonexistent/path/strategy.py")

    def test_is_check_only_hits_evaluate_is_with_l0_ab_and_never_touches_oos_gitea_or_db(self) -> None:
        bt_token = "BACKTEST_SECRET_TOKEN_IS_ONLY"
        calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

        def fake_urlopen(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
            body = json.loads(req.data.decode("utf-8"))
            calls.append((req.full_url, body, dict(req.header_items())))
            return _FakeHTTPResponse({
                "stage": "IS_ONLY",
                "audit_passed": True,
                "metrics": {
                    "sharpe_annual": 1.85,
                    "net_return_pct": 18.4,
                    "max_drawdown_pct": 6.2,
                    "trades_count": 42,
                    "min_trades_met": True,
                    "swap_cost_usd": 145.5,
                    "rollover_nights": 68,
                    "gap_slippage_cost_usd": 32.0,
                    "gap_stop_count": 2,
                    "cost_drag_ratio": 0.142,
                    "swap_warnings": [],
                },
                "ab_comparison": {
                    "baseline_mode": "off",
                    "compare_mode": "scale_and_halt_crisis",
                    "compare_metrics": {
                        "sharpe_annual": 1.92,
                        "net_return_pct": 17.1,
                        "max_drawdown_pct": 5.1,
                        "trades_count": 38,
                        "swap_cost_usd": 120.0,
                        "rollover_nights": 55,
                        "gap_slippage_cost_usd": 20.0,
                        "gap_stop_count": 1,
                        "cost_drag_ratio": 0.125,
                        "swap_warnings": [],
                        "l0_filtered_signals": 4,
                        "risk_coverage_pct": 98.5,
                    },
                },
            })

        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"BACKTEST_AUTH_TOKEN": bt_token}, clear=False),
            mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen),
            contextlib.redirect_stdout(buf),
        ):
            rc = self.mod.main([
                "--mode", "is-check",
                "--params-json", '{"lookback": 48, "atr_period": 14, "sl_atr_mult": 2.5, "tp_atr_mult": 5.0}',
            ])

        self.assertEqual(rc, 0)
        raw_out = buf.getvalue()
        self.assertNotIn(bt_token, raw_out)
        out = json.loads(raw_out)
        self.assertEqual(out["mode"], "is-check")
        self.assertEqual(len(calls), 1)
        url, req_body, req_headers = calls[0]
        self.assertTrue(url.endswith("/evaluate/is"))
        self.assertNotIn("/evaluate/oos", url)
        self.assertTrue(req_body["compare_l0_gate"])
        self.assertEqual(req_body["l0_risk_gate_mode"], "off")
        self.assertEqual(req_headers.get("Authorization"), f"Bearer {bt_token}")

        item = out["results"][0]
        for key in (
            "sharpe_annual", "net_return_pct", "max_drawdown_pct", "trades_count",
            "swap_cost_usd", "rollover_nights", "gap_slippage_cost_usd",
            "gap_stop_count", "cost_drag_ratio", "swap_warnings", "l0_ab_comparison",
        ):
            self.assertIn(key, item)
        self.assertEqual(item["l0_ab_comparison"]["compare_mode"], "scale_and_halt_crisis")
        self.assertEqual(item["l0_ab_comparison"]["compare_metrics"]["l0_filtered_signals"], 4)

    def test_gitea_sync_branches_create_unchanged_and_update(self) -> None:
        source = self.mod.BASELINE_CODE
        expected_sha256 = hashlib.sha256(source.encode("utf-8")).hexdigest()
        commit_a = "1" * 40
        commit_b = "2" * 40
        commit_c = "3" * 40

        # 1. 文件不存在 (404) -> POST 创建
        methods_1: list[tuple[str, str]] = []

        def fake_create(req: Any, timeout: int = 30) -> _FakeHTTPResponse:
            methods_1.append((req.get_method(), req.full_url))
            if req.get_method() == "GET":
                raise _make_http_error(req.full_url, 404, {"message": "Not Found"})
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["branch"], "main")
            self.assertEqual(base64.b64decode(body["content"]).decode("utf-8"), source)
            return _FakeHTTPResponse({"commit": {"sha": commit_a}}, status=201)

        with mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_create):
            res1 = self.mod.sync_source_to_gitea(
                gitea_url="http://127.0.0.1:3001",
                gitea_repo="quant_cio/quant-strategies",
                gitea_path="strategies/xau_donchian_h1.py",
                strategy_id="xau_1",
                strategy_source=source,
                gitea_token="tok_gitea",
            )
        self.assertEqual(res1["action"], "created")
        self.assertEqual(res1["git_commit"], commit_a)
        self.assertEqual(res1["source_sha256"], expected_sha256)
        self.assertEqual([m[0] for m in methods_1], ["GET", "POST"])

        # 2. 文件已存在且内容完全一致 (200) -> 幂等不提交，查 branches/main
        methods_2: list[tuple[str, str]] = []
        encoded_same = base64.b64encode(source.encode("utf-8")).decode("ascii")

        def fake_unchanged(req: Any, timeout: int = 30) -> _FakeHTTPResponse:
            methods_2.append((req.get_method(), req.full_url))
            if "/contents/" in req.full_url:
                return _FakeHTTPResponse({"sha": "blob123", "content": encoded_same + "\n"})
            if "/branches/main" in req.full_url:
                return _FakeHTTPResponse({"name": "main", "commit": {"id": commit_b}})
            raise AssertionError(f"意外请求: {req.get_method()} {req.full_url}")

        with mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_unchanged):
            res2 = self.mod.sync_source_to_gitea(
                gitea_url="http://127.0.0.1:3001",
                gitea_repo="quant_cio/quant-strategies",
                gitea_path="strategies/xau_donchian_h1.py",
                strategy_id="xau_1",
                strategy_source=source,
                gitea_token="tok_gitea",
            )
        self.assertEqual(res2["action"], "unchanged")
        self.assertEqual(res2["git_commit"], commit_b)
        self.assertEqual([m[0] for m in methods_2], ["GET", "GET"])

        # 3. 文件已存在但内容变化 (200) -> PUT 更新（带原 blob sha 与 branch=main）
        methods_3: list[tuple[str, str]] = []
        encoded_old = base64.b64encode(b"# old version\n").decode("ascii")

        def fake_update(req: Any, timeout: int = 30) -> _FakeHTTPResponse:
            methods_3.append((req.get_method(), req.full_url))
            if req.get_method() == "GET":
                return _FakeHTTPResponse({"sha": "old_blob_sha_999", "content": encoded_old})
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["sha"], "old_blob_sha_999")
            self.assertEqual(body["branch"], "main")
            return _FakeHTTPResponse({"commit": {"sha": commit_c}}, status=200)

        with mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_update):
            res3 = self.mod.sync_source_to_gitea(
                gitea_url="http://127.0.0.1:3001",
                gitea_repo="quant_cio/quant-strategies",
                gitea_path="strategies/xau_donchian_h1.py",
                strategy_id="xau_1",
                strategy_source=source,
                gitea_token="tok_gitea",
            )
        self.assertEqual(res3["action"], "updated")
        self.assertEqual(res3["git_commit"], commit_c)
        self.assertEqual([m[0] for m in methods_3], ["GET", "PUT"])

    def test_promote_g4_full_pipeline_wf05_no_raw_source_wf06_report_and_cio_command(self) -> None:
        gitea_token = "SECRET_GITEA_TOKEN_PROMOTE_999"
        commit40 = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
        encoded_same = base64.b64encode(self.mod.BASELINE_CODE.encode("utf-8")).decode("ascii")
        wf05_payloads: list[dict[str, Any]] = []
        wf06_calls: list[tuple[dict[str, Any], int]] = []

        is_metrics = {
            "sharpe_annual": 1.88,
            "net_return_pct": 21.3,
            "max_drawdown_pct": 7.4,
            "trades_count": 48,
            "swap_cost_usd": 162.4,
            "rollover_nights": 74,
            "gap_slippage_cost_usd": 28.5,
            "gap_stop_count": 2,
            "cost_drag_ratio": 0.138,
            "swap_warnings": [],
        }
        oos_metrics = {
            "sharpe_annual": 1.41,
            "net_return_pct": 9.8,
            "max_drawdown_pct": 8.9,
            "trades_count": 19,
            "swap_cost_usd": 64.2,
            "rollover_nights": 31,
            "gap_slippage_cost_usd": 11.4,
            "gap_stop_count": 1,
            "cost_drag_ratio": 0.151,
            "swap_warnings": [],
        }

        def fake_urlopen(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
            url = req.full_url
            if "/contents/" in url:
                return _FakeHTTPResponse({"sha": "blob_x", "content": encoded_same})
            if "/branches/main" in url:
                return _FakeHTTPResponse({"name": "main", "commit": {"id": commit40}})
            if "/webhook/wf05/advance" in url:
                body = json.loads(req.data.decode("utf-8"))
                wf05_payloads.append(body)
                if body["target_stage"] == "G3":
                    return _FakeHTTPResponse({
                        "ok": True,
                        "new_stage": "G3",
                        "artifact": {
                            "oos_is_ratio": 0.75,
                            "is_metrics": is_metrics,
                            "oos_metrics": oos_metrics,
                        },
                    })
                return _FakeHTTPResponse({"ok": True, "new_stage": body["target_stage"], "artifact": {}})
            if "/webhook/wf06/ic-review" in url:
                body = json.loads(req.data.decode("utf-8"))
                wf06_calls.append((body, timeout))
                return _FakeHTTPResponse({
                    "strategy_id": body["strategy_id"],
                    "approved_for_human_cio": True,
                    "risk_veto": False,
                    "compliant": True,
                    "trace_id": "wf06_trace_ok",
                })
            raise AssertionError(f"未预期 URL: {url}")

        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GITEA_TOKEN": gitea_token}, clear=False),
            mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen),
            contextlib.redirect_stdout(buf),
        ):
            rc = self.mod.main([
                "--mode", "promote-g4",
                "--strategy-id", "xau_donchian_20261224",
                "--params-json", '{"lookback": 48, "atr_period": 14, "sl_atr_mult": 2.5, "tp_atr_mult": 5.0}',
                "--magic", "202601",
                "--capital-cap", "10000",
            ])

        self.assertEqual(rc, 0)
        stdout_text = buf.getvalue()
        self.assertNotIn(gitea_token, stdout_text)

        # 核验 WF-05 四关口均不传裸 strategy_source，仅传 gitea_path + git_commit
        self.assertEqual([p["target_stage"] for p in wf05_payloads], ["G0", "G1", "G2", "G3"])
        for p in wf05_payloads:
            self.assertNotIn("strategy_source", p)
            self.assertEqual(p["gitea_path"], "strategies/xau_donchian_h1.py")
            self.assertEqual(p["git_commit"], commit40)

        # 核验 WF-06 超时与 report_text 完整性
        self.assertEqual(len(wf06_calls), 1)
        wf06_body, wf06_timeout = wf06_calls[0]
        self.assertEqual(wf06_timeout, 600)
        report = wf06_body["report_text"]
        expected_sha256 = hashlib.sha256(self.mod.BASELINE_CODE.encode("utf-8")).hexdigest()
        for needle in (
            "swap_cost_usd=162.4",
            "rollover_nights=74",
            "gap_slippage_cost_usd=28.5",
            "gap_stop_count=2",
            "cost_drag_ratio=0.138",
            "swap_cost_usd=64.2",
            "sharpe_annual=1.88",
            "sharpe_annual=1.41",
            "max_drawdown_pct=8.9%",
            "file_path=strategies/xau_donchian_h1.py",
            f"git_commit={commit40}",
            f"source_sha256={expected_sha256}",
        ):
            self.assertIn(needle, report)

        # 核验打印的 CIO 签字命令可被 02_record_cio_signoff.py 原生无损解析
        json_part, cmd_part = stdout_text.split("\n# === 请人类 CIO 复核", 1)
        summary = json.loads(json_part)
        cmd_line = summary["cio_signoff_command"]
        self.assertIn(cmd_line, cmd_part)
        self.assertTrue(cmd_line.startswith("python3 ~/docker/p3_5_aaia_blackbox/02_record_cio_signoff.py "))

        tokens = shlex.split(cmd_line)
        parsed_signoff = self.signoff_mod.parse_args(tokens[2:])
        self.assertEqual(parsed_signoff.strategy_id, "xau_donchian_20261224")
        self.assertEqual(parsed_signoff.decision, "approve")
        self.assertTrue(parsed_signoff.promote_g5)
        self.assertEqual(parsed_signoff.magic, 202601)
        self.assertEqual(parsed_signoff.capital_cap, 10000.0)
        self.assertEqual(parsed_signoff.file_path, "strategies/xau_donchian_h1.py")
        self.assertEqual(parsed_signoff.git_commit, commit40)
        self.assertEqual(parsed_signoff.source_sha256, expected_sha256)
        self.assertEqual(parsed_signoff.backtest_max_dd, 8.9)
        self.assertEqual(
            self.signoff_mod.parse_params_json(parsed_signoff.params_json),
            {"lookback": 48, "atr_period": 14, "sl_atr_mult": 2.5, "tp_atr_mult": 5.0},
        )

    def test_promote_g4_stops_immediately_on_wf05_gate_failure(self) -> None:
        commit40 = "f" * 40
        encoded_same = base64.b64encode(self.mod.BASELINE_CODE.encode("utf-8")).decode("ascii")
        called_urls: list[str] = []

        def fake_urlopen(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
            called_urls.append(req.full_url)
            if "/contents/" in req.full_url:
                return _FakeHTTPResponse({"sha": "blob_x", "content": encoded_same})
            if "/branches/main" in req.full_url:
                return _FakeHTTPResponse({"name": "main", "commit": {"id": commit40}})
            if "/webhook/wf05/advance" in req.full_url:
                body = json.loads(req.data.decode("utf-8"))
                if body["target_stage"] == "G2":
                    return _FakeHTTPResponse({"ok": False, "gate_reasons": ["IS 夏普为负"]})
                return _FakeHTTPResponse({"ok": True})
            raise AssertionError(f"G2 失败后不应调用: {req.full_url}")

        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GITEA_TOKEN": "tok_fail_g2"}, clear=False),
            mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen),
            contextlib.redirect_stdout(buf),
        ):
            rc = self.mod.main([
                "--mode", "promote-g4",
                "--strategy-id", "xau_fail_g2",
                "--params-json", '{"lookback": 24}',
            ])

        self.assertEqual(rc, 1)
        out = json.loads(buf.getvalue())
        self.assertFalse(out["ok"])
        self.assertEqual(out["failed_stage"], "G2")
        self.assertFalse(any("wf06" in u for u in called_urls))

    def test_promote_g4_skip_wf06_and_missing_params_json_rejected(self) -> None:
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            rc_missing = self.mod.main(["--mode", "promote-g4"])
        self.assertEqual(rc_missing, 2)
        self.assertIn("--params-json", err_buf.getvalue())

        commit40 = "e" * 40
        encoded_same = base64.b64encode(self.mod.BASELINE_CODE.encode("utf-8")).decode("ascii")
        called_urls: list[str] = []

        def fake_urlopen(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
            called_urls.append(req.full_url)
            if "/contents/" in req.full_url:
                return _FakeHTTPResponse({"sha": "blob_x", "content": encoded_same})
            if "/branches/main" in req.full_url:
                return _FakeHTTPResponse({"name": "main", "commit": {"id": commit40}})
            if "/webhook/wf05/advance" in req.full_url:
                return _FakeHTTPResponse({"ok": True, "artifact": {"is_metrics": {}, "oos_metrics": {}}})
            raise AssertionError(f"--skip-wf06 不应调用: {req.full_url}")

        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GITEA_TOKEN": "tok_skip"}, clear=False),
            mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen),
            contextlib.redirect_stdout(buf),
        ):
            rc = self.mod.main([
                "--mode", "promote-g4",
                "--strategy-id", "xau_skip_wf06",
                "--params-json", '{"lookback": 48}',
                "--skip-wf06",
            ])

        self.assertEqual(rc, 0)
        self.assertFalse(any("wf06" in u for u in called_urls))

    def test_is_check_default_candidates_and_env_file_token_redaction(self) -> None:
        secret = "BACKTEST_ENV_FILE_SECRET_555"
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
            tf.write(f"BACKTEST_AUTH_TOKEN=\"{secret}\"\n")
            env_path = tf.name
        try:
            with mock.patch.dict(os.environ, {"BACKTEST_AUTH_TOKEN": ""}, clear=False):
                self.assertEqual(self.mod.load_env_token("BACKTEST_AUTH_TOKEN", env_path), secret)
        finally:
            os.unlink(env_path)

        sharpe_by_lb = {24: 0.4, 48: 1.9, 72: 1.2, 96: -0.3}

        def fake_urlopen(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
            body = json.loads(req.data.decode("utf-8"))
            lb = body["params"]["lookback"]
            return _FakeHTTPResponse({
                "audit_passed": True,
                "metrics": {
                    "sharpe_annual": sharpe_by_lb[lb],
                    "net_return_pct": 10.0,
                    "max_drawdown_pct": 5.0,
                    "trades_count": 30,
                    "min_trades_met": True,
                    "swap_cost_usd": 50.0,
                    "rollover_nights": 20,
                    "gap_slippage_cost_usd": 5.0,
                    "gap_stop_count": 0,
                    "cost_drag_ratio": 0.1,
                    "swap_warnings": [],
                },
            })

        with mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen):
            res = self.mod.run_is_check(
                backtest_url="http://172.17.0.1:8702",
                symbol="XAUUSD-ECN",
                timeframe="H1",
                strategy_source=self.mod.BASELINE_CODE,
                backtest_token=secret,
            )
        self.assertEqual(res["candidates_count"], 4)
        self.assertEqual(res["recommended_params"]["lookback"], 48)

        with mock.patch.object(
            self.mod.urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError(f"proxy auth failed with {secret}"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                self.mod.http_json_request("GET", "http://127.0.0.1:3001/test", secrets=[secret])
            self.assertNotIn(secret, str(ctx.exception))
            self.assertIn("[REDACTED]", str(ctx.exception))

    def test_strategy_id_length_capped_at_64(self) -> None:
        sid_64 = "a" * 64
        sid_65 = "a" * 65
        self.assertEqual(self.mod.validate_strategy_id(sid_64), sid_64)
        with self.assertRaises(ValueError):
            self.mod.validate_strategy_id(sid_65)

    def test_wf06_rejected_or_malformed_approved_blocks_approve_command_and_exits_1(self) -> None:
        commit40 = "b" * 40
        encoded_same = base64.b64encode(self.mod.BASELINE_CODE.encode("utf-8")).decode("ascii")
        cases: list[tuple[str, int, dict[str, Any]]] = [
            (
                "veto_false",
                200,
                {"approved_for_human_cio": False, "risk_veto": True, "compliant": True, "trace_id": "t_veto"},
            ),
            (
                "missing_approved_field",
                200,
                {"risk_veto": False, "compliant": True, "trace_id": "t_missing"},
            ),
            (
                "non_bool_approved_string",
                200,
                {"approved_for_human_cio": "true", "risk_veto": False, "compliant": True},
            ),
            (
                "wf06_http_500",
                500,
                {"approved_for_human_cio": True, "detail": "internal error"},
            ),
        ]

        for label, wf06_status, wf06_body in cases:
            with self.subTest(case=label):
                def fake_urlopen(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
                    url = req.full_url
                    if "/contents/" in url:
                        return _FakeHTTPResponse({"sha": "blob_x", "content": encoded_same})
                    if "/branches/main" in url:
                        return _FakeHTTPResponse({"name": "main", "commit": {"id": commit40}})
                    if "/webhook/wf05/advance" in url:
                        return _FakeHTTPResponse({"ok": True, "artifact": {"is_metrics": {}, "oos_metrics": {}}})
                    if "/webhook/wf06/ic-review" in url:
                        if wf06_status != 200:
                            raise _make_http_error(url, wf06_status, wf06_body)
                        return _FakeHTTPResponse(wf06_body, status=wf06_status)
                    raise AssertionError(f"意外 URL: {url}")

                buf = io.StringIO()
                with (
                    mock.patch.dict(os.environ, {"GITEA_TOKEN": "tok_wf06_gate"}, clear=False),
                    mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen),
                    contextlib.redirect_stdout(buf),
                ):
                    rc = self.mod.main([
                        "--mode", "promote-g4",
                        "--strategy-id", "xau_wf06_block",
                        "--params-json", '{"lookback": 48}',
                    ])

                self.assertEqual(rc, 1)
                raw_out = buf.getvalue()
                self.assertNotIn("--decision approve --promote-g5", raw_out)
                self.assertIn("--override-veto", raw_out)
                json_part = raw_out.split("\n# === WF-06", 1)[0]
                summary = json.loads(json_part)
                self.assertFalse(summary["ok"])
                self.assertFalse(summary["wf06_approved"])
                self.assertFalse(summary["wf06"]["approved"])
                self.assertIsNone(summary["cio_signoff_command"])
                self.assertIsInstance(summary["cio_guidance"], str)


if __name__ == "__main__":
    unittest.main()
