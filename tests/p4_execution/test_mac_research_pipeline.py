#!/usr/bin/env python3
"""Mac 研发闭环 (mac_research_pipeline)、Hermes 专属技能安装与 G0-G4 推进增强单元测试。"""

from __future__ import annotations

import ast
import base64
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
MAC_KIT_DIR = REPO_ROOT / "p3_research_pipeline" / "mac_dev_kit"
PIPELINE_PATH = MAC_KIT_DIR / "mac_research_pipeline.py"
LOCAL_IS_PATH = MAC_KIT_DIR / "local_is_research.py"
PROMOTION_PATH = REPO_ROOT / "p4_execution_engine" / "05_run_g0_g4_promotion.py"
INSTALL_SKILLS_SH = MAC_KIT_DIR / "install_mac_skills.sh"
INIT_WORKSPACE_SH = MAC_KIT_DIR / "01_init_mac_workspace.sh"
TUNNEL_SH = MAC_KIT_DIR / "00_nuc_tunnel.sh"

VALID_STRATEGY_SOURCE = """from __future__ import annotations

from typing import Sequence

from strategy_sdk import Bar, BaseStrategy, Signal, SymbolSpec


class MockAdaptiveBreakout(BaseStrategy):
    def on_bar(self, history: Sequence[Bar], spec: SymbolSpec) -> Signal | None:
        lookback = int(self.params.get("lookback", 24))
        atr_period = int(self.params.get("atr_period", 14))
        sl_mult = float(self.params.get("sl_atr_mult", 2.0))
        if len(history) < max(lookback, atr_period) + 2:
            return None
        if self.risk_state is not None and self.risk_state.regime == "CRISIS":
            return Signal(direction=0, stop_loss_points=max(float(spec.trade_stops_level), 10.0), reason="crisis_flat")
        prev_bars = history[-(lookback + 1) : -1]
        cur = history[-1]
        hh = max(b.high for b in prev_bars)
        ll = min(b.low for b in prev_bars)
        trs = [
            max(history[i].high - history[i].low, abs(history[i].high - history[i - 1].close), abs(history[i].low - history[i - 1].close))
            for i in range(-atr_period, 0)
        ]
        atr = sum(trs) / len(trs)
        sl_pts = max((atr * sl_mult) / spec.point, float(spec.trade_stops_level) + 10.0, 100.0)
        if cur.close > hh:
            return Signal(direction=1, stop_loss_points=round(sl_pts, 1), take_profit_points=round(sl_pts * 2.0, 1), risk_fraction=0.005, reason="long")
        if cur.close < ll:
            return Signal(direction=-1, stop_loss_points=round(sl_pts, 1), take_profit_points=round(sl_pts * 2.0, 1), risk_fraction=0.005, reason="short")
        return None
"""

INVALID_STRATEGY_SOURCE = """import os
from strategy_sdk import BaseStrategy, Signal

class BadStrategy(BaseStrategy):
    def on_bar(self, history, spec):
        os.system("echo pwned")
        return None
"""


def _load_module(mod_name: str, file_path: pathlib.Path) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(mod_name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _max_control_depth(node: ast.AST, depth: int = 0) -> int:
    ctrl = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)
    best = depth
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        best = max(best, _max_control_depth(child, depth + 1 if isinstance(child, ctrl) else depth))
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


def _sample_is_bars_payload() -> dict[str, Any]:
    base_ts = 1700000000
    bars = []
    price = 2000.0
    for i in range(40):
        price += 2.5 if i % 3 else -1.2
        bars.append({
            "time": base_ts + i * 3600,
            "open": round(price - 1.0, 2),
            "high": round(price + 3.0, 2),
            "low": round(price - 3.0, 2),
            "close": round(price, 2),
            "tick_volume": 1200 + i * 10,
            "spread": 18,
        })
    return {
        "symbol": "XAUUSD-ECN",
        "timeframe": "H1",
        "split_note": "仅返回前 70% IS 样本与严格截断至 IS 截止时刻的 L0 风险历史",
        "split_meta": {"is_ratio": 0.7, "embargo_bars": 24, "is_bars": 40},
        "count": len(bars),
        "bars": bars,
        "spec": {
            "symbol": "XAUUSD-ECN",
            "asset_class": "METAL",
            "digits": 2,
            "point": 0.01,
            "trade_contract_size": 100.0,
            "trade_tick_value": 1.0,
            "trade_tick_size": 0.01,
            "volume_min": 0.01,
            "volume_max": 50.0,
            "volume_step": 0.01,
            "trade_stops_level": 10,
            "default_slippage_points": 5,
            "max_lots_cap": 10.0,
            "swap_long": -28.5,
            "swap_short": 11.2,
            "swap_mode": 0,
            "swap_rollover3days": 3,
        },
        "risk_history": [
            {"ref_date": "2024-01-01", "release_time": base_ts, "regime": "NORMAL"},
            {"ref_date": "2024-01-02", "release_time": base_ts + 86400, "regime": "FRAGILE"},
            {"ref_date": "2024-01-03", "release_time": base_ts + 172800, "regime": "STRESS"},
        ],
    }


def _sample_rich_metrics(sharpe: float = 1.65, dd: float = 6.2, trades: int = 42, l0_mode: str = "scale_and_halt_crisis") -> dict[str, Any]:
    return {
        "sharpe_annual": sharpe,
        "net_return_pct": round(sharpe * 11.5, 2),
        "max_drawdown_pct": dd,
        "trades_count": trades,
        "min_trades_met": trades >= 15,
        "win_rate": 0.54,
        "deflated_sharpe_prob": 0.91,
        "l0_risk_gate_mode": l0_mode,
        "l0_gate_active": l0_mode != "off",
        "l0_filtered_signals": 5 if l0_mode != "off" else 0,
        "swap_cost_usd": 145.5,
        "rollover_nights": 62,
        "gap_slippage_cost_usd": 24.0,
        "gap_extra_slippage_usd": 24.0,
        "gap_through_sl_loss_usd": 18.5,
        "gap_stop_count": 2,
        "cost_drag_ratio": 0.132,
        "swap_warnings": [],
        "r_multiple_summary": {
            "trades_with_risk": trades,
            "mean_r": 0.34,
            "median_r": 0.18,
            "p10_r": -0.95,
            "p90_r": 1.85,
            "max_r": 3.1,
            "min_r": -1.05,
            "profit_factor": 1.72,
            "avg_win_usd": 820.5,
            "avg_loss_usd": -410.2,
            "payoff_ratio": 2.0,
            "max_single_trade_profit_share_pct": 11.2,
            "top5_profit_share_pct": 31.4,
            "max_underwater_days": 27.0,
            "max_consecutive_losses": 4,
        },
        "long_short_breakdown": {
            "long": {
                "trades": 22,
                "win_rate": 0.5909,
                "net_profit_usd": 9800.0,
                "gross_profit_usd": 10200.0,
                "swap_cost_usd": 190.5,
            },
            "short": {
                "trades": 20,
                "win_rate": 0.485,
                "net_profit_usd": 6200.0,
                "gross_profit_usd": 6350.0,
                "swap_cost_usd": -45.0,
            },
        },
        "buy_and_hold_benchmark": {
            "start_price": 2300.0,
            "end_price": 2578.3,
            "net_return_pct": 12.1,
            "max_dd_pct": 8.4,
            "sharpe": 0.85,
            "excess_return_pct": 6.88,
        },
        "swap_spec_snapshot": {
            "swap_long": -28.5,
            "swap_short": 11.2,
            "swap_mode": 0,
            "swap_rollover3days": 3,
            "default_slippage_points": 5,
            "max_lots_cap": 1.0,
        },
    }


