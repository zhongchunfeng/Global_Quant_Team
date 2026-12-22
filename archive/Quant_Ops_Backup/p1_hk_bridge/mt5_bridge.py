#!/usr/bin/env python3
"""P1 香港 WinServer2022 只读 MT5 执行桥与 Dead-man Switch 守护服务。

安全与合规约束:
1. P1 阶段不提供任何下单/平仓接口，仅提供只读快照、K 线导出与签名心跳。
2. 所有敏感配置通过环境变量注入，严禁硬编码密钥。
3. 每次请求强制校验 HMAC-SHA256 签名与时间戳（±120 秒防重放）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
import time
import urllib.request
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from typing import Any

import MetaTrader5 as mt5
from fastapi import FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel

# --- 配置读取 ---
HMAC_SECRET = os.environ.get("BRIDGE_HMAC_SECRET", "").encode("utf-8")
FEISHU_WEBHOOK_URL = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
DEGRADED_AFTER_SEC = int(os.environ.get("DEGRADED_AFTER_SEC", "180"))   # 3 分钟
FROZEN_AFTER_SEC = int(os.environ.get("FROZEN_AFTER_SEC", "900"))       # 15 分钟
MAX_SKEW_SEC = int(os.environ.get("MAX_TIMESTAMP_SKEW_SEC", "120"))
LOG_DIR = os.environ.get("BRIDGE_LOG_DIR", "./logs")

# --- 结构化日志 ---
os.makedirs(LOG_DIR, exist_ok=True)
logger = logging.getLogger("hk_mt5_bridge")
logger.setLevel(logging.INFO)
_handler = RotatingFileHandler(
    os.path.join(LOG_DIR, "bridge.log"), maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
)
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
logger.addHandler(_handler)


class BridgeState:
    """线程安全的运行状态与 Dead-man Switch 状态机。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.last_nuc_heartbeat: float = time.time()
        self.state: str = "Normal"  # Normal | Degraded | Frozen
        self.frozen_alert_sent: bool = False
        self.manual_frozen: bool = False

    def record_heartbeat(self) -> str:
        with self._lock:
            self.last_nuc_heartbeat = time.time()
            if not self.manual_frozen and self.state != "Frozen":
                self.state = "Normal"
            return self.state

    def evaluate_deadman(self) -> tuple[str, float]:
        with self._lock:
            elapsed = time.time() - self.last_nuc_heartbeat
            if self.manual_frozen or self.state == "Frozen":
                self.state = "Frozen"
                return self.state, elapsed
            if elapsed >= FROZEN_AFTER_SEC:
                self.state = "Frozen"
            elif elapsed >= DEGRADED_AFTER_SEC:
                self.state = "Degraded"
            else:
                self.state = "Normal"
            return self.state, elapsed

    def mark_alert_sent(self) -> bool:
        with self._lock:
            if self.frozen_alert_sent:
                return False
            self.frozen_alert_sent = True
            return True

    def reset_manual(self) -> str:
        with self._lock:
            self.manual_frozen = False
            self.frozen_alert_sent = False
            self.last_nuc_heartbeat = time.time()
            self.state = "Normal"
            return self.state


bridge_state = BridgeState()
_stop_event = threading.Event()


