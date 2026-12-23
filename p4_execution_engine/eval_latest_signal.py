#!/usr/bin/env python3
"""P4 Task 4：同源最新已收盘柱信号评估器（断网 Docker 沙箱 / 本地只读回退模式）。

设计契约:
1. 直接复用 p3_research_pipeline/backtest_engine 的 strategy_sdk.py、ast_auditor.py 与 engine_core.py
   （_build_risk_timeline / _apply_l0_gate_to_risk_fraction / _calc_lots / _load_strategy），
   确保模拟盘与离线回测逻辑 100% 同源。
2. 仅对最后一根已收盘柱调用 strategy.on_bar(closed_bars, spec)，杜绝未来 K 线进入内存。
3. 本文件在 Docker 断网容器内作为入口脚本独立运行，仅依赖标准库、strategy_sdk 与 engine_core。
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ENGINE_DIR = Path(__file__).resolve().parent
BT_ENGINE_DIR = ENGINE_DIR.parent / "p3_research_pipeline" / "backtest_engine"

# 主机侧导入时挂载回测引擎目录；容器侧 /work 已在 sys.path[0]
if BT_ENGINE_DIR.is_dir() and str(BT_ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(BT_ENGINE_DIR))

from engine_core import (  # noqa: E402
    VALID_L0_MODES,
    _apply_l0_gate_to_risk_fraction,
    _build_risk_timeline,
    _calc_lots,
    _load_strategy,
)
from strategy_sdk import Bar, GlobalRiskState, SymbolSpec  # noqa: E402

SANDBOX_IMAGE = os.environ.get("SANDBOX_IMAGE", "python:3.12-alpine")


def _reject_non_finite_json(token: str) -> Any:
    raise ValueError(f"JSON 含非法非有限数值: {token}")


def _parse_json_strict(raw: str) -> dict[str, Any]:
    data = json.loads(raw, parse_constant=_reject_non_finite_json)
    if not isinstance(data, dict):
        raise ValueError("JSON 顶层必须为对象")
    return data


def _finite_float(value: Any, name: str) -> float:
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"字段 {name} 必须为有限浮点数")
    return num


def _build_symbol_spec(raw: dict[str, Any]) -> SymbolSpec:
    return SymbolSpec(
        symbol=str(raw["symbol"]),
        digits=int(raw["digits"]),
        point=_finite_float(raw["point"], "point"),
        trade_contract_size=_finite_float(raw["trade_contract_size"], "trade_contract_size"),
        trade_tick_value=_finite_float(raw["trade_tick_value"], "trade_tick_value"),
        trade_tick_size=_finite_float(raw["trade_tick_size"], "trade_tick_size"),
        volume_min=_finite_float(raw["volume_min"], "volume_min"),
        volume_max=_finite_float(raw["volume_max"], "volume_max"),
        volume_step=_finite_float(raw["volume_step"], "volume_step"),
        trade_stops_level=int(raw.get("trade_stops_level", 0) or 0),
        default_slippage_points=int(raw.get("default_slippage_points", 30) or 30),
        max_lots_cap=_finite_float(raw.get("max_lots_cap", 0.1), "max_lots_cap"),
        asset_class=str(raw.get("asset_class", "METAL")),
        swap_long=_finite_float(raw.get("swap_long", 0.0) or 0.0, "swap_long"),
        swap_short=_finite_float(raw.get("swap_short", 0.0) or 0.0, "swap_short"),
        swap_mode=int(raw.get("swap_mode", 0) or 0),
        swap_rollover3days=int(raw.get("swap_rollover3days", 3) if raw.get("swap_rollover3days") is not None else 3),
    )


def _build_closed_bars(raw_bars: list[dict[str, Any]], as_of_ts: int | None) -> list[Bar]:
    parsed: list[Bar] = []
    for row in raw_bars:
        bar_ts = int(row["time"])
        if as_of_ts is not None and bar_ts > as_of_ts:
            continue
        parsed.append(
            Bar(
                time=bar_ts,
                open=_finite_float(row["open"], "open"),
                high=_finite_float(row["high"], "high"),
                low=_finite_float(row["low"], "low"),
                close=_finite_float(row["close"], "close"),
                tick_volume=int(row.get("tick_volume", 0) or 0),
                spread=int(row.get("spread", 0) or 0),
            )
        )
    parsed.sort(key=lambda b: b.time)
    return parsed


def _select_pit_risk_context(
    timeline: list[GlobalRiskState],
    bar_time: int,
) -> tuple[GlobalRiskState | None, tuple[GlobalRiskState, ...]]:
    """严格双指针语义：仅保留 release_time <= bar_time 的宏观风险快照。"""
    eligible = [state for state in timeline if state.release_time <= bar_time]
    if not eligible:
        return None, ()
    return eligible[-1], tuple(eligible)


def _serialize_risk_state(state: GlobalRiskState | None) -> dict[str, Any] | None:
    if state is None:
        return None
    return {
        "ref_date": state.ref_date,
        "release_time": state.release_time,
        "regime": state.regime,
        "composite_stress_score": state.composite_stress_score,
        "stress_slope_5d": state.stress_slope_5d,
        "global_position_scale": state.global_position_scale,
        "bucket_scale": state.bucket_scale,
    }


def _evaluate_signal_locally(job: dict[str, Any]) -> dict[str, Any]:
    spec = _build_symbol_spec(job["spec"])
    as_of_raw = job.get("as_of_bar_time")
    as_of_ts = int(as_of_raw) if as_of_raw is not None else None
    bars = _build_closed_bars(list(job.get("bars") or []), as_of_ts)
    if not bars:
        raise ValueError("已收盘 K 线列表为空，无法评估最新信号")

    last_bar = bars[-1]
    l0_mode = str(job.get("l0_risk_gate_mode", "scale_and_halt_crisis"))
    if l0_mode not in VALID_L0_MODES:
        raise ValueError(f"非法 l0_risk_gate_mode: {l0_mode}")

    timeline = _build_risk_timeline(job.get("risk_history") or [], spec.asset_class)
    latest_risk, eligible_history = _select_pit_risk_context(timeline, last_bar.time)

    strategy = _load_strategy(str(job["strategy_file"]), dict(job.get("params") or {}))
    strategy.risk_state = latest_risk
    strategy.risk_history = eligible_history
    raw_signal = strategy.on_bar(bars, spec)

    base_out: dict[str, Any] = {
        "audit_passed": True,
        "violations": [],
        "bar_time": last_bar.time,
        "expected_price": last_bar.close,
        "risk_state": _serialize_risk_state(latest_risk),
        "l0_halted": False,
        "effective_risk_fraction": 0.0,
        "suggested_lots": 0.0,
        "signal": None,
    }
    if raw_signal is None:
        return base_out

    direction = int(raw_signal.direction)
    if direction not in (-1, 0, 1):
        raise ValueError(f"非法信号方向: {direction}")

    sl_pts = _finite_float(raw_signal.stop_loss_points, "stop_loss_points")
    tp_pts = _finite_float(raw_signal.take_profit_points, "take_profit_points")
    risk_fraction = _finite_float(raw_signal.risk_fraction, "risk_fraction")
    equity = _finite_float(job.get("initial_equity", 10000.0), "initial_equity")

    if direction != 0:
        min_sl = max(float(spec.trade_stops_level), 0.0)
        if sl_pts <= 0.0 or sl_pts < min_sl:
            base_out["signal_rejected_reason"] = f"INVALID_STOP_LOSS:{sl_pts}<min({min_sl})"
            return base_out
        eff_risk, l0_halted = _apply_l0_gate_to_risk_fraction(risk_fraction, latest_risk, l0_mode)
        lots = 0.0 if l0_halted else _calc_lots(equity, eff_risk, sl_pts, spec)
    else:
        eff_risk = 0.0
        l0_halted = False
        lots = 0.0

    base_out["l0_halted"] = l0_halted
    base_out["effective_risk_fraction"] = round(eff_risk, 8)
    base_out["suggested_lots"] = lots
    base_out["signal"] = {
        "direction": direction,
        "stop_loss_points": sl_pts,
        "take_profit_points": tp_pts,
        "risk_fraction": risk_fraction,
        "reason": str(raw_signal.reason or ""),
        "bar_time": last_bar.time,
        "expected_price": last_bar.close,
    }
    return base_out


def _copy_sandbox_bundle(tmpdir: str, strategy_source: str) -> str:
    os.chmod(tmpdir, 0o755)
    for fname in ("strategy_sdk.py", "engine_core.py"):
        dst = os.path.join(tmpdir, fname)
        shutil.copy2(str(BT_ENGINE_DIR / fname), dst)
        os.chmod(dst, 0o644)

    eval_dst = os.path.join(tmpdir, "eval_latest_signal.py")
    shutil.copy2(os.path.abspath(__file__), eval_dst)
    os.chmod(eval_dst, 0o644)

    strategy_path = os.path.join(tmpdir, "candidate_strategy.py")
    with open(strategy_path, "w", encoding="utf-8") as fh:
        fh.write(strategy_source)
    os.chmod(strategy_path, 0o644)
    return strategy_path


def _run_subprocess_eval(tmpdir: str, input_path: str, use_local: bool, timeout_sec: int) -> dict[str, Any]:
    if use_local:
        cmd = [
            shutil.which("python3") or sys.executable,
            "-B",
            os.path.join(tmpdir, "eval_latest_signal.py"),
            input_path,
        ]
    else:
        cmd = [
            "docker", "run", "--rm",
            "--network=none",
            "--read-only",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
            "--memory=512m",
            "--cpus=1",
            "--pids-limit=64",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-v", f"{tmpdir}:/work:ro",
            SANDBOX_IMAGE,
            "python3", "/work/eval_latest_signal.py", "/work/job_input.json",
        ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
    if res.returncode != 0:
        raise RuntimeError(f"最新信号沙箱评估失败 (exit {res.returncode}): {res.stderr.strip()}")
    return _parse_json_strict(res.stdout.strip())


def evaluate_latest_signal(payload: dict[str, Any]) -> dict[str, Any]:
    """在断网 Docker 沙箱（或受控本地只读回退模式）评估最后一根已收盘柱的同源信号。"""
    source = payload.get("strategy_source")
    if source is not None:
        from ast_auditor import audit_strategy_source

        ok, violations = audit_strategy_source(str(source))
        if not ok:
            return {"audit_passed": False, "violations": violations, "signal": None}
    elif payload.get("strategy_file"):
        with open(str(payload["strategy_file"]), "r", encoding="utf-8") as fh:
            source = fh.read()
        from ast_auditor import audit_strategy_source

        ok, violations = audit_strategy_source(source)
        if not ok:
            return {"audit_passed": False, "violations": violations, "signal": None}
    else:
        raise ValueError("payload 必须提供 strategy_source 或 strategy_file")

    allow_local = bool(payload.get("allow_local_fallback", False))
    force_local = bool(payload.get("force_local", False))
    use_local = force_local or (allow_local and shutil.which("docker") is None)
    timeout_sec = int(payload.get("timeout_sec", 30))

    # 宿主机 dockerd 挂载需要宿主机可见临时父目录（避开 systemd PrivateTmp 隔离）
    tmp_base = os.environ.get("SANDBOX_TMP_BASE", "").strip() or None
    if tmp_base:
        os.makedirs(tmp_base, mode=0o750, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="quant_live_sig_", dir=tmp_base)
    try:
        strategy_path = _copy_sandbox_bundle(tmpdir, str(source))
        job_input = {
            "strategy_file": strategy_path if use_local else "/work/candidate_strategy.py",
            "params": dict(payload.get("params") or {}),
            "spec": dict(payload["spec"]),
            "bars": list(payload.get("bars") or []),
            "initial_equity": float(payload.get("initial_equity", 10000.0)),
            "risk_history": list(payload.get("risk_history") or []),
            "l0_risk_gate_mode": str(payload.get("l0_risk_gate_mode", "scale_and_halt_crisis")),
            "as_of_bar_time": payload.get("as_of_bar_time"),
        }
        input_path = os.path.join(tmpdir, "job_input.json")
        with open(input_path, "w", encoding="utf-8") as fh:
            json.dump(job_input, fh, allow_nan=False)
        os.chmod(input_path, 0o644)
        return _run_subprocess_eval(tmpdir, input_path, use_local=use_local, timeout_sec=timeout_sec)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("用法: eval_latest_signal.py <job_input.json>")
    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        job = _parse_json_strict(fh.read())
    result = _evaluate_signal_locally(job)
    sys.stdout.write(json.dumps(result, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
