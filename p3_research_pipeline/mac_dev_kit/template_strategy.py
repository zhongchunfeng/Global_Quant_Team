#!/usr/bin/env python3
"""Mac 研发端标准策略模板（放到 Gitea quant-strategies 仓库 strategies/<strategy_id>/strategy.py）。"""

from __future__ import annotations

from typing import Sequence

from strategy_sdk import Bar, BaseStrategy, Signal, SymbolSpec


class TemplateVolatilityTrendStrategy(BaseStrategy):
    """基于海龟通道突破 + ATR 止损的合法基线模板（零未来函数、严格 T+1 成交）。"""

    def on_bar(self, history: Sequence[Bar], spec: SymbolSpec) -> Signal | None:
        lookback = int(self.params.get("lookback", 20))
        atr_period = int(self.params.get("atr_period", 14))
        sl_atr_mult = float(self.params.get("sl_atr_mult", 2.0))
        tp_atr_mult = float(self.params.get("tp_atr_mult", 4.0))

        need = max(lookback + 1, atr_period + 1)
        if len(history) < need:
            return None

        # 仅使用已收盘历史 K 线计算 ATR 与突破通道（不含未发生未来柱）
        trs: list[float] = []
        for i in range(-atr_period, 0):
            cur = history[i]
            prev = history[i - 1]
            tr = max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close))
            trs.append(tr)
        atr = sum(trs) / len(trs)
        atr_points = atr / spec.point
        sl_points = max(atr_points * sl_atr_mult, float(spec.trade_stops_level) * 2.0, 200.0)
        tp_points = atr_points * tp_atr_mult

        prev_bars = history[-(lookback + 1) : -1]
        cur_bar = history[-1]
        highest_high = max(b.high for b in prev_bars)
        lowest_low = min(b.low for b in prev_bars)

        if cur_bar.close > highest_high:
            return Signal(
                direction=1,
                stop_loss_points=round(sl_points, 1),
                take_profit_points=round(tp_points, 1),
                risk_fraction=0.005,
                reason="donchian_breakout_long",
            )
        if cur_bar.close < lowest_low:
            return Signal(
                direction=-1,
                stop_loss_points=round(sl_points, 1),
                take_profit_points=round(tp_points, 1),
                risk_fraction=0.005,
                reason="donchian_breakout_short",
            )
        return None
