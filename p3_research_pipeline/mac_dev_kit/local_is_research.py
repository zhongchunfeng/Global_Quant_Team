#!/usr/bin/env python3
"""Mac 端本地 IS（样本内）离线画像拉取与远端沙箱评估脚本。

职责与物理边界:
1. 仅访问 NUC :8702 的 /data/is_bars 与 /evaluate/is（物理隔离后 30% OOS，绝不触碰 OOS）。
2. 支持 --mode fetch | eval | compare：
   - fetch: 拉取 70% IS K 线与 PIT L0 风险历史，输出客观统计画像与真实 Swap 规格；
   - eval: 先本地 AST 静态审计，再调用 :8702/evaluate/is 评估指定 L0 模式并展示完整扩展指标；
   - compare: 先本地 AST 静态审计，再调用 :8702/evaluate/is 做 L0 开启 vs 关闭 A/B 对比。
3. 向后兼容旧 CLI 参数（--strategy / --symbol / --timeframe / --l0-gate / --backtest-url）。
"""

from __future__ import annotations

import argparse
import datetime
import importlib.util
import json
import math
import os
import stat
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Sequence

DEFAULT_INITIAL_EQUITY = 100000.0
DEFAULT_L0_MODE = "scale_and_halt_crisis"
DEFAULT_IS_TRIALS = 1
MAX_IS_TRIALS = 10000
VALID_L0_MODES = frozenset({"off", "scale_only", "scale_and_halt_crisis", "halt_stress_and_crisis"})
DEFAULT_ENV_FILE = Path.home() / ".config" / "quant-team" / "mac_research.env"
AST_AUDITOR_PATH = Path(__file__).resolve().parent.parent / "backtest_engine" / "ast_auditor.py"

_AUDITOR_FN: Any = None


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"禁止非有限 JSON 数值: {token}")


def redact_secrets(text: str, secrets: Sequence[str]) -> str:
    redacted = str(text)
    for sec in secrets:
        if sec:
            redacted = redacted.replace(sec, "[REDACTED]")
    return redacted


