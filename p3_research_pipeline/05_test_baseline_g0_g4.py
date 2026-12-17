#!/usr/bin/env python3
"""P3 Task 6: XAUUSD-ECN 合法基线策略全流程贯通演练 (G0 -> G1 -> G2 -> G3 -> WF-06 投委会)。

注意:
1. 先仅在样本内(IS :8702/evaluate/is)做基线可行性筛选，绝不触碰 OOS 调参。
2. 选定合法基线后，严格通过 WF-05 逐关推进 G0 -> G1 -> G2 -> G3。
3. G3 OOS 盲测通过后，自动触发 WF-06 四方对抗投委会评审并推送飞书请人类 CIO 终审。
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

BASELINE_CODE = """from strategy_sdk import BaseStrategy, Signal

class GoldDonchianBaseline(BaseStrategy):
    def on_bar(self, history, spec):
        lookback = int(self.params.get("lookback", 30))
        atr_period = int(self.params.get("atr_period", 14))
        sl_mult = float(self.params.get("sl_atr_mult", 2.5))
        tp_mult = float(self.params.get("tp_atr_mult", 5.0))
        need = max(lookback + 1, atr_period + 1)
        if len(history) < need:
            return None

        trs = []
        for i in range(-atr_period, 0):
            cur = history[i]
            prev = history[i - 1]
            trs.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))
        atr = sum(trs) / len(trs)
        atr_pts = atr / spec.point
        sl_pts = min(max(atr_pts * sl_mult, float(spec.trade_stops_level) * 2.0, 250.0), 4000.0)
        tp_pts = atr_pts * tp_mult

        prev_bars = history[-(lookback + 1):-1]
        cur_bar = history[-1]
        hh = max(b.high for b in prev_bars)
        ll = min(b.low for b in prev_bars)

        if cur_bar.close > hh:
            return Signal(direction=1, stop_loss_points=round(sl_pts, 1), take_profit_points=round(tp_pts, 1), risk_fraction=0.005, reason="breakout_long")
        if cur_bar.close < ll:
            return Signal(direction=-1, stop_loss_points=round(sl_pts, 1), take_profit_points=round(tp_pts, 1), risk_fraction=0.005, reason="breakout_short")
        return None
