#!/usr/bin/env python3
"""P3 策略标准 SDK（Mac 研发端与 NUC 断网沙箱共享，纯标准库实现）。

防作弊设计:
1. Bar 与 SymbolSpec 为不可变冻结对象，禁止策略原地篡改行情或合约规格。
2. on_bar 仅接收截至当前时刻 t 的历史切片 history（history[-1] 为当前已收盘柱），
   未来 K 线在物理内存中根本不存在，且撮合强制发生在 t+1 开盘价。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Sequence


@dataclass(frozen=True)
class Bar:
    """单根已收盘 K 线（时间升序，time 为 UTC Unix 秒）。"""

    time: int
    open: float
    high: float
    low: float
    close: float
    tick_volume: int
    spread: int


@dataclass(frozen=True)
class SymbolSpec:
    """从 quant_ops.symbol_registry 注入的真实券商合约规格。"""

    symbol: str
    digits: int
    point: float
    trade_contract_size: float
    trade_tick_value: float
    trade_tick_size: float
    volume_min: float
    volume_max: float
    volume_step: float
    trade_stops_level: int
    default_slippage_points: int
    max_lots_cap: float


@dataclass(frozen=True)
class Signal:
    """策略在 t 根收盘后发出的意图信号（将在 t+1 开盘执行）。"""

    direction: Literal[-1, 0, 1]  # 1=做多, -1=做空, 0=平仓空仓
    stop_loss_points: float       # 必填正数（>0 且 >= trade_stops_level），否则引擎直接拒单
    take_profit_points: float = 0.0
    risk_fraction: float = 0.005  # 单笔风险占净值比例，默认 0.5%
    reason: str = ""


class BaseStrategy:
    """所有 G2~G4 策略必须继承的基类。"""

    def __init__(self, params: dict | None = None) -> None:
        self.params: dict = dict(params or {})

    def on_bar(self, history: Sequence[Bar], spec: SymbolSpec) -> Signal | None:
        """基于历史切片 history（含当前已收盘柱 history[-1]）输出信号或 None（保持现状）。"""
        raise NotImplementedError("策略必须实现 on_bar(self, history, spec) 方法")
