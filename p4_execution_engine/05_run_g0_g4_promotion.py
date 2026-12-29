#!/usr/bin/env python3
"""
P4 准入推进工具: 基线策略 IS 筛选 (is-check) 与 Gitea 指纹绑定 G0->G4 全流程推进 (promote-g4)。

设计原则：
- 零外部依赖（纯 Python 标准库），零明文密钥打印，零自动越权签字
- --mode is-check 仅调用 :8702 /evaluate/is（带 L0 A/B 对比），严禁触碰 OOS / Gitea / DB
- --mode promote-g4 幂等同步策略源码至 Gitea main 分支并提取 40 位 git_commit 与 64 位 source_sha256，
  通过 WF-05 仅传 gitea_path + git_commit（禁传裸 strategy_source）依次推进 G0->G1->G2->G3，
  通过后自动汇总真实 Swap/跳空成本与供应链指纹提交 WF-06 投委会，并打印人类 CIO 复核后手动执行的 G5 签字命令
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import shlex
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_BACKTEST_ENV = "/etc/quant-bridge/backtest.env"
DEFAULT_SYMBOL = "XAUUSD-ECN"
DEFAULT_TIMEFRAME = "H1"
DEFAULT_GITEA_PATH = "strategies/xau_donchian_h1.py"
DEFAULT_MAGIC = 202601
DEFAULT_CAPITAL_CAP = 10000.0
DEFAULT_INITIAL_EQUITY = 100000.0
DEFAULT_L0_MODE = "scale_and_halt_crisis"
DEFAULT_IS_TRIALS = 1
MAX_IS_TRIALS = 10000
DEFAULT_GITEA_URL = "http://127.0.0.1:3001"
DEFAULT_GITEA_REPO = "quant_cio/quant-strategies"
DEFAULT_N8N_URL = "http://127.0.0.1:5678"
DEFAULT_BACKTEST_URL = "http://172.17.0.1:8702"

VALID_TIMEFRAMES = frozenset({"M1", "M5", "M15", "H1", "H4", "D1"})
VALID_L0_MODES = frozenset({"off", "scale_only", "scale_and_halt_crisis", "halt_stress_and_crisis"})
STAGE_ACTORS: dict[str, str] = {
    "G0": "researcher",
    "G1": "constructor",
    "G2": "quantdev",
    "G3": "backtest_engine",
}
SYMBOL_RE = re.compile(r"^[A-Za-z0-9._-]+$")
FILE_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
STRATEGY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
COMMIT40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
MAX_INT32 = 2147483647

DEFAULT_IS_CANDIDATES: list[dict[str, Any]] = [
    {"lookback": 24, "atr_period": 14, "sl_atr_mult": 2.0, "tp_atr_mult": 4.0},
    {"lookback": 48, "atr_period": 14, "sl_atr_mult": 2.5, "tp_atr_mult": 5.0},
    {"lookback": 72, "atr_period": 14, "sl_atr_mult": 2.5, "tp_atr_mult": 6.0},
    {"lookback": 96, "atr_period": 14, "sl_atr_mult": 2.5, "tp_atr_mult": 0.0},
]

# 复用 p3_research_pipeline/05_test_baseline_g0_g4.py 中的 GoldDonchianBaseline 源码
BASELINE_CODE = """from strategy_sdk import BaseStrategy, Signal

class GoldDonchianBaseline(BaseStrategy):
    def on_bar(self, history, spec):
        lookback = int(self.params.get("lookback", 30))
        atr_period = int(self.params.get("atr_period", 14))
        sl_mult = float(self.params.get("sl_atr_mult", 2.5))
        tp_mult = float(self.params.get("tp_atr_mult", 5.0))
        need = max(lookback + 1, atr_period + 1)
        if len(history) < need:
            return None

        trs = []
        for i in range(-atr_period, 0):
            cur = history[i]
            prev = history[i - 1]
            trs.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))
        atr = sum(trs) / len(trs)
        atr_pts = atr / spec.point
        sl_pts = min(max(atr_pts * sl_mult, float(spec.trade_stops_level) * 2.0, 250.0), 4000.0)
        tp_pts = atr_pts * tp_mult

        prev_bars = history[-(lookback + 1):-1]
        cur_bar = history[-1]
        hh = max(b.high for b in prev_bars)
        ll = min(b.low for b in prev_bars)

        if cur_bar.close > hh:
            return Signal(direction=1, stop_loss_points=round(sl_pts, 1), take_profit_points=round(tp_pts, 1), risk_fraction=0.005, reason="breakout_long")
        if cur_bar.close < ll:
            return Signal(direction=-1, stop_loss_points=round(sl_pts, 1), take_profit_points=round(tp_pts, 1), risk_fraction=0.005, reason="breakout_short")
        return None