"""


def post_json(url: str, payload: dict[str, Any], token: str | None = None, timeout: int = 180) -> tuple[int, dict[str, Any]]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def load_backtest_token() -> str:
    env_file = "/etc/quant-bridge/backtest.env"
    if os.environ.get("BACKTEST_AUTH_TOKEN"):
        return os.environ["BACKTEST_AUTH_TOKEN"]
    if os.path.exists(env_file):
        for line in open(env_file, encoding="utf-8"):
            if line.startswith("BACKTEST_AUTH_TOKEN="):
                return line.split("=", 1)[1].strip()
    raise RuntimeError("请通过 sudo 运行或 export BACKTEST_AUTH_TOKEN")


def main() -> None:
    parser = argparse.ArgumentParser(description="P3 Task 6 XAUUSD-ECN 基线策略 G0->G4 全流程贯通")
    parser.add_argument("--n8n-url", default="http://127.0.0.1:5678")
    parser.add_argument("--backtest-url", default="http://172.17.0.1:8702")
    args = parser.parse_args()

    bt_token = load_backtest_token()
    candidates = [
        {"lookback": 24, "atr_period": 14, "sl_atr_mult": 2.0, "tp_atr_mult": 4.0},
        {"lookback": 48, "atr_period": 14, "sl_atr_mult": 2.5, "tp_atr_mult": 5.0},
        {"lookback": 72, "atr_period": 14, "sl_atr_mult": 2.5, "tp_atr_mult": 6.0},
        {"lookback": 96, "atr_period": 14, "sl_atr_mult": 2.5, "tp_atr_mult": 0.0},
    ]

    chosen_params = None
    best_is_sharpe = -999.0
    print("[1/4] 仅使用样本内(IS)数据评估候选参数 (XAUUSD-ECN H1)...")
    for p in candidates:
        code, res = post_json(f"{args.backtest_url}/evaluate/is", {
            "symbol": "XAUUSD-ECN", "timeframe": "H1", "strategy_source": BASELINE_CODE, "params": p
        }, token=bt_token)
        m = res.get("metrics") or {}
        print(f"  params={p} -> sharpe={m.get('sharpe_annual')}, trades={m.get('trades_count')}, dd={m.get('max_drawdown_pct')}%")
        if m.get("min_trades_met") and m.get("sharpe_annual", 0) > best_is_sharpe:
            best_is_sharpe = m["sharpe_annual"]
            chosen_params = p

    if not chosen_params or best_is_sharpe <= 0:
        raise RuntimeError("无 IS 正夏普基线参数，停止推进以免浪费 OOS")

    sid = f"xau_donchian_{int(time.time())}"
    print(f"\n[2/4] 选定基线参数 {chosen_params} (IS Sharpe={best_is_sharpe})，通过 WF-05 依次推进 {sid}: G0 -> G1 -> G2 -> G3...")
    for stage in ("G0", "G1", "G2", "G3"):
        code, res = post_json(f"{args.n8n_url}/webhook/wf05/advance", {
            "strategy_id": sid,
            "target_stage": stage,
            "symbol": "XAUUSD-ECN",
            "timeframe": "H1",
            "git_commit": "baseline-smoke-v1",
            "author": "quantdev",
            "strategy_source": BASELINE_CODE,
            "params": chosen_params,
        })
        print(f"  -> {stage}: HTTP {code}, ok={res.get('ok')}")
        if code != 200 or not res.get("ok"):
            print(f"❌ 止步于 {stage}: {json.dumps(res, ensure_ascii=False, indent=2)}")
            return

    oos_art = res.get("artifact", {})
    print(f"\n[3/4] ✅ {sid} 已通过 G3 OOS 盲测！OOS/IS={oos_art.get('oos_is_ratio')}, OOS Sharpe={oos_art.get('oos_metrics', {}).get('sharpe_annual')}")

    report_text = (
        f"策略 {sid} 为 XAUUSD-ECN H1 周期 Donchian {chosen_params['lookback']} 根通道突破趋势跟踪策略。"
        f"收益来源为黄金日内波段动量溢价；入场采用 T 根收盘突破前 {chosen_params['lookback']} 根高低点、"
        f"T+1 开盘撮合；遇反向突破信号提前平仓(reverse)，否则由 {chosen_params['sl_atr_mult']} 倍 ATR(14) 止损（上限 4000 points）"
        f"/ {chosen_params['tp_atr_mult']} 倍 ATR 止盈出场；"
        f"单笔风险严格控制在净值 0.5% 并按 0.01 手取整。IS 夏普 {oos_art.get('is_metrics', {}).get('sharpe_annual')}，"
        f"OOS 夏普 {oos_art.get('oos_metrics', {}).get('sharpe_annual')}。"
    )

    print("[4/4] 触发 WF-06 投委会四方对抗评审（预计 2~4 分钟，请耐心等待）...")
    code_ic, res_ic = post_json(f"{args.n8n_url}/webhook/wf06/ic-review", {
        "strategy_id": sid,
        "git_commit": "baseline-smoke-v1",
        "symbol": "XAUUSD-ECN",
        "timeframe": "H1",
        "report_text": report_text,
        "is_metrics": oos_art.get("is_metrics"),
        "oos_metrics": oos_art.get("oos_metrics"),
        "oos_is_ratio": oos_art.get("oos_is_ratio"),
    }, timeout=600)
    print(f"\n=== WF-06 投委会决议 (HTTP {code_ic}) ===")
    summary_keys = ("strategy_id", "git_commit", "approved_for_human_cio", "risk_veto", "compliant", "feishu_text")
    compact = {k: res_ic[k] for k in summary_keys if k in res_ic}
    if compact:
        compact["minutes_len"] = {k: len(str(v)) for k, v in (res_ic.get("minutes") or {}).items()}
        print(json.dumps(compact, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(res_ic, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
