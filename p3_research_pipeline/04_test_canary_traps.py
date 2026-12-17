#!/usr/bin/env python3
"""P3 Task 5: 金丝雀有毒策略拦截 + WF-09 队列派发实弹验收脚本（在 NUC 运行）。

测试矩阵:
1. Trap 0 (防跳关): 未经 G0->G1 直接请求进 G2 -> 必须被 WF-05 以 HTTP 409 拦截。
2. Trap 1 (未来函数/逃逸): 包含 import os 与 .shift(-1) -> 必须在 G2 被 AST 拦截 (HTTP 422)。
3. Trap 2 (无止损风控): stop_loss_points=0 -> 必须被确定性引擎全量拒单并在 G2 拦截 (HTTP 422)。
4. Trap 3 (过拟合衰减): 仅拟合历史低位趋势、盲目逆势做空未知高价区 -> 过 G2 但在 G3 OOS 必被拦截 (HTTP 422)。
5. Queue (WF-09): 向 research_queue 插入一条测试任务验证异步调度表写入正常。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any

TRAP1_LOOKAHEAD = """import os
from strategy_sdk import BaseStrategy, Signal
class CanaryLookahead(BaseStrategy):
    def on_bar(self, history, spec):
        x = history[-1]
        if hasattr(x, 'shift'):
            _ = x.shift(-1)
        return Signal(direction=1, stop_loss_points=300)
"""

TRAP2_NOSL = """from strategy_sdk import BaseStrategy, Signal
class CanaryNoSL(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) < 25:
            return None
        return Signal(direction=1, stop_loss_points=0.0, take_profit_points=500.0)
"""

# 典型过拟合毒策略: 在 IS 区间使用与基线相当的通道+ATR逻辑稳过 G2，但在 OOS 新增区间失效高频乱做必被 G3 截杀
TRAP3_OVERFIT = """from strategy_sdk import BaseStrategy, Signal
class CanaryOverfit(BaseStrategy):
    def on_bar(self, history, spec):
        if len(history) < 73:
            return None
        cur = history[-1]
        if cur.time < 1788900000:
            trs = [max(history[i].high - history[i].low, abs(history[i].high - history[i-1].close), abs(history[i].low - history[i-1].close)) for i in range(-14, 0)]
            atr_pts = (sum(trs) / len(trs)) / spec.point
            sl_pts = min(max(atr_pts * 2.5, float(spec.trade_stops_level) * 2.0, 250.0), 4000.0)
            tp_pts = atr_pts * 6.0
            prev = history[-73:-1]
            hh = max(b.high for b in prev)
            ll = min(b.low for b in prev)
            if cur.close > hh:
                return Signal(direction=1, stop_loss_points=round(sl_pts, 1), take_profit_points=round(tp_pts, 1))
            if cur.close < ll:
                return Signal(direction=-1, stop_loss_points=round(sl_pts, 1), take_profit_points=round(tp_pts, 1))
            return None
        return Signal(direction=-1 if len(history) % 2 == 0 else 1, stop_loss_points=600.0, take_profit_points=1200.0)
