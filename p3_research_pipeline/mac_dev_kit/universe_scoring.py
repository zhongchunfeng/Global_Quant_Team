#!/usr/bin/env python3
"""Mac 端确定性标的物筛选、5 维量化打分、日收益相关性与策略风格适配引擎。

设计铁律:
1. 100% 确定性数学计算（零 LLM 口算、零外部网络 I/O）。
2. 双层 0.5% 风控粒度：100k USD 基准硬淘汰 + 10k USD 小资金兼容性软警示，避免误杀 NAS100.。
3. 活跃池容量上限 MAX_ACTIVE_SYMBOLS = 12。
"""

from __future__ import annotations

import math
import statistics
import time
from typing import Any

MAX_ACTIVE_SYMBOLS = 12
STALE_QUOTE_MAX_SEC = 72 * 3600
MIN_IS_D1_BARS = 120
MAX_SPREAD_TO_ATR_RATIO = 0.15


def compute_atr14(bars: list[dict[str, Any]], period: int = 14) -> float:
    """计算 Wilder/SMA 真实波幅 ATR14（价格单位）。"""
    if len(bars) < 2:
        return 0.0
    trs: list[float] = []
    for idx in range(1, len(bars)):
        prev_close = float(bars[idx - 1]["close"])
        high = float(bars[idx]["high"])
        low = float(bars[idx]["low"])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)
    window = trs[-period:] if len(trs) >= period else trs
    return sum(window) / len(window) if window else 0.0


def compute_kaufman_er(bars: list[dict[str, Any]], period: int = 20) -> float:
    """计算 Kaufman 趋势效率比 ER ∈ [0, 1]，高值偏趋势，低值偏均值回归。"""
    if len(bars) < period + 1:
        return 0.5
    closes = [float(b["close"]) for b in bars[-(period + 1) :]]
    direction = abs(closes[-1] - closes[0])
    volatility = sum(abs(closes[i] - closes[i - 1]) for i in range(1, len(closes)))
    if volatility <= 1e-12:
        return 0.0
    return min(1.0, max(0.0, direction / volatility))


def _daily_returns_by_ts(bars: list[dict[str, Any]]) -> dict[int, float]:
    returns: dict[int, float] = {}
    for i in range(1, len(bars)):
        prev_c = float(bars[i - 1]["close"])
        curr_c = float(bars[i]["close"])
        if prev_c > 0:
            day_bucket = int(bars[i]["time"]) // 86400
            returns[day_bucket] = (curr_c - prev_c) / prev_c
    return returns


def _pearson(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 20:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx <= 1e-12 or dy <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, num / (dx * dy)))


def evaluate_granularity(
    spec: dict[str, Any],
    atr14_d1: float,
    reference_equity: float = 100000.0,
    small_account_equity: float = 10000.0,
    risk_pct: float = 0.005,
) -> dict[str, Any]:
    """评估 2.5×ATR14_D1 止损下最小手数的单笔风险，执行 100k 硬淘汰 + 10k 软警示。"""
    volume_min = float(spec.get("volume_min") or 0.0)
    tick_value = float(spec.get("trade_tick_value") or 0.0)
    tick_size = float(spec.get("trade_tick_size") or spec.get("point") or 0.0)
    if volume_min <= 0 or tick_value <= 0 or tick_size <= 0 or atr14_d1 <= 0:
        return {
            "hard_pass": False,
            "small_account_warning": True,
            "min_lot_risk_usd": 0.0,
            "hard_budget_usd": reference_equity * risk_pct,
            "small_budget_usd": small_account_equity * risk_pct,
            "risk_ratio_hard": 1.0,
            "reason": "GRANULARITY_FAIL:合约规格或ATR缺失",
        }

    sl_distance = 2.5 * atr14_d1
    min_lot_risk_usd = (sl_distance / tick_size) * tick_value * volume_min
    hard_budget = reference_equity * risk_pct
    small_budget = small_account_equity * risk_pct
    hard_pass = min_lot_risk_usd <= hard_budget
    small_warning = min_lot_risk_usd > small_budget

    return {
        "hard_pass": hard_pass,
        "small_account_warning": small_warning,
        "min_lot_risk_usd": round(min_lot_risk_usd, 4),
        "hard_budget_usd": round(hard_budget, 2),
        "small_budget_usd": round(small_budget, 2),
        "risk_ratio_hard": round(min_lot_risk_usd / hard_budget, 4) if hard_budget > 0 else 1.0,
        "reason": "" if hard_pass else f"GRANULARITY_FAIL:最小手2.5ATR风险${min_lot_risk_usd:.2f}>预算${hard_budget:.2f}",
    }


