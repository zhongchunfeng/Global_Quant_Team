"""Task 6 TDD 测试：人类 CIO 紧急熔断 CLI 与 Web 指挥中心只读执行面板（纯标准库 unittest）。"""

from __future__ import annotations

import ast
import base64
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import re
import stat
import sys
import types
import unittest
from typing import Any
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
CLI_PATH = REPO_ROOT / "p4_execution_engine" / "02_kill_switch_cli.py"
WC_DIR = REPO_ROOT / "p3_5_aaia_blackbox" / "web_console"
WC_APP_DIR = WC_DIR / "app"


def _load_cli_module() -> types.ModuleType:
    if not CLI_PATH.exists():
        raise FileNotFoundError(f"缺少 CLI 脚本: {CLI_PATH}")
    spec = importlib.util.spec_from_file_location("p4_kill_switch_cli", CLI_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["p4_kill_switch_cli"] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_wc_module(mod_name: str, file_name: str) -> types.ModuleType:
    old_path = list(sys.path)
    try:
        sys.path.insert(0, str(WC_APP_DIR))
        spec = importlib.util.spec_from_file_location(mod_name, WC_APP_DIR / file_name)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path[:] = old_path


class _FakeHTTPResponse:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _build_fastapi_stubs() -> dict[str, types.ModuleType]:
    """构造最小 FastAPI/Starlette stub，用于零外部依赖加载真实 web_console/app/main.py。"""
    class _HTTPException(Exception):
        def __init__(self, status_code: int, detail: Any = None) -> None:
            super().__init__(str(detail))
            self.status_code = status_code
            self.detail = detail

    class _Depends:
        def __init__(self, dep: Any) -> None:
            self.dep = dep

    class _FakeApp:
        def __init__(self, **_kwargs: Any) -> None:
            self.routes: dict[tuple[str, str], Any] = {}

        def add_middleware(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def mount(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def _register(self, method: str, path: str) -> Any:
            def decorator(fn: Any) -> Any:
                self.routes[(method, path)] = fn
                return fn

            return decorator

        def get(self, path: str, **_kwargs: Any) -> Any:
            return self._register("GET", path)

        def post(self, path: str, **_kwargs: Any) -> Any:
            return self._register("POST", path)

        def put(self, path: str, **_kwargs: Any) -> Any:
            return self._register("PUT", path)

        def delete(self, path: str, **_kwargs: Any) -> Any:
            return self._register("DELETE", path)

        def patch(self, path: str, **_kwargs: Any) -> Any:
            return self._register("PATCH", path)

        def dispatch(
            self,
            method: str,
            path: str,
            request: Any,
            **kwargs: Any,
        ) -> tuple[int, Any]:
            import asyncio
            import inspect

            fn = self.routes.get((method.upper(), path))
            if fn is None:
                if any(p == path for (_m, p) in self.routes):
                    return 405, {"detail": "Method Not Allowed"}
                return 404, {"detail": "Not Found"}

            sig = inspect.signature(fn)
            call_kwargs: dict[str, Any] = {}
            try:
                for name, param in sig.parameters.items():
                    if isinstance(param.default, _Depends):
                        call_kwargs[name] = param.default.dep(request)
                    elif name in kwargs:
                        call_kwargs[name] = kwargs[name]
                    elif param.default is not inspect.Parameter.empty:
                        call_kwargs[name] = param.default
                result = fn(**call_kwargs)
                if inspect.iscoroutine(result):
                    result = asyncio.run(result)
                return 200, result
            except _HTTPException as exc:
                return exc.status_code, {"detail": exc.detail}

    fastapi_mod = types.ModuleType("fastapi")
    fastapi_mod.Depends = lambda dep: _Depends(dep)  # type: ignore[attr-defined]
    fastapi_mod.FastAPI = _FakeApp  # type: ignore[attr-defined]
    fastapi_mod.HTTPException = _HTTPException  # type: ignore[attr-defined]
    fastapi_mod.Request = object  # type: ignore[attr-defined]
    fastapi_mod.Response = object  # type: ignore[attr-defined]
    fastapi_mod.status = types.SimpleNamespace(HTTP_401_UNAUTHORIZED=401)  # type: ignore[attr-defined]

    responses_mod = types.ModuleType("fastapi.responses")
    responses_mod.FileResponse = object  # type: ignore[attr-defined]
    responses_mod.HTMLResponse = object  # type: ignore[attr-defined]
    responses_mod.PlainTextResponse = object  # type: ignore[attr-defined]

    staticfiles_mod = types.ModuleType("fastapi.staticfiles")
    staticfiles_mod.StaticFiles = lambda **_kwargs: object()  # type: ignore[attr-defined]

    return {
        "fastapi": fastapi_mod,
        "fastapi.responses": responses_mod,
        "fastapi.staticfiles": staticfiles_mod,
    }


class TestKillSwitchCli(unittest.TestCase):
    def setUp(self) -> None:
        self.cli = _load_cli_module()
        self.base_env = {
            "EXEC_ENGINE_URL": "http://127.0.0.1:8704",
            "EXEC_AUTH_TOKEN": "tok_super_secret_p4_cli_987",
        }

    def _run(
        self,
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        opener: Any | None = None,
    ) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.cli.main(argv, env=self.base_env if env is None else env, opener=opener)
        return code, out.getvalue(), err.getvalue()

    def test_cli_is_executable(self) -> None:
        mode = os.stat(CLI_PATH).st_mode
        self.assertTrue(mode & stat.S_IXUSR, "02_kill_switch_cli.py 必须具备可执行权限 (+x)")

    def test_flatten_without_confirm_flag_is_hard_rejected(self) -> None:
        calls: list[Any] = []

        def _opener(req: Any, timeout: float = 0) -> _FakeHTTPResponse:
            calls.append(req)
            return _FakeHTTPResponse({"ok": True})

        code, _out, err = self._run(
            ["flatten", "--reason", "gap risk", "--operator", "cio_alice"],
            opener=_opener,
        )
        self.assertNotEqual(code, 0)
        self.assertIn("--confirm-flatten", err)
        self.assertEqual(calls, [], "缺少 --confirm-flatten 时绝不能发出 HTTP 请求")

    def test_freeze_posts_mode_freeze_only_with_auth_reason_and_operator(self) -> None:
        captured: dict[str, Any] = {}

        def _opener(req: Any, timeout: float = 0) -> _FakeHTTPResponse:
            captured["method"] = req.get_method()
            captured["url"] = req.full_url
            captured["auth"] = req.get_header("Authorization")
            captured["content_type"] = req.get_header("Content-type")
            captured["body"] = json.loads(req.data.decode("utf-8"))
            captured["timeout"] = timeout
            return _FakeHTTPResponse({"ok": True, "http_status": 200})

        code, out, err = self._run(
            ["freeze", "--reason", "spread spike", "--operator", "cio_alice"],
            opener=_opener,
        )
        self.assertEqual(code, 0, f"stderr={err}")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["url"], "http://127.0.0.1:8704/exec/kill-switch")
        self.assertEqual(captured["auth"], "Bearer tok_super_secret_p4_cli_987")
        self.assertEqual(captured["body"]["scope"], "all")
        self.assertEqual(captured["body"]["mode"], "freeze_only")
        self.assertEqual(captured["body"]["reason"], "spread spike")
        self.assertEqual(captured["body"]["operator"], "cio_alice")
        self.assertTrue(json.loads(out)["ok"])

    def test_flatten_with_confirm_and_magic_scope_succeeds(self) -> None:
        captured: dict[str, Any] = {}

        def _opener(req: Any, timeout: float = 0) -> _FakeHTTPResponse:
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeHTTPResponse({"ok": True, "http_status": 200})

        code, _out, err = self._run(
            [
                "flatten",
                "--scope", "magic",
                "--magic", "10042",
                "--strategy-id", "strat_gold_1",
                "--reason", "manual emergency",
                "--operator", "cio_bob",
                "--confirm-flatten",
            ],
            opener=_opener,
        )
        self.assertEqual(code, 0, f"stderr={err}")
        self.assertEqual(captured["url"], "http://127.0.0.1:8704/exec/kill-switch")
        self.assertEqual(captured["body"]["mode"], "flatten_and_freeze")
        self.assertEqual(captured["body"]["scope"], "magic")
        self.assertEqual(captured["body"]["magic"], 10042)
        self.assertEqual(captured["body"]["strategy_id"], "strat_gold_1")
        self.assertEqual(captured["body"]["operator"], "cio_bob")

    def test_state_mutating_commands_require_nonempty_reason_and_operator(self) -> None:
        calls: list[Any] = []

        def _opener(req: Any, timeout: float = 0) -> _FakeHTTPResponse:
            calls.append(req)
            return _FakeHTTPResponse({"ok": True})

        for argv in (
            ["freeze", "--reason", "   ", "--operator", "cio_alice"],
            ["freeze", "--reason", "test_ok"],
            ["flatten", "--reason", "test_ok", "--confirm-flatten"],
            ["unlock", "--unlock-bridge", "--reason", "   ", "--operator", "cio_alice"],
            ["unlock", "--unlock-bridge", "--reason", "recover"],
            ["unlock", "--reason", "no target", "--operator", "cio_alice"],
        ):
            code, _out, _err = self._run(argv, opener=_opener)
            self.assertNotEqual(code, 0, f"非法参数应当硬拒绝: {argv}")
        self.assertEqual(calls, [])

    def test_unlock_reconcile_and_status_contracts(self) -> None:
        seen: list[dict[str, Any]] = []

        def _opener(req: Any, timeout: float = 0) -> _FakeHTTPResponse:
            seen.append(
                {
                    "method": req.get_method(),
                    "url": req.full_url,
                    "auth": req.get_header("Authorization"),
                    "body": json.loads(req.data.decode("utf-8")) if req.data else None,
                }
            )
            return _FakeHTTPResponse({"ok": True, "status": "ok"})

        code, _out, err = self._run(
            [
                "unlock",
                "--unlock-bridge",
                "--unlock-daily-loss",
                "--unlock-magic", "1001",
                "--unlock-symbol", "XAUUSD",
                "--unlock-strategy", "strat_alpha",
                "--day-key", "2026-12-23",
                "--reason", "risk cleared",
                "--operator", "cio_alice",
            ],
            opener=_opener,
        )
        self.assertEqual(code, 0, f"stderr={err}")

        code, _out, err = self._run(["reconcile", "--now-ts", "1700000000"], opener=_opener)
        self.assertEqual(code, 0, f"stderr={err}")

        code, _out, err = self._run(["status"], env={"EXEC_ENGINE_URL": "http://127.0.0.1:8704"}, opener=_opener)
        self.assertEqual(code, 0, f"stderr={err}")

        self.assertEqual(seen[0]["url"], "http://127.0.0.1:8704/exec/unlock")
        self.assertEqual(seen[0]["body"]["unlock_bridge"], True)
        self.assertEqual(seen[0]["body"]["unlock_daily_loss"], True)
        self.assertEqual(seen[0]["body"]["unlock_magics"], [1001])
        self.assertEqual(seen[0]["body"]["unlock_symbols"], ["XAUUSD"])
        self.assertEqual(seen[0]["body"]["unlock_strategies"], ["strat_alpha"])
        self.assertEqual(seen[0]["body"]["day_key"], "2026-12-23")

        self.assertEqual(seen[1]["url"], "http://127.0.0.1:8704/exec/reconcile")
        self.assertEqual(seen[1]["body"], {"now_ts": 1700000000})

        self.assertEqual(seen[2]["method"], "GET")
        self.assertEqual(seen[2]["url"], "http://127.0.0.1:8704/health")
        self.assertIsNone(seen[2]["auth"], "/health GET 不应携带 Bearer Token")

    def test_missing_exec_auth_token_fails_clearly(self) -> None:
        calls: list[Any] = []

        def _opener(req: Any, timeout: float = 0) -> _FakeHTTPResponse:
            calls.append(req)
            return _FakeHTTPResponse({"ok": True})

        for argv in (
            ["freeze", "--reason", "manual", "--operator", "cio_alice"],
            ["flatten", "--reason", "manual", "--operator", "cio_alice", "--confirm-flatten"],
            ["unlock", "--unlock-bridge", "--reason", "manual", "--operator", "cio_alice"],
            ["reconcile"],
        ):
            code, _out, err = self._run(
                argv,
                env={"EXEC_ENGINE_URL": "http://127.0.0.1:8704"},
                opener=_opener,
            )
            self.assertNotEqual(code, 0)
            self.assertIn("EXEC_AUTH_TOKEN", err)
        self.assertEqual(calls, [])

    def test_dry_run_redacts_token_and_makes_no_network_call(self) -> None:
        calls: list[Any] = []

        def _opener(req: Any, timeout: float = 0) -> _FakeHTTPResponse:
            calls.append(req)
            return _FakeHTTPResponse({"ok": True})

        code, out, err = self._run(
            ["--dry-run", "freeze", "--reason", "drill", "--operator", "cio_alice"],
            opener=_opener,
        )
        self.assertEqual(code, 0, f"stderr={err}")
        self.assertEqual(calls, [])
        self.assertNotIn("tok_super_secret_p4_cli_987", out)
        self.assertNotIn("tok_super_secret_p4_cli_987", err)
        preview = json.loads(out)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["headers"]["Authorization"], "Bearer [REDACTED]")
        self.assertEqual(preview["body"]["mode"], "freeze_only")

    def test_network_error_redacts_leaked_token(self) -> None:
        def _opener(_req: Any, timeout: float = 0) -> _FakeHTTPResponse:
            raise RuntimeError("boom tok_super_secret_p4_cli_987 failed")

        code, _out, err = self._run(
            ["freeze", "--reason", "drill", "--operator", "cio_alice"],
            opener=_opener,
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn("tok_super_secret_p4_cli_987", err)
        self.assertIn("[REDACTED]", err)

    def test_flatten_with_failed_tickets_even_on_http_200_exits_nonzero(self) -> None:
        for payload in (
            {"ok": True, "failed_tickets": [21, 22]},
            {"ok": True, "hk_resp": {"failed_tickets": [33]}},
        ):
            def _opener(_req: Any, timeout: float = 0, body: dict[str, Any] = payload) -> _FakeHTTPResponse:
                return _FakeHTTPResponse(body, status=200)

            code, _out, err = self._run(
                ["flatten", "--confirm-flatten", "--reason", "drill", "--operator", "cio_alice"],
                opener=_opener,
            )
            self.assertEqual(code, 1)
            self.assertIn("failed_tickets", err)


class TestWebConsoleExecutionReadonly(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg_mod = _load_wc_module("config", "config.py")
        self.jr_mod = _load_wc_module("job_runner", "job_runner.py")
        self.db_mod = _load_wc_module("test_wc_db_p4", "db_client.py")
        self.settings = self.cfg_mod.get_settings()

    def test_missing_p4_tables_degrade_gracefully_without_exception(self) -> None:
        with mock.patch.object(self.db_mod, "run_psql_json", return_value={"p4_ready": False}) as m_psql:
            res = self.db_mod.fetch_p4_execution_summary(self.settings, limit=30)
        self.assertEqual(res["p4_ready"], False)
        self.assertEqual(res["portfolio_risk_states"], [])
        self.assertEqual(res["recent_intents"], [])
        self.assertEqual(res["recent_deals"], [])
        self.assertEqual(res["recent_reconciles"], [])
        self.assertEqual(res["tca_summary"]["deal_count"], 0)
        self.assertEqual(m_psql.call_count, 1)
        self.assertIn("to_regclass('public.execution_deals')", m_psql.call_args[0][1])

    def test_db_error_degrades_and_redacts_password(self) -> None:
        with mock.patch.object(
            self.db_mod,
            "run_psql_json",
            side_effect=RuntimeError("QUANT_DB_PASSWORD=secret_pg_p4_xyz connection refused"),
        ):
            res = self.db_mod.fetch_p4_execution_summary(self.settings, limit=30)
        self.assertFalse(res["p4_ready"])
        self.assertNotIn("secret_pg_p4_xyz", res.get("error", ""))
        self.assertIn("[REDACTED]", res.get("error", ""))

    def test_populated_tables_aggregate_readonly_and_clamp_limit(self) -> None:
        seen_sqls: list[str] = []

        def _fake_psql(_settings: Any, sql: str) -> dict[str, Any]:
            seen_sqls.append(sql)
            if "to_regclass" in sql:
                return {"p4_ready": True}
            return {
                "p4_ready": True,
                "portfolio_risk_states": [{"scope_key": "PORTFOLIO", "status": "ACTIVE", "current_dd_pct": 0.4}],
                "recent_intents": [{"intent_id": "i-1", "strategy_id": "s-1", "status": "filled"}],
                "recent_deals": [{"deal_ticket": "9001", "slippage_points": 1.2, "swap": -3.5}],
                "tca_summary": {
                    "deal_count": 1,
                    "avg_slippage_points": 1.2,
                    "total_swap": -3.5,
                    "total_commission": -0.7,
                    "total_profit": 42.0,
                },
                "recent_reconciles": [{"reconcile_id": "r-1", "drift_count": 0, "naked_sl_count": 0, "orphan_count": 0}],
            }

        with mock.patch.object(self.db_mod, "run_psql_json", side_effect=_fake_psql):
            res_hi = self.db_mod.fetch_p4_execution_summary(self.settings, limit=500)
            res_lo = self.db_mod.fetch_p4_execution_summary(self.settings, limit=-5)

        self.assertTrue(res_hi["p4_ready"])
        self.assertEqual(res_hi["tca_summary"]["avg_slippage_points"], 1.2)
        self.assertEqual(res_hi["tca_summary"]["total_swap"], -3.5)
        self.assertEqual(res_lo["p4_ready"], True)

        agg_hi = seen_sqls[1]
        agg_lo = seen_sqls[3]
        self.assertIn("LIMIT 100", agg_hi)
        self.assertIn("LIMIT 1", agg_lo)
        for sql in seen_sqls:
            for forbidden in ("INSERT ", "UPDATE ", "DELETE ", "TRUNCATE ", "DROP ", "ALTER "):
                self.assertNotIn(forbidden, sql.upper(), f"只读查询严禁写 SQL: {forbidden}")
        # 最小暴露：不拉取内部完整 l1_check/l2_check/drift_detail JSON
        self.assertNotIn("l1_check", agg_hi)
        self.assertNotIn("l2_check", agg_hi)
        self.assertNotIn("drift_detail", agg_hi)
        # 4 个外层 json_agg 必须显式指定 ORDER BY，防止 PG 不保序导致 reconciles[0] 误判
        for expected_agg in (
            "json_agg(row_to_json(risk_q) ORDER BY CASE WHEN risk_q.scope_key = 'PORTFOLIO' THEN 0 ELSE 1 END, risk_q.scope_key ASC)",
            "json_agg(row_to_json(intents_q) ORDER BY intents_q.created_at::timestamptz DESC, intents_q.intent_id DESC)",
            "json_agg(row_to_json(deals_q) ORDER BY deals_q.deal_time::timestamptz DESC, deals_q.deal_ticket::bigint DESC)",
            "json_agg(row_to_json(rec_q) ORDER BY rec_q.ts::timestamptz DESC, rec_q.reconcile_id DESC)",
        ):
            self.assertIn(expected_agg, agg_hi, f"缺少外层 json_agg 显式排序: {expected_agg}")

    def test_api_execution_summary_get_only_and_auth_enforced(self) -> None:
        stubs = _build_fastapi_stubs()
        main_src_path = WC_APP_DIR / "main.py"
        # AST 确认仅注册 @app.get("/api/execution/summary")
        tree = ast.parse(main_src_path.read_text(encoding="utf-8"))
        matched_methods: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and dec.args
                        and isinstance(dec.args[0], ast.Constant)
                        and dec.args[0].value == "/api/execution/summary"
                    ):
                        matched_methods.append(dec.func.attr.upper())
        self.assertEqual(matched_methods, ["GET"])

        sample_summary = {
            "p4_ready": True,
            "portfolio_risk_states": [{"scope_key": "PORTFOLIO", "status": "ACTIVE"}],
            "recent_intents": [],
            "recent_deals": [],
            "tca_summary": {"deal_count": 0, "avg_slippage_points": None, "total_swap": 0.0, "total_commission": 0.0, "total_profit": 0.0},
            "recent_reconciles": [],
        }

        with (
            mock.patch.dict(sys.modules, stubs),
            mock.patch.dict(
                os.environ,
                {
                    "CONSOLE_USER": "cio",
                    "CONSOLE_PASSWORD": "pw_test_readonly_123",
                    "CONSOLE_SESSION_SECRET": "sess_secret_readonly_456",
                    "CONSOLE_DEV_MODE": "false",
                },
            ),
            mock.patch.object(self.cfg_mod.Settings, "ensure_dirs"),
        ):
            main_mod = _load_wc_module("test_wc_main_p4", "main.py")
            cfg = self.cfg_mod.get_settings()
            app = main_mod.create_app(cfg)

            self.assertIn(("GET", "/api/execution/summary"), app.routes)
            for write_method in ("POST", "PUT", "DELETE", "PATCH"):
                self.assertNotIn((write_method, "/api/execution/summary"), app.routes)

            unauth_req = types.SimpleNamespace(cookies={}, headers={})
            code_401, _ = app.dispatch("GET", "/api/execution/summary", unauth_req)
            self.assertEqual(code_401, 401)

            code_405, _ = app.dispatch("POST", "/api/execution/summary", unauth_req)
            self.assertEqual(code_405, 405)

            basic = base64.b64encode(b"cio:pw_test_readonly_123").decode("ascii")
            auth_req = types.SimpleNamespace(cookies={}, headers={"Authorization": f"Basic {basic}"})
            with mock.patch.object(main_mod, "fetch_p4_execution_summary", return_value=sample_summary) as m_fetch:
                code_200, payload = app.dispatch("GET", "/api/execution/summary", auth_req, limit=30)
                code_200_clamp, _ = app.dispatch("GET", "/api/execution/summary", auth_req, limit=999)
            self.assertEqual(code_200, 200)
            self.assertEqual(code_200_clamp, 200)
            self.assertEqual(payload, sample_summary)
            self.assertEqual(m_fetch.call_args_list, [mock.call(cfg, 30), mock.call(cfg, 100)])

    def test_web_console_contains_no_exec_secrets_or_write_calls_and_no_xss(self) -> None:
        forbidden_tokens = (
            "EXEC_AUTH_TOKEN",
            "BRIDGE_EXEC_HMAC_SECRET",
            "/exec/intent",
            "/exec/kill-switch",
            "/exec/unlock",
            "/exec/reconcile",
        )
        for path in WC_DIR.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(WC_DIR)
            if any(part in ("__pycache__", ".stitch") for part in rel.parts):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for tok in forbidden_tokens:
                self.assertFalse(tok in text, f"web_console 严禁引入执行密钥或写调用: {rel} 命中 {tok}")

        html = (WC_APP_DIR / "static" / "index.html").read_text(encoding="utf-8")
        app_js = (WC_APP_DIR / "static" / "app.js").read_text(encoding="utf-8")
        css = (WC_APP_DIR / "static" / "styles.css").read_text(encoding="utf-8")
        self.assertIn('data-view="execution"', html, "左侧菜单缺少 P4 执行监控独立入口")
        self.assertIn('id="view-execution"', html, "缺少 P4 执行监控独立视图容器")
        self.assertIn('data-jump="execution"', html, "概览页快捷入口缺少 P4 执行监控跳转")
        self.assertIn('id="nav-p4-badge"', html, "左侧菜单缺少 P4 状态徽章")
        self.assertIn('id="p4-exec-panel"', html)
        self.assertIn("P4 执行与对账监控 (只读)", html)
        panel_match = re.search(r'id="p4-exec-panel"[\s\S]*?(?=</section>)', html)
        self.assertIsNotNone(panel_match)
        panel_html = panel_match.group(0)
        self.assertNotIn("<form", panel_html)
        self.assertNotIn("<button", panel_html, "P4 只读监控面板严禁包含任何操作按钮")

        # 顶栏防重叠 CSS 约束：左侧不可被挤扁溢出，中间独立占剩余槽位可横滑
        topbar_left = re.search(r"\.topbar-left\s*\{[^}]*\}", css)
        topbar_center = re.search(r"\.topbar-center\s*\{[^}]*\}", css)
        self.assertIsNotNone(topbar_left)
        self.assertIsNotNone(topbar_center)
        self.assertIn("flex-shrink: 0", topbar_left.group(0))
        self.assertIn("min-width: 0", topbar_center.group(0))
        self.assertIn("flex: 1 1 0", topbar_center.group(0))

        self.assertIn('"execution"', app_js)
        self.assertIn("aria-current", app_js)

        fn_match = re.search(r"async function loadExecutionSummary\(\)[\s\S]*?\n  \}", app_js)
        self.assertIsNotNone(fn_match, "app.js 缺少 loadExecutionSummary()")
        fn_body = fn_match.group(0)
        for dangerous in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(dangerous, fn_body, f"loadExecutionSummary 严禁使用 {dangerous}")
        self.assertIn("textContent", fn_body)


if __name__ == "__main__":
    unittest.main()
