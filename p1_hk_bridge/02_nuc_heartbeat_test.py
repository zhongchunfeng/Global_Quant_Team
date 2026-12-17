#!/usr/bin/env python3
"""P1 NUC 端测试脚本：向香港执行桥发送 HMAC 签名心跳与 K 线拉取验证。

用法:
  export HK_BRIDGE_URL="http://100.x.y.z:8700"
  export BRIDGE_HMAC_SECRET="与香港节点一致的密钥"
  python3 02_nuc_heartbeat_test.py
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import time
import urllib.request
from typing import Any


def signed_request(
    base_url: str,
    path: str,
    secret: bytes,
    method: str = "GET",
    body_obj: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ts = str(int(time.time()))
    raw = json.dumps(body_obj).encode("utf-8") if body_obj is not None else b""
    sig = hmac.new(secret, f"{ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()

    headers = {
        "X-Timestamp": ts,
        "X-Signature": sig,
    }
    if body_obj is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(
        f"{base_url.rstrip('/')}{path}",
        data=raw if body_obj is not None else None,
        headers=headers,
        method=method,
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    base_url = os.environ.get("HK_BRIDGE_URL", "").strip()
    secret = os.environ.get("BRIDGE_HMAC_SECRET", "").encode("utf-8")
    if not base_url or not secret:
        print("缺少 HK_BRIDGE_URL 或 BRIDGE_HMAC_SECRET", file=sys.stderr)
        return 2

    hb = signed_request(base_url, "/heartbeat", secret, method="POST", body_obj={"nuc_ts": int(time.time())})
    print("=== 心跳返回账户快照 ===")
    print(json.dumps(hb, indent=2, ensure_ascii=False))

    rates = signed_request(base_url, "/rates?symbol=XAUUSD-ECN&timeframe=M15&count=10", secret)
    print(f"\n=== XAUUSD-ECN M15 K 线拉取成功: {rates.get('count')} 根 ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
