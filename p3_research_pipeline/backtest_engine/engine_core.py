#!/usr/bin/env python3
"""P3 确定性事件驱动回测引擎（运行于断网 Docker 只读沙箱内，零外部依赖）。

输入（只读挂载路径 /work/job_input.json 或命令行参数指定路径）:
  - strategy_file: 策略源码路径
  - params: 策略参数字典
  - spec: SymbolSpec 字典
  - bars: 按时间升序排列的 K 线字典列表
  - initial_equity: 初始资金（默认 10000.0 USD）
  - n_trials: 累计历史检验次数（用于计算 Deflated Sharpe Ratio）
  - min_trades: 最小交易样本数门禁（默认 15）

核心撮合规则:
  1. 严格 T 时刻计算信号，T+1 根 K 线开盘价执行成交（含真实点差与滑点）。
  2. 强制止损校验：stop_loss_points 必须 > 0 且 >= spec.trade_stops_level，否则拒单并计数。
  3. 手数计算严格按单笔风险上限 (<= 0.5% 净值) 与 spec.volume_step 向下取整并受 max_lots_cap 封顶。
  4. 收益率与夏普比率按自然日净值曲线计算，杜绝因周期不同引起的年化虚高。
"""

from __future__ import annotations

import importlib.util
import json
import math
import statistics
import sys
from datetime import datetime, timezone
from typing import Any

from strategy_sdk import Bar, BaseStrategy, GlobalRiskState, Signal, SymbolSpec

VALID_L0_MODES = {"off", "scale_only", "scale_and_halt_crisis", "halt_stress_and_crisis"}


def _asset_class_to_bucket(asset_class: str) -> str:
    ac = (asset_class or "").strip().upper()
    if ac in ("METAL", "ENERGY", "COMMODITY"):
        return "COMMODITY"
    if ac in ("INDEX", "EQUITY", "US_EQUITY"):
        return "US_EQUITY"
    if ac == "GLOBAL_EQUITY":
        return "GLOBAL_EQUITY"
    if ac in ("RATES", "US_RATES", "BOND"):
        return "US_RATES"
    if ac in ("CREDIT", "GLOBAL_CREDIT"):
        return "GLOBAL_CREDIT"
    if ac == "FX":
        return "FX"
    return "US_EQUITY"


def _build_risk_timeline(
    raw_rows: list[dict[str, Any]] | None,
    asset_class: str,
) -> list[GlobalRiskState]:
    if not raw_rows:
        return []
    bucket_key = _asset_class_to_bucket(asset_class)
    parsed: list[GlobalRiskState] = []
    for r in raw_rows:
        rel_ts = int(r["release_time"])
        g_scale = float(r.get("global_position_scale", 1.0))
        b_scales = r.get("bucket_scales") or {}
        if isinstance(b_scales, dict) and bucket_key in b_scales:
            b_scale = float(b_scales[bucket_key])
        else:
            b_scale = g_scale
        parsed.append(
            GlobalRiskState(
                ref_date=str(r.get("ref_date", "")),
                release_time=rel_ts,
                regime=r.get("regime", "NORMAL"),
                composite_stress_score=float(r.get("composite_stress_score", 0.0)),
                stress_slope_5d=float(r.get("stress_slope_5d", 0.0)),
                global_position_scale=g_scale,
                bucket_scale=b_scale,
                spy_ewma_es_975_pct=float(r["spy_ewma_es_975_pct"]) if r.get("spy_ewma_es_975_pct") is not None else None,
                vix=float(r["vix"]) if r.get("vix") is not None else None,
                vix_term_ratio=float(r["vix_term_ratio"]) if r.get("vix_term_ratio") is not None else None,
                skew=float(r["skew"]) if r.get("skew") is not None else None,
                move=float(r["move"]) if r.get("move") is not None else None,
                hy_oas_pct=float(r["hy_oas_pct"]) if r.get("hy_oas_pct") is not None else None,
                fed_net_liq_bn=float(r["fed_net_liq_bn"]) if r.get("fed_net_liq_bn") is not None else None,
                fed_net_liq_4w_chg_pct=float(r["fed_net_liq_4w_chg_pct"]) if r.get("fed_net_liq_4w_chg_pct") is not None else None,
                absorption_ratio_pct=float(r["absorption_ratio_pct"]) if r.get("absorption_ratio_pct") is not None else None,
                absorption_ratio_zscore=float(r["absorption_ratio_zscore"]) if r.get("absorption_ratio_zscore") is not None else None,
                carry_unwind_score=float(r["carry_unwind_score"]) if r.get("carry_unwind_score") is not None else None,
                simm_squeeze_score=float(r["simm_squeeze_score"]) if r.get("simm_squeeze_score") is not None else None,
            )
        )
    parsed.sort(key=lambda x: x.release_time)
    return parsed


