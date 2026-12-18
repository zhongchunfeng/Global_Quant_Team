#!/usr/bin/env python3
"""NUC 宿主机只读签名中继服务 (nuc_bridge_relay)。

职责与安全边界:
1. 仅监听 Docker 网桥 (默认 172.17.0.1:8701)，供本地 n8n_app / quant_ops_console 容器调用。
2. 从受控环境变量读取 BRIDGE_HMAC_SECRET，密钥绝不进入 n8n 容器与工作流。
3. 硬编码严格白名单：仅转发只读端点 (/health, /heartbeat, /rates, /diagnose)
   及受控 MT5 IPC 重连端点 (/admin/reconnect-mt5，绝不开放下单或 unfreeze)。
4. 强制校验内网 Bearer Token（防同宿主机未授权容器误调）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler

BIND_HOST = os.environ.get("RELAY_BIND_HOST", "172.17.0.1")
BIND_PORT = int(os.environ.get("RELAY_PORT", "8701"))
HK_BRIDGE_URL = os.environ.get("HK_BRIDGE_URL", "http://100.84.210.46:8700").rstrip("/")
HMAC_SECRET = os.environ.get("BRIDGE_HMAC_SECRET", "").encode("utf-8")
RELAY_AUTH_TOKEN = os.environ.get("RELAY_AUTH_TOKEN", "").strip()
LOG_DIR = os.environ.get("RELAY_LOG_DIR", "/var/log/quant-bridge-relay")
ALLOWED_TIMEFRAMES = {"M1", "M5", "M15", "H1", "H4", "D1"}
SYMBOLS_QUERY_RE = re.compile(r"^[A-Za-z0-9._,-]{0,256}$")
ASSET_CLASSES_RE = re.compile(r"^[A-Z,]{0,64}$")

os.makedirs(LOG_DIR, exist_ok=True)
logger = logging.getLogger("nuc_bridge_relay")
logger.setLevel(logging.INFO)
_fh = RotatingFileHandler(
    os.path.join(LOG_DIR, "relay.log"), maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
)
_fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
logger.addHandler(_fh)
logger.addHandler(logging.StreamHandler(sys.stdout))


def sign_headers(body: bytes) -> dict[str, str]:
    """生成 HK 执行桥所需的 HMAC-SHA256 签名请求头。"""
    ts = str(int(time.time()))
    sig = hmac.new(HMAC_SECRET, f"{ts}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    return {"X-Timestamp": ts, "X-Signature": sig}


class RelayHandler(BaseHTTPRequestHandler):
    """只读白名单 HTTP 签名转发处理器。"""

    server_version = "QuantBridgeRelay/1.0"

    def log_message(self, format: str, *args: object) -> None:
        logger.info("%s - %s", self.client_address[0], format % args)

    def _send_json(self, code: int, payload: bytes | dict[str, object]) -> None:
        raw = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _verify_local_token(self) -> bool:
        if not RELAY_AUTH_TOKEN:
            return False
        auth = self.headers.get("Authorization", "")
        expected = f"Bearer {RELAY_AUTH_TOKEN}"
        return hmac.compare_digest(auth.encode("utf-8"), expected.encode("utf-8"))

    def _forward(self, method: str, target_path_and_query: str, body: bytes = b"") -> None:
        headers = sign_headers(body)
        if method == "POST":
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{HK_BRIDGE_URL}{target_path_and_query}",
            data=body if method == "POST" else None,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                self._send_json(resp.status, resp.read())
        except urllib.error.HTTPError as exc:
            err_body = exc.read()
            logger.warning("HK bridge HTTP %s: %s", exc.code, err_body.decode("utf-8", errors="replace"))
            self._send_json(exc.code, err_body or {"detail": str(exc)})
        except Exception as exc:
            logger.error("HK bridge unreachable: %s", exc)
            self._send_json(502, {"detail": f"HK bridge unreachable: {exc}"})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self._forward("GET", "/health")
            return

        if not self._verify_local_token():
            self._send_json(401, {"detail": "Unauthorized relay token"})
            return

        if parsed.path == "/rates":
            qs = urllib.parse.parse_qs(parsed.query)
            symbol = qs.get("symbol", [""])[0].strip()
            timeframe = qs.get("timeframe", ["M15"])[0].strip()
            count_raw = qs.get("count", ["100"])[0].strip()
            if not symbol or timeframe not in ALLOWED_TIMEFRAMES or not count_raw.isdigit():
                self._send_json(400, {"detail": "Invalid symbol, timeframe, or count"})
                return
            query = urllib.parse.urlencode({"symbol": symbol, "timeframe": timeframe, "count": count_raw})
            self._forward("GET", f"/rates?{query}")
            return

        if parsed.path == "/diagnose":
            qs = urllib.parse.parse_qs(parsed.query)
            symbols = qs.get("symbols", [""])[0].strip()
            if not SYMBOLS_QUERY_RE.match(symbols):
                self._send_json(400, {"detail": "Invalid symbols query parameter"})
                return
            suffix = f"?{urllib.parse.urlencode({'symbols': symbols})}" if symbols else ""
            self._forward("GET", f"/diagnose{suffix}")
            return

        if parsed.path == "/symbols/catalog":
            qs = urllib.parse.parse_qs(parsed.query)
            asset_classes = qs.get("asset_classes", [""])[0].strip().upper()
            if not ASSET_CLASSES_RE.match(asset_classes):
                self._send_json(400, {"detail": "Invalid asset_classes query parameter"})
                return
            suffix = f"?{urllib.parse.urlencode({'asset_classes': asset_classes})}" if asset_classes else ""
            self._forward("GET", f"/symbols/catalog{suffix}")
            return

        self._send_json(403, {"detail": "Path not allowed in P2 read-only relay"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if not self._verify_local_token():
            self._send_json(401, {"detail": "Unauthorized relay token"})
            return

        if parsed.path == "/heartbeat":
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(length) if length > 0 else b""
            if not raw_body.strip():
                raw_body = json.dumps({"nuc_ts": int(time.time()), "note": "n8n-wf07"}).encode("utf-8")
            self._forward("POST", "/heartbeat", raw_body)
            return

        if parsed.path == "/admin/reconnect-mt5":
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > 4096:
                self._send_json(413, {"detail": "Payload too large"})
                return
            raw_body = self.rfile.read(length) if length > 0 else b""
            if not raw_body.strip():
                raw_body = json.dumps({"reason": "nuc_relay", "force": False}).encode("utf-8")
            logger.warning("转发受控 MT5 IPC 重连指令 -> %s/admin/reconnect-mt5", HK_BRIDGE_URL)
            self._forward("POST", "/admin/reconnect-mt5", raw_body)
            return

        self._send_json(403, {"detail": "POST path not allowed in P2 read-only relay"})


def main() -> None:
    if len(HMAC_SECRET) < 32:
        logger.critical("BRIDGE_HMAC_SECRET 未设置或长度不足，拒绝启动")
        sys.exit(1)
    if len(RELAY_AUTH_TOKEN) < 16:
        logger.critical("RELAY_AUTH_TOKEN 未设置或长度不足，拒绝启动")
        sys.exit(1)

    server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), RelayHandler)
    logger.info("quant-bridge-relay listening on http://%s:%s -> %s", BIND_HOST, BIND_PORT, HK_BRIDGE_URL)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
