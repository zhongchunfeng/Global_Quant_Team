#!/usr/bin/env python3
"""Mac 端三席 AI 量化研发闭环编排引擎（G0 -> G2 档案与 Gitea PR）。

设计原则与合规边界:
1. 物理隔离：仅访问 NUC :8702 的 /data/is_bars 与 /evaluate/is，绝不触碰 OOS 数据或 OOS 评估。
2. 防数据挖掘：--max-param-grid 硬上限 6，--max-rounds 硬上限 2，真实累加 is_trials_count。
3. 零明文凭据：从 ~/.hermes/profiles/{role}/.env 与 0600 权限校验的 mac_research.env / 环境变量加载密钥，
   全部日志与异常经 redact_secrets() 脱敏，绝不向 .git/config 或 remote URL 写入 Token。
4. 供应链最小特权：仅允许向 Gitea feat/<strategy_id> 分支提交代码与 G2 档案并发起 PR，绝不合入 main。
5. 断点续跑：6 步状态持久化至 <run_dir>/state.json，支持 --resume 跳过已完成步骤。
"""

from __future__ import annotations

import argparse
import ast
import base64
import dataclasses
import datetime
import hashlib
import importlib.util
import json
import math
import os
import py_compile
import re
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Sequence

MAX_PARAM_GRID_HARD_LIMIT = 6
MAX_ROUNDS_HARD_LIMIT = 2
MAX_CODEGEN_RETRIES = 2

DEFAULT_INITIAL_EQUITY = 100000.0
DEFAULT_L0_MODE = "scale_and_halt_crisis"
DEFAULT_BACKTEST_URL = "http://127.0.0.1:8702"
DEFAULT_GITEA_URL = "http://127.0.0.1:3001"
DEFAULT_GITEA_REPO = "quant_cio/quant-strategies"
DEFAULT_ENV_FILE = Path.home() / ".config" / "quant-team" / "mac_research.env"
DEFAULT_PROFILES_ROOT = Path.home() / ".hermes" / "profiles"
DEFAULT_WORKSPACE_DIR = Path.home() / "quant_workspace" / "quant-strategies"
DEFAULT_RUNS_ROOT = Path.home() / "quant_workspace" / "research_runs"

VALID_TIMEFRAMES = frozenset({"M1", "M5", "M15", "H1", "H4", "D1"})
VALID_L0_MODES = frozenset({"off", "scale_only", "scale_and_halt_crisis", "halt_stress_and_crisis"})
SYMBOL_RE = re.compile(r"^[A-Za-z0-9._-]+$")
STRATEGY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
BRANCH_RE = re.compile(r"^feat/[A-Za-z0-9_-]{3,64}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

REQUIRED_HYPOTHESIS_KEYS = (
    "thesis",
    "expected_regime",
    "failure_regimes",
    "cost_and_swap_rationale",
    "strategy_design_spec",
    "param_grid",
)
REQUIRED_LOOKAHEAD_KEYS = (
    "shift_discipline",
    "fill_assumption",
    "intrabar_order",
    "l0_pit_compliance",
)
REQUIRED_REVIEW_KEYS = (
    "approve_for_pr",
    "recommended_capital_cap",
    "correlation_assessment",
    "l0_bucket_feasibility",
    "tail_and_concentration_note",
    "conditions",
)

SCRIPT_DIR = Path(__file__).resolve().parent
AST_AUDITOR_PATH = SCRIPT_DIR.parent / "backtest_engine" / "ast_auditor.py"
SKILLS_ROOT = SCRIPT_DIR / "hermes_skills"

_AUDITOR_FN: Any = None


@dataclasses.dataclass(frozen=True)
class HermesRoleConfig:
    role: str
    base_url: str
    api_key: str
    model_name: str


@dataclasses.dataclass(frozen=True)
class ResearchEnvConfig:
    backtest_auth_token: str
    gitea_quantdev_token: str
    backtest_url: str
    gitea_url: str
    gitea_repo: str


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"禁止非有限 JSON 数值: {token}")


def redact_secrets(text: str, secrets: Sequence[str]) -> str:
    redacted = str(text)
    for sec in secrets:
        if sec:
            redacted = redacted.replace(sec, "[REDACTED]")
    return redacted


def _log(msg: str, secrets: Sequence[str] = ()) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {redact_secrets(msg, secrets)}", file=sys.stderr)


