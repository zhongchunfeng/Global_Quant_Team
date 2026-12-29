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
from datetime import datetime, timedelta, timezone
from typing import Any

from strategy_sdk import Bar, BaseStrategy, GlobalRiskState, Signal, SymbolSpec

VALID_L0_MODES = {"off", "scale_only", "scale_and_halt_crisis", "halt_stress_and_crisis"}
REGIME_NAMES = ("NORMAL", "FRAGILE", "STRESS", "CRISIS", "UNKNOWN")
EXECUTION_PROTOCOL: dict[str, str] = {
    "lookahead_guard": "strict_bar_by_bar_closed_history_slice",
    "entry_fill_rule": "next_bar_open_plus_half_spread_and_slippage",
    "intrabar_sl_tp_priority": "stop_loss_before_take_profit_conservative",
    "gap_stop_priority": "overnight_gap_stop_checked_before_new_signal",
    "l0_pit_rule": "release_time_lte_bar_time_strict_causal",
    "data_source_clock": "utc_epoch_seconds",
}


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
        raw_regime = str(r.get("regime", "NORMAL") or "").strip().upper()
        norm_regime = raw_regime if raw_regime in REGIME_NAMES else "UNKNOWN"
        parsed.append(
            GlobalRiskState(
                ref_date=str(r.get("ref_date", "")),
                release_time=rel_ts,
                regime=norm_regime,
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


def compute_rollover_multipliers(
    prev_ts: int,
    cur_ts: int,
    rollover_hour_utc: int = 21,
    rollover3days: int = 3,
) -> tuple[int, int]:
    """统计 (prev_ts, cur_ts] 内跨过的工作日日切晚数与掉期倍数总和。

    跳过周六与周日；MT5 星期口径为 0=Sun..6=Sat，命中 rollover3days 计 3 倍。
    """
    if not (0 <= rollover_hour_utc <= 23):
        raise ValueError(f"非法的 rollover_hour_utc: {rollover_hour_utc}")
    if cur_ts <= prev_ts:
        return 0, 0

    prev_dt = datetime.fromtimestamp(prev_ts, tz=timezone.utc)
    cur_dt = datetime.fromtimestamp(cur_ts, tz=timezone.utc)
    boundary = prev_dt.replace(hour=rollover_hour_utc, minute=0, second=0, microsecond=0)
    if boundary <= prev_dt:
        boundary += timedelta(days=1)

    nights = 0
    mult_sum = 0
    while boundary <= cur_dt:
        py_dow = boundary.weekday()
        if py_dow < 5:
            nights += 1
            mt5_dow = (py_dow + 1) % 7
            mult_sum += 3 if mt5_dow == rollover3days else 1
        boundary += timedelta(days=1)
    return nights, mult_sum


def calc_swap_usd(
    direction: int,
    lots: float,
    bar_open: float,
    spec: SymbolSpec,
    multiplier: int,
) -> tuple[float, bool]:
    """计算持仓跨日切获得的掉期美元损益（负数为扣费，正数为赚息）。

    返回 (swap_usd, unknown_mode_fallback)。未知 swap_mode 强制 Fail-Closed 惩罚。
    """
    if multiplier <= 0 or lots <= 0 or direction not in (-1, 1):
        return 0.0, False
    mode = int(spec.swap_mode)
    if mode == 0:
        return 0.0, False

    swap_rate = float(spec.swap_long if direction == 1 else spec.swap_short)
    val_per_point = (
        (spec.point / spec.trade_tick_size) * spec.trade_tick_value
        if spec.trade_tick_size > 0
        else 0.0
    )
    if mode == 1:
        return swap_rate * val_per_point * lots * multiplier, False
    if mode == 2:
        return swap_rate * lots * multiplier, False
    if mode in (5, 6):
        # 通过每点美元价值反推合约名义美元价值，兼容非 USD 报价货币
        if spec.point > 0 and val_per_point > 0:
            notional_usd = bar_open * (val_per_point / spec.point) * lots
        else:
            notional_usd = bar_open * spec.trade_contract_size * lots
        return notional_usd * (swap_rate / 100.0) * (multiplier / 360.0), False

    # 未知模式一律按保守负向惩罚处理，禁止白赚未建模的掉期利息
    unit_penalty = max(abs(swap_rate) * max(val_per_point, 1.0), 1.0)
    return -unit_penalty * lots * multiplier, True


def is_gap_bar(
    prev_bar: Bar,
    cur_bar: Bar,
    expected_interval_sec: int,
    spec: SymbolSpec,
) -> bool:
    """判定相邻 K 线是否出现休市时间缺口或显著开盘价格跳空。"""
    interval = max(int(expected_interval_sec), 1)
    time_gap = (cur_bar.time - prev_bar.time) >= max(4 * interval, 12 * 3600)
    price_threshold = max(3.0 * cur_bar.spread * spec.point, 0.003 * abs(prev_bar.close))
    price_gap = abs(cur_bar.open - prev_bar.close) > price_threshold
    return time_gap or price_gap


def _estimate_expected_interval_sec(bars: list[Bar]) -> int:
    diffs = [bars[i].time - bars[i - 1].time for i in range(1, len(bars)) if bars[i].time > bars[i - 1].time]
    if not diffs:
        return 3600
    return max(int(statistics.median(diffs)), 1)


def _check_gap_stop_loss(
    pos: dict[str, Any],
    prev_bar: Bar | None,
    bar: Bar,
    expected_interval_sec: int,
    spec: SymbolSpec,
) -> tuple[float, str, float] | None:
    """检查隔夜老仓是否在开盘瞬间跳空击穿 SL（优先于 signal_exit / reverse 撮合）。"""
    if prev_bar is None or pos["entry_time"] >= bar.time:
        return None
    if not is_gap_bar(prev_bar, bar, expected_interval_sec, spec):
        return None
    direction = pos["direction"]
    sl = pos["sl"]
    if (direction == 1 and bar.open <= sl) or (direction == -1 and bar.open >= sl):
        return bar.open, "stop_loss_gap", 2.0
    return None


def _check_exit_trigger(
    pos: dict[str, Any],
    prev_bar: Bar | None,
    bar: Bar,
    expected_interval_sec: int,
    spec: SymbolSpec,
) -> tuple[float, str, float] | None:
    """检查开盘跳空穿仓与盘中 SL/TP，返回 (exit_price_raw, reason, slippage_multiplier)。"""
    direction = pos["direction"]
    sl = pos["sl"]
    tp = pos["tp"]

    # 直接以 entry_time < bar.time 区分隔夜老仓与当根新仓，彻底杜绝状态标志陈旧误判
    gap_sl = _check_gap_stop_loss(pos, prev_bar, bar, expected_interval_sec, spec)
    if gap_sl is not None:
        return gap_sl
    if prev_bar is not None and pos["entry_time"] < bar.time and is_gap_bar(prev_bar, bar, expected_interval_sec, spec):
        if tp > 0 and ((direction == 1 and bar.open >= tp) or (direction == -1 and bar.open <= tp)):
            return bar.open, "take_profit_gap", 1.0

    # 盘中保守撮合：先止损后止盈
    if direction == 1:
        if bar.low <= sl:
            return sl, "stop_loss", 1.0
        if tp > 0 and bar.high >= tp:
            return tp, "take_profit", 1.0
        return None
    if bar.high >= sl:
        return sl, "stop_loss", 1.0
    if tp > 0 and bar.low <= tp:
        return tp, "take_profit", 1.0
    return None


def _percentile(sorted_vals: list[float], q: float) -> float:
    """对已升序排列的非空序列按线性插值法计算分位数。"""
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _reconcile_regime_net_profits(
    regime_exact: dict[str, float],
    active_regimes: list[str],
    total_net_exact: float,
) -> dict[str, float]:
    """用最大余额法将各活跃体制的精确净盈亏对齐到总净盈亏（美分精度，零尾差）。"""
    rounded_cents: dict[str, int] = {k: int(round(v * 100.0)) for k, v in regime_exact.items()}
    if not active_regimes:
        return {k: round(c / 100.0, 2) + 0.0 for k, c in rounded_cents.items()}

    target_cents = int(round(total_net_exact * 100.0))
    diff_cents = target_cents - sum(rounded_cents[k] for k in active_regimes)
    if diff_cents != 0:
        step = 1 if diff_cents > 0 else -1
        # 正差额优先补给向下舍入残差最大的体制，负差额优先扣减向上舍入残差最大的体制
        ranked = sorted(
            active_regimes,
            key=lambda k: (regime_exact[k] * 100.0 - rounded_cents[k]) * step,
            reverse=True,
        )
        for idx in range(abs(diff_cents)):
            key = ranked[idx % len(ranked)]
            rounded_cents[key] += step

    return {k: round(c / 100.0, 2) + 0.0 for k, c in rounded_cents.items()}


def _compute_regime_breakdown(
    trade_records: list[dict[str, Any]],
    regime_bar_counts: dict[str, int],
    regime_daily_rets: dict[str, list[float]],
    total_net_exact: float,
) -> dict[str, dict[str, Any]]:
    """按进场 L0 体制聚合交易绩效并消除逐笔舍入累计尾差。"""
    grouped: dict[str, list[dict[str, Any]]] = {k: [] for k in REGIME_NAMES}
    for rec in trade_records:
        raw_reg = str(rec.get("entry_regime", "UNKNOWN") or "").strip().upper()
        reg_key = raw_reg if raw_reg in REGIME_NAMES else "UNKNOWN"
        grouped[reg_key].append(rec)

    regime_exact = {k: sum(r["net_usd_exact"] for r in grouped.get(k, [])) for k in REGIME_NAMES}
    active_regimes = [k for k in REGIME_NAMES if grouped.get(k)]
    reconciled_nets = _reconcile_regime_net_profits(regime_exact, active_regimes, total_net_exact)

    breakdown: dict[str, dict[str, Any]] = {}
    for reg_name in REGIME_NAMES:
        r_recs = grouped.get(reg_name, [])
        r_rets = regime_daily_rets.get(reg_name, [])
        if regime_bar_counts.get(reg_name, 0) == 0 and not r_recs:
            continue
        r_wins = sum(1 for r in r_recs if r["net_usd_exact"] > 0.0)
        r_sharpe = 0.0
        if len(r_rets) >= 5:
            r_std = statistics.stdev(r_rets)
            if r_std > 1e-12:
                r_sharpe = round((statistics.mean(r_rets) / r_std) * math.sqrt(252.0), 3)
        breakdown[reg_name] = {
            "bars_count": regime_bar_counts.get(reg_name, 0),
            "days_count": len(r_rets),
            "trades_count": len(r_recs),
            "win_rate": round(r_wins / len(r_recs), 4) if r_recs else 0.0,
            "net_profit_usd": reconciled_nets.get(reg_name, 0.0),
            "sharpe_annual": r_sharpe,
        }
    return breakdown


def _compute_r_multiple_summary(
    trade_records: list[dict[str, Any]],
    max_underwater_days: float,
) -> dict[str, Any]:
    """计算机构级 R 倍数分布、盈亏比、收益集中度与最长水下天数。"""
    r_vals = sorted(float(r["r_multiple"]) for r in trade_records if r.get("r_multiple") is not None)
    win_nets = [float(r["net_usd_exact"]) for r in trade_records if float(r["net_usd_exact"]) > 0.0]
    loss_nets = [float(r["net_usd_exact"]) for r in trade_records if float(r["net_usd_exact"]) < 0.0]

    gross_wins = sum(win_nets)
    gross_losses_abs = abs(sum(loss_nets))
    profit_factor = round(gross_wins / gross_losses_abs, 4) if gross_losses_abs > 1e-12 else None

    avg_win_exact = statistics.mean(win_nets) if win_nets else 0.0
    avg_loss_exact = statistics.mean(loss_nets) if loss_nets else 0.0
    payoff_ratio = round(avg_win_exact / abs(avg_loss_exact), 4) if abs(avg_loss_exact) > 1e-12 else None

    if gross_wins > 1e-12:
        sorted_wins = sorted(win_nets, reverse=True)
        max_single_share = round((sorted_wins[0] / gross_wins) * 100.0, 2)
        top5_share = round((sum(sorted_wins[:5]) / gross_wins) * 100.0, 2)
    else:
        max_single_share = 0.0
        top5_share = 0.0

    # 按平仓顺序统计最长连续亏损笔数（盈利或平手归零）
    max_consecutive_losses = 0
    cur_loss_streak = 0
    for rec in trade_records:
        if float(rec["net_usd_exact"]) < 0.0:
            cur_loss_streak += 1
            if cur_loss_streak > max_consecutive_losses:
                max_consecutive_losses = cur_loss_streak
        else:
            cur_loss_streak = 0

    return {
        "trades_with_risk": len(r_vals),
        "mean_r": round(statistics.mean(r_vals), 4) if r_vals else None,
        "median_r": round(_percentile(r_vals, 0.5), 4) if r_vals else None,
        "p10_r": round(_percentile(r_vals, 0.1), 4) if r_vals else None,
        "p90_r": round(_percentile(r_vals, 0.9), 4) if r_vals else None,
        "max_r": round(r_vals[-1], 4) if r_vals else None,
        "min_r": round(r_vals[0], 4) if r_vals else None,
        "profit_factor": profit_factor,
        "avg_win_usd": round(avg_win_exact, 2) + 0.0,
        "avg_loss_usd": round(avg_loss_exact, 2) + 0.0,
        "payoff_ratio": payoff_ratio,
        "max_single_trade_profit_share_pct": max_single_share,
        "top5_profit_share_pct": top5_share,
        "max_underwater_days": round(max_underwater_days, 2) + 0.0,
        "max_consecutive_losses": max_consecutive_losses,
    }


def _compute_long_short_breakdown(trade_records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """分多空方向统计交易次数、胜率、毛利、净利与 Swap 成本（负值表示赚息）。"""
    result: dict[str, dict[str, Any]] = {}
    for label, direction in (("long", 1), ("short", -1)):
        side = [r for r in trade_records if r["direction"] == direction]
        wins = sum(1 for r in side if r["net_usd_exact"] > 0.0)
        result[label] = {
            "trades": len(side),
            "win_rate": round(wins / len(side), 4) if side else 0.0,
            "net_profit_usd": round(sum(r["net_usd_exact"] for r in side), 2) + 0.0,
            "gross_profit_usd": round(sum(r["gross_usd_exact"] for r in side), 2) + 0.0,
            "swap_cost_usd": round(-sum(r["swap_usd_exact"] for r in side), 2) + 0.0,
        }
    return result


def _compute_buy_and_hold_benchmark(
    bars: list[Bar],
    spec: SymbolSpec,
    strategy_net_return_pct: float,
) -> dict[str, Any]:
    """基于同一 K 线序列首根 open 至末根 close 计算 Buy & Hold 基准与超额收益。"""
    start_price = bars[0].open
    end_price = bars[-1].close
    bh_net_return_pct = ((end_price - start_price) / start_price) * 100.0 if start_price > 0.0 else 0.0

    bh_peak = start_price
    bh_max_dd = 0.0
    bh_daily_price: dict[str, float] = {}
    for b in bars:
        bh_peak = max(bh_peak, b.close)
        if bh_peak > 0.0:
            bh_max_dd = max(bh_max_dd, ((bh_peak - b.close) / bh_peak) * 100.0)
        day_key = datetime.fromtimestamp(b.time, tz=timezone.utc).strftime("%Y-%m-%d")
        bh_daily_price[day_key] = b.close

    bh_daily_rets: list[float] = []
    prev_price = start_price
    for d in sorted(bh_daily_price):
        cur_price = bh_daily_price[d]
        bh_daily_rets.append((cur_price - prev_price) / prev_price if prev_price > 0.0 else 0.0)
        prev_price = cur_price

    bh_sharpe = 0.0
    if len(bh_daily_rets) >= 5:
        std_d = statistics.stdev(bh_daily_rets)
        if std_d > 1e-12:
            bh_sharpe = (statistics.mean(bh_daily_rets) / std_d) * math.sqrt(252.0)

    strat_ret_rounded = round(strategy_net_return_pct, 2)
    bh_ret_rounded = round(bh_net_return_pct, 2)
    price_digits = max(spec.digits, 4)
    return {
        "start_price": round(start_price, price_digits),
        "end_price": round(end_price, price_digits),
        "net_return_pct": bh_ret_rounded,
        "max_dd_pct": round(bh_max_dd, 2),
        "sharpe": round(bh_sharpe, 3),
        "excess_return_pct": round(strat_ret_rounded - bh_ret_rounded, 2),
    }


def _build_swap_spec_snapshot(spec: SymbolSpec) -> dict[str, Any]:
    """原样回显本次回测生效的合约 Swap 与风控规格快照。"""
    return {
        "swap_long": spec.swap_long,
        "swap_short": spec.swap_short,
        "swap_mode": spec.swap_mode,
        "swap_rollover3days": spec.swap_rollover3days,
        "default_slippage_points": spec.default_slippage_points,
        "max_lots_cap": spec.max_lots_cap,
    }


def run_backtest(payload: dict[str, Any]) -> dict[str, Any]:
    spec_dict = dict(payload["spec"])
    spec_dict.setdefault("asset_class", "METAL")
    spec = SymbolSpec(**spec_dict)
    raw_initial_equity = payload.get("initial_equity", 10000.0)
    if isinstance(raw_initial_equity, bool):
        raise ValueError("initial_equity 必须为有限正数")
    initial_equity = float(raw_initial_equity)
    if not math.isfinite(initial_equity) or initial_equity <= 0.0:
        raise ValueError(f"initial_equity 必须为有限正数，当前值: {initial_equity}")
    if not math.isfinite(spec.point) or spec.point <= 0.0:
        raise ValueError(f"spec.point 必须为有限正数，当前值: {spec.point}")
    if not math.isfinite(spec.trade_tick_size) or spec.trade_tick_size <= 0.0:
        raise ValueError(f"spec.trade_tick_size 必须为有限正数，当前值: {spec.trade_tick_size}")
    bars = [Bar(**b) for b in payload["bars"]]
    strategy = _load_strategy(payload["strategy_file"], payload.get("params", {}))
    n_trials = max(1, int(payload.get("n_trials", 1)))
    min_trades = int(payload.get("min_trades", 15))
    rollover_hour_utc = int(payload.get("rollover_hour_utc", 21))
    include_trades = bool(payload.get("include_trades", False))
    l0_mode = str(payload.get("l0_risk_gate_mode", "off") or "off").strip().lower()
    if l0_mode not in VALID_L0_MODES:
        raise ValueError(f"非法的 l0_risk_gate_mode: {l0_mode}")

    risk_timeline = _build_risk_timeline(payload.get("risk_history"), spec.asset_class)
    risk_ptr = 0
    visible_risk_list: list[GlobalRiskState] = []

    if len(bars) < 30:
        raise ValueError(f"K 线样本过少 ({len(bars)} 根)，至少需要 30 根")

    expected_interval_sec = _estimate_expected_interval_sec(bars)
    val_per_point_per_lot = (spec.point / spec.trade_tick_size) * spec.trade_tick_value
    slippage_price = spec.default_slippage_points * spec.point

    equity = initial_equity
    peak_equity = initial_equity
    peak_ts = bars[0].time
    max_underwater_sec = 0
    max_drawdown_pct = 0.0
    gross_pnl_total = 0.0
    spread_slippage_cost_total = 0.0
    gap_slippage_cost_total = 0.0
    gap_through_sl_loss_total = 0.0
    swap_net_total_usd = 0.0
    cost_total_usd = 0.0
    rollover_nights = 0
    gap_stop_count = 0
    swap_warnings: list[str] = []
    rejected_signals = 0
    l0_filtered_signals = 0
    bars_with_risk = 0

    # 当前持仓结构
    pos: dict[str, Any] | None = None
    pending_signal: Signal | None = None
    trades: list[dict[str, Any]] = []
    trade_records: list[dict[str, Any]] = []
    daily_equity: dict[str, float] = {}
    daily_regime: dict[str, str] = {}
    regime_bar_counts: dict[str, int] = {k: 0 for k in REGIME_NAMES}

    def close_position(
        exit_price_raw: float,
        exit_time: int,
        reason: str,
        spread_pts: int,
        slippage_multiplier: float = 1.0,
    ) -> None:
        nonlocal pos, equity, gross_pnl_total, spread_slippage_cost_total
        nonlocal gap_slippage_cost_total, gap_through_sl_loss_total
        nonlocal swap_net_total_usd, cost_total_usd
        if pos is None:
            return
        d = pos["direction"]
        lots = pos["lots"]
        half_spread = 0.5 * spread_pts * spec.point
        slip_mult = max(float(slippage_multiplier), 1.0)
        exit_slip = slippage_price * slip_mult
        # 多头平仓卖在 Bid 侧且扣滑点；空头平仓买在 Ask 侧且扣滑点
        if d == 1:
            exec_exit = exit_price_raw - half_spread - exit_slip
            raw_diff = exit_price_raw - pos["entry_mid"]
        else:
            exec_exit = exit_price_raw + half_spread + exit_slip
            raw_diff = pos["entry_mid"] - exit_price_raw

        gross_usd = (raw_diff / spec.point) * val_per_point_per_lot * lots
        price_net_usd = (((exec_exit - pos["entry_exec"]) * d) / spec.point) * val_per_point_per_lot * lots
        price_cost_usd = gross_usd - price_net_usd
        extra_gap_slip_usd = (((slip_mult - 1.0) * slippage_price) / spec.point) * val_per_point_per_lot * lots
        spread_slip_usd = price_cost_usd - extra_gap_slip_usd
        trade_swap_usd = float(pos.get("swap_accrued_usd", 0.0))
        net_usd = price_net_usd + trade_swap_usd
        cost_usd = price_cost_usd - trade_swap_usd

        if reason == "stop_loss_gap":
            sl_price = float(pos["sl"])
            gap_diff = max(0.0, sl_price - exit_price_raw) if d == 1 else max(0.0, exit_price_raw - sl_price)
            gap_through_sl_loss_total += (gap_diff / spec.point) * val_per_point_per_lot * lots

        initial_risk_usd = float(pos.get("initial_risk_usd", 0.0))
        r_multiple = (net_usd / initial_risk_usd) if initial_risk_usd > 1e-12 else None

        equity += net_usd
        gross_pnl_total += gross_usd
        spread_slippage_cost_total += spread_slip_usd
        gap_slippage_cost_total += extra_gap_slip_usd
        swap_net_total_usd += trade_swap_usd
        cost_total_usd += cost_usd
        entry_regime = str(pos.get("entry_regime", "UNKNOWN"))
        trade_records.append({
            "direction": d,
            "entry_regime": entry_regime,
            "gross_usd_exact": gross_usd,
            "net_usd_exact": net_usd,
            "swap_usd_exact": trade_swap_usd,
            "initial_risk_usd": initial_risk_usd,
            "r_multiple": r_multiple,
        })
        trades.append({
            "entry_time": pos["entry_time"],
            "exit_time": exit_time,
            "direction": d,
            "lots": lots,
            "exit_price_raw": round(exit_price_raw, max(spec.digits, 4)),
            "gross_usd": round(gross_usd, 2),
            "net_usd": round(net_usd, 2),
            "cost_usd": round(cost_usd, 2),
            "swap_usd": round(trade_swap_usd, 2) + 0.0,
            "gap_slippage_usd": round(extra_gap_slip_usd, 2) + 0.0,
            "reason": reason,
            "entry_regime": entry_regime,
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

        prev_bar = bars[idx - 1] if idx > 0 else None

        # 0.5 开盘后、任何平仓或盘中止损前先结算跨越日切点的隔夜 Swap
        if pos is not None and prev_bar is not None:
            nights, mult_sum = compute_rollover_multipliers(
                prev_bar.time,
                bar.time,
                rollover_hour_utc=rollover_hour_utc,
                rollover3days=spec.swap_rollover3days,
            )
            if mult_sum > 0:
                swap_usd, unknown_fb = calc_swap_usd(
                    pos["direction"], pos["lots"], bar.open, spec, mult_sum
                )
                pos["swap_accrued_usd"] += swap_usd
                rollover_nights += nights
                if unknown_fb:
                    warn_msg = f"未知 swap_mode={spec.swap_mode}，已启用 Fail-Closed 保守惩罚计息"
                    if warn_msg not in swap_warnings:
                        swap_warnings.append(warn_msg)

        # 0.6 开盘跳空穿仓 SL 抢占优先于待执行 signal_exit / reverse 信号
        if pos is not None:
            gap_sl = _check_gap_stop_loss(pos, prev_bar, bar, expected_interval_sec, spec)
            if gap_sl is not None:
                exit_raw, exit_reason, slip_mult = gap_sl
                gap_stop_count += 1
                close_position(exit_raw, bar.time, exit_reason, bar.spread, slippage_multiplier=slip_mult)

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
                            initial_risk_usd = (
                                abs(entry_exec - sl_price) * (val_per_point_per_lot / spec.point) * lots
                                if spec.point > 0.0
                                else 0.0
                            )
                            pos = {
                                "direction": sig.direction,
                                "lots": lots,
                                "entry_mid": bar.open,
                                "entry_exec": entry_exec,
                                "entry_time": bar.time,
                                "sl": sl_price,
                                "initial_sl": sl_price,
                                "initial_risk_usd": initial_risk_usd,
                                "tp": tp_price,
                                "entry_regime": cur_regime,
                                "swap_accrued_usd": 0.0,
                            }

        # 2. 跳空穿仓 TP 与盘中 SL / TP 保守检查（先止损后止盈；内部严格校验 entry_time < bar.time）
        if pos is not None:
            trigger = _check_exit_trigger(pos, prev_bar, bar, expected_interval_sec, spec)
            if trigger is not None:
                exit_raw, exit_reason, slip_mult = trigger
                if exit_reason == "stop_loss_gap":
                    gap_stop_count += 1
                close_position(exit_raw, bar.time, exit_reason, bar.spread, slippage_multiplier=slip_mult)

        # 3. 更新日终净值曲线（含浮动盈亏与累计未结 Swap）、最大回撤与最长水下时长
        mtm_equity = equity
        if pos is not None:
            unrealized_pts = ((bar.close - pos["entry_exec"]) * pos["direction"]) / spec.point
            mtm_equity += unrealized_pts * val_per_point_per_lot * pos["lots"] + pos["swap_accrued_usd"]
        if mtm_equity >= peak_equity - 1e-9:
            peak_equity = max(peak_equity, mtm_equity)
            peak_ts = bar.time
        else:
            max_underwater_sec = max(max_underwater_sec, bar.time - peak_ts)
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
        if equity < peak_equity - 1e-9:
            max_underwater_sec = max(max_underwater_sec, bars[-1].time - peak_ts)
            if peak_equity > 0:
                max_drawdown_pct = max(max_drawdown_pct, ((peak_equity - equity) / peak_equity) * 100.0)

    sorted_days = sorted(daily_equity)
    daily_rets: list[float] = []
    regime_daily_rets: dict[str, list[float]] = {k: [] for k in REGIME_NAMES}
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

    wins = sum(1 for r in trade_records if r["net_usd_exact"] > 0.0)
    trades_count = len(trades)
    win_rate = (wins / trades_count) if trades_count > 0 else 0.0
    net_profit = equity - initial_equity
    net_return_pct = (net_profit / initial_equity) * 100.0
    swap_cost_usd = -swap_net_total_usd
    cost_drag_ratio = (cost_total_usd / gross_pnl_total) if gross_pnl_total > 0 else None
    l0_gate_active = l0_mode != "off"
    risk_history_coverage_pct = round((bars_with_risk / len(bars)) * 100.0, 2) if bars else 0.0
    risk_coverage_pct = risk_history_coverage_pct if l0_gate_active else 0.0
    gap_extra_slippage_usd = round(gap_slippage_cost_total, 2) + 0.0

    regime_breakdown = _compute_regime_breakdown(
        trade_records, regime_bar_counts, regime_daily_rets, net_profit
    )
    r_multiple_summary = _compute_r_multiple_summary(
        trade_records, max_underwater_sec / 86400.0
    )
    long_short_breakdown = _compute_long_short_breakdown(trade_records)
    buy_and_hold_benchmark = _compute_buy_and_hold_benchmark(bars, spec, net_return_pct)
    swap_spec_snapshot = _build_swap_spec_snapshot(spec)

    result: dict[str, Any] = {
        "symbol": spec.symbol,
        "asset_class": spec.asset_class,
        "l0_risk_gate_mode": l0_mode,
        "l0_gate_active": l0_gate_active,
        "risk_coverage_pct": risk_coverage_pct,
        "risk_history_coverage_pct": risk_history_coverage_pct,
        "l0_filtered_signals": l0_filtered_signals,
        "bars_count": len(bars),
        "start_ts": bars[0].time,
        "end_ts": bars[-1].time,
        "initial_equity": round(initial_equity, 2),
        "final_equity": round(equity, 2),
        "net_profit": round(net_profit, 2),
        "net_return_pct": round(net_return_pct, 2),
        "gross_profit": round(gross_pnl_total, 2),
        "spread_slippage_cost_usd": round(spread_slippage_cost_total, 2) + 0.0,
        "swap_cost_usd": round(swap_cost_usd, 2) + 0.0,
        "gap_slippage_cost_usd": gap_extra_slippage_usd,
        "gap_extra_slippage_usd": gap_extra_slippage_usd,
        "gap_through_sl_loss_usd": round(gap_through_sl_loss_total, 2) + 0.0,
        "total_cost_usd": round(cost_total_usd, 2) + 0.0,
        "cost_drag_ratio": round(cost_drag_ratio, 4) if cost_drag_ratio is not None else None,
        "rollover_nights": rollover_nights,
        "gap_stop_count": gap_stop_count,
        "swap_warnings": swap_warnings,
        "max_drawdown_pct": round(max_drawdown_pct, 2),
        "sharpe_annual": round(sharpe_annual, 3),
        "deflated_sharpe_prob": _compute_dsr(sharpe_daily, daily_rets, n_trials),
        "trades_count": trades_count,
        "win_rate": round(win_rate, 4),
        "rejected_signals": rejected_signals,
        "min_trades_met": trades_count >= min_trades,
        "regime_breakdown": regime_breakdown,
        "r_multiple_summary": r_multiple_summary,
        "long_short_breakdown": long_short_breakdown,
        "buy_and_hold_benchmark": buy_and_hold_benchmark,
        "swap_spec_snapshot": swap_spec_snapshot,
        "execution_protocol": dict(EXECUTION_PROTOCOL),
    }
    if include_trades:
        result["trades"] = trades
    return result


def main() -> None:
    input_path = sys.argv[1] if len(sys.argv) > 1 else "/work/job_input.json"
    with open(input_path, encoding="utf-8") as fh:
        payload = json.load(fh)
    result = run_backtest(payload)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