def _setup_mock_profiles_and_env(root: pathlib.Path, *, env_mode: int = 0o600) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, dict[str, str]]:
    profiles_root = root / "profiles"
    secrets = {
        "bt": "BT_SECRET_TOKEN_XYZ_999",
        "gitea": "GITEA_SECRET_TOKEN_ABC_888",
        "researcher": "RES_KEY_SECRET_111",
        "quantdev": "QDEV_KEY_SECRET_222",
        "constructor": "CONS_KEY_SECRET_333",
    }
    ports = {"researcher": 18641, "quantdev": 18642, "constructor": 18643}
    for role, port in ports.items():
        rdir = profiles_root / role
        rdir.mkdir(parents=True, exist_ok=True)
        role_env = rdir / ".env"
        role_env.write_text(
            f"API_SERVER_HOST=127.0.0.1\nAPI_SERVER_PORT={port}\nAPI_SERVER_KEY={secrets[role]}\nAPI_SERVER_MODEL_NAME={role}-model\n",
            encoding="utf-8",
        )
        os.chmod(role_env, 0o600)

    env_file = root / "mac_research.env"
    env_file.write_text(
        f"BACKTEST_AUTH_TOKEN={secrets['bt']}\n"
        f"GITEA_QUANTDEV_TOKEN={secrets['gitea']}\n"
        "BACKTEST_URL=http://127.0.0.1:8702\n"
        "GITEA_URL=http://127.0.0.1:3001\n"
        "GITEA_REPO=quant_cio/quant-strategies\n",
        encoding="utf-8",
    )
    os.chmod(env_file, env_mode)

    ws_dir = root / "quant-strategies"
    (ws_dir / "strategies").mkdir(parents=True, exist_ok=True)
    (ws_dir / "strategies" / "existing_gold_h1.py").write_text(
        '"""已有黄金 H1 趋势突破策略"""\nclass ExistingGold:\n    pass\n',
        encoding="utf-8",
    )
    return profiles_root, env_file, ws_dir, secrets