def validate_symbol(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned or not SYMBOL_RE.fullmatch(cleaned):
        raise ValueError(f"非法 symbol: {raw!r}")
    return cleaned


def validate_timeframe(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if cleaned not in VALID_TIMEFRAMES:
        raise ValueError(f"非法 timeframe，必须在 {sorted(VALID_TIMEFRAMES)} 内: {raw!r}")
    return cleaned


def validate_strategy_id(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not STRATEGY_ID_RE.fullmatch(cleaned):
        raise ValueError(f"非法 strategy_id（需 3-64 位字母数字下划线短横线）: {raw!r}")
    return cleaned


def validate_branch_name(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not BRANCH_RE.fullmatch(cleaned):
        raise ValueError(f"非法分支名，仅允许 feat/<safe_id>: {raw!r}")
    return cleaned


def validate_url(raw: str, name: str) -> str:
    url = str(raw or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{name} 非法，仅允许 http/https URL: {raw!r}")
    if parsed.username or parsed.password:
        raise ValueError(f"{name} 禁止内嵌明文凭据 (user:pass@host): {raw!r}")
    return url


def validate_gitea_repo(raw: str) -> str:
    cleaned = str(raw or "").strip().strip("/")
    if not REPO_RE.fullmatch(cleaned):
        raise ValueError(f"非法 gitea_repo（需 owner/repo）: {raw!r}")
    return cleaned


def validate_l0_mode(raw: str) -> str:
    cleaned = str(raw or "").strip().lower()
    if cleaned not in VALID_L0_MODES:
        raise ValueError(f"非法 l0_mode，仅允许 {sorted(VALID_L0_MODES)}: {raw!r}")
    return cleaned


def validate_initial_equity(value: float) -> float:
    if isinstance(value, bool):
        raise ValueError("initial_equity 必须为有限正数")
    num = float(value)
    if not math.isfinite(num) or num <= 0.0:
        raise ValueError(f"initial_equity 必须为有限正数: {value!r}")
    return num


def validate_max_param_grid(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > MAX_PARAM_GRID_HARD_LIMIT:
        raise ValueError(f"--max-param-grid 硬上限为 1..{MAX_PARAM_GRID_HARD_LIMIT}，拒绝执行: {value!r}")
    return value


def validate_max_rounds(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > MAX_ROUNDS_HARD_LIMIT:
        raise ValueError(f"--max-rounds 硬上限为 1..{MAX_ROUNDS_HARD_LIMIT}，拒绝执行: {value!r}")
    return value


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1].strip()
    return value


def parse_env_file(path: Path, *, require_private_mode: bool = False) -> dict[str, str]:
    if not path.is_file():
        return {}
    if require_private_mode:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            raise PermissionError(
                f"凭据文件权限过宽 ({oct(mode)}): {path}，请先执行 chmod 600 \"{path}\""
            )
    result: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        clean_key = key.strip()
        if clean_key:
            result[clean_key] = _strip_quotes(val.strip())
    return result


def _normalize_loopback_host(host: str) -> str:
    cleaned = host.strip()
    if cleaned == "0.0.0.0":
        return "127.0.0.1"
    if cleaned in ("::", "[::]"):
        return "[::1]"
    if cleaned.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(cleaned)
        if parsed.hostname == "0.0.0.0":
            return urllib.parse.urlunparse(parsed._replace(netloc=parsed.netloc.replace("0.0.0.0", "127.0.0.1", 1)))
        if parsed.hostname == "::":
            return urllib.parse.urlunparse(parsed._replace(netloc=parsed.netloc.replace("[::]", "[::1]", 1)))
    return cleaned


def _warn_if_hermes_env_perm_wide(env_path: Path) -> None:
    if not env_path.is_file():
        return
    mode = stat.S_IMODE(env_path.stat().st_mode)
    if mode not in (0o600, 0o400):
        _log(
            f"安全告警: Hermes profile 凭据文件权限为 {oct(mode)}（建议 0600），"
            f"请尽快执行: chmod 600 \"{env_path}\""
        )


def load_hermes_role_config(
    role: str,
    *,
    profiles_root: Path | None = None,
) -> HermesRoleConfig:
    role_clean = role.strip().lower()
    upper = role_clean.upper()
    root = profiles_root or Path(os.environ.get("MAC_HERMES_PROFILES_ROOT", str(DEFAULT_PROFILES_ROOT)))
    env_path = root / role_clean / ".env"
    _warn_if_hermes_env_perm_wide(env_path)
    env_map = parse_env_file(env_path, require_private_mode=False)

    api_key = os.environ.get(f"HERMES_{upper}_API_KEY", "").strip() or env_map.get("API_SERVER_KEY", "").strip()
    if not api_key:
        raise RuntimeError(f"缺少 Hermes {role_clean} 网关 API_SERVER_KEY（路径: {env_path}）")

    override_url = os.environ.get(f"HERMES_{upper}_BASE_URL", "").strip()
    if override_url:
        base_url = validate_url(override_url, f"HERMES_{upper}_BASE_URL")
    else:
        host = _normalize_loopback_host(env_map.get("API_SERVER_HOST", "127.0.0.1").strip() or "127.0.0.1")
        port = env_map.get("API_SERVER_PORT", "").strip()
        if not port.isdigit():
            raise RuntimeError(f"Hermes {role_clean} 缺少合法 API_SERVER_PORT")
        raw_url = host if host.startswith(("http://", "https://")) else f"http://{host}:{port}"
        base_url = validate_url(raw_url, f"hermes_{role_clean}_url")

    model_name = (
        os.environ.get(f"HERMES_{upper}_MODEL_NAME", "").strip()
        or env_map.get("API_SERVER_MODEL_NAME", "").strip()
        or role_clean
    )
    return HermesRoleConfig(role=role_clean, base_url=base_url, api_key=api_key, model_name=model_name)


def load_research_env(env_file: Path | None = None) -> ResearchEnvConfig:
    path = env_file or Path(os.environ.get("MAC_RESEARCH_ENV_FILE", str(DEFAULT_ENV_FILE)))
    file_vals = parse_env_file(path, require_private_mode=True) if path.exists() else {}

    def _pick(key: str, default: str = "") -> str:
        env_v = os.environ.get(key, "").strip()
        if env_v:
            return env_v
        return file_vals.get(key, default).strip()

    bt_token = _pick("BACKTEST_AUTH_TOKEN")
    if not bt_token or bt_token.startswith("CHANGE_ME"):
        raise RuntimeError(f"缺少有效 BACKTEST_AUTH_TOKEN（请设置环境变量或填写 0600 权限的 {path}）")

    gitea_token = _pick("GITEA_QUANTDEV_TOKEN")
    if gitea_token.startswith("CHANGE_ME"):
        gitea_token = ""

    bt_url = validate_url(_pick("BACKTEST_URL", DEFAULT_BACKTEST_URL), "BACKTEST_URL")
    gitea_url = validate_url(_pick("GITEA_URL", DEFAULT_GITEA_URL), "GITEA_URL")
    gitea_repo = validate_gitea_repo(_pick("GITEA_REPO", DEFAULT_GITEA_REPO))

    return ResearchEnvConfig(
        backtest_auth_token=bt_token,
        gitea_quantdev_token=gitea_token,
        backtest_url=bt_url,
        gitea_url=gitea_url,
        gitea_repo=gitea_repo,
    )


def http_json_request(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 180,
    secrets: Sequence[str] = (),
) -> tuple[int, Any]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data: bytes | None = None
    if payload is not None:
        req_headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw, parse_constant=_reject_non_finite) if raw.strip() else {}
            return resp.status, parsed
    except urllib.error.HTTPError as exc:
        raw = redact_secrets(exc.read().decode("utf-8", errors="replace"), secrets)
        exc.close()
        try:
            return exc.code, json.loads(raw, parse_constant=_reject_non_finite)
        except (json.JSONDecodeError, ValueError):
            return exc.code, {"raw": raw}
    except urllib.error.URLError as exc:
        raise RuntimeError(redact_secrets(f"HTTP 请求失败 ({method} {url}): {exc.reason}", secrets)) from exc


def _try_decode_dict(candidate: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(candidate, parse_constant=_reject_non_finite)
    except (json.JSONDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _scan_braced_json_dict(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder(parse_constant=_reject_non_finite)
    pos = 0
    while True:
        idx = text.find("{", pos)
        if idx == -1:
            return None
        try:
            obj, _end = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except (json.JSONDecodeError, ValueError):
            pass
        pos = idx + 1


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """从可能含说明文字或 markdown 代码围栏的 LLM 响应中稳健提取 JSON object。"""
    cleaned = str(raw_text or "").strip()
    if not cleaned:
        raise ValueError("LLM 返回内容为空，无法解析 JSON")

    direct = _try_decode_dict(cleaned)
    if direct is not None:
        return direct

    fences = re.findall(r"```(?:json|JSON)?\s*(.*?)\s*```", cleaned, flags=re.S)
    for block in reversed(fences):
        parsed = _try_decode_dict(block.strip())
        if parsed is not None:
            return parsed

    scanned = _scan_braced_json_dict(cleaned)
    if scanned is not None:
        return scanned

    raise ValueError(f"无法从响应文本中提取合法 JSON object: {cleaned[:200]!r}")


NO_TOOLS_DIRECTIVE = (
    "【严禁调用任何工具】绝对禁止调用 read_file、search_files、terminal、web_search 等任何本地或外部工具；"
    "所有必需的上下文、SDK 契约与指标数据均已完整内联在本次消息中，请单轮直接返回严格 JSON 对象。\n\n"
)

ALLOWED_SDK_IMPORTS_NOTE = (
    "AST 白名单模块（仅限以下标准库与 SDK）：__future__, collections, dataclasses, datetime, "
    "decimal, functools, itertools, math, statistics, strategy_sdk, typing。"
    "严禁使用 eval/exec/open/getattr/setattr/hasattr/locals/globals/__import__ 等受禁调用。"
)


def _load_skill_text(role: str, skill_name: str) -> str:
    path = SKILLS_ROOT / role / skill_name / "SKILL.md"
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


def _load_sdk_contract_text() -> str:
    sdk_path = AST_AUDITOR_PATH.parent / "strategy_sdk.py"
    if not sdk_path.is_file():
        return ALLOWED_SDK_IMPORTS_NOTE
    return (
        "以下是引擎真实运行的 strategy_sdk.py 完整契约源码（请严格遵守，无需读本地文件）：\n"
        "```python\n"
        + sdk_path.read_text(encoding="utf-8").strip()
        + "\n```\n\n"
        + ALLOWED_SDK_IMPORTS_NOTE
    )


def call_hermes_chat(
    cfg: HermesRoleConfig,
    *,
    system_prompt: str,
    user_prompt: str,
    secrets: Sequence[str],
    timeout: int = 300,
) -> dict[str, Any]:
    started = time.monotonic()
    code, resp = http_json_request(
        "POST",
        f"{cfg.base_url}/v1/chat/completions",
        payload={
            "model": cfg.model_name,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        },
        headers={"Authorization": f"Bearer {cfg.api_key}"},
        timeout=timeout,
        secrets=secrets,
    )
    latency_ms = int((time.monotonic() - started) * 1000)
    if code != 200 or not isinstance(resp, dict):
        raise RuntimeError(redact_secrets(f"Hermes {cfg.role} 调用失败 (HTTP {code}): {resp}", secrets))
    choices = resp.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else {}
    msg = first.get("message") if isinstance(first, dict) else {}
    content = str((msg or {}).get("content") or "")
    if not content.strip() or "didn't answer after" in content or "Provider said:" in content:
        raise RuntimeError(redact_secrets(f"Hermes {cfg.role} 返回异常内容: {content[:240]}", secrets))
    return {
        "role": cfg.role,
        "model": str(resp.get("model") or cfg.model_name),
        "latency_ms": latency_ms,
        "usage": resp.get("usage") if isinstance(resp.get("usage"), dict) else {},
        "content": content,
    }


def _get_ast_auditor() -> Any:
    global _AUDITOR_FN
    if _AUDITOR_FN is not None:
        return _AUDITOR_FN
    spec = importlib.util.spec_from_file_location("_quant_ast_auditor", AST_AUDITOR_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 ast_auditor: {AST_AUDITOR_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _AUDITOR_FN = mod.audit_strategy_source
    return _AUDITOR_FN


def _find_strategy_class_name(source_code: str) -> str | None:
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return None
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases = {b.id if isinstance(b, ast.Name) else getattr(b, "attr", "") for b in node.bases}
        if "BaseStrategy" in bases:
            return node.name
    return None


def validate_generated_strategy(source_code: str) -> tuple[bool, list[str], str | None]:
    """执行本地 py_compile + ast_auditor.audit_strategy_source + BaseStrategy 子类校验。"""
    errors: list[str] = []
    if not str(source_code or "").strip():
        return False, ["生成的策略源码为空"], None

    with tempfile.TemporaryDirectory(prefix="quant_codegen_chk_") as tmpdir:
        src_path = Path(tmpdir) / "candidate_strategy.py"
        src_path.write_text(source_code, encoding="utf-8")
        try:
            py_compile.compile(str(src_path), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"py_compile 失败: {exc.msg}")

    auditor = _get_ast_auditor()
    ok, violations = auditor(source_code)
    if not ok:
        errors.extend(str(v) for v in violations)

    cls_name = _find_strategy_class_name(source_code)
    if cls_name is None:
        errors.append("源码未包含顶层继承 BaseStrategy 的策略类")

    return len(errors) == 0, errors, cls_name


def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _compute_atr14_series(bars: list[dict[str, Any]], period: int = 14) -> list[float]:
    if len(bars) <= period:
        return []
    trs: list[float] = []
    for idx in range(1, len(bars)):
        cur = bars[idx]
        prev_c = float(bars[idx - 1]["close"])
        high = float(cur["high"])
        low = float(cur["low"])
        trs.append(max(high - low, abs(high - prev_c), abs(low - prev_c)))
    return [sum(trs[i - period : i]) / period for i in range(period, len(trs) + 1)]


def _summarize_risk_distribution(risk_history: list[dict[str, Any]]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for row in risk_history:
        reg = str(row.get("regime") or "UNKNOWN").upper()
        counts[reg] = counts.get(reg, 0) + 1
    total = len(risk_history)
    ratios = {k: round(v / total, 4) for k, v in sorted(counts.items())} if total > 0 else {}
    return {"total_records": total, "counts": counts, "ratios": ratios}


def compute_is_profile(is_payload: dict[str, Any]) -> dict[str, Any]:
    """纯标准库计算 70% IS 客观画像（绝不输出原始 K 线价格数组，防肉眼过拟合）。"""
    bars = is_payload.get("bars") if isinstance(is_payload.get("bars"), list) else []
    if not bars:
        raise ValueError("/data/is_bars 返回空 K 线数组，无法构建 IS 画像")
    spec = is_payload.get("spec") if isinstance(is_payload.get("spec"), dict) else {}
    risk_hist = is_payload.get("risk_history") if isinstance(is_payload.get("risk_history"), list) else []

    closes = [float(b["close"]) for b in bars]
    spreads = sorted(float(b.get("spread", 0)) for b in bars)
    atr_vals = sorted(_compute_atr14_series(bars, period=14))
    point = float(spec.get("point") or 0.01) or 0.01

    start_ts = int(bars[0]["time"])
    end_ts = int(bars[-1]["time"])
    start_utc = datetime.datetime.fromtimestamp(start_ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_utc = datetime.datetime.fromtimestamp(end_ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    atr_med = statistics.median(atr_vals) if atr_vals else 0.0
    spec_snapshot = {
        "symbol": spec.get("symbol", is_payload.get("symbol")),
        "asset_class": spec.get("asset_class", "UNKNOWN"),
        "digits": spec.get("digits"),
        "point": point,
        "trade_contract_size": spec.get("trade_contract_size"),
        "trade_tick_value": spec.get("trade_tick_value"),
        "trade_tick_size": spec.get("trade_tick_size"),
        "volume_min": spec.get("volume_min"),
        "volume_max": spec.get("volume_max"),
        "volume_step": spec.get("volume_step"),
        "trade_stops_level": spec.get("trade_stops_level"),
        "default_slippage_points": spec.get("default_slippage_points"),
        "max_lots_cap": spec.get("max_lots_cap"),
        "swap_long": spec.get("swap_long", 0.0),
        "swap_short": spec.get("swap_short", 0.0),
        "swap_mode": spec.get("swap_mode", 0),
        "swap_rollover3days": spec.get("swap_rollover3days", 3),
        "spread_median_points": round(statistics.median(spreads), 2) if spreads else 0.0,
    }

    return {
        "symbol": str(is_payload.get("symbol") or spec.get("symbol") or ""),
        "timeframe": str(is_payload.get("timeframe") or ""),
        "bars_count": len(bars),
        "start_ts": start_ts,
        "end_ts": end_ts,
        "start_utc": start_utc,
        "end_utc": end_utc,
        "split_note": str(is_payload.get("split_note") or ""),
        "split_meta": is_payload.get("split_meta") if isinstance(is_payload.get("split_meta"), dict) else None,
        "close_summary": {
            "min": round(min(closes), 6),
            "max": round(max(closes), 6),
            "median": round(statistics.median(closes), 6),
            "start": round(closes[0], 6),
            "end": round(closes[-1], 6),
        },
        "atr14_summary": {
            "median": round(atr_med, 6),
            "p25": round(_percentile(atr_vals, 0.25), 6),
            "p75": round(_percentile(atr_vals, 0.75), 6),
            "p90": round(_percentile(atr_vals, 0.90), 6),
            "median_points": round(atr_med / point, 2) if point > 0 else 0.0,
        },
        "spec_snapshot": spec_snapshot,
        "l0_regime_distribution": _summarize_risk_distribution(risk_hist),
    }


def _summarize_strategy_file(py_path: Path, strategies_root: Path) -> dict[str, Any]:
    rel = py_path.relative_to(strategies_root).as_posix()
    summary: dict[str, Any] = {"file": f"strategies/{rel}", "classes": [], "docstring": ""}
    try:
        tree = ast.parse(py_path.read_text(encoding="utf-8"))
        summary["docstring"] = (ast.get_docstring(tree) or "").splitlines()[0][:160] if ast.get_docstring(tree) else ""
        summary["classes"] = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
    except (OSError, SyntaxError):
        pass
    return summary


def scan_existing_strategies(workspace_dir: Path) -> list[dict[str, Any]]:
    strategies_dir = workspace_dir / "strategies"
    if not strategies_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for py_path in sorted(strategies_dir.rglob("*.py")):
        if py_path.name.startswith("__"):
            continue
        items.append(_summarize_strategy_file(py_path, strategies_dir))
    return items


def _save_state_atomic(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, state_path)


def _sanitize_resumed_state(
    loaded: dict[str, Any],
    *,
    max_param_grid: int,
    max_rounds: int,
) -> dict[str, Any]:
    round_idx = loaded.get("round_index", 1)
    if isinstance(round_idx, bool) or not isinstance(round_idx, int) or not (1 <= round_idx <= max_rounds):
        raise ValueError(f"--resume state.json round_index 非法（需满足 1..{max_rounds}）: {round_idx!r}")
    trials = loaded.get("is_trials_count", 0)
    if isinstance(trials, bool) or not isinstance(trials, int) or trials < 0:
        raise ValueError(f"--resume state.json is_trials_count 非法（需为 >= 0 整数）: {trials!r}")
    artifacts = loaded.get("artifacts")
    if artifacts is None:
        loaded["artifacts"] = {}
        artifacts = loaded["artifacts"]
    if not isinstance(artifacts, dict):
        raise ValueError("--resume state.json artifacts 字段必须为对象")
    hyp = artifacts.get("researcher_hypothesis")
    if isinstance(hyp, dict) and isinstance(hyp.get("param_grid"), list):
        raw_grid = hyp["param_grid"]
        if len(raw_grid) > max_param_grid:
            hyp["param_grid"] = list(raw_grid[:max_param_grid])
            hyp["param_grid_truncated"] = True
            hyp["original_param_grid_len"] = len(raw_grid)
    return loaded


def _load_or_init_state(
    state_path: Path,
    *,
    resume: bool,
    base_state: dict[str, Any],
    max_param_grid: int = MAX_PARAM_GRID_HARD_LIMIT,
    max_rounds: int = MAX_ROUNDS_HARD_LIMIT,
) -> dict[str, Any]:
    if resume and state_path.is_file():
        loaded = json.loads(state_path.read_text(encoding="utf-8"), parse_constant=_reject_non_finite)
        if not isinstance(loaded, dict):
            raise ValueError(f"state.json 格式损坏: {state_path}")
        return _sanitize_resumed_state(loaded, max_param_grid=max_param_grid, max_rounds=max_rounds)
    _save_state_atomic(state_path, base_state)
    return base_state


def _mark_step_done(state_path: Path, state: dict[str, Any], step: str, artifact: Any) -> None:
    state.setdefault("artifacts", {})[step] = artifact
    done = state.setdefault("completed_steps", [])
    if step not in done:
        done.append(step)
    _save_state_atomic(state_path, state)


def _run_step1_fetch_is_profile(
    *,
    env_cfg: ResearchEnvConfig,
    symbol: str,
    timeframe: str,
    workspace_dir: Path,
    secrets: Sequence[str],
) -> dict[str, Any]:
    qs = urllib.parse.urlencode({"symbol": symbol, "timeframe": timeframe, "include_risk": "1"})
    url = f"{env_cfg.backtest_url}/data/is_bars?{qs}"
    code, resp = http_json_request(
        "GET",
        url,
        headers={"Authorization": f"Bearer {env_cfg.backtest_auth_token}"},
        timeout=60,
        secrets=secrets,
    )
    if code != 200 or not isinstance(resp, dict):
        raise RuntimeError(redact_secrets(f"Step 1 拉取 /data/is_bars 失败 (HTTP {code}): {resp}", secrets))
    if "oos_bars" in resp:
        raise RuntimeError("安全拦截: /data/is_bars 响应异常包含 oos_bars 字段")
    profile = compute_is_profile(resp)
    existing = scan_existing_strategies(workspace_dir)
    return {"is_profile": profile, "existing_strategies": existing}


def _validate_hypothesis_payload(raw_obj: dict[str, Any], max_param_grid: int) -> dict[str, Any]:
    missing = [k for k in REQUIRED_HYPOTHESIS_KEYS if k not in raw_obj]
    if missing:
        raise ValueError(f"researcher 立项 JSON 缺少必填字段: {missing}")
    grid = raw_obj.get("param_grid")
    if not isinstance(grid, list) or not grid or not all(isinstance(p, dict) for p in grid):
        raise ValueError("researcher 立项 param_grid 必须为非空 dict 列表")
    truncated = len(grid) > max_param_grid
    clean_grid = list(grid[:max_param_grid])
    return {
        "thesis": str(raw_obj["thesis"]).strip(),
        "expected_regime": str(raw_obj["expected_regime"]).strip(),
        "failure_regimes": raw_obj["failure_regimes"] if isinstance(raw_obj["failure_regimes"], list) else [str(raw_obj["failure_regimes"])],
        "cost_and_swap_rationale": str(raw_obj["cost_and_swap_rationale"]).strip(),
        "strategy_design_spec": str(raw_obj["strategy_design_spec"]).strip(),
        "param_grid": clean_grid,
        "param_grid_truncated": truncated,
        "original_param_grid_len": len(grid),
    }


def _run_step2_researcher_hypothesis(
    *,
    role_cfg: HermesRoleConfig,
    thesis_prompt: str,
    step1_data: dict[str, Any],
    max_param_grid: int,
    failure_diagnosis: str | None,
    secrets: Sequence[str],
) -> dict[str, Any]:
    skill_doc = _load_skill_text("researcher", "quant-alpha-hypothesis")
    system_prompt = (
        NO_TOOLS_DIRECTIVE
        + "你是量化研究总监 (researcher)。必须严格遵循以下 G0 立项技能规范并返回纯 JSON 对象：\n\n"
        + skill_doc
    )
    payload_ctx: dict[str, Any] = {
        "user_thesis_prompt": thesis_prompt,
        "max_param_grid": max_param_grid,
        "is_profile": step1_data["is_profile"],
        "existing_strategies": step1_data["existing_strategies"],
    }
    if failure_diagnosis:
        payload_ctx["previous_round_failure_diagnosis"] = failure_diagnosis

    user_prompt = (
        NO_TOOLS_DIRECTIVE
        + "请基于以下 70% IS 客观市场画像（无原始逐柱价格序列、无任何 OOS 信息）设计 G0 交易假说与稀疏参数邻域"
        f"（param_grid 最多 {max_param_grid} 组），严格返回 JSON：\n"
        + json.dumps(payload_ctx, ensure_ascii=False, indent=2)
    )
    call_res = call_hermes_chat(role_cfg, system_prompt=system_prompt, user_prompt=user_prompt, secrets=secrets)
    parsed = extract_json_object(call_res["content"])
    hypothesis = _validate_hypothesis_payload(parsed, max_param_grid)
    hypothesis["_llm_meta"] = {"model": call_res["model"], "latency_ms": call_res["latency_ms"], "usage": call_res["usage"]}
    return hypothesis


def _extract_codegen_fields(parsed: dict[str, Any]) -> tuple[str, dict[str, str], str]:
    source_code = str(parsed.get("source_code") or "").strip()
    decls_raw = parsed.get("lookahead_declarations")
    if not isinstance(decls_raw, dict):
        raise ValueError("quantdev 响应缺少 lookahead_declarations dict")
    decls: dict[str, str] = {}
    missing_decls: list[str] = []
    for k in REQUIRED_LOOKAHEAD_KEYS:
        val = str(decls_raw.get(k) or "").strip()
        if not val:
            missing_decls.append(k)
        decls[k] = val
    if missing_decls:
        raise ValueError(f"lookahead_declarations 缺少必填声明: {missing_decls}")
    notes = str(parsed.get("implementation_notes") or "").strip()
    return source_code, decls, notes


def _run_step3_quantdev_codegen(
    *,
    role_cfg: HermesRoleConfig,
    hypothesis: dict[str, Any],
    spec_snapshot: dict[str, Any],
    secrets: Sequence[str],
) -> dict[str, Any]:
    skill_doc = _load_skill_text("quantdev", "quant-strategy-codegen")
    sdk_contract = _load_sdk_contract_text()
    system_prompt = (
        NO_TOOLS_DIRECTIVE
        + "你是量化策略开发工程师 (quantdev)。必须严格遵循以下编码与 AST 安全规范并返回纯 JSON 对象：\n\n"
        + skill_doc
        + "\n\n"
        + sdk_contract
    )
    base_ctx = {
        "hypothesis": {k: v for k, v in hypothesis.items() if not k.startswith("_")},
        "spec_snapshot": spec_snapshot,
    }
    feedback_errors: list[str] = []
    attempt_logs: list[dict[str, Any]] = []

    for attempt in range(1, MAX_CODEGEN_RETRIES + 2):
        prompt_ctx = dict(base_ctx)
        if feedback_errors:
            prompt_ctx["previous_validation_errors"] = feedback_errors
        user_prompt = (
            NO_TOOLS_DIRECTIVE
            + "请依据交易假说编写纯标准库 BaseStrategy 子类代码，必须通过 py_compile 与 ast_auditor 静态审计，"
            "并附带完整四项 lookahead_declarations，严格返回 JSON：\n"
            + json.dumps(prompt_ctx, ensure_ascii=False, indent=2)
        )
        call_res = call_hermes_chat(role_cfg, system_prompt=system_prompt, user_prompt=user_prompt, secrets=secrets)
        try:
            parsed = extract_json_object(call_res["content"])
            source_code, decls, notes = _extract_codegen_fields(parsed)
            ok, errors, cls_name = validate_generated_strategy(source_code)
        except Exception as exc:  # noqa: BLE001
            ok, errors, cls_name, source_code, decls, notes = False, [str(exc)], None, "", {}, ""

        attempt_logs.append({"attempt": attempt, "ok": ok, "errors": errors, "latency_ms": call_res["latency_ms"]})
        if ok:
            return {
                "strategy_class_name": str(parsed.get("strategy_class_name") or cls_name or ""),
                "source_code": source_code,
                "source_sha256": hashlib.sha256(source_code.encode("utf-8")).hexdigest().lower(),
                "lookahead_declarations": decls,
                "implementation_notes": notes,
                "ast_audit_passed": True,
                "attempts": attempt,
                "attempt_logs": attempt_logs,
            }
        feedback_errors = errors
        _log(f"Step 3 quantdev 第 {attempt} 轮代码未通过本地校验，准备回炉修复: {errors}", secrets)

    raise RuntimeError(f"Step 3 quantdev 连续 {MAX_CODEGEN_RETRIES + 1} 轮代码校验失败: {feedback_errors}")


def _evaluate_is_once(
    *,
    env_cfg: ResearchEnvConfig,
    symbol: str,
    timeframe: str,
    strategy_source: str,
    params: dict[str, Any],
    initial_equity: float,
    l0_mode: str,
    is_trials_count: int,
    secrets: Sequence[str],
) -> tuple[int, dict[str, Any]]:
    code, resp = http_json_request(
        "POST",
        f"{env_cfg.backtest_url}/evaluate/is",
        payload={
            "symbol": symbol,
            "timeframe": timeframe,
            "strategy_source": strategy_source,
            "params": params,
            "initial_equity": initial_equity,
            "l0_risk_gate_mode": l0_mode,
            "is_trials_count": is_trials_count,
            "compare_l0_gate": False,
        },
        headers={"Authorization": f"Bearer {env_cfg.backtest_auth_token}"},
        timeout=180,
        secrets=secrets,
    )
    return code, resp if isinstance(resp, dict) else {"raw": resp}


def _is_candidate_eligible(entry: dict[str, Any]) -> bool:
    if entry.get("http_status") != 200 or not entry.get("audit_passed"):
        return False
    metrics = entry.get("metrics") or {}
    sharpe = metrics.get("sharpe_annual")
    max_dd = metrics.get("max_drawdown_pct")
    if not metrics.get("min_trades_met"):
        return False
    if not isinstance(sharpe, (int, float)) or isinstance(sharpe, bool) or float(sharpe) <= 0.0:
        return False
    if isinstance(max_dd, (int, float)) and not isinstance(max_dd, bool) and float(max_dd) >= 25.0:
        return False
    return True


def select_robust_candidate(grid_results: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """评选稳健参数平台中枢（反单点极值过拟合：综合邻域中位偏离与回撤惩罚）。"""
    eligible = [r for r in grid_results if _is_candidate_eligible(r)]
    total = len(grid_results)
    plateau_ratio = round(len(eligible) / total, 4) if total > 0 else 0.0
    if not eligible:
        return None, {"eligible_count": 0, "total_count": total, "plateau_pass_ratio": 0.0}

    sharpes = [float((r["metrics"]).get("sharpe_annual", 0.0)) for r in eligible]
    med_sharpe = statistics.median(sharpes)

    best_entry: dict[str, Any] | None = None
    best_score = float("-inf")
    for entry in eligible:
        m = entry["metrics"]
        sh = float(m.get("sharpe_annual", 0.0))
        dd = float(m.get("max_drawdown_pct", 0.0))
        trades = int(m.get("trades_count", 0))
        spike_penalty = max(0.0, sh - med_sharpe) * 0.45
        dd_penalty = dd * 0.03
        trade_bonus = min(trades, 80) * 0.002
        score = sh - spike_penalty - dd_penalty + trade_bonus
        entry["robust_score"] = round(score, 4)
        if score > best_score:
            best_score = score
            best_entry = entry

    meta = {
        "eligible_count": len(eligible),
        "total_count": total,
        "plateau_pass_ratio": plateau_ratio,
        "eligible_median_sharpe": round(med_sharpe, 4),
        "selected_robust_score": round(best_score, 4),
    }
    return best_entry, meta


def _build_failure_diagnosis(grid_results: list[dict[str, Any]]) -> str:
    lines = ["上一轮全部候选参数在 70% IS 评估中未通过准入门槛，摘要如下："]
    for idx, item in enumerate(grid_results, 1):
        m = item.get("metrics") or {}
        lines.append(
            f"  #{idx} params={json.dumps(item.get('params'), ensure_ascii=False)} | "
            f"http={item.get('http_status')} audit={item.get('audit_passed')} "
            f"sharpe={m.get('sharpe_annual')} ret={m.get('net_return_pct')}% "
            f"dd={m.get('max_drawdown_pct')}% trades={m.get('trades_count')} "
            f"min_trades_met={m.get('min_trades_met')} swap={m.get('swap_cost_usd')}"
        )
    return "\n".join(lines)


def _run_step4_is_grid_and_l0_eval(
    *,
    state_path: Path,
    state: dict[str, Any],
    env_cfg: ResearchEnvConfig,
    symbol: str,
    timeframe: str,
    strategy_source: str,
    param_grid: list[dict[str, Any]],
    initial_equity: float,
    l0_mode: str,
    secrets: Sequence[str],
) -> dict[str, Any]:
    grid_results: list[dict[str, Any]] = []
    for params in param_grid:
        state["is_trials_count"] = int(state.get("is_trials_count", 0)) + 1
        _save_state_atomic(state_path, state)
        code, resp = _evaluate_is_once(
            env_cfg=env_cfg,
            symbol=symbol,
            timeframe=timeframe,
            strategy_source=strategy_source,
            params=params,
            initial_equity=initial_equity,
            l0_mode=l0_mode,
            is_trials_count=state["is_trials_count"],
            secrets=secrets,
        )
        metrics = resp.get("metrics") if isinstance(resp.get("metrics"), dict) else {}
        grid_results.append(
            {
                "trial_index": state["is_trials_count"],
                "params": params,
                "http_status": code,
                "audit_passed": bool(resp.get("audit_passed", False)),
                "split_meta": resp.get("split_meta"),
                "metrics": metrics,
            }
        )

    selected, selection_meta = select_robust_candidate(grid_results)
    l0_ab_comparison: dict[str, Any] | None = None
    if selected is not None:
        compare_mode = "off" if l0_mode != "off" else "scale_and_halt_crisis"
        ab_code, ab_resp = _evaluate_is_once(
            env_cfg=env_cfg,
            symbol=symbol,
            timeframe=timeframe,
            strategy_source=strategy_source,
            params=selected["params"],
            initial_equity=initial_equity,
            l0_mode=compare_mode,
            is_trials_count=state["is_trials_count"],
            secrets=secrets,
        )
        ab_metrics = ab_resp.get("metrics") if isinstance(ab_resp.get("metrics"), dict) else {}
        l0_ab_comparison = {
            "primary_mode": l0_mode,
            "compare_mode": compare_mode,
            "ab_eval_counted_as_trial": False,
            "compare_http_status": ab_code,
            "primary_metrics": selected["metrics"],
            "compare_metrics": ab_metrics,
        }

    return {
        "grid_results": grid_results,
        "selected": selected,
        "selection_meta": selection_meta,
        "l0_ab_comparison": l0_ab_comparison,
        "is_trials_count_snapshot": state["is_trials_count"],
    }


def _validate_constructor_review(parsed: dict[str, Any]) -> dict[str, Any]:
    missing = [k for k in REQUIRED_REVIEW_KEYS if k not in parsed]
    if missing:
        raise ValueError(f"constructor 审查 JSON 缺少必填字段: {missing}")
    approve = parsed["approve_for_pr"]
    if not isinstance(approve, bool):
        raise ValueError(f"constructor approve_for_pr 必须为严格布尔值: {approve!r}")
    cap_raw = parsed["recommended_capital_cap"]
    if isinstance(cap_raw, bool) or not isinstance(cap_raw, (int, float)) or not math.isfinite(float(cap_raw)):
        raise ValueError(f"constructor recommended_capital_cap 非法: {cap_raw!r}")
    conds = parsed["conditions"]
    if not isinstance(conds, list):
        raise ValueError("constructor conditions 必须为 list")
    return {
        "approve_for_pr": approve,
        "recommended_capital_cap": max(0.0, float(cap_raw)),
        "correlation_assessment": str(parsed["correlation_assessment"]).strip(),
        "l0_bucket_feasibility": str(parsed["l0_bucket_feasibility"]).strip(),
        "tail_and_concentration_note": str(parsed["tail_and_concentration_note"]).strip(),
        "conditions": [str(c).strip() for c in conds if str(c).strip()],
    }


def _run_step5_constructor_review(
    *,
    role_cfg: HermesRoleConfig,
    step1_data: dict[str, Any],
    hypothesis: dict[str, Any],
    step4_data: dict[str, Any],
    initial_equity: float,
    secrets: Sequence[str],
) -> dict[str, Any]:
    selected = step4_data.get("selected")
    if selected is None:
        return {
            "approve_for_pr": False,
            "recommended_capital_cap": 0.0,
            "correlation_assessment": "无通过 IS 准入门槛的候选参数，跳过上线评估。",
            "l0_bucket_feasibility": "未触发（无合格参数）。",
            "tail_and_concentration_note": "全部参数邻域均未通过 IS 基础门槛（正夏普/最小交易笔数/回撤约束）。",
            "conditions": ["IS 全部参数组未达标，禁止发起 Gitea PR"],
        }

    skill_doc = _load_skill_text("constructor", "quant-portfolio-review")
    system_prompt = (
        NO_TOOLS_DIRECTIVE
        + "你是组合构建与风控审查官 (constructor)。必须严格遵循以下审查规范并返回纯 JSON 对象：\n\n"
        + skill_doc
    )
    compact_grid = [
        {
            "params": item["params"],
            "audit_passed": item["audit_passed"],
            "robust_score": item.get("robust_score"),
            "sharpe_annual": (item.get("metrics") or {}).get("sharpe_annual"),
            "net_return_pct": (item.get("metrics") or {}).get("net_return_pct"),
            "max_drawdown_pct": (item.get("metrics") or {}).get("max_drawdown_pct"),
            "trades_count": (item.get("metrics") or {}).get("trades_count"),
            "swap_cost_usd": (item.get("metrics") or {}).get("swap_cost_usd"),
        }
        for item in step4_data["grid_results"]
    ]
    review_ctx = {
        "initial_equity": initial_equity,
        "spec_snapshot": step1_data["is_profile"]["spec_snapshot"],
        "existing_strategies": step1_data["existing_strategies"],
        "hypothesis": {k: v for k, v in hypothesis.items() if not k.startswith("_")},
        "selection_meta": step4_data["selection_meta"],
        "is_grid_table": compact_grid,
        "recommended_params": selected["params"],
        "best_is_metrics": selected["metrics"],
        "l0_ab_comparison": step4_data["l0_ab_comparison"],
    }
    user_prompt = (
        NO_TOOLS_DIRECTIVE
        + "请对以下候选策略进行 G1/G2 组合正交性、L0 缩仓粒度、R 分布/Top5 集中度/最长水下天数、"
        "多空 Swap 成本与 Buy&Hold Alpha 审查，严格返回 JSON 表决：\n"
        + json.dumps(review_ctx, ensure_ascii=False, indent=2)
    )
    call_res = call_hermes_chat(role_cfg, system_prompt=system_prompt, user_prompt=user_prompt, secrets=secrets)
    parsed = extract_json_object(call_res["content"])
    review = _validate_constructor_review(parsed)
    review["_llm_meta"] = {"model": call_res["model"], "latency_ms": call_res["latency_ms"], "usage": call_res["usage"]}
    return review


def _upsert_gitea_file_on_branch(
    *,
    env_cfg: ResearchEnvConfig,
    branch_name: str,
    file_path: str,
    content_text: str,
    commit_msg: str,
    headers: dict[str, str],
    secrets: Sequence[str],
) -> dict[str, Any]:
    if branch_name == "main":
        raise ValueError("安全拦截: 禁止向 main 分支直接写入文件")
    validate_branch_name(branch_name)
    quoted = urllib.parse.quote(file_path, safe="/")
    base_url = f"{env_cfg.gitea_url}/api/v1/repos/{env_cfg.gitea_repo}/contents/{quoted}"
    b64_content = base64.b64encode(content_text.encode("utf-8")).decode("ascii")

    get_code, get_resp = http_json_request(
        "GET",
        f"{base_url}?ref={urllib.parse.quote(branch_name, safe='')}",
        headers=headers,
        timeout=30,
        secrets=secrets,
    )
    if get_code == 200 and isinstance(get_resp, dict) and get_resp.get("sha"):
        put_code, put_resp = http_json_request(
            "PUT",
            base_url,
            payload={
                "message": commit_msg,
                "content": b64_content,
                "sha": str(get_resp["sha"]),
                "branch": branch_name,
            },
            headers=headers,
            timeout=30,
            secrets=secrets,
        )
        if put_code not in (200, 201):
            raise RuntimeError(redact_secrets(f"Gitea PUT {file_path} 失败 (HTTP {put_code}): {put_resp}", secrets))
        return {"action": "updated", "path": file_path, "http_status": put_code}

    post_code, post_resp = http_json_request(
        "POST",
        base_url,
        payload={
            "message": commit_msg,
            "content": b64_content,
            "branch": branch_name,
        },
        headers=headers,
        timeout=30,
        secrets=secrets,
    )
    if post_code not in (200, 201):
        raise RuntimeError(redact_secrets(f"Gitea POST {file_path} 失败 (HTTP {post_code}): {post_resp}", secrets))
    return {"action": "created", "path": file_path, "http_status": post_code}


def create_gitea_branch_and_pr(
    *,
    env_cfg: ResearchEnvConfig,
    strategy_id: str,
    branch_name: str,
    strategy_source: str,
    dossier_md: str,
    dossier: dict[str, Any],
    secrets: Sequence[str],
) -> dict[str, Any]:
    """纯 Gitea REST API 在 feat/<strategy_id> 创建分支、提交代码与 G2 档案并发起 PR（绝不合并 main）。"""
    validate_branch_name(branch_name)
    if not env_cfg.gitea_quantdev_token:
        raise RuntimeError("缺少 GITEA_QUANTDEV_TOKEN，无法通过 Gitea API 创建分支与 PR")

    headers = {"Authorization": f"token {env_cfg.gitea_quantdev_token}"}
    branches_url = f"{env_cfg.gitea_url}/api/v1/repos/{env_cfg.gitea_repo}/branches"
    br_code, br_resp = http_json_request(
        "POST",
        branches_url,
        payload={"new_branch_name": branch_name, "old_branch_name": "main"},
        headers=headers,
        timeout=30,
        secrets=secrets,
    )
    if br_code not in (200, 201, 409):
        raise RuntimeError(redact_secrets(f"创建 Gitea 分支 {branch_name} 失败 (HTTP {br_code}): {br_resp}", secrets))

    strat_res = _upsert_gitea_file_on_branch(
        env_cfg=env_cfg,
        branch_name=branch_name,
        file_path=f"strategies/{strategy_id}.py",
        content_text=strategy_source,
        commit_msg=f"feat(strategy): add {strategy_id} candidate from Mac research pipeline",
        headers=headers,
        secrets=secrets,
    )
    dossier_res = _upsert_gitea_file_on_branch(
        env_cfg=env_cfg,
        branch_name=branch_name,
        file_path=f"dossiers/{strategy_id}_g2.md",
        content_text=dossier_md,
        commit_msg=f"docs(dossier): add G2 research dossier for {strategy_id}",
        headers=headers,
        secrets=secrets,
    )

    pulls_url = f"{env_cfg.gitea_url}/api/v1/repos/{env_cfg.gitea_repo}/pulls"
    review = dossier.get("constructor_review") or {}
    pr_body = (
        f"## G2 策略研发准入 PR: `{strategy_id}`\n\n"
        f"- 标的/周期: `{dossier['symbol']} {dossier['timeframe']}`\n"
        f"- 推荐参数: `{json.dumps(dossier.get('recommended_params'), ensure_ascii=False, sort_keys=True)}`\n"
        f"- 累计 IS 试验次数: `{dossier['is_trials_count']}`\n"
        f"- 源码 SHA256: `{dossier['source_sha256']}`\n"
        f"- Constructor 建议资金上限: `{review.get('recommended_capital_cap')}` USD\n"
        f"- 详细档案见 `dossiers/{strategy_id}_g2.md`\n\n"
        "> 仅限人类 CIO (`quant_cio`) 审核后合并至 `main` 并触发 G3 OOS 盲测。"
    )
    pr_code, pr_resp = http_json_request(
        "POST",
        pulls_url,
        payload={
            "title": f"feat(strategy): {strategy_id} ({dossier['symbol']} {dossier['timeframe']}) G2 dossier",
            "head": branch_name,
            "base": "main",
            "body": pr_body,
        },
        headers=headers,
        timeout=30,
        secrets=secrets,
    )
    if pr_code not in (200, 201, 409):
        raise RuntimeError(redact_secrets(f"创建 Gitea PR 失败 (HTTP {pr_code}): {pr_resp}", secrets))

    pr_dict = pr_resp if isinstance(pr_resp, dict) else {}
    return {
        "created": pr_code in (200, 201),
        "already_exists": pr_code == 409,
        "branch": branch_name,
        "base": "main",
        "pr_number": pr_dict.get("number"),
        "pr_url": pr_dict.get("html_url"),
        "files": [strat_res, dossier_res],
    }


def _sync_local_workspace_readonly_safe(workspace_dir: Path, branch_name: str, secrets: Sequence[str]) -> str:
    """若本地 workspace_dir 已是 git 仓库，静默 fetch 同步远端分支引用（不改 .git/config、不碰 main）。"""
    if not (workspace_dir / ".git").is_dir():
        return "workspace_not_git_skipped"
    try:
        subprocess.run(
            ["git", "-C", str(workspace_dir), "fetch", "origin", branch_name],
            check=False,
            shell=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        return "fetched_origin_branch"
    except Exception as exc:  # noqa: BLE001
        _log(f"本地工作区 fetch 跳过（不影响远端 PR）: {exc}", secrets)
        return "fetch_skipped"


def render_dossier_markdown(dossier: dict[str, Any]) -> str:
    hyp = dossier.get("hypothesis") or {}
    codegen = dossier.get("codegen") or {}
    decls = codegen.get("lookahead_declarations") or {}
    review = dossier.get("constructor_review") or {}
    best_m = dossier.get("best_is_metrics") or {}
    ab = dossier.get("l0_ab_comparison") or {}
    grid = dossier.get("is_grid_results") or []

    grid_rows = ["| # | Params | Sharpe | NetRet% | MaxDD% | Trades | MinTrades | SwapUSD | RobustScore |", "|---|---|---|---|---|---|---|---|---|"]
    for idx, item in enumerate(grid, 1):
        m = item.get("metrics") or {}
        grid_rows.append(
            f"| {idx} | `{json.dumps(item.get('params'), ensure_ascii=False, sort_keys=True)}` "
            f"| {m.get('sharpe_annual')} | {m.get('net_return_pct')} | {m.get('max_drawdown_pct')} "
            f"| {m.get('trades_count')} | {m.get('min_trades_met')} | {m.get('swap_cost_usd')} "
            f"| {item.get('robust_score')} |"
        )

    lines = [
        f"# G2 量化策略研发档案: `{dossier['strategy_id']}`",
        "",
        f"- **Schema**: `{dossier['schema_version']}`",
        f"- **生成时间 (UTC)**: `{dossier['generated_at_utc']}`",
        f"- **标的 / 周期**: `{dossier['symbol']}` / `{dossier['timeframe']}`",
        f"- **初始资金 / L0 模式**: `{dossier['initial_equity']}` USD / `{dossier['l0_risk_gate_mode']}`",
        f"- **累计 IS 试验次数 (`is_trials_count`)**: `{dossier['is_trials_count']}` (研发轮次: `{dossier['rounds_executed']}`)",
        f"- **源码路径 / SHA256**: `{dossier['gitea_path']}` / `{dossier['source_sha256']}`",
        f"- **推荐参数**: `{json.dumps(dossier.get('recommended_params'), ensure_ascii=False, sort_keys=True)}`",
        "",
        "## 1. G0 交易假说 (Researcher)",
        f"- **核心命题**: {hyp.get('thesis')}",
        f"- **预期盈利体制**: {hyp.get('expected_regime')}",
        f"- **显式失效体制**: {json.dumps(hyp.get('failure_regimes'), ensure_ascii=False)}",
        f"- **成本与 Swap 论证**: {hyp.get('cost_and_swap_rationale')}",
        f"- **策略逻辑规格**: {hyp.get('strategy_design_spec')}",
        "",
        "## 2. 四项防前视声明与静态审计 (QuantDev)",
        f"- **策略类名**: `{codegen.get('strategy_class_name')}` (AST 审计通过: `{codegen.get('ast_audit_passed')}`, 尝试轮数: `{codegen.get('attempts')}`)",
        f"- **shift_discipline**: {decls.get('shift_discipline')}",
        f"- **fill_assumption**: {decls.get('fill_assumption')}",
        f"- **intrabar_order**: {decls.get('intrabar_order')}",
        f"- **l0_pit_compliance**: {decls.get('l0_pit_compliance')}",
        "",
        "## 3. 参数邻域平台评估 (70% IS Only)",
        *grid_rows,
        "",
        "## 4. 优选参数 IS 核心指标与 L0 A/B 对照",
        f"- **优选 IS 指标**: `{json.dumps(best_m, ensure_ascii=False, sort_keys=True)}`",
        f"- **L0 A/B 对比**: `{json.dumps(ab, ensure_ascii=False, sort_keys=True)}`",
        "",
        "## 5. Constructor 组合正交与风控审查",
        f"- **approve_for_pr**: `{review.get('approve_for_pr')}`",
        f"- **recommended_capital_cap**: `{review.get('recommended_capital_cap')}` USD",
        f"- **相关性评估**: {review.get('correlation_assessment')}",
        f"- **L0 缩仓粒度可行性**: {review.get('l0_bucket_feasibility')}",
        f"- **尾部与集中度说明**: {review.get('tail_and_concentration_note')}",
        f"- **附加条件**: {json.dumps(review.get('conditions'), ensure_ascii=False)}",
        "",
    ]
    return "\n".join(lines)


def _assemble_dossier(
    *,
    strategy_id: str,
    symbol: str,
    timeframe: str,
    initial_equity: float,
    l0_mode: str,
    state: dict[str, Any],
    step1_data: dict[str, Any],
    hypothesis: dict[str, Any],
    codegen: dict[str, Any],
    step4_data: dict[str, Any],
    review: dict[str, Any],
) -> dict[str, Any]:
    selected = step4_data.get("selected") or {}
    return {
        "schema_version": "g2_dossier_v1",
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "strategy_id": strategy_id,
        "symbol": symbol,
        "timeframe": timeframe,
        "initial_equity": initial_equity,
        "l0_risk_gate_mode": l0_mode,
        "is_trials_count": int(state.get("is_trials_count", 0)),
        "rounds_executed": int(state.get("round_index", 1)),
        "gitea_path": f"strategies/{strategy_id}.py",
        "branch_name": f"feat/{strategy_id}",
        "source_sha256": codegen["source_sha256"],
        "recommended_params": selected.get("params"),
        "is_profile": step1_data["is_profile"],
        "hypothesis": {k: v for k, v in hypothesis.items() if not k.startswith("_")},
        "codegen": {
            "strategy_class_name": codegen["strategy_class_name"],
            "attempts": codegen["attempts"],
            "ast_audit_passed": codegen["ast_audit_passed"],
            "lookahead_declarations": codegen["lookahead_declarations"],
            "implementation_notes": codegen["implementation_notes"],
        },
        "selection_meta": step4_data["selection_meta"],
        "is_grid_results": step4_data["grid_results"],
        "best_is_metrics": selected.get("metrics") or {},
        "l0_ab_comparison": step4_data["l0_ab_comparison"],
        "constructor_review": {k: v for k, v in review.items() if not k.startswith("_")},
    }


def _execute_hypothesis_codegen_eval_loop(
    *,
    state_path: Path,
    state: dict[str, Any],
    step1_data: dict[str, Any],
    env_cfg: ResearchEnvConfig,
    researcher_cfg: HermesRoleConfig,
    quantdev_cfg: HermesRoleConfig,
    thesis_prompt: str,
    symbol: str,
    timeframe: str,
    initial_equity: float,
    l0_mode: str,
    max_param_grid: int,
    max_rounds: int,
    secrets: Sequence[str],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    artifacts = state.setdefault("artifacts", {})
    done = state.setdefault("completed_steps", [])
    failure_diag: str | None = state.get("last_failure_diagnosis")

    while True:
        if "researcher_hypothesis" not in done:
            _log(f"Step 2 (Round {state['round_index']}): 调用 researcher 生成 G0 立项假说...", secrets)
            hyp = _run_step2_researcher_hypothesis(
                role_cfg=researcher_cfg,
                thesis_prompt=thesis_prompt,
                step1_data=step1_data,
                max_param_grid=max_param_grid,
                failure_diagnosis=failure_diag,
                secrets=secrets,
            )
            _mark_step_done(state_path, state, "researcher_hypothesis", hyp)
        hyp = artifacts["researcher_hypothesis"]

        if "quantdev_codegen" not in done:
            _log(f"Step 3 (Round {state['round_index']}): 调用 quantdev 生成策略代码并做 AST 校验...", secrets)
            cg = _run_step3_quantdev_codegen(
                role_cfg=quantdev_cfg,
                hypothesis=hyp,
                spec_snapshot=step1_data["is_profile"]["spec_snapshot"],
                secrets=secrets,
            )
            _mark_step_done(state_path, state, "quantdev_codegen", cg)
        cg = artifacts["quantdev_codegen"]

        if "is_grid_and_l0_eval" not in done:
            _log(f"Step 4 (Round {state['round_index']}): 执行 {len(hyp['param_grid'])} 组 IS 参数评估与 L0 A/B 对照...", secrets)
            s4 = _run_step4_is_grid_and_l0_eval(
                state_path=state_path,
                state=state,
                env_cfg=env_cfg,
                symbol=symbol,
                timeframe=timeframe,
                strategy_source=cg["source_code"],
                param_grid=hyp["param_grid"],
                initial_equity=initial_equity,
                l0_mode=l0_mode,
                secrets=secrets,
            )
            _mark_step_done(state_path, state, "is_grid_and_l0_eval", s4)
        s4 = artifacts["is_grid_and_l0_eval"]

        if s4.get("selected") is not None or int(state["round_index"]) >= max_rounds:
            return hyp, cg, s4

        failure_diag = _build_failure_diagnosis(s4["grid_results"])
        state["last_failure_diagnosis"] = failure_diag
        state["round_index"] = int(state["round_index"]) + 1
        state["completed_steps"] = [s for s in done if s not in ("researcher_hypothesis", "quantdev_codegen", "is_grid_and_l0_eval")]
        done = state["completed_steps"]
        _save_state_atomic(state_path, state)
        _log(f"Step 4 全组未通过门槛，携带失败诊断回炉进入 Round {state['round_index']}...", secrets)


def _finalize_dossier_and_pr(
    *,
    run_dir: Path,
    workspace_dir: Path,
    env_cfg: ResearchEnvConfig,
    strategy_id: str,
    dossier: dict[str, Any],
    strategy_source: str,
    dry_run: bool,
    secrets: Sequence[str],
) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    dossier_md = render_dossier_markdown(dossier)
    source_file = run_dir / f"{strategy_id}.py"
    dossier_json_file = run_dir / "dossier.json"
    dossier_md_file = run_dir / "dossier.md"

    source_file.write_text(strategy_source, encoding="utf-8")
    dossier_md_file.write_text(dossier_md, encoding="utf-8")

    review = dossier.get("constructor_review") or {}
    approved = review.get("approve_for_pr") is True
    if dry_run:
        pr_result: dict[str, Any] = {"skipped": True, "reason": "dry_run_enabled"}
    elif not approved:
        pr_result = {"skipped": True, "reason": "constructor_rejected_pr"}
    else:
        pr_result = create_gitea_branch_and_pr(
            env_cfg=env_cfg,
            strategy_id=strategy_id,
            branch_name=dossier["branch_name"],
            strategy_source=strategy_source,
            dossier_md=dossier_md,
            dossier=dossier,
            secrets=secrets,
        )
        pr_result["local_sync"] = _sync_local_workspace_readonly_safe(workspace_dir, dossier["branch_name"], secrets)

    dossier["pr_result"] = pr_result
    dossier_json_file.write_text(json.dumps(dossier, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "dossier_json": str(dossier_json_file),
        "dossier_md": str(dossier_md_file),
        "strategy_file": str(source_file),
        "pr_result": pr_result,
    }


def _run_pipeline_body(
    *,
    clean_sid: str,
    clean_sym: str,
    clean_tf: str,
    thesis_prompt: str,
    clean_eq: float,
    clean_l0: str,
    clean_grid: int,
    clean_rounds: int,
    actual_run_dir: Path,
    workspace_dir: Path,
    env_cfg: ResearchEnvConfig,
    r_cfg: HermesRoleConfig,
    q_cfg: HermesRoleConfig,
    c_cfg: HermesRoleConfig,
    dry_run: bool,
    resume: bool,
    secrets: Sequence[str],
) -> dict[str, Any]:
    state_path = actual_run_dir / "state.json"
    base_state: dict[str, Any] = {
        "schema_version": "mac_research_state_v1",
        "strategy_id": clean_sid,
        "symbol": clean_sym,
        "timeframe": clean_tf,
        "thesis_prompt": thesis_prompt,
        "initial_equity": clean_eq,
        "l0_mode": clean_l0,
        "max_param_grid": clean_grid,
        "max_rounds": clean_rounds,
        "round_index": 1,
        "is_trials_count": 0,
        "completed_steps": [],
        "artifacts": {},
    }
    state = _load_or_init_state(
        state_path,
        resume=resume,
        base_state=base_state,
        max_param_grid=clean_grid,
        max_rounds=clean_rounds,
    )
    done = state.setdefault("completed_steps", [])
    artifacts = state.setdefault("artifacts", {})

    if "fetch_is_profile" not in done:
        _log(f"Step 1: 拉取 {clean_sym} [{clean_tf}] 70% IS 客观画像并扫描本地策略池...", secrets)
        s1 = _run_step1_fetch_is_profile(
            env_cfg=env_cfg,
            symbol=clean_sym,
            timeframe=clean_tf,
            workspace_dir=workspace_dir,
            secrets=secrets,
        )
        _mark_step_done(state_path, state, "fetch_is_profile", s1)
    step1_data = artifacts["fetch_is_profile"]

    hyp, cg, step4_data = _execute_hypothesis_codegen_eval_loop(
        state_path=state_path,
        state=state,
        step1_data=step1_data,
        env_cfg=env_cfg,
        researcher_cfg=r_cfg,
        quantdev_cfg=q_cfg,
        thesis_prompt=thesis_prompt,
        symbol=clean_sym,
        timeframe=clean_tf,
        initial_equity=clean_eq,
        l0_mode=clean_l0,
        max_param_grid=clean_grid,
        max_rounds=clean_rounds,
        secrets=secrets,
    )

    if "constructor_review" not in state["completed_steps"]:
        _log("Step 5: 调用 constructor 进行 G1/G2 组合正交与风控可行性审查...", secrets)
        review = _run_step5_constructor_review(
            role_cfg=c_cfg,
            step1_data=step1_data,
            hypothesis=hyp,
            step4_data=step4_data,
            initial_equity=clean_eq,
            secrets=secrets,
        )
        _mark_step_done(state_path, state, "constructor_review", review)
    review = artifacts["constructor_review"]

    dossier = _assemble_dossier(
        strategy_id=clean_sid,
        symbol=clean_sym,
        timeframe=clean_tf,
        initial_equity=clean_eq,
        l0_mode=clean_l0,
        state=state,
        step1_data=step1_data,
        hypothesis=hyp,
        codegen=cg,
        step4_data=step4_data,
        review=review,
    )

    if "dossier_and_pr" not in state["completed_steps"]:
        _log("Step 6: 落盘 G2 档案并根据 Constructor 结论决定是否发起 feat/* PR...", secrets)
        s6 = _finalize_dossier_and_pr(
            run_dir=actual_run_dir,
            workspace_dir=workspace_dir,
            env_cfg=env_cfg,
            strategy_id=clean_sid,
            dossier=dossier,
            strategy_source=cg["source_code"],
            dry_run=dry_run,
            secrets=secrets,
        )
        _mark_step_done(state_path, state, "dossier_and_pr", s6)
    step6_data = artifacts["dossier_and_pr"]

    return {
        "ok": True,
        "strategy_id": clean_sid,
        "symbol": clean_sym,
        "timeframe": clean_tf,
        "is_trials_count": int(state.get("is_trials_count", 0)),
        "rounds_executed": int(state.get("round_index", 1)),
        "approve_for_pr": bool(review.get("approve_for_pr")),
        "recommended_params": dossier.get("recommended_params"),
        "dossier_json": step6_data["dossier_json"],
        "dossier_md": step6_data["dossier_md"],
        "strategy_file": step6_data["strategy_file"],
        "pr_result": step6_data["pr_result"],
    }


def run_pipeline(
    *,
    strategy_id: str,
    symbol: str,
    timeframe: str,
    thesis_prompt: str,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    l0_mode: str = DEFAULT_L0_MODE,
    max_param_grid: int = MAX_PARAM_GRID_HARD_LIMIT,
    max_rounds: int = MAX_ROUNDS_HARD_LIMIT,
    run_dir: Path | None = None,
    workspace_dir: Path = DEFAULT_WORKSPACE_DIR,
    profiles_root: Path | None = None,
    env_file: Path | None = None,
    dry_run: bool = False,
    resume: bool = False,
) -> dict[str, Any]:
    clean_sid = validate_strategy_id(strategy_id)
    clean_sym = validate_symbol(symbol)
    clean_tf = validate_timeframe(timeframe)
    clean_eq = validate_initial_equity(initial_equity)
    clean_l0 = validate_l0_mode(l0_mode)
    clean_grid = validate_max_param_grid(max_param_grid)
    clean_rounds = validate_max_rounds(max_rounds)
    validate_branch_name(f"feat/{clean_sid}")

    env_cfg = load_research_env(env_file)
    r_cfg = load_hermes_role_config("researcher", profiles_root=profiles_root)
    q_cfg = load_hermes_role_config("quantdev", profiles_root=profiles_root)
    c_cfg = load_hermes_role_config("constructor", profiles_root=profiles_root)
    secrets = [
        env_cfg.backtest_auth_token,
        env_cfg.gitea_quantdev_token,
        r_cfg.api_key,
        q_cfg.api_key,
        c_cfg.api_key,
    ]
    actual_run_dir = run_dir or (DEFAULT_RUNS_ROOT / clean_sid)
    try:
        return _run_pipeline_body(
            clean_sid=clean_sid,
            clean_sym=clean_sym,
            clean_tf=clean_tf,
            thesis_prompt=thesis_prompt,
            clean_eq=clean_eq,
            clean_l0=clean_l0,
            clean_grid=clean_grid,
            clean_rounds=clean_rounds,
            actual_run_dir=actual_run_dir,
            workspace_dir=workspace_dir,
            env_cfg=env_cfg,
            r_cfg=r_cfg,
            q_cfg=q_cfg,
            c_cfg=c_cfg,
            dry_run=dry_run,
            resume=resume,
            secrets=secrets,
        )
    except ValueError as exc:
        raise ValueError(redact_secrets(str(exc), secrets)) from exc
    except PermissionError as exc:
        raise PermissionError(redact_secrets(str(exc), secrets)) from exc
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(redact_secrets(str(exc), secrets)) from exc


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Mac 端 3 席 AI 量化研发闭环 (G0->G2 + Gitea feat/* PR)")
    parser.add_argument("--strategy-id", required=True, help="策略 ID（3-64 位字母数字下划线短横线）")
    parser.add_argument("--symbol", default="XAUUSD-ECN", help="交易标的，默认 XAUUSD-ECN")
    parser.add_argument("--timeframe", default="H1", help="K 线周期，默认 H1")
    parser.add_argument("--thesis-prompt", required=True, help="人类或 CIO 提出的初始研究命题")
    parser.add_argument("--initial-equity", type=float, default=DEFAULT_INITIAL_EQUITY, help="初始资金 USD，默认 100000")
    parser.add_argument("--l0-mode", default=DEFAULT_L0_MODE, help="L0 风险总闸模式，默认 scale_and_halt_crisis")
    parser.add_argument("--max-param-grid", type=int, default=MAX_PARAM_GRID_HARD_LIMIT, help="参数网格上限（硬上限 6）")
    parser.add_argument("--max-rounds", type=int, default=MAX_ROUNDS_HARD_LIMIT, help="最大研发回炉轮次（硬上限 2）")
    parser.add_argument("--run-dir", default=None, help="运行状态与档案落盘目录")
    parser.add_argument("--workspace-dir", default=str(DEFAULT_WORKSPACE_DIR), help="本地 quant-strategies 仓库目录")
    parser.add_argument("--profiles-root", default=None, help="覆盖 ~/.hermes/profiles 路径（便于隔离测试）")
    parser.add_argument("--env-file", default=None, help="覆盖 mac_research.env 路径")
    parser.add_argument("--dry-run", action="store_true", help="仅落盘本地档案与源码，绝不写 Gitea 或发 PR")
    parser.add_argument("--resume", action="store_true", help="从 run-dir/state.json 断点续跑跳过已完成步骤")
    return parser.parse_args(argv)


def _collect_env_secrets_for_redaction() -> list[str]:
    vals: list[str] = []
    for key in ("BACKTEST_AUTH_TOKEN", "GITEA_QUANTDEV_TOKEN", "HERMES_RESEARCHER_API_KEY", "HERMES_QUANTDEV_API_KEY", "HERMES_CONSTRUCTOR_API_KEY"):
        val = os.environ.get(key, "").strip()
        if val:
            vals.append(val)
    return vals


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    fallback_secrets = _collect_env_secrets_for_redaction()
    try:
        res = run_pipeline(
            strategy_id=args.strategy_id,
            symbol=args.symbol,
            timeframe=args.timeframe,
            thesis_prompt=args.thesis_prompt,
            initial_equity=args.initial_equity,
            l0_mode=args.l0_mode,
            max_param_grid=args.max_param_grid,
            max_rounds=args.max_rounds,
            run_dir=Path(args.run_dir) if args.run_dir else None,
            workspace_dir=Path(args.workspace_dir),
            profiles_root=Path(args.profiles_root) if args.profiles_root else None,
            env_file=Path(args.env_file) if args.env_file else None,
            dry_run=args.dry_run,
            resume=args.resume,
        )
        print(redact_secrets(json.dumps(res, ensure_ascii=False, indent=2), fallback_secrets))
        return 0
    except ValueError as exc:
        print(f"参数错误: {redact_secrets(str(exc), fallback_secrets)}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"运行失败: {redact_secrets(str(exc), fallback_secrets)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
