#!/usr/bin/env python3
"""P0 冒烟测试：验证 OpenAI 兼容接口的 Tool Calling 稳定性与结构化输出率。

用法示例:
  export SMOKE_BASE_URL="http://127.0.0.1:8888/v1"
  export SMOKE_API_KEY="你的oMLX_API_Key"
  export SMOKE_MODEL="Qwen4-35B-A3B-4bit"
  export SMOKE_ROUNDS="20"
  python3 04_smoke_test_tool_calling.py
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any


TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "submit_report",
            "description": "向 n8n 状态机提交策略研究或风控结论",
            "parameters": {
                "type": "object",
                "properties": {
                    "strategy_id": {"type": "string"},
                    "veto": {"type": "boolean"},
                    "sharpe_is": {"type": "number"},
                },
                "required": ["strategy_id", "veto", "sharpe_is"],
            },
        },
    }
]


def call_once(base_url: str, api_key: str, model: str) -> tuple[bool, str]:
    """执行单次 Tool Calling 请求并校验参数完整性。"""
    url = f"{base_url.rstrip('/')}/chat/completions"
    payload = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {
                "role": "user",
                "content": (
                    "请调用 submit_report 工具提交测试结果："
                    "strategy_id='XAU-TEST-01'，veto=false，sharpe_is=1.85。"
                    "必须使用工具调用，不要直接回复文本。"
                ),
            }
        ],
        "tools": TOOLS,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:200]}"
    except Exception as exc:  # noqa: BLE001
        return False, f"请求异常: {exc}"

    choices = body.get("choices", [])
    if not choices:
        return False, "返回无 choices"

    tool_calls = choices[0].get("message", {}).get("tool_calls") or []
    if not tool_calls:
        return False, "未触发 tool_calls"

    fn = tool_calls[0].get("function", {})
    if fn.get("name") != "submit_report":
        return False, f"工具名不匹配: {fn.get('name')}"

    try:
        args = json.loads(fn.get("arguments", "{}"))
    except json.JSONDecodeError as exc:
        return False, f"参数非合法 JSON: {exc}"

    if args.get("strategy_id") == "XAU-TEST-01" and isinstance(args.get("veto"), bool):
        return True, "OK"
    return False, f"参数值异常: {args}"


def main() -> int:
    base_url = os.environ.get("SMOKE_BASE_URL", "").strip()
    api_key = os.environ.get("SMOKE_API_KEY", "").strip()
    model = os.environ.get("SMOKE_MODEL", "").strip()
    rounds = int(os.environ.get("SMOKE_ROUNDS", "20"))

    if not base_url or not api_key or not model:
        print("缺少环境变量：SMOKE_BASE_URL / SMOKE_API_KEY / SMOKE_MODEL", file=sys.stderr)
        return 2

    passed = 0
    for idx in range(1, rounds + 1):
        ok, msg = call_once(base_url, api_key, model)
        if ok:
            passed += 1
        print(f"[{idx:02d}/{rounds:02d}] {'PASS' if ok else 'FAIL'} - {msg}")

    rate = passed / rounds * 100
    print(f"\n结果汇总: {passed}/{rounds} ({rate:.1f}%) | 验收标准 >= 95.0%")
    return 0 if rate >= 95.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