class TestMacKitStandardsAndShellScripts(unittest.TestCase):
    def test_python_scripts_stdlib_executable_and_low_nesting(self) -> None:
        stdlib_names = set(sys.stdlib_module_names) | {"__future__"}
        for path in (PIPELINE_PATH, LOCAL_IS_PATH, PROMOTION_PATH):
            mode = os.stat(path).st_mode
            self.assertTrue(bool(mode & stat.S_IXUSR), f"{path.name} 必须具备可执行权限")
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertIn(alias.name.split(".")[0], stdlib_names, f"{path.name} 引入非标准库: {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertIn(node.module.split(".")[0], stdlib_names, f"{path.name} 引入非标准库: {node.module}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    depth = _max_control_depth(node)
                    self.assertLessEqual(depth, 3, f"{path.name}:{node.name} 嵌套深度 {depth} > 3")

    def test_shell_scripts_executable_and_bash_syntax_ok(self) -> None:
        for script in (TUNNEL_SH, INIT_WORKSPACE_SH, INSTALL_SKILLS_SH):
            self.assertTrue(bool(os.stat(script).st_mode & stat.S_IXUSR), f"{script.name} 缺少 +x 权限")
            proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"bash -n 失败 ({script.name}): {proc.stderr}")

    def test_install_mac_skills_idempotent_and_frontmatter_valid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for _run in range(2):
                proc = subprocess.run(
                    [str(INSTALL_SKILLS_SH), "--target-root", td],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

            expected = [
                ("researcher", "quant-alpha-hypothesis"),
                ("quantdev", "quant-strategy-codegen"),
                ("constructor", "quant-portfolio-review"),
            ]
            for role, skill_name in expected:
                skill_md = pathlib.Path(td) / role / "skills" / "quant" / skill_name / "SKILL.md"
                self.assertTrue(skill_md.is_file(), f"缺少安装文件: {skill_md}")
                text = skill_md.read_text(encoding="utf-8")
                self.assertTrue(text.startswith("---\n"))
                self.assertIn(f"name: {skill_name}", text)
                self.assertIn("platforms: [macos, linux]", text)
                self.assertIn("metadata:", text)
                self.assertIn("hermes:", text)

    def test_init_mac_workspace_skip_clone_preserves_existing_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = pathlib.Path(td) / "cfg"
            ws_dir = pathlib.Path(td) / "ws"
            proc1 = subprocess.run(
                [str(INIT_WORKSPACE_SH), "--skip-clone", "--config-dir", str(cfg_dir), "--workspace-dir", str(ws_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc1.returncode, 0, proc1.stderr)
            self.assertEqual(stat.S_IMODE(cfg_dir.stat().st_mode), 0o700)
            example = cfg_dir / "mac_research.env.example"
            self.assertTrue(example.is_file())
            self.assertEqual(stat.S_IMODE(example.stat().st_mode), 0o600)

            active = cfg_dir / "mac_research.env"
            active.write_text("BACKTEST_AUTH_TOKEN=KEEP_ME\n", encoding="utf-8")
            os.chmod(active, 0o600)

            proc2 = subprocess.run(
                [str(INIT_WORKSPACE_SH), "--skip-clone", "--config-dir", str(cfg_dir), "--workspace-dir", str(ws_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertEqual(active.read_text(encoding="utf-8"), "BACKTEST_AUTH_TOKEN=KEEP_ME\n")

    def test_init_workspace_rejects_non_private_env_and_creates_pr_via_python_env(self) -> None:
        script_text = INIT_WORKSPACE_SH.read_text(encoding="utf-8")
        self.assertNotIn("Authorization: token ${token}", script_text)
        self.assertNotIn("curl -sS", script_text)

        with tempfile.TemporaryDirectory() as td:
            cfg_dir = pathlib.Path(td) / "cfg"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            env_file = cfg_dir / "mac_research.env"
            env_file.write_text("GITEA_QUANTDEV_TOKEN=TOK_SECRET_ENV_TEST\n", encoding="utf-8")

            # 0644 权限必须 Fail-Closed 拒绝并返回非零
            os.chmod(env_file, 0o644)
            bad_cmd = f'source "{INIT_WORKSPACE_SH}"; CONFIG_DIR="{cfg_dir}"; unset GITEA_QUANTDEV_TOKEN; load_gitea_token_if_available'
            proc_bad = subprocess.run(["bash", "-c", bad_cmd], capture_output=True, text=True, check=False)
            self.assertEqual(proc_bad.returncode, 1)
            self.assertIn("600", proc_bad.stderr)
            self.assertNotIn("TOK_SECRET_ENV_TEST", proc_bad.stdout)

            # 0600 权限允许正常读取
            os.chmod(env_file, 0o600)
            proc_ok = subprocess.run(["bash", "-c", bad_cmd], capture_output=True, text=True, check=False)
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertEqual(proc_ok.stdout, "TOK_SECRET_ENV_TEST")

            # 验证 create_gitea_pr_via_api 通过 python3 + 环境变量安全发送 JSON
            captured: dict[str, Any] = {}

            class _FakeGiteaHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: object) -> None:
                    return

                def do_POST(self) -> None:  # noqa: N802
                    length = int(self.headers.get("Content-Length", "0"))
                    captured["path"] = self.path
                    captured["auth"] = self.headers.get("Authorization")
                    captured["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
                    self.send_response(201)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"number": 1}')

            server = HTTPServer(("127.0.0.1", 0), _FakeGiteaHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                host, port = server.server_address
                pr_cmd = (
                    f'source "{INIT_WORKSPACE_SH}"; '
                    f'GITEA_URL="http://{host}:{port}"; '
                    f'GITEA_REPO="quant_cio/quant-strategies"; '
                    f'create_gitea_pr_via_api "feat/sync-sdk-templates" "TOK_PR_SECRET_999"'
                )
                proc_pr = subprocess.run(["bash", "-c", pr_cmd], capture_output=True, text=True, check=False)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

            self.assertEqual(proc_pr.returncode, 0, proc_pr.stderr)
            self.assertEqual(captured["path"], "/api/v1/repos/quant_cio/quant-strategies/pulls")
            self.assertEqual(captured["auth"], "token TOK_PR_SECRET_999")
            self.assertEqual(captured["body"]["head"], "feat/sync-sdk-templates")
            self.assertEqual(captured["body"]["base"], "main")

    def test_nuc_tunnel_rejects_invalid_ports(self) -> None:
        for bad_port in ("0", "65536", "abc", "-1", "080"):
            env = dict(os.environ, QUANT_LOCAL_GITEA_PORT=bad_port, QUANT_LOCAL_BACKTEST_PORT="8702")
            proc = subprocess.run([str(TUNNEL_SH), "status"], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 2, f"非法端口 {bad_port!r} 应返回 2")
            self.assertIn("1~65535", proc.stderr)
            env2 = dict(os.environ, QUANT_LOCAL_GITEA_PORT="3001", QUANT_LOCAL_BACKTEST_PORT=bad_port)
            proc2 = subprocess.run([str(TUNNEL_SH), "status"], env=env2, capture_output=True, text=True, check=False)
            self.assertEqual(proc2.returncode, 2, f"非法端口 {bad_port!r} 应返回 2")


class TestMacResearchPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module("mac_research_pipeline_mod", PIPELINE_PATH)
        self.local_mod = _load_module("local_is_research_mod", LOCAL_IS_PATH)

    def test_extract_json_object_handles_dirty_markdown_and_rejects_nan(self) -> None:
        dirty = (
            "以下是我的分析思考：\n```python\nx = 1\n```\n最终输出如下：\n"
            "```json\n{\"thesis\": \"趋势扩散\", \"param_grid\": [{\"lookback\": 24}]}\n```\n祝好！"
        )
        obj = self.mod.extract_json_object(dirty)
        self.assertEqual(obj["thesis"], "趋势扩散")
        self.assertEqual(obj["param_grid"], [{"lookback": 24}])

        inline_dirty = '思考中... {"approve_for_pr": true, "recommended_capital_cap": 10000} 完成。'
        obj2 = self.mod.extract_json_object(inline_dirty)
        self.assertTrue(obj2["approve_for_pr"])

        with self.assertRaises(ValueError):
            self.mod.extract_json_object('{"val": NaN}')

    def test_hard_limits_reject_param_grid_gt_6_and_rounds_gt_2_and_bad_env_perm(self) -> None:
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            rc1 = self.mod.main([
                "--strategy-id", "xau_test_01",
                "--thesis-prompt", "test",
                "--max-param-grid", "7",
            ])
        self.assertEqual(rc1, 2)
        self.assertIn("--max-param-grid", err_buf.getvalue())

        err_buf2 = io.StringIO()
        with contextlib.redirect_stderr(err_buf2):
            rc2 = self.mod.main([
                "--strategy-id", "xau_test_01",
                "--thesis-prompt", "test",
                "--max-rounds", "3",
            ])
        self.assertEqual(rc2, 2)
        self.assertIn("--max-rounds", err_buf2.getvalue())

        with tempfile.TemporaryDirectory() as td:
            profiles_root, env_file, ws_dir, _ = _setup_mock_profiles_and_env(pathlib.Path(td), env_mode=0o644)
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(PermissionError):
                    self.mod.run_pipeline(
                        strategy_id="xau_perm_check",
                        symbol="XAUUSD-ECN",
                        timeframe="H1",
                        thesis_prompt="perm test",
                        run_dir=pathlib.Path(td) / "run",
                        workspace_dir=ws_dir,
                        profiles_root=profiles_root,
                        env_file=env_file,
                    )

    def test_full_6_step_closed_loop_with_ast_retry_and_gitea_feat_pr_no_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            profiles_root, env_file, ws_dir, secrets = _setup_mock_profiles_and_env(root)
            run_dir = root / "run_01"

            codegen_calls = 0
            researcher_prompts: list[str] = []
            gitea_requests: list[tuple[str, str, dict[str, Any] | None]] = []
            eval_calls: list[dict[str, Any]] = []

            def fake_urlopen(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
                nonlocal codegen_calls
                url = req.full_url
                method = req.get_method()
                body = json.loads(req.data.decode("utf-8")) if req.data else None

                if "/data/is_bars" in url:
                    return _FakeHTTPResponse(_sample_is_bars_payload())

                if ":18641/v1/chat/completions" in url:
                    researcher_prompts.append(body["messages"][1]["content"])
                    hyp = {
                        "thesis": "黄金 H1 波动率扩张后趋势延续",
                        "expected_regime": "NORMAL / FRAGILE",
                        "failure_regimes": ["低波震荡", "CRISIS 流动性踩踏"],
                        "cost_and_swap_rationale": "平均持仓 < 24h，单笔预期 R 覆盖点差与 Swap",
                        "strategy_design_spec": "Donchian shift(1) 突破 + ATR 动态止损 + CRISIS 平仓",
                        "param_grid": [
                            {"lookback": 24, "atr_period": 14, "sl_atr_mult": 2.0},
                            {"lookback": 36, "atr_period": 14, "sl_atr_mult": 2.5},
                            {"lookback": 48, "atr_period": 14, "sl_atr_mult": 2.5},
                        ],
                    }
                    return _FakeHTTPResponse({
                        "model": "researcher-model",
                        "choices": [{"message": {"content": f"分析完成：\n```json\n{json.dumps(hyp, ensure_ascii=False)}\n```"}}],
                        "usage": {"total_tokens": 500},
                    })

                if ":18642/v1/chat/completions" in url:
                    codegen_calls += 1
                    src = INVALID_STRATEGY_SOURCE if codegen_calls == 1 else VALID_STRATEGY_SOURCE
                    if codegen_calls == 2:
                        self.assertIn("previous_validation_errors", body["messages"][1]["content"])
                    cg = {
                        "strategy_class_name": "MockAdaptiveBreakout",
                        "source_code": src,
                        "lookahead_declarations": {
                            "shift_discipline": "仅使用 history[-(lookback+1):-1] 计算通道，严格 shift(1)",
                            "fill_assumption": "信号在 t 收盘发出，t+1 开盘加点差与滑点成交",
                            "intrabar_order": "遵守引擎跳空开盘止损优先及同柱先损后盈顺序",
                            "l0_pit_compliance": "只读 self.risk_state，CRISIS 强平空仓",
                        },
                        "implementation_notes": "纯标准库实现",
                    }
                    return _FakeHTTPResponse({
                        "model": "quantdev-model",
                        "choices": [{"message": {"content": json.dumps(cg, ensure_ascii=False)}}],
                    })

                if "/evaluate/is" in url:
                    eval_calls.append(body)
                    lb = body["params"]["lookback"]
                    mode = body["l0_risk_gate_mode"]
                    sh_map = {24: 1.45, 36: 1.82, 48: 1.75}
                    sh = sh_map[lb] if mode != "off" else sh_map[lb] - 0.15
                    dd = 5.4 if mode != "off" else 8.9
                    return _FakeHTTPResponse({
                        "stage": "IS_ONLY",
                        "audit_passed": True,
                        "split_meta": {"is_ratio": 0.7, "embargo_bars": 24},
                        "metrics": _sample_rich_metrics(sharpe=sh, dd=dd, trades=44, l0_mode=mode),
                    })

                if ":18643/v1/chat/completions" in url:
                    rev = {
                        "approve_for_pr": True,
                        "recommended_capital_cap": 15000.0,
                        "correlation_assessment": "与既有策略周期和滤波机制正交度良好",
                        "l0_bucket_feasibility": "100k 初始资金在 0.25x 缩仓下最小手数 >= 0.03，满足 volume_min=0.01",
                        "tail_and_concentration_note": "PF=1.72, Top5 占比 31.4%, 最长水下 27 天，分布健康",
                        "conditions": ["G3 OOS 需重点观察 Swap 拖累"],
                    }
                    return _FakeHTTPResponse({
                        "model": "constructor-model",
                        "choices": [{"message": {"content": f"审查意见：\n```json\n{json.dumps(rev, ensure_ascii=False)}\n```"}}],
                    })

                if ":3001/api/v1/repos/quant_cio/quant-strategies/" in url:
                    gitea_requests.append((method, url, body))
                    self.assertNotIn("/merge", url)
                    if url.endswith("/branches"):
                        self.assertEqual(body["new_branch_name"], "feat/xau_adapt_01")
                        return _FakeHTTPResponse({"name": "feat/xau_adapt_01"}, status=201)
                    if "/contents/" in url and method == "GET":
                        raise _make_http_error(url, 404, {"message": "Not Found"})
                    if "/contents/" in url and method == "POST":
                        self.assertEqual(body["branch"], "feat/xau_adapt_01")
                        return _FakeHTTPResponse({"commit": {"sha": "a" * 40}}, status=201)
                    if url.endswith("/pulls"):
                        self.assertEqual(body["head"], "feat/xau_adapt_01")
                        self.assertEqual(body["base"], "main")
                        return _FakeHTTPResponse({"number": 12, "html_url": "http://127.0.0.1:3001/quant_cio/quant-strategies/pulls/12"}, status=201)

                raise AssertionError(f"未预期请求: {method} {url}")

            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen),
                contextlib.redirect_stdout(buf),
            ):
                rc = self.mod.main([
                    "--strategy-id", "xau_adapt_01",
                    "--symbol", "XAUUSD-ECN",
                    "--timeframe", "H1",
                    "--thesis-prompt", "探索黄金 H1 自适应趋势突破",
                    "--run-dir", str(run_dir),
                    "--workspace-dir", str(ws_dir),
                    "--profiles-root", str(profiles_root),
                    "--env-file", str(env_file),
                ])

            self.assertEqual(rc, 0)
            stdout_txt = buf.getvalue()
            for sec in secrets.values():
                self.assertNotIn(sec, stdout_txt)

            res = json.loads(stdout_txt)
            self.assertTrue(res["ok"])
            self.assertTrue(res["approve_for_pr"])
            self.assertEqual(res["is_trials_count"], 3)
            self.assertEqual(codegen_calls, 2)
            # 3 组网格 + 1 次优选参数 L0 off 对照
            self.assertEqual(len(eval_calls), 4)
            self.assertEqual(eval_calls[-1]["l0_risk_gate_mode"], "off")
            self.assertEqual(eval_calls[0]["initial_equity"], 100000.0)
            # 确认未把原始 bars 数组送给 researcher
            self.assertNotIn('"tick_volume"', researcher_prompts[0])
            self.assertIn("existing_gold_h1.py", researcher_prompts[0])

            # 校验落盘档案与 Gitea PR 调用
            dossier = json.loads((run_dir / "dossier.json").read_text(encoding="utf-8"))
            self.assertEqual(dossier["schema_version"], "g2_dossier_v1")
            self.assertEqual(dossier["codegen"]["attempts"], 2)
            self.assertEqual(dossier["is_trials_count"], 3)
            self.assertEqual(dossier["pr_result"]["pr_number"], 12)
            self.assertTrue((run_dir / "dossier.md").is_file())
            self.assertTrue((run_dir / "xau_adapt_01.py").is_file())
            gitea_methods = [(m, u.split("/quant-strategies/")[1].split("?")[0]) for m, u, _ in gitea_requests]
            self.assertIn(("POST", "branches"), gitea_methods)
            self.assertIn(("POST", "contents/strategies/xau_adapt_01.py"), gitea_methods)
            self.assertIn(("POST", "contents/dossiers/xau_adapt_01_g2.md"), gitea_methods)
            self.assertIn(("POST", "pulls"), gitea_methods)

    def test_dry_run_skips_all_gitea_writes_and_resume_skips_completed_steps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            profiles_root, env_file, ws_dir, _ = _setup_mock_profiles_and_env(root)
            run_dir = root / "run_resume"
            called_urls: list[str] = []

            def fake_urlopen(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
                url = req.full_url
                called_urls.append(url)
                if ":3001" in url:
                    raise AssertionError("dry-run 绝不应触发 Gitea 写请求")
                if ":18643/v1/chat/completions" in url:
                    rev = {
                        "approve_for_pr": True,
                        "recommended_capital_cap": 10000.0,
                        "correlation_assessment": "低相关",
                        "l0_bucket_feasibility": "满足最小手数",
                        "tail_and_concentration_note": "尾部可控",
                        "conditions": [],
                    }
                    return _FakeHTTPResponse({"model": "c", "choices": [{"message": {"content": json.dumps(rev)}}]})
                raise AssertionError(f"--resume 不应重跑已完成前置步骤: {url}")

            # 预置 state.json 已完成前 4 步
            run_dir.mkdir(parents=True, exist_ok=True)
            preset_state = {
                "schema_version": "mac_research_state_v1",
                "strategy_id": "xau_resume_01",
                "symbol": "XAUUSD-ECN",
                "timeframe": "H1",
                "thesis_prompt": "resume test",
                "initial_equity": 100000.0,
                "l0_mode": "scale_and_halt_crisis",
                "max_param_grid": 6,
                "max_rounds": 2,
                "round_index": 1,
                "is_trials_count": 2,
                "completed_steps": [
                    "fetch_is_profile",
                    "researcher_hypothesis",
                    "quantdev_codegen",
                    "is_grid_and_l0_eval",
                ],
                "artifacts": {
                    "fetch_is_profile": {
                        "is_profile": self.mod.compute_is_profile(_sample_is_bars_payload()),
                        "existing_strategies": [],
                    },
                    "researcher_hypothesis": {
                        "thesis": "t",
                        "expected_regime": "NORMAL",
                        "failure_regimes": ["CRISIS"],
                        "cost_and_swap_rationale": "ok",
                        "strategy_design_spec": "spec",
                        "param_grid": [{"lookback": 24}],
                    },
                    "quantdev_codegen": {
                        "strategy_class_name": "MockAdaptiveBreakout",
                        "source_code": VALID_STRATEGY_SOURCE,
                        "source_sha256": "c" * 64,
                        "lookahead_declarations": {
                            "shift_discipline": "ok",
                            "fill_assumption": "ok",
                            "intrabar_order": "ok",
                            "l0_pit_compliance": "ok",
                        },
                        "implementation_notes": "ok",
                        "ast_audit_passed": True,
                        "attempts": 1,
                    },
                    "is_grid_and_l0_eval": {
                        "grid_results": [{"params": {"lookback": 24}, "http_status": 200, "audit_passed": True, "metrics": _sample_rich_metrics()}],
                        "selected": {"params": {"lookback": 24}, "metrics": _sample_rich_metrics()},
                        "selection_meta": {"eligible_count": 1, "total_count": 1, "plateau_pass_ratio": 1.0},
                        "l0_ab_comparison": {"primary_mode": "scale_and_halt_crisis", "compare_mode": "off"},
                    },
                },
            }
            (run_dir / "state.json").write_text(json.dumps(preset_state, ensure_ascii=False), encoding="utf-8")

            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen),
            ):
                res = self.mod.run_pipeline(
                    strategy_id="xau_resume_01",
                    symbol="XAUUSD-ECN",
                    timeframe="H1",
                    thesis_prompt="resume test",
                    run_dir=run_dir,
                    workspace_dir=ws_dir,
                    profiles_root=profiles_root,
                    env_file=env_file,
                    dry_run=True,
                    resume=True,
                )

            self.assertEqual(len(called_urls), 1)
            self.assertIn(":18643/v1/chat/completions", called_urls[0])
            self.assertTrue(res["pr_result"]["skipped"])
            self.assertEqual(res["pr_result"]["reason"], "dry_run_enabled")
            self.assertEqual(res["is_trials_count"], 2)

    def test_failed_round_retries_once_and_accumulates_trials_and_redacts_secrets_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            profiles_root, env_file, ws_dir, secrets = _setup_mock_profiles_and_env(root)
            res_calls = 0

            def fake_round_retry(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
                nonlocal res_calls
                url = req.full_url
                body = json.loads(req.data.decode("utf-8")) if req.data else None
                if "/data/is_bars" in url:
                    return _FakeHTTPResponse(_sample_is_bars_payload())
                if ":18641/v1/chat/completions" in url:
                    res_calls += 1
                    if res_calls == 2:
                        self.assertIn("previous_round_failure_diagnosis", body["messages"][1]["content"])
                    hyp = {
                        "thesis": f"round {res_calls}",
                        "expected_regime": "NORMAL",
                        "failure_regimes": ["CRISIS"],
                        "cost_and_swap_rationale": "ok",
                        "strategy_design_spec": "spec",
                        "param_grid": [{"lookback": 20 * res_calls}, {"lookback": 30 * res_calls}],
                    }
                    return _FakeHTTPResponse({"model": "r", "choices": [{"message": {"content": json.dumps(hyp)}}]})
                if ":18642/v1/chat/completions" in url:
                    cg = {
                        "strategy_class_name": "MockAdaptiveBreakout",
                        "source_code": VALID_STRATEGY_SOURCE,
                        "lookahead_declarations": {
                            "shift_discipline": "ok",
                            "fill_assumption": "ok",
                            "intrabar_order": "ok",
                            "l0_pit_compliance": "ok",
                        },
                        "implementation_notes": "ok",
                    }
                    return _FakeHTTPResponse({"model": "q", "choices": [{"message": {"content": json.dumps(cg)}}]})
                if "/evaluate/is" in url:
                    sh = -0.4 if res_calls == 1 else 1.5
                    return _FakeHTTPResponse({"audit_passed": True, "metrics": _sample_rich_metrics(sharpe=sh)})
                if ":18643/v1/chat/completions" in url:
                    rev = {
                        "approve_for_pr": False,
                        "recommended_capital_cap": 0.0,
                        "correlation_assessment": "高相关",
                        "l0_bucket_feasibility": "紧绷",
                        "tail_and_concentration_note": "拒绝",
                        "conditions": ["暂缓"],
                    }
                    return _FakeHTTPResponse({"model": "c", "choices": [{"message": {"content": json.dumps(rev)}}]})
                raise AssertionError(f"constructor 拒绝后不应调 Gitea: {url}")

            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_round_retry),
            ):
                out = self.mod.run_pipeline(
                    strategy_id="xau_round2_01",
                    symbol="XAUUSD-ECN",
                    timeframe="H1",
                    thesis_prompt="retry test",
                    run_dir=root / "run_r2",
                    workspace_dir=ws_dir,
                    profiles_root=profiles_root,
                    env_file=env_file,
                )

            self.assertEqual(res_calls, 2)
            self.assertEqual(out["rounds_executed"], 2)
            # Round 1 (2 trials) + Round 2 (2 trials) = 4
            self.assertEqual(out["is_trials_count"], 4)
            self.assertFalse(out["approve_for_pr"])
            self.assertEqual(out["pr_result"]["reason"], "constructor_rejected_pr")

            # 验证异常中所有密钥均被脱敏
            def fake_fail_with_secrets(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
                raise urllib.error.URLError(
                    f"leak {secrets['bt']} {secrets['gitea']} {secrets['researcher']} {secrets['quantdev']} {secrets['constructor']}"
                )

            err_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_fail_with_secrets),
                contextlib.redirect_stderr(err_buf),
            ):
                rc = self.mod.main([
                    "--strategy-id", "xau_redact_01",
                    "--thesis-prompt", "redact",
                    "--run-dir", str(root / "run_err"),
                    "--workspace-dir", str(ws_dir),
                    "--profiles-root", str(profiles_root),
                    "--env-file", str(env_file),
                ])
            self.assertEqual(rc, 1)
            err_txt = err_buf.getvalue()
            self.assertIn("[REDACTED]", err_txt)
            for sec in secrets.values():
                self.assertNotIn(sec, err_txt)

    def test_local_is_research_fetch_eval_and_compare_modes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            strat_file = pathlib.Path(td) / "s.py"
            strat_file.write_text(VALID_STRATEGY_SOURCE, encoding="utf-8")
            calls: list[tuple[str, dict[str, Any] | None]] = []

            def fake_urlopen(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
                body = json.loads(req.data.decode("utf-8")) if req.data else None
                calls.append((req.full_url, body))
                if "/data/is_bars" in req.full_url:
                    return _FakeHTTPResponse(_sample_is_bars_payload())
                if "/evaluate/is" in req.full_url:
                    resp = {
                        "audit_passed": True,
                        "split_meta": {"is_ratio": 0.7, "embargo_bars": 24},
                        "metrics": _sample_rich_metrics(l0_mode=body["l0_risk_gate_mode"]),
                    }
                    if body.get("compare_l0_gate"):
                        resp["ab_comparison"] = {
                            "baseline_mode": body["l0_risk_gate_mode"],
                            "compare_mode": "off",
                            "compare_metrics": _sample_rich_metrics(sharpe=1.3, dd=9.1, l0_mode="off"),
                        }
                    return _FakeHTTPResponse(resp)
                raise AssertionError(req.full_url)

            with (
                mock.patch.dict(os.environ, {"BACKTEST_AUTH_TOKEN": "LOCAL_BT_SECRET"}, clear=False),
                mock.patch.object(self.local_mod.urllib.request, "urlopen", side_effect=fake_urlopen),
            ):
                buf_f = io.StringIO()
                with contextlib.redirect_stdout(buf_f):
                    rc_f = self.local_mod.main(["--mode", "fetch", "--symbol", "XAUUSD-ECN", "--timeframe", "H1"])
                self.assertEqual(rc_f, 0)
                self.assertIn("swap_long=-28.5", buf_f.getvalue())

                buf_c = io.StringIO()
                with contextlib.redirect_stdout(buf_c):
                    rc_c = self.local_mod.main([
                        "--mode", "compare",
                        "--strategy", str(strat_file),
                        "--initial-equity", "100000",
                        "--l0-mode", "scale_and_halt_crisis",
                        "--is-trials", "4",
                    ])
                self.assertEqual(rc_c, 0)
                out_c = buf_c.getvalue()
                for key in ("r_multiple_summary", "long_short_breakdown", "buy_and_hold_benchmark", "swap_spec_snapshot", "l0_gate_active=True", "对照模式 (off)"):
                    self.assertIn(key, out_c)
                self.assertNotIn("LOCAL_BT_SECRET", out_c)
                self.assertEqual(calls[-1][1]["initial_equity"], 100000.0)
                self.assertEqual(calls[-1][1]["is_trials_count"], 4)

    def test_url_embedded_creds_rejected_l0_modes_unified_hermes_host_norm_and_resume_sanitization(self) -> None:
        promo_mod = _load_module("p4_promo_url_l0_check", PROMOTION_PATH)
        expected_l0 = {"off", "scale_only", "scale_and_halt_crisis", "halt_stress_and_crisis"}
        self.assertEqual(set(self.mod.VALID_L0_MODES), expected_l0)
        self.assertEqual(set(self.local_mod.VALID_L0_MODES), expected_l0)
        self.assertEqual(set(promo_mod.VALID_L0_MODES), expected_l0)
        self.assertEqual(self.mod.validate_l0_mode("halt_stress_and_crisis"), "halt_stress_and_crisis")
        self.assertEqual(promo_mod.validate_l0_mode("halt_stress_and_crisis"), "halt_stress_and_crisis")

        # 三处 validate_url 均拒绝内嵌凭据 URL
        for bad_url in ("http://user:pass@127.0.0.1:8702", "https://token@127.0.0.1:3001"):
            with self.assertRaises(ValueError):
                self.mod.validate_url(bad_url, "TEST_URL")
            with self.assertRaises(ValueError):
                self.local_mod._validate_url(bad_url)
            with self.assertRaises(ValueError):
                promo_mod.validate_url(bad_url, "TEST_URL")

        # load_hermes_role_config: 0.0.0.0 -> 127.0.0.1, :: -> [::1], 非 600/400 .env 告警不崩溃
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            p_res = root / "researcher"
            p_res.mkdir(parents=True)
            env_res = p_res / ".env"
            env_res.write_text(
                "API_SERVER_HOST=0.0.0.0\nAPI_SERVER_PORT=18641\nAPI_SERVER_KEY=KEY_0000\n",
                encoding="utf-8",
            )
            os.chmod(env_res, 0o644)

            p_qd = root / "quantdev"
            p_qd.mkdir(parents=True)
            env_qd = p_qd / ".env"
            env_qd.write_text(
                "API_SERVER_HOST=::\nAPI_SERVER_PORT=18642\nAPI_SERVER_KEY=KEY_IPV6\n",
                encoding="utf-8",
            )
            os.chmod(env_qd, 0o600)

            err_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                contextlib.redirect_stderr(err_buf),
            ):
                cfg_res = self.mod.load_hermes_role_config("researcher", profiles_root=root)
                cfg_qd = self.mod.load_hermes_role_config("quantdev", profiles_root=root)

            self.assertEqual(cfg_res.base_url, "http://127.0.0.1:18641")
            self.assertEqual(cfg_qd.base_url, "http://[::1]:18642")
            self.assertIn("chmod 600", err_buf.getvalue())
            self.assertIn(str(env_res), err_buf.getvalue())
            self.assertNotIn(str(env_qd), err_buf.getvalue())

            # --resume state.json 二次兜底校验：param_grid 截断、round_index 与 is_trials_count 越界拒绝
            state_path = root / "state.json"
            tampered = {
                "round_index": 1,
                "is_trials_count": 3,
                "completed_steps": ["fetch_is_profile", "researcher_hypothesis"],
                "artifacts": {
                    "researcher_hypothesis": {
                        "param_grid": [{"lookback": i} for i in range(12)],
                    }
                },
            }
            state_path.write_text(json.dumps(tampered), encoding="utf-8")
            loaded = self.mod._load_or_init_state(
                state_path,
                resume=True,
                base_state={},
                max_param_grid=4,
                max_rounds=2,
            )
            self.assertEqual(len(loaded["artifacts"]["researcher_hypothesis"]["param_grid"]), 4)
            self.assertTrue(loaded["artifacts"]["researcher_hypothesis"]["param_grid_truncated"])

            for bad_field in ({"round_index": 0}, {"round_index": 3}, {"round_index": True}, {"is_trials_count": -1}):
                bad_state = dict(tampered, **bad_field)
                state_path.write_text(json.dumps(bad_state), encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.mod._load_or_init_state(
                        state_path,
                        resume=True,
                        base_state={},
                        max_param_grid=6,
                        max_rounds=2,
                    )


class TestPromotionScriptDossierAndActors(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module("p4_promo_dossier_test", PROMOTION_PATH)

    def test_dossier_file_auto_assembly_stage_actors_and_structured_wf06_report(self) -> None:
        commit40 = "d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5"
        encoded_same = base64.b64encode(self.mod.BASELINE_CODE.encode("utf-8")).decode("ascii")
        wf05_payloads: list[dict[str, Any]] = []
        wf06_reports: list[str] = []

        dossier_obj = {
            "schema_version": "g2_dossier_v1",
            "strategy_id": "xau_dossier_01",
            "symbol": "XAUUSD-ECN",
            "timeframe": "H1",
            "gitea_path": "strategies/xau_dossier_01.py",
            "initial_equity": 100000.0,
            "l0_risk_gate_mode": "scale_and_halt_crisis",
            "is_trials_count": 5,
            "recommended_params": {"lookback": 36, "atr_period": 14, "sl_atr_mult": 2.5, "tp_atr_mult": 5.0},
            "hypothesis": {
                "thesis": "黄金突破叠加 L0 风险总闸",
                "expected_regime": "NORMAL/FRAGILE",
                "failure_regimes": ["窄幅震荡", "CRISIS"],
            },
            "codegen": {
                "lookahead_declarations": {
                    "shift_discipline": "严格 history[:-1] 计算通道",
                    "fill_assumption": "t+1 开盘撮合",
                    "intrabar_order": "先跳空止损后止盈",
                    "l0_pit_compliance": "严格 PIT release_time <= bar.time",
                }
            },
            "is_grid_results": [
                {"params": {"lookback": 24}, "metrics": {"sharpe_annual": 1.35, "net_return_pct": 14.0, "max_drawdown_pct": 6.1, "trades_count": 48}},
                {"params": {"lookback": 36}, "metrics": {"sharpe_annual": 1.82, "net_return_pct": 21.0, "max_drawdown_pct": 5.4, "trades_count": 42}},
            ],
            "l0_ab_comparison": {
                "primary_mode": "scale_and_halt_crisis",
                "compare_mode": "off",
                "primary_metrics": {"sharpe_annual": 1.82, "max_drawdown_pct": 5.4},
                "compare_metrics": {"sharpe_annual": 1.61, "max_drawdown_pct": 9.3},
            },
            "constructor_review": {
                "approve_for_pr": True,
                "recommended_capital_cap": 15000.0,
                "correlation_assessment": "策略池正交性良好",
                "l0_bucket_feasibility": "0.25x 缩仓手数合规",
                "tail_and_concentration_note": "Top5 盈利占比健康",
                "conditions": ["密切跟踪 Swap 成本"],
            },
        }

        def fake_urlopen(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
            url = req.full_url
            if "/contents/" in url:
                return _FakeHTTPResponse({"sha": "blob1", "content": encoded_same})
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
                            "oos_is_ratio": 0.78,
                            "effective_n_trials": 5,
                            "split_meta": {"is_ratio": 0.7, "embargo_bars": 24},
                            "gate_policy": {"min_oos_is_ratio": 0.5, "max_oos_dd_pct": 15.0},
                            "is_metrics": _sample_rich_metrics(sharpe=1.82, dd=5.4, trades=42),
                            "oos_metrics": _sample_rich_metrics(sharpe=1.42, dd=6.8, trades=18),
                        },
                    })
                return _FakeHTTPResponse({"ok": True, "new_stage": body["target_stage"], "artifact": {}})
            if "/webhook/wf06/ic-review" in url:
                body = json.loads(req.data.decode("utf-8"))
                wf06_reports.append(body["report_text"])
                return _FakeHTTPResponse({
                    "strategy_id": body["strategy_id"],
                    "approved_for_human_cio": True,
                    "risk_veto": False,
                    "compliant": True,
                    "trace_id": "wf06_trace_dossier",
                })
            raise AssertionError(url)

        with tempfile.TemporaryDirectory() as td:
            dossier_path = pathlib.Path(td) / "dossier.json"
            dossier_path.write_text(json.dumps(dossier_obj, ensure_ascii=False), encoding="utf-8")

            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"GITEA_TOKEN": "tok_dossier_test"}, clear=False),
                mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen),
                contextlib.redirect_stdout(buf),
            ):
                rc = self.mod.main([
                    "--mode", "promote-g4",
                    "--dossier-file", str(dossier_path),
                ])

            self.assertEqual(rc, 0)
            self.assertEqual(len(wf05_payloads), 4)
            self.assertEqual(
                [(p["target_stage"], p["actor"]) for p in wf05_payloads],
                [
                    ("G0", "researcher"),
                    ("G1", "constructor"),
                    ("G2", "quantdev"),
                    ("G3", "backtest_engine"),
                ],
            )
            for p in wf05_payloads:
                self.assertEqual(p["initial_equity"], 100000.0)
                self.assertEqual(p["l0_risk_gate_mode"], "scale_and_halt_crisis")
                self.assertEqual(p["is_trials_count"], 5)
                self.assertEqual(p["params"], dossier_obj["recommended_params"])
                self.assertNotIn("strategy_source", p)

            report = wf06_reports[0]
            for needle in (
                "shift_discipline=严格 history[:-1] 计算通道",
                "fill_assumption=t+1 开盘撮合",
                "intrabar_order=先跳空止损后止盈",
                "l0_pit_compliance=严格 PIT release_time <= bar.time",
                "[参数邻域平台表]",
                "is_trials_count=5",
                "effective_n_trials=5",
                "embargo_bars",
                "gate_policy",
                "profit_factor",
                "top5_profit_share_pct",
                "max_underwater_days",
                "long_short_breakdown",
                "swap_spec_snapshot",
                "swap_long",
                "gap_extra_slippage_usd=24.0",
                "gap_through_sl_loss_usd=18.5",
                "buy_and_hold_benchmark",
                "excess_return_pct",
                "net_profit_usd",
                "swap_cost_usd",
                "max_consecutive_losses",
                "策略池正交性良好",
                "0.25x 缩仓手数合规",
            ):
                self.assertIn(needle, report)

            # 验证显式 CLI 参数优先级高于档案默认值，且 --no-stage-actors 生效
            wf05_payloads.clear()
            buf2 = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"GITEA_TOKEN": "tok_dossier_test"}, clear=False),
                mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen),
                contextlib.redirect_stdout(buf2),
            ):
                rc2 = self.mod.main([
                    "--mode", "promote-g4",
                    "--dossier-file", str(dossier_path),
                    "--params-json", '{"lookback": 72}',
                    "--initial-equity", "50000",
                    "--l0-mode", "scale_only",
                    "--is-trials", "9",
                    "--no-stage-actors",
                    "--skip-wf06",
                ])
            self.assertEqual(rc2, 0)
            self.assertTrue(all(p["actor"] == "quantdev" for p in wf05_payloads))
            self.assertEqual(wf05_payloads[0]["params"], {"lookback": 72})
            self.assertEqual(wf05_payloads[0]["initial_equity"], 50000.0)
            self.assertEqual(wf05_payloads[0]["l0_risk_gate_mode"], "scale_only")
            self.assertEqual(wf05_payloads[0]["is_trials_count"], 9)

    def test_dossier_constructor_reject_blocked_without_override_and_metrics_slice_complete(self) -> None:
        rich = _sample_rich_metrics(sharpe=1.75, dd=5.8, trades=38)
        sliced = self.mod._extract_metrics_slice(rich)
        for key in (
            "deflated_sharpe_prob",
            "gap_through_sl_loss_usd",
            "gap_extra_slippage_usd",
            "r_multiple_summary",
            "long_short_breakdown",
            "buy_and_hold_benchmark",
            "swap_spec_snapshot",
            "l0_gate_active",
        ):
            self.assertIn(key, sliced)
            self.assertEqual(sliced[key], rich[key])

        rejected_dossier = {
            "schema_version": "g2_dossier_v1",
            "strategy_id": "xau_rejected_01",
            "symbol": "XAUUSD-ECN",
            "timeframe": "H1",
            "gitea_path": "strategies/xau_rejected_01.py",
            "recommended_params": {"lookback": 36},
            "constructor_review": {
                "approve_for_pr": False,
                "recommended_capital_cap": 12000.0,
                "correlation_assessment": "高度重叠",
                "l0_bucket_feasibility": "0.25x 不足最小手数",
                "tail_and_concentration_note": "尾部过于集中",
                "conditions": ["拒绝推进"],
            },
        }
        with tempfile.TemporaryDirectory() as td:
            dpath = pathlib.Path(td) / "rejected_dossier.json"
            dpath.write_text(json.dumps(rejected_dossier, ensure_ascii=False), encoding="utf-8")

            err_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"GITEA_TOKEN": "tok_reject_test"}, clear=False),
                mock.patch.object(
                    self.mod.urllib.request,
                    "urlopen",
                    side_effect=AssertionError("approve_for_pr=False 拦截时不应发出任何网络请求"),
                ),
                contextlib.redirect_stderr(err_buf),
            ):
                rc = self.mod.main([
                    "--mode", "promote-g4",
                    "--dossier-file", str(dpath),
                ])
            self.assertEqual(rc, 2)
            self.assertIn("approve_for_pr", err_buf.getvalue())
            self.assertIn("--override-constructor-reject", err_buf.getvalue())

            # 传入 --override-constructor-reject 允许推进，且未显式传 --capital-cap 时给出 recommended_capital_cap 提示
            commit40 = "e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6"
            encoded_same = base64.b64encode(self.mod.BASELINE_CODE.encode("utf-8")).decode("ascii")

            def fake_urlopen(req: Any, timeout: int = 180) -> _FakeHTTPResponse:
                url = req.full_url
                if "/contents/" in url:
                    return _FakeHTTPResponse({"sha": "blob1", "content": encoded_same})
                if "/branches/main" in url:
                    return _FakeHTTPResponse({"name": "main", "commit": {"id": commit40}})
                if "/webhook/wf05/advance" in url:
                    body = json.loads(req.data.decode("utf-8"))
                    return _FakeHTTPResponse({
                        "ok": True,
                        "new_stage": body["target_stage"],
                        "artifact": {
                            "oos_is_ratio": 0.8,
                            "is_metrics": rich,
                            "oos_metrics": rich,
                        } if body["target_stage"] == "G3" else {},
                    })
                raise AssertionError(url)

            out_buf = io.StringIO()
            err_buf2 = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"GITEA_TOKEN": "tok_reject_test"}, clear=False),
                mock.patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen),
                contextlib.redirect_stdout(out_buf),
                contextlib.redirect_stderr(err_buf2),
            ):
                rc_ov = self.mod.main([
                    "--mode", "promote-g4",
                    "--dossier-file", str(dpath),
                    "--override-constructor-reject",
                    "--skip-wf06",
                ])
            self.assertEqual(rc_ov, 0)
            self.assertIn("recommended_capital_cap=12000", err_buf2.getvalue())
            # 保持默认 capital_cap=10000 兼容存量约定
            parsed_out = json.loads(out_buf.getvalue().split("\n# ===")[0])
            self.assertEqual(parsed_out["capital_cap"], 10000.0)
            self.assertEqual(parsed_out["oos_metrics"]["deflated_sharpe_prob"], rich["deflated_sharpe_prob"])
            self.assertEqual(parsed_out["oos_metrics"]["r_multiple_summary"]["max_consecutive_losses"], 4)


if __name__ == "__main__":
    unittest.main()