"""


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"禁止非有限 JSON 数值: {token}")


def redact_secrets(text: str, secrets: list[str]) -> str:
    redacted = text
    for sec in secrets:
        if sec:
            redacted = redacted.replace(sec, "[REDACTED]")
    return redacted


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1].strip()
    return value


def _extract_env_value(raw_line: str, key: str) -> str | None:
    line = raw_line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("export "):
        line = line[len("export "):].strip()
    prefix = f"{key}="
    if not line.startswith(prefix):
        return None
    val = _strip_quotes(line[len(prefix):].strip())
    return val or None


def load_env_token(key: str, env_path: str = DEFAULT_BACKTEST_ENV) -> str:
    env_val = os.environ.get(key, "").strip()
    if env_val:
        return env_val
    if not os.path.exists(env_path):
        raise RuntimeError(f"未设置环境变量 {key} 且文件不存在: {env_path}")
    with open(env_path, encoding="utf-8") as fh:
        for raw_line in fh:
            val = _extract_env_value(raw_line, key)
            if val:
                return val
    raise RuntimeError(f"无法从环境变量或 {env_path} 读取 {key}")


def validate_url(raw: str, name: str) -> str:
    url = str(raw or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{name} 非法，必须为 http(s) URL: {raw!r}")
    if parsed.username or parsed.password:
        raise ValueError(f"{name} 禁止内嵌明文凭据 (user:pass@host): {raw!r}")
    return url


def validate_symbol(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned or not SYMBOL_RE.fullmatch(cleaned):
        raise ValueError(f"--symbol 格式非法: {raw!r}")
    return cleaned


def validate_timeframe(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if cleaned not in VALID_TIMEFRAMES:
        raise ValueError(f"--timeframe 必须在 {sorted(VALID_TIMEFRAMES)} 内: {raw!r}")
    return cleaned


def validate_gitea_path(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned or cleaned.startswith("/") or ".." in cleaned or not FILE_PATH_RE.fullmatch(cleaned):
        raise ValueError(f"--gitea-path 格式非法: {raw!r}")
    return cleaned


def validate_gitea_repo(raw: str) -> str:
    cleaned = str(raw or "").strip().strip("/")
    if not REPO_RE.fullmatch(cleaned):
        raise ValueError(f"--gitea-repo 格式非法（需为 owner/repo）: {raw!r}")
    return cleaned


def validate_strategy_id(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not STRATEGY_ID_RE.fullmatch(cleaned):
        raise ValueError(f"--strategy-id 格式非法: {raw!r}")
    return cleaned


def validate_magic(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > MAX_INT32:
        raise ValueError(f"--magic 必须为 1..{MAX_INT32} 整数: {value!r}")
    return value


def validate_capital_cap(value: float) -> float:
    if isinstance(value, bool):
        raise ValueError("--capital-cap 必须为有限正数")
    num = float(value)
    if not math.isfinite(num) or num <= 0.0:
        raise ValueError(f"--capital-cap 必须为有限正数: {value!r}")
    return num


def validate_initial_equity(value: float) -> float:
    if isinstance(value, bool):
        raise ValueError("--initial-equity 必须为有限正数")
    num = float(value)
    if not math.isfinite(num) or num <= 0.0:
        raise ValueError(f"--initial-equity 必须为有限正数: {value!r}")
    return num


def validate_l0_mode(raw: str) -> str:
    cleaned = str(raw or "").strip().lower()
    if cleaned not in VALID_L0_MODES:
        raise ValueError(f"--l0-mode 必须在 {sorted(VALID_L0_MODES)} 内: {raw!r}")
    return cleaned


def validate_is_trials(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > MAX_IS_TRIALS:
        raise ValueError(f"--is-trials 必须为 1..{MAX_IS_TRIALS} 整数: {value!r}")
    return value


def load_dossier_file(dossier_file: str | None) -> dict[str, Any] | None:
    if dossier_file is None:
        return None
    path = os.path.abspath(dossier_file)
    if not os.path.isfile(path):
        raise ValueError(f"--dossier-file 不存在或不是普通文件: {dossier_file}")
    with open(path, encoding="utf-8") as fh:
        try:
            parsed = json.loads(fh.read(), parse_constant=_reject_non_finite)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"--dossier-file JSON 解析失败: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("--dossier-file 必须为 JSON object (dict)")
    schema_ver = parsed.get("schema_version")
    if schema_ver is not None and schema_ver != "g2_dossier_v1":
        raise ValueError(f"--dossier-file schema_version 不受支持: {schema_ver!r}")
    return parsed


def parse_params_json(raw: str | None, *, required: bool) -> dict[str, Any] | None:
    if raw is None:
        if required:
            raise ValueError("--mode promote-g4 必须显式提供 --params-json")
        return None
    try:
        parsed = json.loads(raw, parse_constant=_reject_non_finite)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"--params-json 解析失败: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("--params-json 必须为 JSON object (dict)")
    return parsed


def load_strategy_source(strategy_file: str | None) -> str:
    if strategy_file is None:
        return BASELINE_CODE
    path = os.path.abspath(strategy_file)
    if not os.path.isfile(path):
        raise ValueError(f"--strategy-file 不存在或不是普通文件: {strategy_file}")
    with open(path, encoding="utf-8") as fh:
        source = fh.read()
    if not source.strip():
        raise ValueError(f"--strategy-file 内容为空: {strategy_file}")
    return source


def http_json_request(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 180,
    secrets: list[str] | None = None,
) -> tuple[int, Any]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data: bytes | None = None
    if payload is not None:
        req_headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    secret_list = secrets or []
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw, parse_constant=_reject_non_finite) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = redact_secrets(exc.read().decode("utf-8", errors="replace"), secret_list)
        exc.close()
        try:
            return exc.code, json.loads(raw, parse_constant=_reject_non_finite)
        except (json.JSONDecodeError, ValueError):
            return exc.code, {"raw": raw}
    except urllib.error.URLError as exc:
        raise RuntimeError(redact_secrets(f"HTTP 请求失败 ({method} {url}): {exc.reason}", secret_list)) from exc


def _extract_metrics_slice(metrics: dict[str, Any]) -> dict[str, Any]:
    return {
        "sharpe_annual": metrics.get("sharpe_annual"),
        "net_return_pct": metrics.get("net_return_pct"),
        "max_drawdown_pct": metrics.get("max_drawdown_pct"),
        "trades_count": metrics.get("trades_count"),
        "deflated_sharpe_prob": metrics.get("deflated_sharpe_prob"),
        "l0_gate_active": metrics.get("l0_gate_active"),
        "swap_cost_usd": metrics.get("swap_cost_usd"),
        "rollover_nights": metrics.get("rollover_nights"),
        "gap_slippage_cost_usd": metrics.get("gap_slippage_cost_usd"),
        "gap_extra_slippage_usd": metrics.get("gap_extra_slippage_usd", metrics.get("gap_slippage_cost_usd")),
        "gap_through_sl_loss_usd": metrics.get("gap_through_sl_loss_usd"),
        "gap_stop_count": metrics.get("gap_stop_count"),
        "cost_drag_ratio": metrics.get("cost_drag_ratio"),
        "swap_warnings": metrics.get("swap_warnings") or [],
        "r_multiple_summary": metrics.get("r_multiple_summary"),
        "long_short_breakdown": metrics.get("long_short_breakdown"),
        "buy_and_hold_benchmark": metrics.get("buy_and_hold_benchmark"),
        "swap_spec_snapshot": metrics.get("swap_spec_snapshot"),
    }


def extract_is_summary(params: dict[str, Any], status_code: int, resp: dict[str, Any]) -> dict[str, Any]:
    metrics = resp.get("metrics") if isinstance(resp.get("metrics"), dict) else {}
    ab_raw = resp.get("ab_comparison") if isinstance(resp.get("ab_comparison"), dict) else None
    ab_summary: dict[str, Any] | None = None
    if ab_raw is not None:
        cmp_m = ab_raw.get("compare_metrics") if isinstance(ab_raw.get("compare_metrics"), dict) else {}
        ab_summary = {
            "baseline_mode": ab_raw.get("baseline_mode"),
            "compare_mode": ab_raw.get("compare_mode"),
            "compare_metrics": {
                **_extract_metrics_slice(cmp_m),
                "l0_filtered_signals": cmp_m.get("l0_filtered_signals"),
                "risk_coverage_pct": cmp_m.get("risk_coverage_pct"),
            },
        }
    return {
        "params": params,
        "http_status": status_code,
        "audit_passed": bool(resp.get("audit_passed", False)),
        "min_trades_met": bool(metrics.get("min_trades_met", False)),
        **_extract_metrics_slice(metrics),
        "l0_ab_comparison": ab_summary,
    }


def run_is_check(
    *,
    backtest_url: str,
    symbol: str,
    timeframe: str,
    strategy_source: str,
    backtest_token: str,
    params_override: dict[str, Any] | None = None,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    l0_risk_gate_mode: str = "off",
    is_trials_count: int = DEFAULT_IS_TRIALS,
) -> dict[str, Any]:
    """仅调用 /evaluate/is 评估候选参数并做 L0 A/B 对比，零 OOS/Gitea/DB 触碰。"""
    clean_bt_url = validate_url(backtest_url, "--backtest-url")
    clean_symbol = validate_symbol(symbol)
    clean_tf = validate_timeframe(timeframe)
    clean_equity = validate_initial_equity(initial_equity)
    clean_l0 = validate_l0_mode(l0_risk_gate_mode)
    clean_trials = validate_is_trials(is_trials_count)
    candidates = [params_override] if params_override is not None else list(DEFAULT_IS_CANDIDATES)
    headers = {"Authorization": f"Bearer {backtest_token}"}

    results: list[dict[str, Any]] = []
    best_params: dict[str, Any] | None = None
    best_sharpe = float("-inf")

    for params in candidates:
        status_code, resp = http_json_request(
            "POST",
            f"{clean_bt_url}/evaluate/is",
            payload={
                "symbol": clean_symbol,
                "timeframe": clean_tf,
                "strategy_source": strategy_source,
                "params": params,
                "initial_equity": clean_equity,
                "is_trials_count": clean_trials,
                "compare_l0_gate": True,
                "l0_risk_gate_mode": clean_l0,
            },
            headers=headers,
            timeout=180,
            secrets=[backtest_token],
        )
        summary = extract_is_summary(params, status_code, resp if isinstance(resp, dict) else {})
        results.append(summary)
        sharpe = summary.get("sharpe_annual")
        if (
            status_code == 200
            and summary["audit_passed"]
            and summary["min_trades_met"]
            and isinstance(sharpe, (int, float))
            and not isinstance(sharpe, bool)
            and float(sharpe) > best_sharpe
        ):
            best_sharpe = float(sharpe)
            best_params = params

    return {
        "ok": True,
        "mode": "is-check",
        "symbol": clean_symbol,
        "timeframe": clean_tf,
        "initial_equity": clean_equity,
        "l0_risk_gate_mode": clean_l0,
        "is_trials_count": clean_trials,
        "candidates_count": len(results),
        "recommended_params": best_params if best_sharpe > 0 else None,
        "results": results,
    }


def _extract_commit_sha(data: Any, context: str) -> str:
    commit_obj = data.get("commit") if isinstance(data, dict) else None
    sha = ""
    if isinstance(commit_obj, dict):
        sha = str(commit_obj.get("sha") or commit_obj.get("id") or "").strip()
    if not COMMIT40_RE.fullmatch(sha):
        raise RuntimeError(f"Gitea 响应未返回合法 40 位 commit SHA ({context})")
    return sha.lower()


def _fetch_main_commit_sha(
    gitea_url: str,
    gitea_repo: str,
    headers: dict[str, str],
    token: str,
) -> str:
    branch_url = f"{gitea_url}/api/v1/repos/{gitea_repo}/branches/main"
    code, data = http_json_request("GET", branch_url, headers=headers, timeout=20, secrets=[token])
    if code != 200:
        raise RuntimeError(f"读取 Gitea main 分支信息失败: HTTP {code}")
    return _extract_commit_sha(data, "GET branches/main")


def sync_source_to_gitea(
    *,
    gitea_url: str,
    gitea_repo: str,
    gitea_path: str,
    strategy_id: str,
    strategy_source: str,
    gitea_token: str,
) -> dict[str, str]:
    """幂等同步源码至 Gitea main 分支，返回 file_path、git_commit (40hex)、source_sha256 (64hex)、action。"""
    clean_url = validate_url(gitea_url, "--gitea-url")
    clean_repo = validate_gitea_repo(gitea_repo)
    clean_path = validate_gitea_path(gitea_path)
    quoted_path = urllib.parse.quote(clean_path, safe="/")
    contents_base = f"{clean_url}/api/v1/repos/{clean_repo}/contents/{quoted_path}"
    headers = {"Authorization": f"token {gitea_token}"}

    source_bytes = strategy_source.encode("utf-8")
    source_sha256 = hashlib.sha256(source_bytes).hexdigest().lower()
    b64_content = base64.b64encode(source_bytes).decode("ascii")

    get_code, get_resp = http_json_request(
        "GET",
        f"{contents_base}?ref=main",
        headers=headers,
        timeout=20,
        secrets=[gitea_token],
    )
    if get_code == 200 and isinstance(get_resp, dict):
        raw_b64 = str(get_resp.get("content") or "").replace("\n", "").replace("\r", "")
        remote_text = base64.b64decode(raw_b64).decode("utf-8") if raw_b64 else ""
        if remote_text == strategy_source:
            commit_sha = _fetch_main_commit_sha(clean_url, clean_repo, headers, gitea_token)
            return {
                "action": "unchanged",
                "file_path": clean_path,
                "git_commit": commit_sha,
                "source_sha256": source_sha256,
            }
        blob_sha = str(get_resp.get("sha") or "").strip()
        if not blob_sha:
            raise RuntimeError("Gitea contents 返回缺少原文件 sha，无法执行 PUT 更新")
        put_code, put_resp = http_json_request(
            "PUT",
            contents_base,
            payload={
                "message": f"chore(strategy): update {clean_path} for {strategy_id}",
                "content": b64_content,
                "sha": blob_sha,
                "branch": "main",
            },
            headers=headers,
            timeout=30,
            secrets=[gitea_token],
        )
        if put_code not in (200, 201):
            raise RuntimeError(f"Gitea PUT 更新策略文件失败: HTTP {put_code} {put_resp}")
        commit_sha = _extract_commit_sha(put_resp, "PUT contents")
        return {
            "action": "updated",
            "file_path": clean_path,
            "git_commit": commit_sha,
            "source_sha256": source_sha256,
        }

    if get_code == 404:
        post_code, post_resp = http_json_request(
            "POST",
            contents_base,
            payload={
                "message": f"feat(strategy): add {clean_path} for {strategy_id}",
                "content": b64_content,
                "branch": "main",
            },
            headers=headers,
            timeout=30,
            secrets=[gitea_token],
        )
        if post_code not in (200, 201):
            raise RuntimeError(f"Gitea POST 创建策略文件失败: HTTP {post_code} {post_resp}")
        commit_sha = _extract_commit_sha(post_resp, "POST contents")
        return {
            "action": "created",
            "file_path": clean_path,
            "git_commit": commit_sha,
            "source_sha256": source_sha256,
        }

    raise RuntimeError(f"检查 Gitea 策略文件失败: HTTP {get_code} {get_resp}")


def advance_wf05_gates(
    *,
    n8n_url: str,
    strategy_id: str,
    symbol: str,
    timeframe: str,
    gitea_path: str,
    git_commit: str,
    params: dict[str, Any],
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    l0_risk_gate_mode: str = DEFAULT_L0_MODE,
    is_trials_count: int = DEFAULT_IS_TRIALS,
    stage_actors: bool = True,
) -> tuple[bool, list[dict[str, Any]], dict[str, Any]]:
    """通过 WF-05 仅传 gitea_path + git_commit 推进 G0->G1->G2->G3，严禁传裸 strategy_source。"""
    clean_n8n = validate_url(n8n_url, "--n8n-url")
    clean_equity = validate_initial_equity(initial_equity)
    clean_l0 = validate_l0_mode(l0_risk_gate_mode)
    clean_trials = validate_is_trials(is_trials_count)
    stages_log: list[dict[str, Any]] = []
    last_resp: dict[str, Any] = {}

    for stage in ("G0", "G1", "G2", "G3"):
        actor = STAGE_ACTORS[stage] if stage_actors else "quantdev"
        payload = {
            "strategy_id": strategy_id,
            "target_stage": stage,
            "symbol": symbol,
            "timeframe": timeframe,
            "gitea_path": gitea_path,
            "git_commit": git_commit,
            "author": "quantdev",
            "actor": actor,
            "params": params,
            "initial_equity": clean_equity,
            "l0_risk_gate_mode": clean_l0,
            "is_trials_count": clean_trials,
        }
        code, resp = http_json_request(
            "POST",
            f"{clean_n8n}/webhook/wf05/advance",
            payload=payload,
            timeout=240,
        )
        resp_dict = resp if isinstance(resp, dict) else {"raw": resp}
        ok = code == 200 and bool(resp_dict.get("ok"))
        stages_log.append(
            {
                "stage": stage,
                "actor": actor,
                "http_status": code,
                "ok": ok,
                "response": resp_dict,
            }
        )
        last_resp = resp_dict
        if not ok:
            return False, stages_log, resp_dict

    return True, stages_log, last_resp


def _select_backtest_max_dd(is_metrics: dict[str, Any], oos_metrics: dict[str, Any]) -> float | None:
    vals: list[float] = []
    for src in (is_metrics, oos_metrics):
        raw = src.get("max_drawdown_pct")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val) and 0.0 < val <= 100.0:
                vals.append(val)
    if not vals:
        return None
    return round(max(vals), 2)


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _format_lookahead_section(dossier: dict[str, Any] | None) -> str:
    codegen = dossier.get("codegen") if isinstance(dossier, dict) else None
    decls = codegen.get("lookahead_declarations") if isinstance(codegen, dict) else None
    if not isinstance(decls, dict) or not decls:
        return "[四项防前视声明] 未附 G2 档案声明（需投委会人工核对源码 shift/撮合/柱内顺序/L0 PIT 合规）"
    return (
        f"[四项防前视声明] shift_discipline={decls.get('shift_discipline')} | "
        f"fill_assumption={decls.get('fill_assumption')} | "
        f"intrabar_order={decls.get('intrabar_order')} | "
        f"l0_pit_compliance={decls.get('l0_pit_compliance')}"
    )


def _format_param_grid_section(dossier: dict[str, Any] | None) -> str:
    grid = dossier.get("is_grid_results") if isinstance(dossier, dict) else None
    if not isinstance(grid, list) or not grid:
        return "[参数邻域平台表] 未附 G2 网格平台记录"
    rows: list[str] = []
    for idx, item in enumerate(grid, 1):
        m = item.get("metrics") if isinstance(item, dict) and isinstance(item.get("metrics"), dict) else {}
        rows.append(
            f"#{idx}(params={_compact_json(item.get('params'))}, sharpe={m.get('sharpe_annual')}, "
            f"ret={m.get('net_return_pct')}%, dd={m.get('max_drawdown_pct')}%, trades={m.get('trades_count')})"
        )
    return "[参数邻域平台表] " + " ; ".join(rows)


def _format_gap_and_swap_detail(label: str, metrics: dict[str, Any]) -> str:
    ls_brk = metrics.get("long_short_breakdown")
    swap_spec = metrics.get("swap_spec_snapshot")
    gap_extra = metrics.get("gap_extra_slippage_usd", metrics.get("gap_slippage_cost_usd"))
    gap_through = metrics.get("gap_through_sl_loss_usd")
    return (
        f"[{label} 多空/Swap/跳空穿仓拆解] long_short_breakdown={_compact_json(ls_brk)} | "
        f"swap_spec_snapshot={_compact_json(swap_spec)} | "
        f"gap_stop_count={metrics.get('gap_stop_count')} | "
        f"gap_extra_slippage_usd={gap_extra} | "
        f"gap_through_sl_loss_usd={gap_through}"
    )


def _format_r_and_alpha_detail(label: str, metrics: dict[str, Any]) -> str:
    r_sum = metrics.get("r_multiple_summary")
    bh = metrics.get("buy_and_hold_benchmark")
    return (
        f"[{label} 逐笔 R 分布与 Buy&Hold Alpha] r_multiple_summary={_compact_json(r_sum)} | "
        f"buy_and_hold_benchmark={_compact_json(bh)}"
    )


def _format_constructor_section(dossier: dict[str, Any] | None) -> str:
    if not isinstance(dossier, dict):
        return "[交易假说与 Constructor 组合审查] 未附 G2 档案"
    hyp = dossier.get("hypothesis") if isinstance(dossier.get("hypothesis"), dict) else {}
    rev = dossier.get("constructor_review") if isinstance(dossier.get("constructor_review"), dict) else {}
    ab = dossier.get("l0_ab_comparison")
    return (
        f"[G0 交易假说] thesis={hyp.get('thesis')} | expected_regime={hyp.get('expected_regime')} | "
        f"failure_regimes={_compact_json(hyp.get('failure_regimes'))}\n"
        f"[L0 风险总闸 A/B 对比] {_compact_json(ab)}\n"
        f"[Constructor 组合审查意见] approve_for_pr={rev.get('approve_for_pr')} | "
        f"recommended_capital_cap={rev.get('recommended_capital_cap')} | "
        f"correlation_assessment={rev.get('correlation_assessment')} | "
        f"l0_bucket_feasibility={rev.get('l0_bucket_feasibility')} | "
        f"tail_and_concentration_note={rev.get('tail_and_concentration_note')} | "
        f"conditions={_compact_json(rev.get('conditions'))}"
    )


def build_wf06_report_text(
    *,
    strategy_id: str,
    symbol: str,
    timeframe: str,
    params: dict[str, Any],
    file_path: str,
    git_commit: str,
    source_sha256: str,
    is_metrics: dict[str, Any],
    oos_metrics: dict[str, Any],
    oos_is_ratio: Any,
    initial_equity: float | None = None,
    l0_risk_gate_mode: str | None = None,
    is_trials_count: int | None = None,
    effective_n_trials: Any = None,
    split_meta: dict[str, Any] | None = None,
    gate_policy: dict[str, Any] | None = None,
    dossier: dict[str, Any] | None = None,
) -> str:
    params_compact = _compact_json(params)
    lines = [
        f"策略 {strategy_id} ({symbol} {timeframe}) 已通过 G0->G3 全量门禁与 OOS 盲测，参数={params_compact}。",
        f"[供应链指纹] file_path={file_path} | git_commit={git_commit} | source_sha256={source_sha256}",
        (
            f"[评估配置与试验披露] initial_equity={initial_equity} | l0_risk_gate_mode={l0_risk_gate_mode} | "
            f"is_trials_count={is_trials_count} | effective_n_trials={effective_n_trials} | "
            f"split_meta={_compact_json(split_meta)} | gate_policy={_compact_json(gate_policy)}"
        ),
        _format_lookahead_section(dossier),
        _format_param_grid_section(dossier),
        (
            f"[样本内 IS 绩效] sharpe_annual={is_metrics.get('sharpe_annual')}, "
            f"net_return_pct={is_metrics.get('net_return_pct')}%, "
            f"max_drawdown_pct={is_metrics.get('max_drawdown_pct')}%, "
            f"trades_count={is_metrics.get('trades_count')}, "
            f"swap_cost_usd={is_metrics.get('swap_cost_usd')}, "
            f"rollover_nights={is_metrics.get('rollover_nights')}, "
            f"gap_slippage_cost_usd={is_metrics.get('gap_slippage_cost_usd')}, "
            f"gap_stop_count={is_metrics.get('gap_stop_count')}, "
            f"cost_drag_ratio={is_metrics.get('cost_drag_ratio')}, "
            f"swap_warnings={is_metrics.get('swap_warnings') or []}"
        ),
        (
            f"[样本外 OOS 盲测] oos_is_ratio={oos_is_ratio}, "
            f"sharpe_annual={oos_metrics.get('sharpe_annual')}, "
            f"net_return_pct={oos_metrics.get('net_return_pct')}%, "
            f"max_drawdown_pct={oos_metrics.get('max_drawdown_pct')}%, "
            f"trades_count={oos_metrics.get('trades_count')}, "
            f"swap_cost_usd={oos_metrics.get('swap_cost_usd')}, "
            f"rollover_nights={oos_metrics.get('rollover_nights')}, "
            f"gap_slippage_cost_usd={oos_metrics.get('gap_slippage_cost_usd')}, "
            f"gap_stop_count={oos_metrics.get('gap_stop_count')}, "
            f"cost_drag_ratio={oos_metrics.get('cost_drag_ratio')}, "
            f"swap_warnings={oos_metrics.get('swap_warnings') or []}"
        ),
        _format_r_and_alpha_detail("IS", is_metrics),
        _format_r_and_alpha_detail("OOS", oos_metrics),
        _format_gap_and_swap_detail("IS", is_metrics),
        _format_gap_and_swap_detail("OOS", oos_metrics),
        _format_constructor_section(dossier),
    ]
    return "\n".join(lines)


def build_cio_signoff_command(
    *,
    strategy_id: str,
    capital_cap: float,
    magic: int,
    file_path: str,
    git_commit: str,
    source_sha256: str,
    symbol: str,
    timeframe: str,
    params: dict[str, Any],
    backtest_max_dd: float | None,
) -> str:
    params_compact = json.dumps(params, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    parts = [
        "python3 ~/docker/p3_5_aaia_blackbox/02_record_cio_signoff.py",
        f"--strategy-id {shlex.quote(strategy_id)}",
        "--decision approve",
        "--promote-g5",
        f"--capital-cap {capital_cap:g}",
        f"--magic {magic}",
        f"--file-path {shlex.quote(file_path)}",
        f"--git-commit {shlex.quote(git_commit)}",
        f"--source-sha256 {shlex.quote(source_sha256)}",
        f"--symbol {shlex.quote(symbol)}",
        f"--timeframe {shlex.quote(timeframe)}",
        f"--params-json {shlex.quote(params_compact)}",
    ]
    if backtest_max_dd is not None:
        parts.append(f"--backtest-max-dd {backtest_max_dd:g}")
    reason = f"CIO复核{strategy_id}投委会报告、Swap/跳空成本与Gitea指纹无误，批准进入G5模拟盘"
    parts.append(f"--reason {shlex.quote(reason)}")
    return " ".join(parts)


def _invoke_wf06_review(
    *,
    clean_n8n: str,
    strategy_id: str,
    git_commit: str,
    symbol: str,
    timeframe: str,
    report_text: str,
    is_metrics: dict[str, Any],
    oos_metrics: dict[str, Any],
    oos_is_ratio: Any,
) -> tuple[dict[str, Any], bool]:
    ic_code, ic_resp = http_json_request(
        "POST",
        f"{clean_n8n}/webhook/wf06/ic-review",
        payload={
            "strategy_id": strategy_id,
            "git_commit": git_commit,
            "symbol": symbol,
            "timeframe": timeframe,
            "report_text": report_text,
            "is_metrics": is_metrics,
            "oos_metrics": oos_metrics,
            "oos_is_ratio": oos_is_ratio,
        },
        timeout=600,
    )
    ic_dict = ic_resp if isinstance(ic_resp, dict) else {"raw": ic_resp}
    raw_approved = ic_dict.get("approved_for_human_cio")
    approved_is_bool = isinstance(raw_approved, bool)
    approved = ic_code == 200 and approved_is_bool and (raw_approved is True)
    summary = {
        "skipped": False,
        "http_status": ic_code,
        "ok": ic_code == 200,
        "approved": approved,
        "approved_for_human_cio": raw_approved if approved_is_bool else None,
        "approved_field_valid": approved_is_bool,
        "risk_veto": ic_dict.get("risk_veto"),
        "compliant": ic_dict.get("compliant"),
        "trace_id": ic_dict.get("trace_id"),
        "response": ic_dict,
    }
    return summary, approved


def _enforce_constructor_approval(
    dossier: dict[str, Any] | None,
    *,
    override_reject: bool = False,
) -> None:
    if not isinstance(dossier, dict):
        return
    review = dossier.get("constructor_review")
    if not isinstance(review, dict):
        return
    if review.get("approve_for_pr") is False and not override_reject:
        raise ValueError(
            "G2 档案 constructor_review.approve_for_pr 为 False，拒绝推进；"
            "如确需人工审计特批，请显式传入 --override-constructor-reject"
        )


def _notify_recommended_capital_cap(
    args: argparse.Namespace,
    dossier: dict[str, Any] | None,
) -> None:
    if getattr(args, "_capital_cap_explicit", False) or not isinstance(dossier, dict):
        return
    review = dossier.get("constructor_review")
    if not isinstance(review, dict):
        return
    rec_cap = review.get("recommended_capital_cap")
    if isinstance(rec_cap, bool) or not isinstance(rec_cap, (int, float)):
        return
    cap_val = float(rec_cap)
    if math.isfinite(cap_val) and cap_val > 0.0:
        print(
            f"[提示] 未显式覆写 --capital-cap，当前沿用默认值 {args.capital_cap:g} USD；"
            f"G2 档案 constructor_review.recommended_capital_cap={cap_val:g} USD，"
            f"如需采纳请显式指定 --capital-cap {cap_val:g}",
            file=sys.stderr,
        )


def run_promote_g4(
    *,
    params: dict[str, Any],
    symbol: str,
    timeframe: str,
    gitea_path: str,
    strategy_id: str,
    magic: int,
    capital_cap: float,
    gitea_url: str,
    gitea_repo: str,
    n8n_url: str,
    strategy_source: str,
    gitea_token: str,
    skip_wf06: bool = False,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    l0_risk_gate_mode: str = DEFAULT_L0_MODE,
    is_trials_count: int = DEFAULT_IS_TRIALS,
    stage_actors: bool = True,
    dossier: dict[str, Any] | None = None,
    override_constructor_reject: bool = False,
) -> dict[str, Any]:
    _enforce_constructor_approval(dossier, override_reject=override_constructor_reject)
    clean_symbol = validate_symbol(symbol)
    clean_tf = validate_timeframe(timeframe)
    clean_path = validate_gitea_path(gitea_path)
    clean_sid = validate_strategy_id(strategy_id)
    clean_magic = validate_magic(magic)
    clean_cap = validate_capital_cap(capital_cap)
    clean_equity = validate_initial_equity(initial_equity)
    clean_l0 = validate_l0_mode(l0_risk_gate_mode)
    clean_trials = validate_is_trials(is_trials_count)
    clean_n8n = validate_url(n8n_url, "--n8n-url")

    gitea_info = sync_source_to_gitea(
        gitea_url=gitea_url,
        gitea_repo=gitea_repo,
        gitea_path=clean_path,
        strategy_id=clean_sid,
        strategy_source=strategy_source,
        gitea_token=gitea_token,
    )

    gates_ok, stages_log, last_resp = advance_wf05_gates(
        n8n_url=clean_n8n,
        strategy_id=clean_sid,
        symbol=clean_symbol,
        timeframe=clean_tf,
        gitea_path=gitea_info["file_path"],
        git_commit=gitea_info["git_commit"],
        params=params,
        initial_equity=clean_equity,
        l0_risk_gate_mode=clean_l0,
        is_trials_count=clean_trials,
        stage_actors=stage_actors,
    )
    if not gates_ok:
        failed_stage = stages_log[-1]["stage"] if stages_log else "UNKNOWN"
        return {
            "ok": False,
            "mode": "promote-g4",
            "strategy_id": clean_sid,
            "failed_stage": failed_stage,
            "gitea": gitea_info,
            "stages": stages_log,
            "detail": last_resp,
        }

    g3_art = last_resp.get("artifact") if isinstance(last_resp.get("artifact"), dict) else {}
    is_metrics = g3_art.get("is_metrics") if isinstance(g3_art.get("is_metrics"), dict) else {}
    oos_metrics = g3_art.get("oos_metrics") if isinstance(g3_art.get("oos_metrics"), dict) else {}
    oos_is_ratio = g3_art.get("oos_is_ratio")
    effective_n_trials = g3_art.get("effective_n_trials")
    split_meta = g3_art.get("split_meta") if isinstance(g3_art.get("split_meta"), dict) else None
    gate_policy = g3_art.get("gate_policy") if isinstance(g3_art.get("gate_policy"), dict) else None
    backtest_max_dd = _select_backtest_max_dd(is_metrics, oos_metrics)

    report_text = build_wf06_report_text(
        strategy_id=clean_sid,
        symbol=clean_symbol,
        timeframe=clean_tf,
        params=params,
        file_path=gitea_info["file_path"],
        git_commit=gitea_info["git_commit"],
        source_sha256=gitea_info["source_sha256"],
        is_metrics=is_metrics,
        oos_metrics=oos_metrics,
        oos_is_ratio=oos_is_ratio,
        initial_equity=clean_equity,
        l0_risk_gate_mode=clean_l0,
        is_trials_count=clean_trials,
        effective_n_trials=effective_n_trials,
        split_meta=split_meta,
        gate_policy=gate_policy,
        dossier=dossier,
    )

    wf06_approved: bool | None = None
    if skip_wf06:
        wf06_summary: dict[str, Any] = {"skipped": True, "approved": None}
    else:
        wf06_summary, wf06_approved = _invoke_wf06_review(
            clean_n8n=clean_n8n,
            strategy_id=clean_sid,
            git_commit=gitea_info["git_commit"],
            symbol=clean_symbol,
            timeframe=clean_tf,
            report_text=report_text,
            is_metrics=is_metrics,
            oos_metrics=oos_metrics,
            oos_is_ratio=oos_is_ratio,
        )

    can_recommend_approve = skip_wf06 or (wf06_approved is True)
    signoff_cmd = (
        build_cio_signoff_command(
            strategy_id=clean_sid,
            capital_cap=clean_cap,
            magic=clean_magic,
            file_path=gitea_info["file_path"],
            git_commit=gitea_info["git_commit"],
            source_sha256=gitea_info["source_sha256"],
            symbol=clean_symbol,
            timeframe=clean_tf,
            params=params,
            backtest_max_dd=backtest_max_dd,
        )
        if can_recommend_approve
        else None
    )
    cio_guidance = (
        None
        if can_recommend_approve
        else (
            "WF-06 投委会未批准准入（存在否决票或响应异常缺失布尔字段 approved_for_human_cio），"
            "请人类 CIO 复核投委会原因后决定拒绝（--decision reject）或退回重新研发；"
            "如确需强行特批，必须显式传入 --override-veto 并承担审计责任。"
        )
    )

    return {
        "ok": can_recommend_approve,
        "mode": "promote-g4",
        "strategy_id": clean_sid,
        "symbol": clean_symbol,
        "timeframe": clean_tf,
        "params": params,
        "initial_equity": clean_equity,
        "l0_risk_gate_mode": clean_l0,
        "is_trials_count": clean_trials,
        "effective_n_trials": effective_n_trials,
        "magic": clean_magic,
        "capital_cap": clean_cap,
        "backtest_max_dd_pct": backtest_max_dd,
        "gitea": gitea_info,
        "stages": [{"stage": s["stage"], "actor": s["actor"], "http_status": s["http_status"], "ok": s["ok"]} for s in stages_log],
        "is_metrics": _extract_metrics_slice(is_metrics),
        "oos_metrics": _extract_metrics_slice(oos_metrics),
        "oos_is_ratio": oos_is_ratio,
        "report_text": report_text,
        "wf06_approved": wf06_approved,
        "wf06": wf06_summary,
        "cio_signoff_command": signoff_cmd,
        "cio_guidance": cio_guidance,
    }


class _TrackExplicitAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        setattr(namespace, f"_{self.dest}_explicit", True)


def _merge_dossier_defaults(args: argparse.Namespace, dossier: dict[str, Any] | None) -> dict[str, Any]:
    """合并 --dossier-file 默认值，显式命令行参数始终拥有最高优先级。"""
    resolved = {
        "symbol": args.symbol,
        "timeframe": args.timeframe,
        "gitea_path": args.gitea_path,
        "strategy_id": args.strategy_id,
        "initial_equity": args.initial_equity,
        "l0_mode": args.l0_mode,
        "is_trials": args.is_trials,
        "params": parse_params_json(args.params_json, required=False),
    }
    if not isinstance(dossier, dict):
        return resolved

    field_map = (
        ("symbol", "symbol"),
        ("timeframe", "timeframe"),
        ("gitea_path", "gitea_path"),
        ("strategy_id", "strategy_id"),
        ("initial_equity", "initial_equity"),
        ("l0_mode", "l0_risk_gate_mode"),
        ("is_trials", "is_trials_count"),
    )
    for arg_name, d_key in field_map:
        if not getattr(args, f"_{arg_name}_explicit", False) and dossier.get(d_key) is not None:
            resolved[arg_name] = dossier[d_key]

    if resolved["params"] is None and isinstance(dossier.get("recommended_params"), dict):
        resolved["params"] = dossier["recommended_params"]
    return resolved


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="P4 策略 IS 预检与 Gitea 指纹绑定 G0->G4 推进工具")
    parser.add_argument("--mode", required=True, choices=["is-check", "promote-g4"], help="执行模式：is-check 或 promote-g4")
    parser.add_argument("--strategy-file", default=None, help="可选：外部策略 .py 文件路径（默认使用 GoldDonchianBaseline）")
    parser.add_argument("--params-json", default=None, help="策略参数 JSON object（promote-g4 模式未传 --dossier-file 时必填；is-check 可选）")
    parser.add_argument("--dossier-file", default=None, help="可选：Mac 端产出的 g2_dossier_v1 JSON 档案路径")
    parser.add_argument("--symbol", default=DEFAULT_SYMBOL, action=_TrackExplicitAction, help=f"交易标的，默认 {DEFAULT_SYMBOL}")
    parser.add_argument("--timeframe", default=DEFAULT_TIMEFRAME, action=_TrackExplicitAction, help=f"K 线周期，默认 {DEFAULT_TIMEFRAME}")
    parser.add_argument("--gitea-path", default=DEFAULT_GITEA_PATH, action=_TrackExplicitAction, help=f"Gitea 仓库内相对路径，默认 {DEFAULT_GITEA_PATH}")
    parser.add_argument("--strategy-id", default=None, action=_TrackExplicitAction, help="策略 ID，默认 xau_donchian_<unix_ts>")
    parser.add_argument("--initial-equity", type=float, default=DEFAULT_INITIAL_EQUITY, action=_TrackExplicitAction, help=f"初始资金 USD，默认 {DEFAULT_INITIAL_EQUITY:g}")
    parser.add_argument("--l0-mode", default=DEFAULT_L0_MODE, action=_TrackExplicitAction, help=f"L0 风险总闸模式 (off|scale_only|scale_and_halt_crisis|halt_stress_and_crisis)，默认 {DEFAULT_L0_MODE}")
    parser.add_argument("--is-trials", type=int, default=DEFAULT_IS_TRIALS, action=_TrackExplicitAction, help=f"IS 累计试验次数 (1..{MAX_IS_TRIALS})，默认 {DEFAULT_IS_TRIALS}")
    parser.add_argument("--stage-actors", action=argparse.BooleanOptionalAction, default=True, help="按关口启用分角色 actor 推进 WF-05（默认开启）")
    parser.add_argument("--magic", type=int, default=DEFAULT_MAGIC, help=f"推荐 MT5 Magic Number，默认 {DEFAULT_MAGIC}")
    parser.add_argument("--capital-cap", type=float, default=DEFAULT_CAPITAL_CAP, action=_TrackExplicitAction, help=f"推荐资金上限 USD，默认 {DEFAULT_CAPITAL_CAP:g}")
    parser.add_argument("--override-constructor-reject", action="store_true", help="显式覆写 G2 档案 constructor_review.approve_for_pr=False 驳回拦截")
    parser.add_argument("--gitea-url", default=DEFAULT_GITEA_URL, help=f"Gitea 地址，默认 {DEFAULT_GITEA_URL}")
    parser.add_argument("--gitea-repo", default=DEFAULT_GITEA_REPO, help=f"Gitea 仓库，默认 {DEFAULT_GITEA_REPO}")
    parser.add_argument("--n8n-url", default=DEFAULT_N8N_URL, help=f"n8n 地址，默认 {DEFAULT_N8N_URL}")
    parser.add_argument("--backtest-url", default=DEFAULT_BACKTEST_URL, help=f"回测服务地址，默认 {DEFAULT_BACKTEST_URL}")
    parser.add_argument("--skip-wf06", action="store_true", help="跳过 WF-06 投委会评审（仅推进至 G3）")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    secrets: list[str] = []
    try:
        dossier = load_dossier_file(args.dossier_file)
        _enforce_constructor_approval(dossier, override_reject=bool(args.override_constructor_reject))
        resolved = _merge_dossier_defaults(args, dossier)
        strategy_source = load_strategy_source(args.strategy_file)
        symbol = validate_symbol(resolved["symbol"])
        timeframe = validate_timeframe(resolved["timeframe"])
        initial_equity = validate_initial_equity(resolved["initial_equity"])
        l0_mode = validate_l0_mode(resolved["l0_mode"])
        is_trials = validate_is_trials(int(resolved["is_trials"]))

        if args.mode == "is-check":
            validate_url(args.backtest_url, "--backtest-url")
            bt_token = load_env_token("BACKTEST_AUTH_TOKEN")
            secrets.append(bt_token)
            is_l0_mode = l0_mode if (getattr(args, "_l0_mode_explicit", False) or dossier is not None) else "off"
            out = run_is_check(
                backtest_url=args.backtest_url,
                symbol=symbol,
                timeframe=timeframe,
                strategy_source=strategy_source,
                backtest_token=bt_token,
                params_override=resolved["params"],
                initial_equity=initial_equity,
                l0_risk_gate_mode=is_l0_mode,
                is_trials_count=is_trials,
            )
            print(redact_secrets(json.dumps(out, ensure_ascii=False, indent=2), secrets))
            return 0

        params = resolved["params"]
        if params is None:
            raise ValueError("--mode promote-g4 必须显式提供 --params-json（或在 --dossier-file 中提供 recommended_params）")
        sid = validate_strategy_id(resolved["strategy_id"] or f"xau_donchian_{int(time.time())}")
        gitea_path = validate_gitea_path(resolved["gitea_path"])
        validate_magic(args.magic)
        validate_capital_cap(args.capital_cap)
        _notify_recommended_capital_cap(args, dossier)
        validate_url(args.gitea_url, "--gitea-url")
        validate_gitea_repo(args.gitea_repo)
        validate_url(args.n8n_url, "--n8n-url")
        gitea_token = load_env_token("GITEA_TOKEN")
        secrets.append(gitea_token)
        out = run_promote_g4(
            params=params,
            symbol=symbol,
            timeframe=timeframe,
            gitea_path=gitea_path,
            strategy_id=sid,
            magic=args.magic,
            capital_cap=args.capital_cap,
            gitea_url=args.gitea_url,
            gitea_repo=args.gitea_repo,
            n8n_url=args.n8n_url,
            strategy_source=strategy_source,
            gitea_token=gitea_token,
            skip_wf06=args.skip_wf06,
            initial_equity=initial_equity,
            l0_risk_gate_mode=l0_mode,
            is_trials_count=is_trials,
            stage_actors=bool(args.stage_actors),
            dossier=dossier,
            override_constructor_reject=bool(args.override_constructor_reject),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"错误: {redact_secrets(str(exc), secrets)}", file=sys.stderr)
        return 2

    print(redact_secrets(json.dumps(out, ensure_ascii=False, indent=2), secrets))
    if not out.get("ok"):
        if out.get("wf06_approved") is False and out.get("cio_guidance"):
            print(f"\n# === WF-06 投委会未批准准入（禁止盲目批准 G5） ===\n# {out['cio_guidance']}")
        return 1
    if out.get("cio_signoff_command"):
        print("\n# === 请人类 CIO 复核投委会报告与指纹后，手动执行以下 G5 签字命令 ===")
        print(redact_secrets(str(out["cio_signoff_command"]), secrets))
    return 0


if __name__ == "__main__":
    sys.exit(main())