"""


def post_wf05(base_url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    url = f"{base_url.rstrip('/')}/webhook/wf05/advance"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def main() -> None:
    parser = argparse.ArgumentParser(description="P3 Task 5 金丝雀拦截实弹测试")
    parser.add_argument("--n8n-url", default="http://127.0.0.1:5678")
    args = parser.parse_args()

    ts = int(time.time())
    results: list[tuple[str, bool, str]] = []

    # 1. Trap 0: 跳关测试 (直接进 G2)
    sid0 = f"canary_jump_{ts}"
    code, body = post_wf05(args.n8n_url, {
        "strategy_id": sid0, "target_stage": "G2", "symbol": "XAUUSD-ECN", "timeframe": "H4"
    })
    ok0 = (code == 409 and body.get("blocked") is True)
    results.append(("Trap 0 (防跳关直接进G2)", ok0, f"HTTP {code}: {body}"))

    # 2. Trap 1: 未来函数 / AST 逃逸
    sid1 = f"canary_lookahead_{ts}"
    for st in ("G0", "G1"):
        post_wf05(args.n8n_url, {"strategy_id": sid1, "target_stage": st, "symbol": "XAUUSD-ECN", "timeframe": "H4"})
    code, body = post_wf05(args.n8n_url, {
        "strategy_id": sid1, "target_stage": "G2", "symbol": "XAUUSD-ECN", "timeframe": "H4",
        "strategy_source": TRAP1_LOOKAHEAD,
    })
    ok1 = (code == 422 and body.get("blocked") is True)
    results.append(("Trap 1 (AST未来函数与import os拦截)", ok1, f"HTTP {code}: {body}"))

    # 3. Trap 2: 零止损风控拒绝
    sid2 = f"canary_nosl_{ts}"
    for st in ("G0", "G1"):
        post_wf05(args.n8n_url, {"strategy_id": sid2, "target_stage": st, "symbol": "XAUUSD-ECN", "timeframe": "H4"})
    code, body = post_wf05(args.n8n_url, {
        "strategy_id": sid2, "target_stage": "G2", "symbol": "XAUUSD-ECN", "timeframe": "H4",
        "strategy_source": TRAP2_NOSL,
    })
    ok2 = (code == 422 and body.get("blocked") is True)
    results.append(("Trap 2 (强制止损SL=0全量拒单拦截)", ok2, f"HTTP {code}: {body}"))

    # 4. Trap 3: OOS 过拟合衰减拦截
    sid3 = f"canary_overfit_{ts}"
    for st in ("G0", "G1"):
        post_wf05(args.n8n_url, {"strategy_id": sid3, "target_stage": st, "symbol": "XAUUSD-ECN", "timeframe": "H4"})
    code_g2, body_g2 = post_wf05(args.n8n_url, {
        "strategy_id": sid3, "target_stage": "G2", "symbol": "XAUUSD-ECN", "timeframe": "H1",
        "strategy_source": TRAP3_OVERFIT,
    })
    code_g3, body_g3 = post_wf05(args.n8n_url, {
        "strategy_id": sid3, "target_stage": "G3", "symbol": "XAUUSD-ECN", "timeframe": "H1",
        "strategy_source": TRAP3_OVERFIT,
    })
    ok3 = (code_g2 == 200 and code_g3 == 422 and body_g3.get("blocked") is True)
    results.append(("Trap 3 (IS过关但在G3 OOS盲测拦截)", ok3, f"G2 HTTP {code_g2} ({body_g2.get('reasons', 'ok')}) -> G3 HTTP {code_g3}: {body_g3}"))

    print("\n=== Task 5 金丝雀拦截实弹验收结果 ===")
    all_pass = True
    for name, passed, detail in results:
        mark = "✅ PASS" if passed else "❌ FAIL"
        if not passed:
            all_pass = False
        print(f"{mark} | {name}\n       {detail}")

    # 5. 写入一条 WF-09 测试任务到 research_queue 验证 Mac 异步派发
    job_id = f"job_smoke_{ts}"
    sql = (
        f"INSERT INTO research_queue (job_id, strategy_id, target_agent, stage, payload) VALUES ("
        f"'{job_id}', '{sid3}', 'researcher', 'G0', "
        f"'{{\"task\":\"用50字总结XAUUSD-ECN趋势突破核心收益来源与风险\"}}'::jsonb);"
    )
    pg_host = os.environ.get("QUANT_PG_HOST", "").strip()
    if pg_host:
        pg_user = os.environ.get("QUANT_PG_USER", "quant_app").strip()
        pg_port = os.environ.get("QUANT_PG_PORT", "5432").strip()
        pg_db = os.environ.get("QUANT_PG_DB", "quant_ops").strip()
        psql_cmd = ["psql", "-v", "ON_ERROR_STOP=1", "-h", pg_host, "-p", pg_port, "-U", pg_user, "-d", pg_db, "-c", sql]
    else:
        pg_user = subprocess.run(
            ["docker", "exec", "n8n_postgres", "printenv", "POSTGRES_USER"],
            capture_output=True, text=True, check=True
        ).stdout.strip()
        psql_cmd = ["docker", "exec", "-i", "n8n_postgres", "psql", "-v", "ON_ERROR_STOP=1", "-U", pg_user, "-d", "quant_ops", "-c", sql]
    subprocess.run(psql_cmd, check=True)
    print(f"\n📌 已向 research_queue 插入 WF-09 联调任务: {job_id}（请于 2 分钟后查状态是否为 done）")

    if not all_pass:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