def _apply_l0_gate_to_risk_fraction(
    base_risk_fraction: float,
    risk_state: GlobalRiskState | None,
    mode: str,
) -> tuple[float, bool]:
    """返回 (调整后 risk_fraction, 是否被 L0 拦截禁开新仓)。"""
    if mode == "off" or risk_state is None:
        return base_risk_fraction, False
    effective_scale = min(risk_state.global_position_scale, risk_state.bucket_scale)
    if mode == "scale_only":
        if effective_scale <= 0.0:
            return 0.0, True
        return base_risk_fraction * effective_scale, False
    if mode == "scale_and_halt_crisis":
        if risk_state.regime == "CRISIS" or effective_scale <= 0.0:
            return 0.0, True
        return base_risk_fraction * effective_scale, False
    if mode == "halt_stress_and_crisis":
        if risk_state.regime in ("STRESS", "CRISIS") or effective_scale <= 0.0:
            return 0.0, True
        return base_risk_fraction * effective_scale, False
    return base_risk_fraction, False


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam 标准正态分布分位数近似（无需 scipy）。"""
    if p <= 0.0:
        return -10.0
    if p >= 1.0:
        return 10.0
    a = [-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02,
         1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00]
    b = [-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02,
         6.680131188771972e01, -1.328068155288572e01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00,
         -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00, 3.754408661907416e00]
    plow, phigh = 0.02425, 1.0 - 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (((((a[0]*r+a[1])*r+a[2])*r+a[3])*r+a[4])*r+a[5])*q / (((((b[0]*r+b[1])*r+b[2])*r+b[3])*r+b[4])*r+1.0)
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)


def _compute_dsr(sharpe_daily: float, daily_returns: list[float], n_trials: int) -> float:
    """基于 Bailey & López de Prado 计算 Deflated Sharpe Ratio 置信概率。"""
    n = len(daily_returns)
    if n < 5 or sharpe_daily <= 0:
        return 0.0
    mean_r = statistics.mean(daily_returns)
    std_r = statistics.stdev(daily_returns)
    if std_r <= 1e-12:
        return 0.0
    skew = sum(((r - mean_r) / std_r) ** 3 for r in daily_returns) / n
    kurt = sum(((r - mean_r) / std_r) ** 4 for r in daily_returns) / n

    trials = max(1, int(n_trials))
    if trials == 1:
        sr_benchmark = 0.0
    else:
        euler_gamma = 0.5772156649
        z1 = _norm_ppf(1.0 - 1.0 / trials)
        z2 = _norm_ppf(1.0 - 1.0 / (trials * math.e))
        sr_benchmark = ((1.0 - euler_gamma) * z1 + euler_gamma * z2) * (1.0 / math.sqrt(max(n - 1, 1)))

    denom_inner = 1.0 - skew * sharpe_daily + ((kurt - 1.0) / 4.0) * (sharpe_daily ** 2)
    denom = math.sqrt(max(denom_inner, 1e-6))
    z_stat = (sharpe_daily - sr_benchmark) * math.sqrt(n - 1) / denom
    return round(_norm_cdf(z_stat), 4)


def _load_strategy(strategy_path: str, params: dict) -> BaseStrategy:
    spec_mod = importlib.util.spec_from_file_location("candidate_strategy", strategy_path)
    if spec_mod is None or spec_mod.loader is None:
        raise RuntimeError(f"无法加载策略模块: {strategy_path}")
    mod = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(mod)
    for attr in dir(mod):
        obj = getattr(mod, attr)
        if isinstance(obj, type) and issubclass(obj, BaseStrategy) and obj is not BaseStrategy:
            return obj(params=params)
    raise RuntimeError("策略文件中未找到 BaseStrategy 子类")


def _calc_lots(equity: float, risk_fraction: float, sl_points: float, spec: SymbolSpec) -> float:
    capped_risk = min(max(risk_fraction, 0.0), 0.005)
    risk_usd = equity * capped_risk
    val_per_point_per_lot = (spec.point / spec.trade_tick_size) * spec.trade_tick_value
    if val_per_point_per_lot <= 0 or sl_points <= 0:
        return 0.0
    raw_lots = risk_usd / (sl_points * val_per_point_per_lot)
    step = spec.volume_step
    floored = math.floor((raw_lots + 1e-12) / step) * step
    lots = min(floored, spec.max_lots_cap, spec.volume_max)
    lots = round(lots, 4)
    if lots < spec.volume_min:
        return 0.0
    return lots


def run_backtest(payload: dict[str, Any]) -> dict[str, Any]:
    spec_dict = dict(payload["spec"])
    spec_dict.setdefault("asset_class", "METAL")
    spec = SymbolSpec(**spec_dict)
    bars = [Bar(**b) for b in payload["bars"]]
    strategy = _load_strategy(payload["strategy_file"], payload.get("params", {}))
    initial_equity = float(payload.get("initial_equity", 10000.0))
    n_trials = int(payload.get("n_trials", 1))
    min_trades = int(payload.get("min_trades", 15))
    l0_mode = str(payload.get("l0_risk_gate_mode", "off") or "off").strip().lower()
    if l0_mode not in VALID_L0_MODES:
        raise ValueError(f"非法的 l0_risk_gate_mode: {l0_mode}")

    risk_timeline = _build_risk_timeline(payload.get("risk_history"), spec.asset_class)
    risk_ptr = 0
    visible_risk_list: list[GlobalRiskState] = []

    if len(bars) < 30:
        raise ValueError(f"K 线样本过少 ({len(bars)} 根)，至少需要 30 根")

    val_per_point_per_lot = (spec.point / spec.trade_tick_size) * spec.trade_tick_value
    slippage_price = spec.default_slippage_points * spec.point

    equity = initial_equity
    peak_equity = initial_equity
    max_drawdown_pct = 0.0
    gross_pnl_total = 0.0
    cost_total_usd = 0.0
    rejected_signals = 0
    l0_filtered_signals = 0
    bars_with_risk = 0

    # 当前持仓结构
    pos: dict[str, Any] | None = None
    pending_signal: Signal | None = None
    trades: list[dict[str, Any]] = []
    daily_equity: dict[str, float] = {}
    daily_regime: dict[str, str] = {}
    regime_bar_counts: dict[str, int] = {k: 0 for k in ("NORMAL", "FRAGILE", "STRESS", "CRISIS", "UNKNOWN")}

    def close_position(exit_price_raw: float, exit_time: int, reason: str, spread_pts: int) -> None:
        nonlocal pos, equity, gross_pnl_total, cost_total_usd
        if pos is None:
            return
        d = pos["direction"]
        lots = pos["lots"]
        half_spread = 0.5 * spread_pts * spec.point
        # 多头平仓卖在 Bid 侧且扣滑点；空头平仓买在 Ask 侧且扣滑点
        if d == 1:
            exec_exit = exit_price_raw - half_spread - slippage_price
            raw_diff = exit_price_raw - pos["entry_mid"]
        else:
            exec_exit = exit_price_raw + half_spread + slippage_price
            raw_diff = pos["entry_mid"] - exit_price_raw

        gross_points = raw_diff / spec.point
        gross_usd = gross_points * val_per_point_per_lot * lots
        net_points = ((exec_exit - pos["entry_exec"]) * d) / spec.point
        net_usd = net_points * val_per_point_per_lot * lots
        cost_usd = gross_usd - net_usd

        equity += net_usd
        gross_pnl_total += gross_usd
        cost_total_usd += cost_usd
        trades.append({
            "entry_time": pos["entry_time"],
            "exit_time": exit_time,
            "direction": d,
            "lots": lots,
            "gross_usd": round(gross_usd, 2),
            "net_usd": round(net_usd, 2),
            "cost_usd": round(cost_usd, 2),
            "reason": reason,
            "entry_regime": pos.get("entry_regime", "UNKNOWN"),
        })
        pos = None

    for idx, bar in enumerate(bars):
        # 0. 严格因果推进 PIT 风险状态指针（仅纳入 release_time <= bar.time 的历史记录）
        while risk_ptr < len(risk_timeline) and risk_timeline[risk_ptr].release_time <= bar.time:
            visible_risk_list.append(risk_timeline[risk_ptr])
            risk_ptr += 1
        cur_risk: GlobalRiskState | None = visible_risk_list[-1] if visible_risk_list else None
        cur_regime = cur_risk.regime if cur_risk is not None else "UNKNOWN"
        regime_bar_counts[cur_regime] = regime_bar_counts.get(cur_regime, 0) + 1
        if cur_risk is not None:
            bars_with_risk += 1

        # 1. T+1 开盘撮合上一根收盘后产生的信号
        if pending_signal is not None:
            sig = pending_signal
            pending_signal = None
            if sig.direction == 0 and pos is not None:
                close_position(bar.open, bar.time, sig.reason or "signal_exit", bar.spread)
            elif sig.direction in (-1, 1):
                if pos is not None and pos["direction"] != sig.direction:
                    close_position(bar.open, bar.time, "reverse", bar.spread)
                if pos is None:
                    eff_risk_frac, l0_blocked = _apply_l0_gate_to_risk_fraction(
                        sig.risk_fraction, cur_risk, l0_mode
                    )
                    if l0_blocked:
                        l0_filtered_signals += 1
                    elif sig.stop_loss_points <= 0 or sig.stop_loss_points < spec.trade_stops_level:
                        rejected_signals += 1
                    else:
                        lots = _calc_lots(equity, eff_risk_frac, sig.stop_loss_points, spec)
                        if lots <= 0:
                            rejected_signals += 1
                        else:
                            half_spread = 0.5 * bar.spread * spec.point
                            if sig.direction == 1:
                                entry_exec = bar.open + half_spread + slippage_price
                                sl_price = entry_exec - sig.stop_loss_points * spec.point
                                tp_price = (entry_exec + sig.take_profit_points * spec.point) if sig.take_profit_points > 0 else 0.0
                            else:
                                entry_exec = bar.open - half_spread - slippage_price
                                sl_price = entry_exec + sig.stop_loss_points * spec.point
                                tp_price = (entry_exec - sig.take_profit_points * spec.point) if sig.take_profit_points > 0 else 0.0
                            pos = {
                                "direction": sig.direction,
                                "lots": lots,
                                "entry_mid": bar.open,
                                "entry_exec": entry_exec,
                                "entry_time": bar.time,
                                "sl": sl_price,
                                "tp": tp_price,
                                "entry_regime": cur_regime,
                            }

        # 2. 盘中 SL / TP 保守检查（先止损后止盈）
        if pos is not None:
            if pos["direction"] == 1:
                if bar.low <= pos["sl"]:
                    close_position(pos["sl"], bar.time, "stop_loss", bar.spread)
                elif pos["tp"] > 0 and bar.high >= pos["tp"]:
                    close_position(pos["tp"], bar.time, "take_profit", bar.spread)
            else:
                if bar.high >= pos["sl"]:
                    close_position(pos["sl"], bar.time, "stop_loss", bar.spread)
                elif pos["tp"] > 0 and bar.low <= pos["tp"]:
                    close_position(pos["tp"], bar.time, "take_profit", bar.spread)

        # 3. 更新日终净值曲线（含浮动盈亏）与最大回撤
        mtm_equity = equity
        if pos is not None:
            unrealized_pts = ((bar.close - pos["entry_exec"]) * pos["direction"]) / spec.point
            mtm_equity += unrealized_pts * val_per_point_per_lot * pos["lots"]
        peak_equity = max(peak_equity, mtm_equity)
        if peak_equity > 0:
            dd_pct = ((peak_equity - mtm_equity) / peak_equity) * 100.0
            max_drawdown_pct = max(max_drawdown_pct, dd_pct)

        day_key = datetime.fromtimestamp(bar.time, tz=timezone.utc).strftime("%Y-%m-%d")
        daily_equity[day_key] = mtm_equity
        daily_regime[day_key] = cur_regime

        # 4. 收盘后调用策略（只传入截至当前 idx 的历史切片 + 仅 release_time <= bar.time 的只读风险快照）
        if idx < len(bars) - 1:
            strategy.risk_state = cur_risk
            strategy.risk_history = tuple(visible_risk_list)
            sig = strategy.on_bar(bars[: idx + 1], spec)
            if sig is not None:
                pending_signal = sig

    # 回测结束按最后一根收盘价强平
    if pos is not None:
        close_position(bars[-1].close, bars[-1].time, "end_of_test", bars[-1].spread)
        day_key = datetime.fromtimestamp(bars[-1].time, tz=timezone.utc).strftime("%Y-%m-%d")
        daily_equity[day_key] = equity

    sorted_days = sorted(daily_equity)
    daily_rets: list[float] = []
    regime_daily_rets: dict[str, list[float]] = {k: [] for k in ("NORMAL", "FRAGILE", "STRESS", "CRISIS", "UNKNOWN")}
    prev_eq = initial_equity
    for d in sorted_days:
        cur_eq = daily_equity[d]
        d_ret = (cur_eq - prev_eq) / prev_eq if prev_eq > 0 else 0.0
        daily_rets.append(d_ret)
        reg_d = daily_regime.get(d, "UNKNOWN")
        regime_daily_rets.setdefault(reg_d, []).append(d_ret)
        prev_eq = cur_eq

    sharpe_daily = 0.0
    sharpe_annual = 0.0
    if len(daily_rets) >= 5:
        std_d = statistics.stdev(daily_rets)
        if std_d > 1e-12:
            sharpe_daily = statistics.mean(daily_rets) / std_d
            sharpe_annual = sharpe_daily * math.sqrt(252.0)

    # 分体制绩效归因表
    regime_breakdown: dict[str, dict[str, Any]] = {}
    for reg_name in ("NORMAL", "FRAGILE", "STRESS", "CRISIS", "UNKNOWN"):
        r_trades = [t for t in trades if t.get("entry_regime") == reg_name]
        r_rets = regime_daily_rets.get(reg_name, [])
        if regime_bar_counts.get(reg_name, 0) == 0 and not r_trades:
            continue
        r_wins = sum(1 for t in r_trades if t["net_usd"] > 0)
        r_net = round(sum(t["net_usd"] for t in r_trades), 2)
        r_sharpe = 0.0
        if len(r_rets) >= 5:
            r_std = statistics.stdev(r_rets)
            if r_std > 1e-12:
                r_sharpe = round((statistics.mean(r_rets) / r_std) * math.sqrt(252.0), 3)
        regime_breakdown[reg_name] = {
            "bars_count": regime_bar_counts.get(reg_name, 0),
            "days_count": len(r_rets),
            "trades_count": len(r_trades),
            "win_rate": round(r_wins / len(r_trades), 4) if r_trades else 0.0,
            "net_profit_usd": r_net,
            "sharpe_annual": r_sharpe,
        }

    wins = sum(1 for t in trades if t["net_usd"] > 0)
    trades_count = len(trades)
    win_rate = (wins / trades_count) if trades_count > 0 else 0.0
    net_profit = equity - initial_equity
    net_return_pct = (net_profit / initial_equity) * 100.0
    cost_drag_ratio = (cost_total_usd / gross_pnl_total) if gross_pnl_total > 0 else None
    risk_coverage_pct = round((bars_with_risk / len(bars)) * 100.0, 2) if bars else 0.0

    return {
        "symbol": spec.symbol,
        "asset_class": spec.asset_class,
        "l0_risk_gate_mode": l0_mode,
        "risk_coverage_pct": risk_coverage_pct,
        "l0_filtered_signals": l0_filtered_signals,
        "bars_count": len(bars),
        "start_ts": bars[0].time,
        "end_ts": bars[-1].time,
        "initial_equity": round(initial_equity, 2),
        "final_equity": round(equity, 2),
        "net_profit": round(net_profit, 2),
        "net_return_pct": round(net_return_pct, 2),
        "gross_profit": round(gross_pnl_total, 2),
        "total_cost_usd": round(cost_total_usd, 2),
        "cost_drag_ratio": round(cost_drag_ratio, 4) if cost_drag_ratio is not None else None,
        "max_drawdown_pct": round(max_drawdown_pct, 2),
        "sharpe_annual": round(sharpe_annual, 3),
        "deflated_sharpe_prob": _compute_dsr(sharpe_daily, daily_rets, n_trials),
        "trades_count": trades_count,
        "win_rate": round(win_rate, 4),
        "rejected_signals": rejected_signals,
        "min_trades_met": trades_count >= min_trades,
        "regime_breakdown": regime_breakdown,
    }


def main() -> None:
    input_path = sys.argv[1] if len(sys.argv) > 1 else "/work/job_input.json"
    with open(input_path, encoding="utf-8") as fh:
        payload = json.load(fh)
    result = run_backtest(payload)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