def send_feishu_direct_alert(title: str, text: str) -> None:
    """NUC 失联时由香港节点直连飞书 Webhook 发送紧急告警。"""
    if not FEISHU_WEBHOOK_URL:
        logger.warning("FEISHU_WEBHOOK_URL 未配置，跳过告警: %s", title)
        return
    payload = {
        "msg_type": "text",
        "content": {"text": f"【香港MT5执行桥告警】{title}\n{text}"},
    }
    req = urllib.request.Request(
        FEISHU_WEBHOOK_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            logger.info("飞书直连告警发送完成: status=%s", resp.status)
    except Exception as exc:  # noqa: BLE001
        logger.error("飞书直连告警发送失败: %s", exc)


def _watchdog_loop() -> None:
    while not _stop_event.wait(15.0):
        state, elapsed = bridge_state.evaluate_deadman()
        if state == "Frozen" and bridge_state.mark_alert_sent():
            logger.critical("Dead-man Switch 触发 Frozen！已失联 %.1f 秒", elapsed)
            send_feishu_direct_alert(
                "NUC 心跳失联 -> Frozen",
                f"已超过 {elapsed:.0f} 秒未收到 NUC 心跳，已锁定禁止开新仓，请立即核查。",
            )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if not HMAC_SECRET:
        raise RuntimeError("必须设置环境变量 BRIDGE_HMAC_SECRET")
    if not mt5.initialize():
        raise RuntimeError(f"MT5 初始化失败: {mt5.last_error()}")
    logger.info("HK MT5 只读执行桥启动成功")
    t = threading.Thread(target=_watchdog_loop, daemon=True)
    t.start()
    try:
        yield
    finally:
        _stop_event.set()
        mt5.shutdown()
        logger.info("HK MT5 只读执行桥已关闭")


app = FastAPI(title="HK MT5 Read-Only Bridge (P1)", lifespan=lifespan)


def verify_hmac(body: bytes, x_timestamp: str | None, x_signature: str | None) -> None:
    """校验时间戳防重放与 HMAC-SHA256 签名。"""
    if not x_timestamp or not x_signature:
        raise HTTPException(status_code=401, detail="缺少签名头 X-Timestamp / X-Signature")
    try:
        ts = int(x_timestamp)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="X-Timestamp 格式错误") from exc

    if abs(time.time() - ts) > MAX_SKEW_SEC:
        raise HTTPException(status_code=401, detail="请求已过期（超过允许时钟偏差）")

    expected = hmac.new(HMAC_SECRET, f"{x_timestamp}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, x_signature):
        raise HTTPException(status_code=401, detail="HMAC 签名校验失败")


def get_account_snapshot() -> dict[str, Any]:
    """读取 MT5 账户净值、保证金与按 magic 汇总的持仓。"""
    acc = mt5.account_info()
    term = mt5.terminal_info()
    if acc is None:
        raise HTTPException(status_code=503, detail=f"MT5 账户读取失败: {mt5.last_error()}")

    positions = mt5.positions_get() or []
    by_magic: dict[int, list[dict[str, Any]]] = {}
    for pos in positions:
        by_magic.setdefault(pos.magic, []).append(
            {
                "ticket": pos.ticket,
                "symbol": pos.symbol,
                "type": "BUY" if pos.type == 0 else "SELL",
                "volume": pos.volume,
                "price_open": pos.price_open,
                "sl": pos.sl,
                "tp": pos.tp,
                "profit": pos.profit,
                "swap": pos.swap,
            }
        )

    state, elapsed = bridge_state.evaluate_deadman()
    return {
        "bridge_state": state,
        "seconds_since_last_heartbeat": round(elapsed, 1),
        "terminal_connected": term.connected if term else False,
        "login": acc.login,
        "trade_mode": acc.trade_mode,
        "balance": acc.balance,
        "equity": acc.equity,
        "margin": acc.margin,
        "margin_level": acc.margin_level,
        "positions_by_magic": by_magic,
        "ts": int(time.time()),
    }


class HeartbeatRequest(BaseModel):
    nuc_ts: int
    note: str = "ping"


@app.get("/health")
def health() -> dict[str, Any]:
    """无敏感信息的健康探针。"""
    state, elapsed = bridge_state.evaluate_deadman()
    term = mt5.terminal_info()
    return {
        "ok": bool(term and term.connected),
        "bridge_state": state,
        "seconds_since_last_heartbeat": round(elapsed, 1),
    }


@app.post("/heartbeat")
async def heartbeat(
    request: Request,
    x_timestamp: str | None = Header(default=None),
    x_signature: str | None = Header(default=None),
) -> dict[str, Any]:
    body = await request.body()
    verify_hmac(body, x_timestamp, x_signature)
    _ = HeartbeatRequest.model_validate_json(body)
    bridge_state.record_heartbeat()
    return get_account_snapshot()


@app.post("/admin/unfreeze")
async def unfreeze(
    request: Request,
    x_timestamp: str | None = Header(default=None),
    x_signature: str | None = Header(default=None),
) -> dict[str, str]:
    """人工确认后解除 Frozen 状态。"""
    body = await request.body()
    verify_hmac(body, x_timestamp, x_signature)
    new_state = bridge_state.reset_manual()
    logger.warning("收到人工签名指令，bridge_state 已重置为 %s", new_state)
    return {"bridge_state": new_state}


@app.get("/rates")
def read_rates(
    symbol: str = Query(..., description="MT5 精确品种名，如 XAUUSD-ECN"),
    timeframe: str = Query("M15", description="M1/M5/M15/H1/H4/D1"),
    count: int = Query(500, ge=10, le=5000),
    x_timestamp: str | None = Header(default=None),
    x_signature: str | None = Header(default=None),
) -> dict[str, Any]:
    """只读导出历史 K 线，确保回测与实盘同源。"""
    verify_hmac(b"", x_timestamp, x_signature)
    tf_map = {
        "M1": mt5.TIMEFRAME_M1,
        "M5": mt5.TIMEFRAME_M5,
        "M15": mt5.TIMEFRAME_M15,
        "H1": mt5.TIMEFRAME_H1,
        "H4": mt5.TIMEFRAME_H4,
        "D1": mt5.TIMEFRAME_D1,
    }
    if timeframe not in tf_map:
        raise HTTPException(status_code=400, detail=f"不支持的周期: {timeframe}")

    if not mt5.symbol_select(symbol, True):
        raise HTTPException(status_code=404, detail=f"品种不存在或不可用: {symbol}")

    rates = mt5.copy_rates_from_pos(symbol, tf_map[timeframe], 0, count)
    if rates is None:
        raise HTTPException(status_code=503, detail=f"读取 K 线失败: {mt5.last_error()}")

    rows = [
        {
            "time": int(r["time"]),
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
            "tick_volume": int(r["tick_volume"]),
            "spread": int(r["spread"]),
        }
        for r in rates
    ]
    return {"symbol": symbol, "timeframe": timeframe, "count": len(rows), "rates": rows}
