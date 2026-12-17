#!/usr/bin/env python3
"""Mac 端本地 IS（样本内）离线研发与验证脚本。

职责与物理边界:
1. 通过 NUC :8702/data/is_bars 只拉取前 70% IS 样本（物理无法触及后 30% OOS）。
2. 先执行 AST 静态检查，再调用本地或断网 Docker 容器跑通 IS 回测。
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
    qs = urllib.parse.urlencode({"symbol": symbol, "timeframe": timeframe})
    req = urllib.request.Request(
        f"{backtest_url.rstrip('/')}/data/is_bars?{qs}",
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(description="Mac 本地 IS 样本内策略验证")
    parser.add_argument("--strategy", required=True, help="策略文件路径 (.py)")
    parser.add_argument("--symbol", default="XAUUSD-ECN")
    parser.add_argument("--timeframe", default="H4")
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

    print(f"正在拉取 {args.symbol} [{args.timeframe}] 样本内(IS)数据...")
    data = fetch_is_data(args.backtest_url, token, args.symbol, args.timeframe)
    print(f"已获取 {data['count']} 根 IS K 线（{data['split_note']}），正在断网沙箱运行...")

    res = execute_in_sandbox(
        strategy_source=source,
        spec=data["spec"],
        bars=data["bars"],
        initial_equity=10000.0,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