def compute_return_correlations(
    candidate_bars: dict[str, list[dict[str, Any]]],
    active_bars: dict[str, list[dict[str, Any]]],
) -> dict[str, dict[str, float]]:
    """计算每个候选品种与当前活跃池品种的 IS 日收益 Pearson 相关系数。"""
    active_rets = {sym: _daily_returns_by_ts(bars) for sym, bars in active_bars.items() if bars}
    matrix: dict[str, dict[str, float]] = {}
    for cand, bars in candidate_bars.items():
        c_ret = _daily_returns_by_ts(bars)
        row: dict[str, float] = {}
        for act_sym, a_ret in active_rets.items():
            common_days = sorted(set(c_ret.keys()) & set(a_ret.keys()))
            xs = [c_ret[d] for d in common_days]
            ys = [a_ret[d] for d in common_days]
            row[act_sym] = round(_pearson(xs, ys), 4)
        matrix[cand] = row
    return matrix


def _infer_best_fit_style(er: float) -> str:
    if er >= 0.42:
        return "trend"
    if er <= 0.22:
        return "mean_reversion"
    return "hybrid"


def score_universe_candidates(
    catalog_symbols: list[dict[str, Any]],
    bars_by_symbol: dict[str, list[dict[str, Any]]],
    active_symbols: list[str],
    reference_equity: float = 100000.0,
    small_account_equity: float = 10000.0,
    now_ts: int | None = None,
    shortlist_limit: int = 15,
) -> dict[str, Any]:
    """执行确定性硬门槛过滤与 5 维量化打分，产出 Top shortlist 与淘汰明细。"""
    ref_now = int(now_ts if now_ts is not None else time.time())
    active_set = set(active_symbols)
    active_bars = {s: bars_by_symbol.get(s, []) for s in active_symbols if bars_by_symbol.get(s)}

    passed_stage1: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for spec in catalog_symbols:
        sym = str(spec.get("symbol", "")).strip()
        if not sym or sym in active_set:
            continue

        bid = float(spec.get("bid") or 0.0)
        tick_time = int(spec.get("tick_time") or 0)
        if bid <= 0 or tick_time <= 0 or (ref_now - tick_time) > STALE_QUOTE_MAX_SEC:
            rejected.append({"symbol": sym, "reason": "STALE_QUOTE:无有效报价、无tick时间戳或报价停更>72h"})
            continue

        bars = bars_by_symbol.get(sym) or []
        if len(bars) < MIN_IS_D1_BARS:
            rejected.append({"symbol": sym, "reason": f"INSUFFICIENT_HISTORY:IS D1样本仅{len(bars)}根(<{MIN_IS_D1_BARS})"})
            continue

        atr14 = compute_atr14(bars, 14)
        point = float(spec.get("point") or 0.0)
        spread_pts = float(spec.get("spread") or 0.0)
        if spread_pts <= 0 and bars:
            spread_pts = float(statistics.median(int(b.get("spread") or 0) for b in bars[-60:]))
        spread_price = spread_pts * point
        spread_atr_ratio = (spread_price / atr14) if atr14 > 0 else 1.0
        if spread_atr_ratio > MAX_SPREAD_TO_ATR_RATIO:
            rejected.append(
                {"symbol": sym, "reason": f"HIGH_SPREAD_FRICTION:点差/ATR={spread_atr_ratio:.3f}>{MAX_SPREAD_TO_ATR_RATIO}"}
            )
            continue

        gran = evaluate_granularity(
            spec,
            atr14_d1=atr14,
            reference_equity=reference_equity,
            small_account_equity=small_account_equity,
        )
        if not gran["hard_pass"]:
            rejected.append({"symbol": sym, "reason": gran["reason"]})
            continue

        passed_stage1.append(
            {
                "spec": spec,
                "bars": bars,
                "atr14_d1": atr14,
                "spread_atr_ratio": spread_atr_ratio,
                "granularity": gran,
            }
        )

    cand_bars_map = {item["spec"]["symbol"]: item["bars"] for item in passed_stage1}
    corr_matrix = compute_return_correlations(cand_bars_map, active_bars)

    scored: list[dict[str, Any]] = []
    for item in passed_stage1:
        spec = item["spec"]
        sym = spec["symbol"]
        bars = item["bars"]
        gran = item["granularity"]

        # 1. 成本效率分 (0~100, 权重 30%)
        cost_score = max(0.0, min(100.0, 100.0 * (1.0 - item["spread_atr_ratio"] / MAX_SPREAD_TO_ATR_RATIO)))

        # 2. 持有成本分 (0~100, 权重 15%): 按 swap_mode 区分点数 vs 年化百分比口径
        swap_long = float(spec.get("swap_long") or 0.0)
        swap_short = float(spec.get("swap_short") or 0.0)
        swap_mode = int(spec.get("swap_mode") or 0)
        worst_neg_swap = max(0.0, -min(swap_long, swap_short))
        # swap_mode 2/3/5/6 为年化百分比类口径（如 -6.5%），其余多为点数/货币口径
        swap_scale = 8.0 if swap_mode in {2, 3, 5, 6} else 20.0
        swap_score = max(0.0, min(100.0, 100.0 * math.exp(-worst_neg_swap / swap_scale)))

        # 3. 风控粒度分 (0~100, 权重 20%): 最小手风险占 100k 预算越低越好，触发 10k 警示扣 20 分
        gran_score = max(0.0, min(100.0, 100.0 * (1.0 - gran["risk_ratio_hard"])))
        if gran["small_account_warning"]:
            gran_score = max(0.0, gran_score - 20.0)

        # 4. 流动性与风格清晰度分 (0~100, 权重 15%)
        avg_vol = statistics.mean(float(b.get("tick_volume") or 0.0) for b in bars[-60:])
        vol_score = min(100.0, 20.0 * math.log10(max(1.0, avg_vol)))
        er = compute_kaufman_er(bars, 20)
        style_clarity = min(100.0, abs(er - 0.32) * 200.0 + 40.0)
        liq_style_score = 0.6 * vol_score + 0.4 * style_clarity

        # 5. 组合低相关增量分 (0~100, 权重 20%)
        corrs = corr_matrix.get(sym, {})
        max_abs_corr = max((abs(v) for v in corrs.values()), default=0.0)
        corr_score = max(0.0, min(100.0, 100.0 * (1.0 - max_abs_corr)))

        total_score = (
            0.30 * cost_score
            + 0.15 * swap_score
            + 0.20 * gran_score
            + 0.15 * liq_style_score
            + 0.20 * corr_score
        )

        scored.append(
            {
                "symbol": sym,
                "description": spec.get("description", ""),
                "asset_class": spec.get("inferred_asset_class", spec.get("asset_class", "OTHER")),
                "total_score": round(total_score, 2),
                "subscores": {
                    "cost_efficiency": round(cost_score, 2),
                    "carry_swap": round(swap_score, 2),
                    "risk_granularity": round(gran_score, 2),
                    "liquidity_style": round(liq_style_score, 2),
                    "correlation": round(corr_score, 2),
                },
                "atr14_d1": round(item["atr14_d1"], 6),
                "spread_atr_ratio": round(item["spread_atr_ratio"], 5),
                "min_lot_risk_usd": gran["min_lot_risk_usd"],
                "small_account_warning": gran["small_account_warning"],
                "kaufman_er": round(er, 4),
                "best_fit_style": _infer_best_fit_style(er),
                "max_abs_corr": round(max_abs_corr, 4),
                "correlations": corrs,
                "spec": {
                    "digits": spec.get("digits"),
                    "point": spec.get("point"),
                    "trade_contract_size": spec.get("trade_contract_size"),
                    "trade_tick_value": spec.get("trade_tick_value"),
                    "trade_tick_size": spec.get("trade_tick_size"),
                    "volume_min": spec.get("volume_min"),
                    "volume_max": spec.get("volume_max"),
                    "volume_step": spec.get("volume_step"),
                    "filling_mode": spec.get("filling_mode"),
                    "trade_stops_level": spec.get("trade_stops_level"),
                    "swap_long": swap_long,
                    "swap_short": swap_short,
                    "swap_mode": spec.get("swap_mode", 0),
                },
            }
        )

    scored.sort(key=lambda r: r["total_score"], reverse=True)
    return {
        "reference_equity": reference_equity,
        "small_account_equity": small_account_equity,
        "max_active_symbols": MAX_ACTIVE_SYMBOLS,
        "current_active_count": len(active_symbols),
        "pool_capacity_remaining": max(0, MAX_ACTIVE_SYMBOLS - len(active_symbols)),
        "shortlist": scored[:shortlist_limit],
        "rejected_count": len(rejected),
        "rejected": rejected,
        "correlation_matrix": corr_matrix,
    }


