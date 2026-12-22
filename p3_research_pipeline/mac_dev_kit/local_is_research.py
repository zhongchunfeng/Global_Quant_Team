#!/usr/bin/env python3
"""Mac 端本地 IS（样本内）离线研发与 L0 全球风险过滤 A/B 验证脚本。

职责与物理边界:
1. 通过 NUC :8702/data/is_bars 只拉取前 70% IS 样本及物理截断至 IS 截止时刻的 L0 风险历史（无法触及后 30% OOS）。
2. 先执行 AST 静态检查，再调用断网沙箱（Mac 无 Docker 时自动安全回退本地纯标准库隔离执行）跑通 IS 回测。
3. 支持 --l0-gate compare，一键输出“裸策略 vs 叠加 L0 全球风险总闸”的 A/B 对比与四档体制绩效拆解。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request

ENGINE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backtest_engine"))
sys.path.insert(0, ENGINE_DIR)

from ast_auditor import audit_strategy_source  # noqa: E402
from sandbox_runner import execute_in_sandbox  # noqa: E402


def fetch_is_data(backtest_url: str, token: str, symbol: str, timeframe: str) -> dict:
    qs = urllib.parse.urlencode({"symbol": symbol, "timeframe": timeframe, "include_risk": "1"})
    req = urllib.request.Request(
        f"{backtest_url.rstrip('/')}/data/is_bars?{qs}",
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(description="Mac 本地 IS 样本内策略与 L0 风险过滤 A/B 验证")
    parser.add_argument("--strategy", required=True, help="策略文件路径 (.py)")
    parser.add_argument("--symbol", default="XAUUSD-ECN")
    parser.add_argument("--timeframe", default="H4")
    parser.add_argument(
        "--l0-gate",
        choices=["off", "scale_only", "scale_and_halt_crisis", "halt_stress_and_crisis", "compare"],
        default="compare",
        help="L0 全球风险过滤模式（compare=自动对比裸策略与 scale_and_halt_crisis）",
    )
    parser.add_argument("--backtest-url", default=os.environ.get("NUC_BACKTEST_URL", "http://127.0.0.1:8702"))
    args = parser.parse_args()

    token = os.environ.get("BACKTEST_AUTH_TOKEN", "").strip()
    if not token:
        print("错误: 请先 export BACKTEST_AUTH_TOKEN=<NUC backtest.env 中的 Token>", file=sys.stderr)
        sys.exit(1)

    with open(args.strategy, encoding="utf-8") as fh:
        source = fh.read()

    ok, violations = audit_strategy_source(source)
    if not ok:
        print("AST 静态审计未通过:", json.dumps(violations, ensure_ascii=False, indent=2), file=sys.stderr)
        sys.exit(2)

    print(f"正在拉取 {args.symbol} [{args.timeframe}] 样本内(IS) K 线与 PIT 全球风险历史...")
    data = fetch_is_data(args.backtest_url, token, args.symbol, args.timeframe)
    risk_hist = data.get("risk_history") or []
    print(f"已获取 {data['count']} 根 IS K 线 + {len(risk_hist)} 条 PIT L0 风险记录（{data['split_note']}）")

    if args.l0_gate == "compare":
        base_res = execute_in_sandbox(
            strategy_source=source,
            spec=data["spec"],
            bars=data["bars"],
            initial_equity=10000.0,
            risk_history=risk_hist,
            l0_risk_gate_mode="off",
            allow_local_fallback=True,
        )
        l0_res = execute_in_sandbox(
            strategy_source=source,
            spec=data["spec"],
            bars=data["bars"],
            initial_equity=10000.0,
            risk_history=risk_hist,
            l0_risk_gate_mode="scale_and_halt_crisis",
            allow_local_fallback=True,
        )
        print(json.dumps({"baseline_off": base_res, "l0_scale_and_halt_crisis": l0_res}, ensure_ascii=False, indent=2))
    else:
        res = execute_in_sandbox(
            strategy_source=source,
            spec=data["spec"],
            bars=data["bars"],
            initial_equity=10000.0,
            risk_history=risk_hist,
            l0_risk_gate_mode=args.l0_gate,
            allow_local_fallback=True,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
