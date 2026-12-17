#!/usr/bin/env python3
"""P1 只读探测脚本：在香港 WinServer2022 上探测 MT5 账户与 XAUUSD/NAS100 精确品种规格。"""

from __future__ import annotations

import json
import sys
from typing import Any

import MetaTrader5 as mt5


PATTERNS = ("*XAUUSD*", "*NAS100*", "*USTEC*", "*NDX*")


def collect_symbol_specs(pattern: str) -> list[dict[str, Any]]:
    """按通配符检索 MT5 品种并返回关键合约参数。"""
    symbols = mt5.symbols_get(group=pattern) or []
    results: list[dict[str, Any]] = []
    for sym in symbols:
        mt5.symbol_select(sym.name, True)
        tick = mt5.symbol_info_tick(sym.name)
        results.append(
            {
                "name": sym.name,
                "description": sym.description,
                "digits": sym.digits,
                "point": sym.point,
                "spread": sym.spread,
                "volume_min": sym.volume_min,
                "volume_max": sym.volume_max,
                "volume_step": sym.volume_step,
                "trade_contract_size": sym.trade_contract_size,
                "trade_tick_value": sym.trade_tick_value,
                "trade_tick_size": sym.trade_tick_size,
                "filling_mode": sym.filling_mode,
                "trade_stops_level": sym.trade_stops_level,
                "bid": tick.bid if tick else None,
                "ask": tick.ask if tick else None,
                "server_time": tick.time if tick else None,
            }
        )
    return results


def main() -> int:
    if not mt5.initialize():
        print(f"MT5 初始化失败: {mt5.last_error()}", file=sys.stderr)
        return 1

    try:
        account = mt5.account_info()
        terminal = mt5.terminal_info()
        report: dict[str, Any] = {
            "account": {
                "login": account.login if account else None,
                "server": account.server if account else None,
                "trade_mode": account.trade_mode if account else None,  # 0=Demo, 1=Contest, 2=Real
                "currency": account.currency if account else None,
                "balance": account.balance if account else None,
                "equity": account.equity if account else None,
                "leverage": account.leverage if account else None,
            },
            "terminal_connected": terminal.connected if terminal else False,
            "symbols": {},
        }
        for pat in PATTERNS:
            report["symbols"][pat] = collect_symbol_specs(pat)

        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
