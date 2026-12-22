#!/usr/bin/env python3
"""P3.6 Top-Down Global Risk-First 示范策略模板（标的无关，适用于任意注册品种）。

核心思路:
1. 先看 L0 全球系统性风险体制 (`self.risk_state`)：
   - CRISIS 或 VIX/VIX3M 严重倒挂 (>= 1.08) 时强制平仓空仓，绝不逆系统性流动性踩踏开仓；
   - STRESS / FRAGILE 时按 `min(global_position_scale, bucket_scale)` 动态缩减单笔风险预算；
   - 若某品种处于无风险数据覆盖的早期阶段 (`risk_state is None`)，自动降级为保守 0.5x 风险预算。
2. 仅在风险闸门放行时，结合唐奇安通道突破与 ATR 止损执行交易。
"""

from __future__ import annotations

from typing import Sequence

from strategy_sdk import Bar, BaseStrategy, Signal, SymbolSpec


class MacroRiskFilteredBreakout(BaseStrategy):
    def on_bar(self, history: Sequence[Bar], spec: SymbolSpec) -> Signal | None:
        lookback = int(self.params.get("lookback", 20))
        atr_period = int(self.params.get("atr_period", 14))
        sl_atr_mult = float(self.params.get("sl_atr_mult", 2.0))
        base_risk = float(self.params.get("base_risk_fraction", 0.005))
        halt_on_stress = bool(self.params.get("halt_on_stress", False))

        if len(history) < max(lookback, atr_period) + 2:
            return None

        # 1. L0 全球宏观风险先行过滤（Top-Down Risk-First）
        rs = self.risk_state
        risk_scale = 0.5
        if rs is not None:
            if rs.regime == "CRISIS" or (rs.vix_term_ratio is not None and rs.vix_term_ratio >= 1.08):
                return Signal(
                    direction=0,
                    stop_loss_points=max(float(spec.trade_stops_level), 10.0),
                    reason=f"l0_crisis_flat:{rs.regime}:{rs.composite_stress_score}",
                )
            if halt_on_stress and rs.regime == "STRESS":
                return Signal(
                    direction=0,
                    stop_loss_points=max(float(spec.trade_stops_level), 10.0),
                    reason=f"l0_stress_flat:{rs.composite_stress_score}",
                )
            risk_scale = min(rs.global_position_scale, rs.bucket_scale)
            if risk_scale <= 0.0:
                return None

        # 2. 确定性唐奇安突破 + ATR 动态止损
        recent = history[-lookback - 1 : -1]
        cur = history[-1]
        high_ch = max(b.high for b in recent)
        low_ch = min(b.low for b in recent)

        trs: list[float] = []
        for i in range(-atr_period, 0):
            b_cur = history[i]
            b_prev = history[i - 1]
            tr = max(
                b_cur.high - b_cur.low,
                abs(b_cur.high - b_prev.close),
                abs(b_cur.low - b_prev.close),
            )
            trs.append(tr)
        atr = sum(trs) / len(trs)
        sl_points = max((atr * sl_atr_mult) / spec.point, float(spec.trade_stops_level) + 5.0)
        eff_risk = max(0.0005, base_risk * risk_scale)

        if cur.close > high_ch:
            return Signal(
                direction=1,
                stop_loss_points=round(sl_points, 1),
                take_profit_points=round(sl_points * 2.2, 1),
                risk_fraction=eff_risk,
                reason=f"donchian_long|regime={rs.regime if rs else 'NA'}|scale={risk_scale:.2f}",
            )
        if cur.close < low_ch:
            return Signal(
                direction=-1,
                stop_loss_points=round(sl_points, 1),
                take_profit_points=round(sl_points * 2.2, 1),
                risk_fraction=eff_risk,
                reason=f"donchian_short|regime={rs.regime if rs else 'NA'}|scale={risk_scale:.2f}",
            )
        return None