def rank_active_pool_for_strategy(
    active_specs: list[dict[str, Any]],
    bars_by_symbol: dict[str, list[dict[str, Any]]],
    style: str,
) -> list[dict[str, Any]]:
    """层 2 适配接口：在已获批合规池内按策略风格对标的做确定性排序。"""
    if style not in {"trend", "mean_reversion", "volatility"}:
        raise ValueError(f"不支持的策略风格: {style}")

    ranked: list[dict[str, Any]] = []
    for spec in active_specs:
        sym = str(spec.get("symbol", "")).strip()
        bars = bars_by_symbol.get(sym) or []
        if len(bars) < 30:
            continue
        er = compute_kaufman_er(bars, 20)
        atr14 = compute_atr14(bars, 14)
        atr60 = compute_atr14(bars, 60)
        vol_expansion = (atr14 / atr60) if atr60 > 1e-12 else 1.0

        if style == "trend":
            fit_score = er * 100.0
        elif style == "mean_reversion":
            fit_score = (1.0 - er) * 100.0
        else:
            fit_score = min(100.0, vol_expansion * 50.0)

        ranked.append(
            {
                "symbol": sym,
                "asset_class": spec.get("asset_class", "OTHER"),
                "style": style,
                "fit_score": round(fit_score, 2),
                "kaufman_er": round(er, 4),
                "vol_expansion_ratio": round(vol_expansion, 4),
                "atr14_d1": round(atr14, 6),
            }
        )

    ranked.sort(key=lambda r: r["fit_score"], reverse=True)
    return ranked