def _get_ast_auditor() -> Any:
    global _AUDITOR_FN
    if _AUDITOR_FN is not None:
        return _AUDITOR_FN
    spec = importlib.util.spec_from_file_location("_local_is_ast_auditor", AST_AUDITOR_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 ast_auditor: {AST_AUDITOR_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _AUDITOR_FN = mod.audit_strategy_source
    return _AUDITOR_FN


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1].strip()
    return value


def _load_env_file_value(env_file: Path, key: str) -> str:
    if not env_file.is_file():
        return ""
    mode = stat.S_IMODE(env_file.stat().st_mode)
    if mode & 0o077:
        raise PermissionError(f"凭据文件权限过宽 ({oct(mode)}): {env_file}，请执行 chmod 600")
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if line.startswith(f"{key}="):
            return _strip_quotes(line.split("=", 1)[1].strip())
    return ""


def resolve_backtest_token(env_file: Path = DEFAULT_ENV_FILE) -> str:
    token = os.environ.get("BACKTEST_AUTH_TOKEN", "").strip()
    if not token:
        token = _load_env_file_value(env_file, "BACKTEST_AUTH_TOKEN")
    if not token or token.startswith("CHANGE_ME"):
        raise RuntimeError(
            f"请先 export BACKTEST_AUTH_TOKEN 或在 0600 权限的 {env_file} 中填写有效 Token"
        )
    return token


def _validate_url(raw: str) -> str:
    url = str(raw or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"非法 --backtest-url: {raw!r}")
    if parsed.username or parsed.password:
        raise ValueError(f"非法 --backtest-url（禁止内嵌明文凭据）: {raw!r}")
    return url


def _validate_positive_equity(value: float) -> float:
    num = float(value)
    if isinstance(value, bool) or not math.isfinite(num) or num <= 0.0:
        raise ValueError(f"--initial-equity 必须为有限正数: {value!r}")
    return num


def _validate_is_trials(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > MAX_IS_TRIALS:
        raise ValueError(f"--is-trials 必须为 1..{MAX_IS_TRIALS} 整数: {value!r}")
    return value


def _http_json(
    method: str,
    url: str,
    *,
    token: str,
    payload: dict[str, Any] | None = None,
    timeout: int = 180,
) -> tuple[int, dict[str, Any]]:
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    data: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            obj = json.loads(raw, parse_constant=_reject_non_finite) if raw.strip() else {}
            return resp.status, obj if isinstance(obj, dict) else {"raw": obj}
    except urllib.error.HTTPError as exc:
        raw = redact_secrets(exc.read().decode("utf-8", errors="replace"), [token])
        exc.close()
        try:
            obj = json.loads(raw, parse_constant=_reject_non_finite)
            return exc.code, obj if isinstance(obj, dict) else {"raw": obj}
        except (json.JSONDecodeError, ValueError):
            return exc.code, {"raw": raw}
    except urllib.error.URLError as exc:
        raise RuntimeError(redact_secrets(f"HTTP 请求失败 ({method} {url}): {exc.reason}", [token])) from exc


def fetch_is_data(backtest_url: str, token: str, symbol: str, timeframe: str) -> dict[str, Any]:
    clean_url = _validate_url(backtest_url)
    qs = urllib.parse.urlencode({"symbol": symbol, "timeframe": timeframe, "include_risk": "1"})
    code, resp = _http_json("GET", f"{clean_url}/data/is_bars?{qs}", token=token, timeout=60)
    if code != 200:
        raise RuntimeError(redact_secrets(f"拉取 /data/is_bars 失败 (HTTP {code}): {resp}", [token]))
    return resp


def evaluate_is_remote(
    *,
    backtest_url: str,
    token: str,
    symbol: str,
    timeframe: str,
    strategy_source: str,
    params: dict[str, Any],
    initial_equity: float,
    l0_mode: str,
    is_trials: int,
    compare_l0: bool,
) -> dict[str, Any]:
    clean_url = _validate_url(backtest_url)
    code, resp = _http_json(
        "POST",
        f"{clean_url}/evaluate/is",
        token=token,
        payload={
            "symbol": symbol,
            "timeframe": timeframe,
            "strategy_source": strategy_source,
            "params": params,
            "initial_equity": initial_equity,
            "l0_risk_gate_mode": l0_mode,
            "is_trials_count": is_trials,
            "compare_l0_gate": compare_l0,
        },
        timeout=180,
    )
    if code != 200:
        raise RuntimeError(redact_secrets(f"调用 /evaluate/is 失败 (HTTP {code}): {resp}", [token]))
    return resp


def format_fetch_summary(data: dict[str, Any]) -> str:
    bars = data.get("bars") if isinstance(data.get("bars"), list) else []
    spec = data.get("spec") if isinstance(data.get("spec"), dict) else {}
    risk_hist = data.get("risk_history") if isinstance(data.get("risk_history"), list) else []
    start_utc = datetime.datetime.fromtimestamp(int(bars[0]["time"]), tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if bars else "N/A"
    end_utc = datetime.datetime.fromtimestamp(int(bars[-1]["time"]), tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if bars else "N/A"
    closes = [float(b["close"]) for b in bars]
    reg_counts: dict[str, int] = {}
    for row in risk_hist:
        reg = str(row.get("regime") or "UNKNOWN").upper()
        reg_counts[reg] = reg_counts.get(reg, 0) + 1

    lines = [
        f"=== IS 样本内画像: {data.get('symbol')} [{data.get('timeframe')}] ===",
        f"K线数: {len(bars)} | 时间窗: {start_utc} -> {end_utc}",
        f"切分说明: {data.get('split_note', '')}",
        f"Split Meta: {json.dumps(data.get('split_meta'), ensure_ascii=False)}",
        f"收盘价区间: min={min(closes) if closes else 'N/A'} median={round(statistics.median(closes), 4) if closes else 'N/A'} max={max(closes) if closes else 'N/A'}",
        f"合约与 Swap 规格: point={spec.get('point')} vol_min={spec.get('volume_min')} stops_level={spec.get('trade_stops_level')} "
        f"swap_long={spec.get('swap_long')} swap_short={spec.get('swap_short')} swap_mode={spec.get('swap_mode')} rollover3d={spec.get('swap_rollover3days')}",
        f"PIT L0 风险记录数: {len(risk_hist)} | 体制分布: {json.dumps(reg_counts, ensure_ascii=False, sort_keys=True)}",
    ]
    return "\n".join(lines)


def _format_metrics_block(title: str, metrics: dict[str, Any]) -> list[str]:
    r_sum = metrics.get("r_multiple_summary")
    ls_brk = metrics.get("long_short_breakdown")
    bh = metrics.get("buy_and_hold_benchmark")
    swap_spec = metrics.get("swap_spec_snapshot")
    return [
        f"--- {title} ---",
        f"核心绩效: sharpe={metrics.get('sharpe_annual')} | net_ret={metrics.get('net_return_pct')}% | "
        f"max_dd={metrics.get('max_drawdown_pct')}% | trades={metrics.get('trades_count')} (min_met={metrics.get('min_trades_met')}) | "
        f"win_rate={metrics.get('win_rate')} | dsr={metrics.get('deflated_sharpe_prob')}",
        f"交易成本与 L0: l0_mode={metrics.get('l0_risk_gate_mode')} | l0_gate_active={metrics.get('l0_gate_active')} | "
        f"l0_filtered={metrics.get('l0_filtered_signals')} | swap_cost_usd={metrics.get('swap_cost_usd')} | "
        f"gap_extra_slippage_usd={metrics.get('gap_extra_slippage_usd', metrics.get('gap_slippage_cost_usd'))} | "
        f"gap_through_sl_loss_usd={metrics.get('gap_through_sl_loss_usd')} (gap_stops={metrics.get('gap_stop_count')}) | "
        f"cost_drag_ratio={metrics.get('cost_drag_ratio')}",
        f"R 倍数分布 (r_multiple_summary): {json.dumps(r_sum, ensure_ascii=False, sort_keys=True)}",
        f"多空与 Swap 拆分 (long_short_breakdown): {json.dumps(ls_brk, ensure_ascii=False, sort_keys=True)}",
        f"Buy&Hold 基准 (buy_and_hold_benchmark): {json.dumps(bh, ensure_ascii=False, sort_keys=True)}",
        f"真实 Swap 规格快照 (swap_spec_snapshot): {json.dumps(swap_spec, ensure_ascii=False, sort_keys=True)}",
    ]


def format_eval_summary(resp: dict[str, Any], *, symbol: str, timeframe: str) -> str:
    metrics = resp.get("metrics") if isinstance(resp.get("metrics"), dict) else {}
    lines = [
        f"=== IS 沙箱评估汇总: {symbol} [{timeframe}] (audit_passed={resp.get('audit_passed')}) ===",
        f"Split Meta: {json.dumps(resp.get('split_meta'), ensure_ascii=False)}",
        *_format_metrics_block(f"主模式 ({metrics.get('l0_risk_gate_mode', 'N/A')})", metrics),
    ]
    ab = resp.get("ab_comparison") if isinstance(resp.get("ab_comparison"), dict) else None
    if ab is not None:
        cmp_m = ab.get("compare_metrics") if isinstance(ab.get("compare_metrics"), dict) else {}
        lines.extend(_format_metrics_block(f"对照模式 ({ab.get('compare_mode', 'N/A')})", cmp_m))
    return "\n".join(lines)


def _resolve_effective_mode_and_l0(args: argparse.Namespace) -> tuple[str, str]:
    mode = str(args.mode)
    l0_mode = str(args.l0_mode)
    legacy_gate = getattr(args, "l0_gate", None)
    if legacy_gate == "compare" and not getattr(args, "_mode_explicit", False):
        mode = "compare"
    elif legacy_gate in VALID_L0_MODES and not getattr(args, "_l0_mode_explicit", False):
        l0_mode = str(legacy_gate)
        if not getattr(args, "_mode_explicit", False):
            mode = "eval"
    if l0_mode not in VALID_L0_MODES:
        raise ValueError(f"非法 --l0-mode，仅允许 {sorted(VALID_L0_MODES)}: {l0_mode!r}")
    return mode, l0_mode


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


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    default_bt = os.environ.get("BACKTEST_URL") or os.environ.get("NUC_BACKTEST_URL") or "http://127.0.0.1:8702"
    parser = argparse.ArgumentParser(description="Mac 本地 IS 样本内画像与远端沙箱评估工具")
    parser.add_argument("--mode", choices=["fetch", "eval", "compare"], default="compare", action=_TrackExplicitAction, help="运行模式：fetch / eval / compare")
    parser.add_argument("--strategy", default=None, help="策略文件路径 (.py)（eval/compare 模式必填）")
    parser.add_argument("--symbol", default="XAUUSD-ECN", help="交易标的，默认 XAUUSD-ECN")
    parser.add_argument("--timeframe", default="H4", help="K 线周期，默认 H4")
    parser.add_argument("--initial-equity", type=float, default=DEFAULT_INITIAL_EQUITY, help="初始资金 USD，默认 100000")
    parser.add_argument("--l0-mode", choices=sorted(VALID_L0_MODES), default=DEFAULT_L0_MODE, action=_TrackExplicitAction, help="L0 全球风险过滤模式")
    parser.add_argument("--is-trials", type=int, default=DEFAULT_IS_TRIALS, help="IS 累计试验次数（用于 DSR 惩罚）")
    parser.add_argument("--params-json", default=None, help="可选：策略参数 JSON object")
    parser.add_argument("--l0-gate", choices=sorted(VALID_L0_MODES) + ["compare"], default=None, help="向后兼容旧参数")
    parser.add_argument("--backtest-url", default=default_bt, help="NUC 回测服务地址")
    parser.add_argument("--env-file", default=str(DEFAULT_ENV_FILE), help="本地凭据 env 文件路径")
    parser.add_argument("--json", action="store_true", dest="output_json", help="输出原始 JSON 结果")
    return parser.parse_args(argv)


def _parse_optional_params(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    obj = json.loads(raw, parse_constant=_reject_non_finite)
    if not isinstance(obj, dict):
        raise ValueError("--params-json 必须为 JSON object")
    return obj


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    token = ""
    try:
        mode, l0_mode = _resolve_effective_mode_and_l0(args)
        initial_equity = _validate_positive_equity(args.initial_equity)
        is_trials = _validate_is_trials(args.is_trials)
        params = _parse_optional_params(args.params_json)
        token = resolve_backtest_token(Path(args.env_file))

        if mode == "fetch":
            data = fetch_is_data(args.backtest_url, token, args.symbol, args.timeframe)
            output = json.dumps(data, ensure_ascii=False, indent=2) if args.output_json else format_fetch_summary(data)
            print(redact_secrets(output, [token]))
            return 0

        if not args.strategy:
            raise ValueError(f"--mode {mode} 必须提供 --strategy <.py>")
        source = Path(args.strategy).read_text(encoding="utf-8")
        ok, violations = _get_ast_auditor()(source)
        if not ok:
            print("AST 静态审计未通过:", json.dumps(violations, ensure_ascii=False, indent=2), file=sys.stderr)
            return 2

        resp = evaluate_is_remote(
            backtest_url=args.backtest_url,
            token=token,
            symbol=args.symbol,
            timeframe=args.timeframe,
            strategy_source=source,
            params=params,
            initial_equity=initial_equity,
            l0_mode=l0_mode,
            is_trials=is_trials,
            compare_l0=(mode == "compare"),
        )
        output = (
            json.dumps(resp, ensure_ascii=False, indent=2)
            if args.output_json
            else format_eval_summary(resp, symbol=args.symbol, timeframe=args.timeframe)
        )
        print(redact_secrets(output, [token]))
        return 0
    except ValueError as exc:
        print(f"参数错误: {redact_secrets(str(exc), [token])}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"错误: {redact_secrets(str(exc), [token])}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
