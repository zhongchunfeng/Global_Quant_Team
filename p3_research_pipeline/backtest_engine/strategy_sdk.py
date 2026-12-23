#!/usr/bin/env python3
"""P3 / P3.6 策略标准 SDK（Mac 研发端与 NUC 断网沙箱共享，纯标准库实现）。

防作弊设计:
1. Bar、SymbolSpec 与 GlobalRiskState 均为不可变冻结对象，禁止策略原地篡改行情、合约或宏观风险状态。
2. on_bar 仅接收截至当前时刻 t 的历史切片 history（history[-1] 为当前已收盘柱），
   未来 K 线在物理内存中根本不存在，且撮合强制发生在 t+1 开盘价。
3. self.risk_state 与 self.risk_history 严格由引擎按双指针校验 `release_time <= bar.time` 注入，
   且 IS 样本内阶段在数据库查询层已物理截断 OOS 风险历史，杜绝任何前视泄露。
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
    asset_class: str = "METAL"
    swap_long: float = 0.0
    swap_short: float = 0.0
    swap_mode: int = 0
    swap_rollover3days: int = 3


@dataclass(frozen=True)
class GlobalRiskState:
    """严格 PIT 无前视的 L0 全球系统性风险体制快照（标的无关）。"""

    ref_date: str
    release_time: int  # UTC Unix 秒，严格满足 release_time <= bar.time
    regime: Literal["NORMAL", "FRAGILE", "STRESS", "CRISIS"]
    composite_stress_score: float
    stress_slope_5d: float
    global_position_scale: float
    bucket_scale: float  # 按当前 spec.asset_class 自动映射的资产桶缩放系数
    spy_ewma_es_975_pct: float | None = None
    vix: float | None = None
    vix_term_ratio: float | None = None
    skew: float | None = None
    move: float | None = None
    hy_oas_pct: float | None = None
    fed_net_liq_bn: float | None = None
    fed_net_liq_4w_chg_pct: float | None = None
    absorption_ratio_pct: float | None = None
    absorption_ratio_zscore: float | None = None
    carry_unwind_score: float | None = None
    simm_squeeze_score: float | None = None


@dataclass(frozen=True)
class Signal:
    """策略在 t 根收盘后发出的意图信号（将在 t+1 开盘执行）。"""

    direction: Literal[-1, 0, 1]  # 1=做多, -1=做空, 0=平仓空仓
    stop_loss_points: float       # 必填正数（>0 且 >= trade_stops_level），否则引擎直接拒单
    take_profit_points: float = 0.0
    risk_fraction: float = 0.005  # 单笔风险占净值比例，默认 0.5%
    reason: str = ""


class BaseStrategy:
    """所有 G2~G4 策略必须继承的基类（向后 100% 兼容旧策略）。"""

    def __init__(self, params: dict | None = None) -> None:
        self.params: dict = dict(params or {})
        self.risk_state: GlobalRiskState | None = None
        self.risk_history: tuple[GlobalRiskState, ...] = ()

    def on_bar(self, history: Sequence[Bar], spec: SymbolSpec) -> Signal | None:
        """基于历史切片 history（含当前已收盘柱 history[-1]）及只读 self.risk_state 输出信号或 None。"""
        raise NotImplementedError("策略必须实现 on_bar(self, history, spec) 方法")
