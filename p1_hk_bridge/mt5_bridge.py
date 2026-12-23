#!/usr/bin/env python3
"""P1 香港 WinServer2022 只读 MT5 执行桥与 Dead-man Switch 守护服务。

安全与合规约束:
1. P1 阶段不提供任何下单/平仓接口，仅提供只读快照、K 线导出与签名心跳。
2. 所有敏感配置通过环境变量注入，严禁硬编码密钥。
3. 每次请求强制校验 HMAC-SHA256 签名与时间戳（±120 秒防重放）。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.request
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal, ROUND_FLOOR
from logging.handlers import RotatingFileHandler
from typing import Any

import MetaTrader5 as mt5
from fastapi import FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel

_BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)
import exec_risk_guard  # noqa: E402

# --- 配置读取 ---
HMAC_SECRET = os.environ.get("BRIDGE_HMAC_SECRET", "").encode("utf-8")
EXECUTION_ENABLED = os.environ.get("BRIDGE_EXECUTION_ENABLED", "false").strip() == "true"
EXEC_HMAC_SECRET = os.environ.get("BRIDGE_EXEC_HMAC_SECRET", "").encode("utf-8")
EXEC_MAX_SKEW_SEC = int(os.environ.get("BRIDGE_EXEC_MAX_SKEW_SEC", "60"))
EXEC_ALLOWED_LOGIN = int(os.environ.get("BRIDGE_ALLOWED_LOGIN", "1404139"))
EXEC_ALLOWED_IPS = {
    ip.strip() for ip in os.environ.get("BRIDGE_EXEC_ALLOWED_IPS", "100.75.93.73").split(",") if ip.strip()
}
FEISHU_WEBHOOK_URL = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
DEGRADED_AFTER_SEC = int(os.environ.get("DEGRADED_AFTER_SEC", "180"))   # 3 分钟
FROZEN_AFTER_SEC = int(os.environ.get("FROZEN_AFTER_SEC", "900"))       # 15 分钟
MAX_SKEW_SEC = int(os.environ.get("MAX_TIMESTAMP_SKEW_SEC", "120"))
LOG_DIR = os.environ.get("BRIDGE_LOG_DIR", "./logs")
EXEC_DB_PATH = os.environ.get("BRIDGE_EXEC_DB_PATH", os.path.join(LOG_DIR, "bridge_exec.db"))
L3_SL_GUARD_TIMEOUT_SEC = float(os.environ.get("L3_SL_GUARD_TIMEOUT_SEC", "3.0"))
L3_SL_RETRY_DELAY_SEC = float(os.environ.get("L3_SL_RETRY_DELAY_SEC", "0.5"))
MARGIN_DELEVERAGE_RECHECK_SEC = float(os.environ.get("MARGIN_DELEVERAGE_RECHECK_SEC", "2.0"))
MT5_TERMINAL_PATH = os.environ.get("MT5_TERMINAL_PATH", "").strip()
MT5_RECONNECT_COOLDOWN_SEC = max(5, int(os.environ.get("MT5_RECONNECT_COOLDOWN_SEC", "15")))
DEFAULT_DIAG_SYMBOLS = [
    s.strip() for s in os.environ.get("DEFAULT_DIAG_SYMBOLS", "XAUUSD-ECN,NAS100.").split(",") if s.strip()
]
IPC_ERROR_CODES = {-10001, -10004, -10005}
SYMBOL_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
ASSET_CLASSES_RE = re.compile(r"^[A-Z,]{0,64}$")
VALID_ASSET_CLASSES = {"FX", "METAL", "INDEX", "ENERGY", "CRYPTO", "OTHER"}
DEFAULT_CATALOG_ASSET_CLASSES = {"FX", "METAL", "INDEX", "ENERGY"}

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

    def force_freeze(self, reason: str) -> str:
        """强制冻结执行桥，须人工调用解锁后方可恢复新开仓。"""
        with self._lock:
            self.manual_frozen = True
            self.state = "Frozen"
            logger.critical("执行桥已强制冻结: reason=%s", reason)
            return self.state

    def reset_manual(self) -> str:
        with self._lock:
            self.manual_frozen = False
            self.frozen_alert_sent = False
            self.last_nuc_heartbeat = time.time()
            self.state = "Normal"
            return self.state


bridge_state = BridgeState()
exec_ledger = exec_risk_guard.ExecLedgerDB(EXEC_DB_PATH)
risk_guard = exec_risk_guard.L1RiskGuard(exec_ledger)
_stop_event = threading.Event()


def _mt5_last_error_info() -> dict[str, Any]:
    """统一格式化 mt5.last_error() 为结构化字典。"""
    raw = mt5.last_error()
    if isinstance(raw, tuple) and len(raw) >= 2:
        return {"code": int(raw[0]), "message": str(raw[1])}
    return {"code": 0, "message": str(raw)}


def _is_ipc_disconnected() -> tuple[bool, Any, dict[str, Any]]:
    """探测当前 MT5 IPC 通道是否断开。"""
    term = mt5.terminal_info()
    err = _mt5_last_error_info()
    ipc_broken = term is None or err["code"] in IPC_ERROR_CODES
    return ipc_broken, term, err


def _init_mt5_sdk() -> bool:
    """仅调用官方 MetaTrader5 SDK 初始化，零外部 Shell 执行。"""
    if MT5_TERMINAL_PATH:
        return bool(mt5.initialize(path=MT5_TERMINAL_PATH))
    return bool(mt5.initialize())


class MT5ReconnectGuard:
    """线程安全的 MT5 IPC 受控重连守护器（带防风暴冷却）。"""

    def __init__(self, cooldown_sec: int) -> None:
        self._lock = threading.Lock()
        self._cooldown_sec = cooldown_sec
        self._last_attempt_ts: float = 0.0
        self.reconnect_count: int = 0
        self.last_result: dict[str, Any] = {}

    def reconnect(self, reason: str, force: bool = False) -> dict[str, Any]:
        """串行执行 MT5 shutdown + initialize，绝不修改 Dead-man Switch Frozen 锁。"""
        with self._lock:
            now = time.time()
            min_gap = 5.0 if force else float(self._cooldown_sec)
            elapsed = now - self._last_attempt_ts
            if self._last_attempt_ts > 0 and elapsed < min_gap:
                remaining = round(min_gap - elapsed, 1)
                logger.info("MT5 重连处于冷却期 (reason=%s, remaining=%ss)", reason, remaining)
                return {
                    "attempted": False,
                    "reconnected": False,
                    "skipped_cooldown": True,
                    "cooldown_remaining_sec": remaining,
                    "reason": reason,
                    "last_error": _mt5_last_error_info(),
                }

            self._last_attempt_ts = now
            self.reconnect_count += 1
            logger.warning("开始受控 MT5 IPC 重连 #%d (reason=%s)", self.reconnect_count, reason)
            try:
                mt5.shutdown()
            except Exception as exc:  # noqa: BLE001
                logger.warning("mt5.shutdown() 异常忽略: %s", exc)

            ok = _init_mt5_sdk()
            err = _mt5_last_error_info()
            term = mt5.terminal_info() if ok else None
            acc = mt5.account_info() if ok else None
            result = {
                "attempted": True,
                "reconnected": bool(ok and term is not None),
                "skipped_cooldown": False,
                "cooldown_remaining_sec": 0.0,
                "reason": reason,
                "attempt_seq": self.reconnect_count,
                "terminal_connected": bool(term and term.connected),
                "account_login": acc.login if acc else None,
                "last_error": err,
                "ts": int(time.time()),
            }
            self.last_result = result
            if result["reconnected"]:
                logger.info(
                    "MT5 IPC 重连成功 #%d (connected=%s, login=%s)",
                    self.reconnect_count,
                    result["terminal_connected"],
                    result["account_login"],
                )
            else:
                logger.error("MT5 IPC 重连失败 #%d: %s", self.reconnect_count, err)
            return result


reconnect_guard = MT5ReconnectGuard(cooldown_sec=MT5_RECONNECT_COOLDOWN_SEC)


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
        if EXECUTION_ENABLED:
            try:
                check_and_run_margin_deleveraging()
            except Exception as exc:  # noqa: BLE001
                logger.error("保证金强减巡检异常: %s", exc)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    if not HMAC_SECRET:
        raise RuntimeError("必须设置环境变量 BRIDGE_HMAC_SECRET")
    if EXECUTION_ENABLED:
        if not EXEC_HMAC_SECRET:
            raise RuntimeError("执行模式启用时必须设置独立环境变量 BRIDGE_EXEC_HMAC_SECRET")
        if hmac.compare_digest(EXEC_HMAC_SECRET, HMAC_SECRET):
            raise RuntimeError("严禁复用只读密钥 BRIDGE_HMAC_SECRET 作为执行写密钥 BRIDGE_EXEC_HMAC_SECRET")
        # 启动期提前 Fail-Fast 校验 tzdata，只读模式下不触发以免拖垮行情桥。
        exec_risk_guard.get_ny_tz()
    if not _init_mt5_sdk():
        raise RuntimeError(f"MT5 初始化失败: {mt5.last_error()}")
    logger.info("HK MT5 执行桥启动成功 (execution_enabled=%s)", EXECUTION_ENABLED)
    t = threading.Thread(target=_watchdog_loop, daemon=True)
    t.start()
    try:
        yield
    finally:
        _stop_event.set()
        exec_ledger.close()
        mt5.shutdown()
        logger.info("HK MT5 执行桥已关闭")


app = FastAPI(title="HK MT5 Read-Only Bridge (P1.1 Self-Heal)", lifespan=lifespan)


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
    """读取 MT5 账户净值、保证金与按 magic 汇总的持仓（IPC 断线时尝试冷却自愈一次）。"""
    acc = mt5.account_info()
    term = mt5.terminal_info()
    if acc is None or term is None:
        err = _mt5_last_error_info()
        if term is None or err["code"] in IPC_ERROR_CODES:
            rec = reconnect_guard.reconnect(reason="heartbeat_ipc_lost", force=False)
            if rec.get("reconnected"):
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


def build_mt5_diagnostics(symbols: list[str]) -> dict[str, Any]:
    """分层收集 Bridge、MT5 IPC、券商连接态与品种报价状态，产出确定性根因枚举。"""
    state, elapsed = bridge_state.evaluate_deadman()
    ipc_broken, term, last_err = _is_ipc_disconnected()
    acc = None if ipc_broken else mt5.account_info()
    if not ipc_broken and acc is None:
        last_err = _mt5_last_error_info()

    symbol_checks: list[dict[str, Any]] = []
    missing_symbols: list[str] = []
    if not ipc_broken:
        for sym in symbols:
            info = mt5.symbol_info(sym)
            selected = bool(mt5.symbol_select(sym, True)) if info is not None else False
            latest_bar_ts: int | None = None
            if selected:
                rates = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_M15, 0, 1)
                if rates is not None and len(rates) > 0:
                    latest_bar_ts = int(rates[0]["time"])
            ok_sym = bool(info is not None and selected)
            if not ok_sym:
                missing_symbols.append(sym)
            symbol_checks.append(
                {
                    "symbol": sym,
                    "exists": info is not None,
                    "selected": selected,
                    "latest_m15_bar_ts": latest_bar_ts,
                }
            )

    # 根因判定遵循故障优先级：IPC 断线 > 券商离线 > 账户不可读 > 品种缺失 > Dead-man Frozen > OK
    if ipc_broken:
        root_cause = "MT5_IPC_DISCONNECTED"
        remediation = "MT5 桌面端退出、重启或 IPC 管道失效；可执行 /admin/reconnect-mt5 自愈，若持续失败请登录 HK 检查 MT5 客户端。"
    elif not bool(term and term.connected):
        root_cause = "MT5_TERMINAL_OFFLINE"
        remediation = "MT5 客户端进程存在但未连接券商服务器，请核查 HK 网络或券商账号登录状态。"
    elif acc is None:
        root_cause = "MT5_ACCOUNT_UNAVAILABLE"
        remediation = "MT5 终端已启动但无法读取账户信息，请核查 Demo 账号 1404139 是否掉线或到期。"
    elif missing_symbols:
        root_cause = "SYMBOL_NOT_FOUND"
        remediation = f"MT5 市场报价缺少品种 {', '.join(missing_symbols)}，请核对品种后缀。"
    elif state == "Frozen":
        root_cause = "BRIDGE_FROZEN"
        remediation = "Dead-man Switch 处于 Frozen 锁仓保护态，请人工确认后显式调用 /admin/unfreeze。"
    else:
        root_cause = "OK"
        remediation = "全链路健康，无需干预。"

    return {
        "ok": root_cause == "OK",
        "root_cause": root_cause,
        "remediation": remediation,
        "bridge_state": state,
        "seconds_since_last_heartbeat": round(elapsed, 1),
        "mt5_ipc_ok": not ipc_broken,
        "terminal_connected": bool(term and term.connected),
        "trade_allowed": bool(term and getattr(term, "trade_allowed", False)),
        "login": acc.login if acc else None,
        "trade_mode": acc.trade_mode if acc else None,
        "equity": acc.equity if acc else None,
        "last_error": last_err,
        "symbols": symbol_checks,
        "reconnect_count": reconnect_guard.reconnect_count,
        "ts": int(time.time()),
    }


class HeartbeatRequest(BaseModel):
    nuc_ts: int
    note: str = "ping"


class ReconnectRequest(BaseModel):
    reason: str = "manual_api"
    force: bool = False


@app.get("/health")
def health() -> dict[str, Any]:
    """无敏感信息的健康探针。"""
    state, elapsed = bridge_state.evaluate_deadman()
    ipc_broken, term, err = _is_ipc_disconnected()
    return {
        "ok": bool(not ipc_broken and term and term.connected),
        "bridge_state": state,
        "seconds_since_last_heartbeat": round(elapsed, 1),
        "mt5_ipc_ok": not ipc_broken,
        "mt5_last_error": err,
    }


@app.get("/diagnose")
def diagnose(
    symbols: str = Query("", description="逗号分隔的品种列表，默认检查核心品种"),
    x_timestamp: str | None = Header(default=None),
    x_signature: str | None = Header(default=None),
) -> dict[str, Any]:
    """只读分层诊断端点，精确区分 IPC 断线、券商离线与品种缺失。"""
    verify_hmac(b"", x_timestamp, x_signature)
    if symbols.strip():
        parsed = [s.strip() for s in symbols.split(",") if s.strip()][:10]
        if any(not SYMBOL_PATTERN.match(s) for s in parsed):
            raise HTTPException(status_code=400, detail="symbols 包含非法字符")
        target_symbols = parsed
    else:
        target_symbols = list(DEFAULT_DIAG_SYMBOLS)
    return build_mt5_diagnostics(target_symbols)


@app.post("/admin/reconnect-mt5")
async def admin_reconnect_mt5(
    request: Request,
    x_timestamp: str | None = Header(default=None),
    x_signature: str | None = Header(default=None),
) -> dict[str, Any]:
    """受控重连 MT5 IPC 管道（绝不解除 Frozen 锁，零 Shell 命令执行）。"""
    body = await request.body()
    verify_hmac(body, x_timestamp, x_signature)
    req_data = ReconnectRequest.model_validate_json(body) if body.strip() else ReconnectRequest()
    reason = req_data.reason[:64] if req_data.reason else "manual_api"
    rec = reconnect_guard.reconnect(reason=reason, force=req_data.force)
    diag = build_mt5_diagnostics(list(DEFAULT_DIAG_SYMBOLS))
    return {
        "reconnect": rec,
        "diagnostics": diag,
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
    """仅限非执行模式且非手动冻结的 Dead-man 失联态解锁；执行冻结态必须走 /exec/admin/unlock。"""
    body = await request.body()
    verify_hmac(body, x_timestamp, x_signature)
    if EXECUTION_ENABLED or bridge_state.manual_frozen:
        raise HTTPException(
            status_code=403,
            detail="执行模式或手动冻结态下禁止通过 /admin/unfreeze 解锁，请使用 POST /exec/admin/unlock",
        )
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

    ipc_broken, _term, err = _is_ipc_disconnected()
    if ipc_broken:
        rec = reconnect_guard.reconnect(reason="rates_ipc_lost", force=False)
        if not rec.get("reconnected"):
            raise HTTPException(
                status_code=503,
                detail=f"MT5 IPC 已断开且自动重连失败: {rec.get('last_error', err)}",
            )

    if not mt5.symbol_select(symbol, True):
        # 二次核查：防止把 IPC 刚断开的瞬态错误误判为 404 品种不存在
        ipc_after, _t2, err_after = _is_ipc_disconnected()
        if ipc_after:
            rec = reconnect_guard.reconnect(reason="rates_select_ipc_lost", force=False)
            if not (rec.get("reconnected") and mt5.symbol_select(symbol, True)):
                raise HTTPException(
                    status_code=503,
                    detail=f"MT5 IPC 断开导致无法读取品种 {symbol}: {rec.get('last_error', err_after)}",
                )
        else:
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


def infer_asset_class(symbol: str, path: str) -> str:
    """结合 MT5 券商分组路径与品种前缀推断资产大类。"""
    p = (path or "").lower()
    s = (symbol or "").upper()
    if any(k in p for k in ("crypto", "digital")) or any(
        s.startswith(pfx) for pfx in ("BTC", "ETH", "SOL", "XRP", "LTC", "DOGE", "ADA", "BNB")
    ):
        return "CRYPTO"
    if any(k in p for k in ("metal", "gold", "silver", "precious")) or any(
        s.startswith(pfx) for pfx in ("XAU", "XAG", "XPT", "XPD", "GOLD", "SILVER")
    ):
        return "METAL"
    if any(k in p for k in ("energ", "oil", "gas", "commodit")) or any(
        s.startswith(pfx) for pfx in ("USO", "UKO", "USOIL", "UKOIL", "WTI", "BRENT", "XTI", "XBR", "NGAS", "XNG")
    ):
        return "ENERGY"
    if any(k in p for k in ("indic", "index", "cash", "future")) or any(
        s.startswith(pfx)
        for pfx in (
            "NAS100", "USTEC", "NDX", "US30", "DJ30", "SP500", "US500", "SPX",
            "GER40", "DE40", "DAX", "UK100", "JPN225", "JP225", "HK50", "AUS200", "FRA40", "EU50",
        )
    ):
        return "INDEX"
    if any(k in p for k in ("forex", "fx", "major", "minor", "exotic", "cross")):
        return "FX"
    fx_ccys = ("USD", "EUR", "GBP", "JPY", "AUD", "NZD", "CAD", "CHF")
    clean = re.sub(r"[^A-Z]", "", s)
    if len(clean) >= 6 and clean[:3] in fx_ccys and clean[3:6] in fx_ccys:
        return "FX"
    return "OTHER"


def build_symbols_catalog(asset_classes: set[str] | None = None) -> dict[str, Any]:
    """只读扫描 MT5 可完整交易品种目录，供 NUC/Mac 动态选标模块使用。"""
    ipc_broken, _term, err = _is_ipc_disconnected()
    if ipc_broken:
        rec = reconnect_guard.reconnect(reason="catalog_ipc_lost", force=False)
        if not rec.get("reconnected"):
            raise HTTPException(
                status_code=503,
                detail=f"MT5 IPC 已断开且自动重连失败: {rec.get('last_error', err)}",
            )

    raw_symbols = mt5.symbols_get()
    if raw_symbols is None:
        raise HTTPException(status_code=503, detail=f"读取 MT5 品种目录失败: {mt5.last_error()}")

    allowed = asset_classes if asset_classes else DEFAULT_CATALOG_ASSET_CLASSES
    full_mode = int(getattr(mt5, "SYMBOL_TRADE_MODE_FULL", 4))
    rows: list[dict[str, Any]] = []
    for sym in raw_symbols:
        if int(getattr(sym, "trade_mode", -1)) != full_mode:
            continue
        name = str(getattr(sym, "name", "")).strip()
        if not name or not SYMBOL_PATTERN.match(name):
            continue
        path = str(getattr(sym, "path", "") or "")
        asset_cls = infer_asset_class(name, path)
        if asset_cls not in allowed:
            continue
        tick = mt5.symbol_info_tick(name)
        rows.append(
            {
                "symbol": name,
                "description": str(getattr(sym, "description", "") or ""),
                "path": path,
                "inferred_asset_class": asset_cls,
                "digits": int(getattr(sym, "digits", 2)),
                "point": float(getattr(sym, "point", 0.01)),
                "trade_contract_size": float(getattr(sym, "trade_contract_size", 1.0)),
                "trade_tick_value": float(getattr(sym, "trade_tick_value", 0.01)),
                "trade_tick_size": float(getattr(sym, "trade_tick_size", 0.01)),
                "volume_min": float(getattr(sym, "volume_min", 0.01)),
                "volume_max": float(getattr(sym, "volume_max", 100.0)),
                "volume_step": float(getattr(sym, "volume_step", 0.01)),
                "filling_mode": int(getattr(sym, "filling_mode", 2)),
                "trade_stops_level": int(getattr(sym, "trade_stops_level", 0)),
                "spread": int(getattr(sym, "spread", 0)),
                "spread_float": bool(getattr(sym, "spread_float", True)),
                "swap_long": float(getattr(sym, "swap_long", 0.0)),
                "swap_short": float(getattr(sym, "swap_short", 0.0)),
                "swap_mode": int(getattr(sym, "swap_mode", 0)),
                "swap_rollover3days": int(getattr(sym, "swap_rollover3days", 3)),
                "bid": float(tick.bid) if tick and getattr(tick, "bid", None) is not None else 0.0,
                "ask": float(tick.ask) if tick and getattr(tick, "ask", None) is not None else 0.0,
                "tick_time": int(tick.time) if tick and getattr(tick, "time", None) is not None else 0,
            }
        )

    rows.sort(key=lambda r: (r["inferred_asset_class"], r["symbol"]))
    return {
        "count": len(rows),
        "filtered_asset_classes": sorted(allowed),
        "generated_at": int(time.time()),
        "symbols": rows,
    }


@app.get("/symbols/catalog")
def symbols_catalog(
    asset_classes: str = Query(
        default="FX,METAL,INDEX,ENERGY",
        description="逗号分隔资产类白名单，可选 FX,METAL,INDEX,ENERGY,CRYPTO,OTHER",
    ),
    x_timestamp: str | None = Header(default=None),
    x_signature: str | None = Header(default=None),
) -> dict[str, Any]:
    """只读返回券商可交易品种目录与合约摩擦参数。"""
    verify_hmac(b"", x_timestamp, x_signature)
    cleaned = asset_classes.strip().upper()
    if not ASSET_CLASSES_RE.match(cleaned):
        raise HTTPException(status_code=400, detail="asset_classes 参数包含非法字符")
    parsed_set = {c for c in cleaned.split(",") if c} if cleaned else set(DEFAULT_CATALOG_ASSET_CLASSES)
    unknown = parsed_set - VALID_ASSET_CLASSES
    if unknown:
        raise HTTPException(status_code=400, detail=f"不支持的资产类: {sorted(unknown)}")
    return build_symbols_catalog(parsed_set)


# --- P4 受控执行写通道（四重物理锁死 + SQLite 严格幂等 + L1/L3 硬风控） ---


def _demo_trade_mode() -> int:
    return int(getattr(mt5, "ACCOUNT_TRADE_MODE_DEMO", 0))


def _resolve_filling_mode(sym_info: Any) -> int:
    mask = int(getattr(sym_info, "filling_mode", 0) or 0)
    if mask & 2:
        return int(getattr(mt5, "ORDER_FILLING_IOC", 1))
    if mask & 1:
        return int(getattr(mt5, "ORDER_FILLING_FOK", 0))
    return int(getattr(mt5, "ORDER_FILLING_RETURN", 2))


def _normalize_volume(vol: float, step: float, vmin: float) -> float:
    d_step = Decimal(str(step if step > 0 else 0.01))
    d_vol = Decimal(str(max(0.0, vol)))
    floored = float((d_vol / d_step).to_integral_value(rounding=ROUND_FLOOR) * d_step)
    return 0.0 if floored + 1e-9 < vmin else round(floored, 8)


def _symbol_info_to_dict(symbol: str, sym_info: Any) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "digits": int(getattr(sym_info, "digits", 2) or 2),
        "point": float(getattr(sym_info, "point", 0.0) or 0.0),
        "trade_tick_value": float(getattr(sym_info, "trade_tick_value", 0.0) or 0.0),
        "trade_tick_size": float(getattr(sym_info, "trade_tick_size", 0.0) or 0.0),
        "trade_stops_level": float(getattr(sym_info, "trade_stops_level", 0.0) or 0.0),
        "volume_min": float(getattr(sym_info, "volume_min", 0.01) or 0.01),
        "volume_max": float(getattr(sym_info, "volume_max", 0.0) or 0.0),
        "volume_step": float(getattr(sym_info, "volume_step", 0.01) or 0.01),
        "filling_mode": int(getattr(sym_info, "filling_mode", 0) or 0),
        "spread": float(getattr(sym_info, "spread", 0.0) or 0.0),
    }


def _calc_sl_tp_prices(
    direction: int, price: float, sl_points: float, tp_points: float, point: float, digits: int
) -> tuple[float, float]:
    if direction > 0:
        sl = round(price - sl_points * point, digits) if sl_points > 0 else 0.0
        tp = round(price + tp_points * point, digits) if tp_points > 0 else 0.0
        return sl, tp
    sl = round(price + sl_points * point, digits) if sl_points > 0 else 0.0
    tp = round(price - tp_points * point, digits) if tp_points > 0 else 0.0
    return sl, tp


def _reject_non_finite_json(token: str) -> Any:
    raise ValueError(f"禁止非有限 JSON 数值: {token}")


def _parse_json_strict(body: bytes) -> dict[str, Any]:
    """严格解析 JSON 对象，拒绝 NaN / Infinity / -Infinity 防止绕过数值风控。"""
    try:
        parsed = json.loads(body.decode("utf-8"), parse_constant=_reject_non_finite_json)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"非法 JSON 请求体: {exc}") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="请求载荷必须为 JSON 对象")
    return parsed


def _extract_request_target(request: Request) -> tuple[str, str]:
    """提取 HTTP 方法与 path[?query]，供写签名原文绑定防跨端点/篡改参数重放。"""
    method = str(getattr(request, "method", "") or "").upper()
    url_obj = getattr(request, "url", None)
    path = str(getattr(url_obj, "path", "") or "")
    query = str(getattr(url_obj, "query", "") or "")
    if not method or not path:
        raise HTTPException(status_code=401, detail="缺少请求方法或路径，无法完成写签名校验")
    path_and_query = f"{path}?{query}" if query else path
    return method, path_and_query


def build_exec_signing_payload(timestamp: str, method: str, path_and_query: str, body: bytes) -> bytes:
    """构造 /exec/* 权威 HMAC 签名原文：{ts}.{METHOD}.{path[?query]}.{body}。"""
    return f"{timestamp}.{method.upper()}.{path_and_query}.".encode("utf-8") + body


def _parse_strict_int(value: Any) -> int | None:
    """严格整数解析：拒绝 None、bool、浮点及非法字符串，避免 Fail-Open 或 TypeError 500。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text and (text.isdigit() or (text[0] in ("+", "-") and text[1:].isdigit())):
            return int(text)
    return None


def _send_alert_safe(title: str, body: str) -> None:
    try:
        send_feishu_direct_alert(title, body)
    except Exception as exc:  # noqa: BLE001
        logger.error("发送飞书告警异常 title=%s err=%s", title, exc)


def verify_exec_access(
    request: Request, body: bytes, x_exec_timestamp: str | None, x_exec_signature: str | None
) -> Any:
    """四重物理锁死校验：开关锁 -> 来源 IP 锁 -> 独立写密钥与绑定方法/路径签名(±60s) -> Demo 双锁。"""
    if not EXECUTION_ENABLED:
        raise HTTPException(status_code=403, detail="执行写通道已禁用 (BRIDGE_EXECUTION_ENABLED != true)")

    client = getattr(request, "client", None)
    client_ip = str(getattr(client, "host", "") or "")
    if client_ip not in EXEC_ALLOWED_IPS:
        logger.warning("拒绝非白名单 IP 访问执行写端点: ip=%s", client_ip)
        raise HTTPException(status_code=403, detail="来源 IP 不在执行写白名单内")

    if not EXEC_HMAC_SECRET:
        raise HTTPException(status_code=403, detail="未配置独立写签名密钥 BRIDGE_EXEC_HMAC_SECRET")
    if HMAC_SECRET and hmac.compare_digest(EXEC_HMAC_SECRET, HMAC_SECRET):
        logger.critical("检测到 BRIDGE_EXEC_HMAC_SECRET 复用只读密钥 BRIDGE_HMAC_SECRET，已硬拒单")
        raise HTTPException(status_code=403, detail="严禁复用只读密钥 BRIDGE_HMAC_SECRET 作为执行写密钥")
    if not x_exec_timestamp or not x_exec_signature:
        raise HTTPException(status_code=401, detail="缺少执行写签名头 X-Exec-Timestamp / X-Exec-Signature")
    try:
        ts = int(x_exec_timestamp)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="X-Exec-Timestamp 格式错误") from exc
    if abs(time.time() - ts) > EXEC_MAX_SKEW_SEC:
        raise HTTPException(status_code=401, detail="执行写请求已过期（超过 ±60s 允许偏差）")

    method, path_and_query = _extract_request_target(request)
    signing_bytes = build_exec_signing_payload(x_exec_timestamp, method, path_and_query, body)
    expected = hmac.new(EXEC_HMAC_SECRET, signing_bytes, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, x_exec_signature):
        raise HTTPException(status_code=401, detail="执行写 HMAC 签名校验失败")

    acc = mt5.account_info()
    if acc is None:
        raise HTTPException(status_code=503, detail=f"MT5 账户不可读: {mt5.last_error()}")

    acc_login = _parse_strict_int(getattr(acc, "login", None))
    acc_mode = _parse_strict_int(getattr(acc, "trade_mode", None))
    if acc_login is None or acc_login != int(EXEC_ALLOWED_LOGIN):
        _send_alert_safe(
            "执行桥账号越界拦截 (P0)",
            f"检测到 MT5 登录账号 login={acc_login!r} 与锁定账号 {EXEC_ALLOWED_LOGIN} 不符，已硬拒单！",
        )
        raise HTTPException(status_code=403, detail=f"账号越界拦截: login={acc_login}")
    if acc_mode is None or acc_mode != _demo_trade_mode():
        _send_alert_safe(
            "执行桥实盘模式拦截 (P0)",
            f"检测到非 Demo 模式 trade_mode={acc_mode!r} (login={acc_login})，已硬拒单！",
        )
        raise HTTPException(status_code=403, detail=f"非 Demo 账号硬拒单: trade_mode={acc_mode}")
    return acc


def _send_close_position(pos: Any, volume: float, deviation: int, comment: str) -> Any:
    symbol = str(pos.symbol)
    sym_info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if sym_info is None or tick is None:
        return None
    is_buy_pos = int(pos.type) == 0
    order_type = int(getattr(mt5, "ORDER_TYPE_SELL", 1)) if is_buy_pos else int(getattr(mt5, "ORDER_TYPE_BUY", 0))
    price = float(tick.bid if is_buy_pos else tick.ask)
    req = {
        "action": int(getattr(mt5, "TRADE_ACTION_DEAL", 1)),
        "symbol": symbol,
        "volume": float(volume),
        "type": order_type,
        "position": int(pos.ticket),
        "price": price,
        "deviation": int(deviation),
        "magic": int(pos.magic),
        "comment": comment[:31],
        "type_time": int(getattr(mt5, "ORDER_TIME_GTC", 0)),
        "type_filling": _resolve_filling_mode(sym_info),
    }
    return mt5.order_send(req)


def _get_magic_symbol_positions(magic: int, symbol: str) -> tuple[list[Any], float]:
    raw_positions = mt5.positions_get(symbol=symbol) or []
    matched = [p for p in raw_positions if int(p.magic) == int(magic) and str(p.symbol) == symbol]
    signed = sum(float(p.volume) if int(p.type) == 0 else -float(p.volume) for p in matched)
    return matched, round(signed, 8)


def _resolve_position_ticket(order_ticket: int, deal_ticket: int) -> int:
    """优先从权威成交记录读取 position_id（兼容 Hedging/Netting 差异），无结果时回退 order_ticket。"""
    if deal_ticket > 0:
        deals = mt5.history_deals_get(ticket=int(deal_ticket)) or []
        for deal in deals:
            pos_id = int(getattr(deal, "position_id", 0) or 0)
            if pos_id > 0:
                return pos_id
    return int(order_ticket)


def _is_position_sl_protected(position_ticket: int) -> bool:
    pos_list = mt5.positions_get(ticket=int(position_ticket)) or []
    return any(float(getattr(p, "sl", 0.0) or 0.0) > 0.0 for p in pos_list)


def _enforce_l3_sl_guard(
    position_ticket: int,
    symbol: str,
    magic: int,
    direction: int,
    sl_price: float,
    tp_price: float,
    volume: float,
    deviation: int,
    state_ctx: dict[str, Any] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """L3 止损 3 秒守卫：成交后若 pos.sl==0，最多补挂 2 次，失败或超时立即市价强平并锁 magic。"""
    if _is_position_sl_protected(position_ticket):
        return True, "SL_VERIFIED", {"sl_attempts": 0}

    start_mono = time.monotonic()
    attempts = 0
    for attempt in range(1, 3):
        if time.monotonic() - start_mono >= L3_SL_GUARD_TIMEOUT_SEC:
            break
        attempts = attempt
        sltp_req = {
            "action": int(getattr(mt5, "TRADE_ACTION_SLTP", 6)),
            "position": int(position_ticket),
            "symbol": symbol,
            "sl": float(sl_price),
            "tp": float(tp_price),
            "magic": int(magic),
        }
        mt5.order_send(sltp_req)
        if _is_position_sl_protected(position_ticket):
            return True, "SL_REATTACHED", {"sl_attempts": attempts}
        remaining = L3_SL_GUARD_TIMEOUT_SEC - (time.monotonic() - start_mono)
        if attempt < 2 and remaining > 0:
            time.sleep(min(L3_SL_RETRY_DELAY_SEC, remaining))

    # 补挂 2 次均失败或耗时达到守卫上限：立刻发起反向市价平仓，宁可吃点差绝不裸奔。
    pos_list = mt5.positions_get(ticket=int(position_ticket)) or []
    target_pos = pos_list[0] if pos_list else type(
        "_FallbackPos",
        (),
        {"ticket": position_ticket, "symbol": symbol, "magic": magic, "type": 0 if direction > 0 else 1},
    )()
    close_res = _send_close_position(target_pos, volume, deviation, "l3_sl_guard_close")
    close_ret = int(getattr(close_res, "retcode", -1)) if close_res is not None else -1
    done_code = int(getattr(mt5, "TRADE_RETCODE_DONE", 10009))
    if close_ret == done_code:
        _send_alert_safe(
            "L3 止损补挂失败 -> 市价强平 (P0)",
            f"ticket={position_ticket}, symbol={symbol}, magic={magic}, sl_attempts={attempts}, close_retcode={close_ret}，已锁定该 magic。",
        )
        try:
            exec_ledger.lock_magic(magic, "L3_SL_GUARD_EMERGENCY_CLOSE")
        except Exception as exc:  # noqa: BLE001
            logger.error("L3 强平后锁定 magic 失败（SQLite 异常）magic=%s err=%s", magic, exc)
        return False, "EMERGENCY_CLOSED", {"sl_attempts": attempts, "emergency_close_retcode": close_ret}

    # 强平也未完整成交：先置位错误状态并发 P0 告警，再尝试 SQLite 锁 magic，防磁盘 I/O 异常吞没告警。
    if state_ctx is not None:
        state_ctx["sl_close_failed"] = True
    _send_alert_safe(
        "L3 止损强平失败 -> 存在裸奔持仓 (P0 最高紧急)",
        f"ticket={position_ticket}, symbol={symbol}, magic={magic}, sl_attempts={attempts}, close_retcode={close_ret}，请立即登录 MT5 人工处置！",
    )
    try:
        exec_ledger.lock_magic(magic, "L3_SL_GUARD_EMERGENCY_CLOSE")
    except Exception as exc:  # noqa: BLE001
        logger.error("L3 强平失败后锁定 magic 失败（SQLite 异常）magic=%s err=%s", magic, exc)
    return False, "EMERGENCY_CLOSE_FAILED", {"sl_attempts": attempts, "emergency_close_retcode": close_ret}


def _close_delta_positions(
    positions: list[Any],
    volume_to_close: float,
    step: float,
    vmin: float,
    deviation: int,
    state_ctx: dict[str, Any] | None = None,
) -> tuple[bool, list[int], dict[str, Any]]:
    remaining = round(float(volume_to_close), 8)
    closed_tickets: list[int] = []
    done_code = int(getattr(mt5, "TRADE_RETCODE_DONE", 10009))
    partial_code = int(getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010))
    last_ret = done_code
    last_price = 0.0
    last_order = 0
    for pos in positions:
        if remaining + 1e-9 < vmin:
            break
        vol = _normalize_volume(min(float(pos.volume), remaining), step, vmin)
        if vol <= 0:
            continue
        if state_ctx is not None:
            state_ctx["order_sent"] = True
        res = _send_close_position(pos, vol, deviation, "p4_reduce")
        if res is None:
            return False, closed_tickets, {"mt5_retcode": -1, "error": "close_send_none", "remaining_volume": remaining}
        last_ret = int(getattr(res, "retcode", -1))
        last_price = float(getattr(res, "price", 0.0) or 0.0)
        last_order = int(getattr(res, "order", 0) or 0)
        if last_ret not in (done_code, partial_code):
            return False, closed_tickets, {"mt5_retcode": last_ret, "order_ticket": last_order, "remaining_volume": remaining}
        raw_filled = float(getattr(res, "volume", 0.0) or 0.0)
        filled_vol = raw_filled if raw_filled > 0 else (vol if last_ret == done_code else 0.0)
        if filled_vol <= 0:
            return False, closed_tickets, {"mt5_retcode": last_ret, "order_ticket": last_order, "error": "partial_zero_fill", "remaining_volume": remaining}
        if state_ctx is not None:
            state_ctx["order_filled"] = True
        closed_tickets.append(int(pos.ticket))
        remaining = round(max(0.0, remaining - filled_vol), 8)
        if last_ret == partial_code and filled_vol + 1e-9 < vol:
            # 部分成交未平净该笔仓位，立即停止避免误以为已平净而反向开新仓。
            return False, closed_tickets, {"mt5_retcode": last_ret, "order_ticket": last_order, "exec_price": last_price, "remaining_volume": remaining}
    fully_closed = remaining + 1e-9 < vmin
    return fully_closed, closed_tickets, {
        "mt5_retcode": last_ret,
        "order_ticket": last_order,
        "exec_price": last_price,
        "remaining_volume": remaining,
    }


def _open_new_exposure(
    symbol: str,
    magic: int,
    direction: int,
    volume: float,
    sl_points: float,
    tp_points: float,
    deviation: int,
    sym_info: Any,
    tick: Any,
    state_ctx: dict[str, Any] | None = None,
    intent_id: str = "",
) -> tuple[str, dict[str, Any]]:
    digits = int(getattr(sym_info, "digits", 2) or 2)
    point = float(getattr(sym_info, "point", 0.0) or 0.0)
    price = float(tick.ask if direction > 0 else tick.bid)
    sl_price, tp_price = _calc_sl_tp_prices(direction, price, sl_points, tp_points, point, digits)
    order_type = int(getattr(mt5, "ORDER_TYPE_BUY", 0)) if direction > 0 else int(getattr(mt5, "ORDER_TYPE_SELL", 1))
    clean_intent = str(intent_id or "").strip()
    order_comment = f"int:{clean_intent[:24]}" if clean_intent else "p4_intent"
    req = {
        "action": int(getattr(mt5, "TRADE_ACTION_DEAL", 1)),
        "symbol": symbol,
        "volume": float(volume),
        "type": order_type,
        "price": price,
        "sl": sl_price,
        "tp": tp_price,
        "deviation": int(deviation),
        "magic": int(magic),
        "comment": order_comment,
        "type_time": int(getattr(mt5, "ORDER_TIME_GTC", 0)),
        "type_filling": _resolve_filling_mode(sym_info),
    }
    if state_ctx is not None:
        state_ctx["order_sent"] = True
    res = mt5.order_send(req)
    if res is None:
        return "REJECTED", {"mt5_retcode": -1, "error": "order_send_none"}
    retcode = int(getattr(res, "retcode", -1))
    order_ticket = int(getattr(res, "order", 0) or 0)
    deal_ticket = int(getattr(res, "deal", 0) or 0)
    exec_price = float(getattr(res, "price", 0.0) or 0.0)
    exec_vol = float(getattr(res, "volume", 0.0) or 0.0)
    done_code = int(getattr(mt5, "TRADE_RETCODE_DONE", 10009))
    partial_code = int(getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010))
    pos_ticket = _resolve_position_ticket(order_ticket, deal_ticket) if retcode in (done_code, partial_code) else order_ticket
    info: dict[str, Any] = {
        "mt5_retcode": retcode,
        "order_ticket": order_ticket,
        "deal_ticket": deal_ticket,
        "position_ticket": pos_ticket,
        "exec_price": exec_price,
        "exec_volume": exec_vol,
        "sl_price": sl_price,
        "tp_price": tp_price,
    }
    if retcode not in (done_code, partial_code):
        return "REJECTED", info
    if state_ctx is not None:
        state_ctx["order_filled"] = True

    ok_sl, sl_status, sl_meta = _enforce_l3_sl_guard(
        pos_ticket, symbol, magic, direction, sl_price, tp_price, exec_vol or volume, deviation, state_ctx=state_ctx
    )
    info.update(sl_meta)
    info["sl_guard_status"] = sl_status
    if not ok_sl:
        return sl_status, info
    return ("PARTIAL" if retcode == partial_code else "FILLED"), info


def _cancel_pending_orders(scope: str, magic: int | None = None, symbol: str | None = None) -> int:
    orders = mt5.orders_get() or []
    cancelled = 0
    for ord_obj in orders:
        if scope == "magic" and int(ord_obj.magic) != int(magic or -1):
            continue
        if scope == "symbol" and str(ord_obj.symbol) != str(symbol or ""):
            continue
        req = {"action": int(getattr(mt5, "TRADE_ACTION_REMOVE", 8)), "order": int(ord_obj.ticket)}
        res = mt5.order_send(req)
        if res is not None and int(getattr(res, "retcode", -1)) == int(getattr(mt5, "TRADE_RETCODE_DONE", 10009)):
            cancelled += 1
    return cancelled


def check_and_run_margin_deleveraging() -> dict[str, Any]:
    """当 margin_level < 150% 时按亏损最大/流动性最优顺序强减 50%，2s 重测并冻结防新开。"""
    if not EXECUTION_ENABLED:
        return {"triggered": False, "reason": "execution_disabled"}
    acc = mt5.account_info()
    if acc is None:
        return {"triggered": False, "reason": "account_unavailable"}
    acc_login = _parse_strict_int(getattr(acc, "login", None))
    acc_mode = _parse_strict_int(getattr(acc, "trade_mode", None))
    if acc_login is None or acc_login != int(EXEC_ALLOWED_LOGIN) or acc_mode is None or acc_mode != _demo_trade_mode():
        _send_alert_safe(
            "强减巡检账号锁不匹配拦截 (P0)",
            f"检测到 login={acc_login!r}, trade_mode={acc_mode!r} 与 Demo 锁 ({EXEC_ALLOWED_LOGIN}/{_demo_trade_mode()}) 不符，已跳过强减！",
        )
        return {"triggered": False, "reason": "demo_lock_mismatch"}

    margin = float(getattr(acc, "margin", 0.0) or 0.0)
    margin_level = float(getattr(acc, "margin_level", 0.0) or 0.0)
    if margin <= 0 or margin_level >= exec_risk_guard.DEFAULT_MARGIN_FORCE_REDUCE:
        return {"triggered": False, "margin_level": margin_level}

    raw_positions = mt5.positions_get() or []
    pos_dicts: list[dict[str, Any]] = []
    symbol_spreads: dict[str, float] = {}
    pos_map: dict[int, Any] = {}
    for pos in raw_positions:
        sym = str(pos.symbol)
        info = mt5.symbol_info(sym)
        tick = mt5.symbol_info_tick(sym)
        if tick and float(tick.bid) > 0:
            symbol_spreads[sym] = max(0.0, (float(tick.ask) - float(tick.bid)) / float(tick.bid))
        pos_map[int(pos.ticket)] = pos
        pos_dicts.append(
            {
                "ticket": int(pos.ticket),
                "symbol": sym,
                "magic": int(pos.magic),
                "type": int(pos.type),
                "volume": float(pos.volume),
                "volume_step": float(getattr(info, "volume_step", 0.01) or 0.01) if info else 0.01,
                "volume_min": float(getattr(info, "volume_min", 0.01) or 0.01) if info else 0.01,
                "profit": float(getattr(pos, "profit", 0.0) or 0.0),
                "swap": float(getattr(pos, "swap", 0.0) or 0.0),
            }
        )

    ranked = risk_guard.select_margin_deleveraging_candidates(pos_dicts, symbol_spreads)
    reduced: list[dict[str, Any]] = []
    for cand in ranked:
        pos = pos_map[int(cand["ticket"])]
        res = _send_close_position(pos, float(cand["reduce_volume"]), 50, "margin_delev")
        ret = int(getattr(res, "retcode", -1)) if res is not None else -1
        reduced.append({"ticket": int(cand["ticket"]), "volume": float(cand["reduce_volume"]), "retcode": ret})
        time.sleep(MARGIN_DELEVERAGE_RECHECK_SEC)
        refreshed = mt5.account_info()
        if refreshed is not None and float(getattr(refreshed, "margin_level", 0.0) or 0.0) >= exec_risk_guard.DEFAULT_MARGIN_FORCE_REDUCE:
            break

    bridge_state.force_freeze("MARGIN_LEVEL_BELOW_150")
    send_feishu_direct_alert(
        "保证金低于 150% 自动强减 (P0)",
        f"初始 margin_level={margin_level:.1f}%，已执行强减 {len(reduced)} 笔并冻结新开仓: {reduced}",
    )
    return {"triggered": True, "initial_margin_level": margin_level, "reduced": reduced, "bridge_state": bridge_state.state}


def _handle_exec_intent_sync(
    request: Request,
    body: bytes,
    x_exec_timestamp: str | None,
    x_exec_signature: str | None,
) -> dict[str, Any]:
    acc = verify_exec_access(request, body, x_exec_timestamp, x_exec_signature)
    payload = _parse_json_strict(body)

    intent_id = str(payload.get("intent_id", "")).strip()
    symbol = str(payload.get("symbol", "")).strip()
    if not intent_id or not symbol or not SYMBOL_PATTERN.match(symbol):
        raise HTTPException(status_code=400, detail="缺少合法的 intent_id 或 symbol")
    if "magic" not in payload or "valid_until" not in payload:
        raise HTTPException(status_code=400, detail="缺少必填字段 magic / valid_until")
    try:
        magic_val = int(payload["magic"])
        int(payload["valid_until"])
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="magic 与 valid_until 必须为整数") from exc

    acq_status, prev_result = exec_ledger.try_acquire_intent(intent_id, payload)
    if acq_status == "IN_FLIGHT":
        raise HTTPException(status_code=409, detail="intent_id 正在执行中 (IN_FLIGHT)")
    if acq_status == "TERMINAL":
        replay = dict(prev_result or {})
        replay["intent_id"] = intent_id
        replay["idempotent_replay"] = True
        return replay

    state_ctx: dict[str, Any] = {"order_sent": False, "order_filled": False, "sl_close_failed": False}
    try:
        return _execute_acquired_intent(intent_id, payload, acc, state_ctx=state_ctx)
    except Exception as exc:  # noqa: BLE001
        if state_ctx.get("sl_close_failed"):
            err_status = "EMERGENCY_CLOSE_FAILED"
        elif state_ctx.get("order_filled") or state_ctx.get("order_sent"):
            err_status = "PARTIAL"
        else:
            err_status = "REJECTED"
        if err_status != "REJECTED":
            exec_ledger.lock_magic(magic_val, f"POST_ORDER_EXCEPTION:{type(exc).__name__}")
            send_feishu_direct_alert(
                "执行意图发单后异常 (P0)",
                f"intent_id={intent_id}, magic={magic_val}, status={err_status}, err={exc}，已锁定 magic 请核查持仓！",
            )
        err_result = {
            "intent_id": intent_id,
            "status": err_status,
            "reasons": [f"EXEC_EXCEPTION:{type(exc).__name__}"],
            "order_sent": bool(state_ctx.get("order_sent")),
            "order_filled": bool(state_ctx.get("order_filled")),
            "idempotent_replay": False,
        }
        exec_ledger.finalize_intent(intent_id, err_status, err_result)
        logger.error("执行意图异常 intent_id=%s status=%s err=%s", intent_id, err_status, exc)
        return err_result


@app.post("/exec/intent")
async def exec_intent(
    request: Request,
    x_exec_timestamp: str | None = Header(default=None),
    x_exec_signature: str | None = Header(default=None),
) -> dict[str, Any]:
    """目标仓位意图执行端点：全同步阻塞逻辑放入线程池，避免阻塞 ASGI 事件循环。"""
    body = await request.body()
    return await asyncio.to_thread(_handle_exec_intent_sync, request, body, x_exec_timestamp, x_exec_signature)


def _execute_acquired_intent(
    intent_id: str, payload: dict[str, Any], acc: Any, state_ctx: dict[str, Any] | None = None
) -> dict[str, Any]:
    now_ts = int(time.time())
    symbol = str(payload["symbol"])
    magic = int(payload["magic"])
    sym_info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if sym_info is None or tick is None:
        res = {"intent_id": intent_id, "status": "REJECTED", "reasons": ["SYMBOL_OR_TICK_UNAVAILABLE"], "idempotent_replay": False}
        exec_ledger.finalize_intent(intent_id, "REJECTED", res)
        return res

    positions, current_signed = _get_magic_symbol_positions(magic, symbol)
    eval_payload = dict(payload)
    eval_payload["current_signed_lots"] = current_signed
    acc_dict = {
        "login": int(getattr(acc, "login", 0)),
        "trade_mode": int(getattr(acc, "trade_mode", -1)),
        "balance": float(getattr(acc, "balance", 0.0) or 0.0),
        "equity": float(getattr(acc, "equity", 0.0) or 0.0),
        "margin": float(getattr(acc, "margin", 0.0) or 0.0),
        "margin_level": float(getattr(acc, "margin_level", 0.0) or 0.0),
    }
    sym_dict = _symbol_info_to_dict(symbol, sym_info)
    tick_dict = {"bid": float(getattr(tick, "bid", 0.0) or 0.0), "ask": float(getattr(tick, "ask", 0.0) or 0.0)}
    state_name, _ = bridge_state.evaluate_deadman()

    ok, reasons, risk_meta = risk_guard.evaluate_intent(eval_payload, acc_dict, sym_dict, tick_dict, state_name, now_ts)
    if not ok:
        if "RATE_LIMIT_EXCEEDED" in reasons:
            send_feishu_direct_alert("报单频控触发锁定 (P0)", f"magic={magic} 触发频控上限并已自动锁定: {reasons}")
        status = "EXPIRED" if risk_meta.get("expired") else "REJECTED"
        res = {"intent_id": intent_id, "status": status, "reasons": reasons, "risk_meta": risk_meta, "idempotent_replay": False}
        exec_ledger.finalize_intent(intent_id, status, res)
        return res

    target_dir = int(payload.get("target_direction", 0))
    target_lots = float(payload.get("target_lots", 0.0))
    target_signed = round(target_dir * target_lots, 8)
    step = sym_dict["volume_step"]
    vmin = sym_dict["volume_min"]
    delta = round(target_signed - current_signed, 8)
    if abs(delta) < max(step / 2.0, 1e-9):
        res = {"intent_id": intent_id, "status": "FILLED", "no_op": True, "delta": 0.0, "risk_meta": risk_meta, "idempotent_replay": False}
        exec_ledger.finalize_intent(intent_id, "FILLED", res)
        return res

    exec_ledger.record_order_attempt(magic, now_ts)
    deviation = int(payload.get("max_slippage_points") or 30)
    sl_points = float(payload.get("sl_points", 0.0) or 0.0)
    tp_points = float(payload.get("tp_points", 0.0) or 0.0)

    status, exec_info = _dispatch_target_delta(
        positions, current_signed, target_signed, target_dir, target_lots, delta,
        symbol, magic, sl_points, tp_points, deviation, step, vmin, sym_info, tick,
        state_ctx=state_ctx,
        intent_id=intent_id,
    )
    final_res = {
        "intent_id": intent_id,
        "status": status,
        "delta": delta,
        "risk_meta": risk_meta,
        "idempotent_replay": False,
        **exec_info,
    }
    exec_ledger.finalize_intent(intent_id, status, final_res)
    return final_res


def _dispatch_target_delta(
    positions: list[Any],
    current_signed: float,
    target_signed: float,
    target_dir: int,
    target_lots: float,
    delta: float,
    symbol: str,
    magic: int,
    sl_points: float,
    tp_points: float,
    deviation: int,
    step: float,
    vmin: float,
    sym_info: Any,
    tick: Any,
    state_ctx: dict[str, Any] | None = None,
    intent_id: str = "",
) -> tuple[str, dict[str, Any]]:
    # 1) 纯减仓 / 全平
    if abs(target_signed) <= 1e-9 or (current_signed * target_signed > 0 and abs(target_signed) < abs(current_signed)):
        close_vol = _normalize_volume(abs(delta), step, vmin)
        ok_close, closed, info = _close_delta_positions(positions, close_vol, step, vmin, deviation, state_ctx=state_ctx)
        info["closed_tickets"] = closed
        if ok_close:
            return "FILLED", info
        return ("PARTIAL" if closed else "REJECTED"), info

    # 2) 反手：必须确认旧仓完全平净并重拉最新报价后才开新方向；任何半途失败均标 PARTIAL 杜绝谎报 REJECTED。
    if current_signed * target_signed < 0:
        ok_flat, closed, flat_info = _close_delta_positions(positions, abs(current_signed), step, vmin, deviation, state_ctx=state_ctx)
        if not ok_flat:
            return ("PARTIAL" if closed else "REJECTED"), {"closed_tickets": closed, "stage": "reverse_close_incomplete", **flat_info}
        open_vol = _normalize_volume(target_lots, step, vmin)
        if open_vol <= 0:
            return "PARTIAL", {"closed_tickets": closed, "stage": "reverse_open_skipped", "error": "VOLUME_BELOW_MIN_AFTER_CLOSE"}
        fresh_tick = mt5.symbol_info_tick(symbol)
        if fresh_tick is None:
            return "PARTIAL", {"closed_tickets": closed, "stage": "reverse_open_skipped", "error": "FRESH_TICK_UNAVAILABLE_AFTER_CLOSE"}
        status, open_info = _open_new_exposure(
            symbol, magic, target_dir, open_vol, sl_points, tp_points, deviation, sym_info, fresh_tick,
            state_ctx=state_ctx, intent_id=intent_id,
        )
        open_info["closed_tickets"] = closed
        if status == "REJECTED":
            open_info["stage"] = "reverse_open_failed"
            open_info["open_rejected"] = True
            return "PARTIAL", open_info
        return status, open_info

    # 3) 新开 / 同向加仓
    open_dir = 1 if delta > 0 else -1
    open_vol = _normalize_volume(abs(delta), step, vmin)
    if open_vol <= 0:
        return "REJECTED", {"error": "VOLUME_BELOW_MIN"}
    return _open_new_exposure(
        symbol, magic, open_dir, open_vol, sl_points, tp_points, deviation, sym_info, tick,
        state_ctx=state_ctx, intent_id=intent_id,
    )


@app.get("/exec/intent/{intent_id}")
def get_exec_intent(
    intent_id: str,
    request: Request,
    x_exec_timestamp: str | None = Header(default=None),
    x_exec_signature: str | None = Header(default=None),
) -> dict[str, Any]:
    """查询本地 SQLite 幂等账本中的意图状态与历史结果。"""
    verify_exec_access(request, b"", x_exec_timestamp, x_exec_signature)
    record = exec_ledger.get_intent(intent_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"未找到意图: {intent_id}")
    return record


def _handle_sync_risk_context_sync(
    request: Request, body: bytes, x_exec_timestamp: str | None, x_exec_signature: str | None
) -> dict[str, Any]:
    verify_exec_access(request, body, x_exec_timestamp, x_exec_signature)
    payload = _parse_json_strict(body)
    counts = exec_ledger.sync_risk_context(payload)
    return {"ok": True, "synced": counts, "ts": int(time.time())}


@app.post("/exec/sync-risk-context")
async def sync_risk_context(
    request: Request,
    x_exec_timestamp: str | None = Header(default=None),
    x_exec_signature: str | None = Header(default=None),
) -> dict[str, Any]:
    """同步 symbol_registry / symbol_microstructure / blackout_events 至 HK SQLite。"""
    body = await request.body()
    return await asyncio.to_thread(_handle_sync_risk_context_sync, request, body, x_exec_timestamp, x_exec_signature)


def _handle_kill_switch_sync(
    request: Request, body: bytes, x_exec_timestamp: str | None, x_exec_signature: str | None
) -> dict[str, Any]:
    verify_exec_access(request, body, x_exec_timestamp, x_exec_signature)
    payload = _parse_json_strict(body)

    scope = str(payload.get("scope", "all")).strip().lower()
    mode = str(payload.get("mode", "freeze_only")).strip().lower()
    reason = str(payload.get("reason", "manual_kill_switch"))[:128]
    magic = int(payload["magic"]) if payload.get("magic") is not None else None
    symbol = str(payload["symbol"]).strip() if payload.get("symbol") else None
    if scope not in {"magic", "symbol", "all"} or mode not in {"freeze_only", "flatten_and_freeze"}:
        raise HTTPException(status_code=400, detail="非法 scope 或 mode")
    if scope == "magic" and magic is None:
        raise HTTPException(status_code=400, detail="scope=magic 时必须提供 magic")
    if scope == "symbol" and not symbol:
        raise HTTPException(status_code=400, detail="scope=symbol 时必须提供 symbol")

    cancelled = _cancel_pending_orders(scope, magic=magic, symbol=symbol)
    if scope == "all":
        bridge_state.force_freeze(reason)
    elif scope == "magic" and magic is not None:
        exec_ledger.lock_magic(magic, reason)
    elif scope == "symbol" and symbol:
        exec_ledger.lock_symbol(symbol, reason)

    closed_tickets: list[int] = []
    failed_tickets: list[int] = []
    if mode == "flatten_and_freeze":
        for pos in (mt5.positions_get() or []):
            if scope == "magic" and int(pos.magic) != int(magic or -1):
                continue
            if scope == "symbol" and str(pos.symbol) != str(symbol or ""):
                continue
            res = _send_close_position(pos, float(pos.volume), 50, "kill_switch_flat")
            ret = int(getattr(res, "retcode", -1)) if res is not None else -1
            if ret in (int(getattr(mt5, "TRADE_RETCODE_DONE", 10009)), int(getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010))):
                closed_tickets.append(int(pos.ticket))
            else:
                failed_tickets.append(int(pos.ticket))

    flatten_failed = mode == "flatten_and_freeze" and bool(failed_tickets)
    alert_title = (
        f"Kill Switch 强平存在失败票据 (P0 {scope}/{mode})"
        if flatten_failed
        else f"Kill Switch 触发 ({scope}/{mode})"
    )
    _send_alert_safe(
        alert_title,
        f"reason={reason}, cancelled_orders={cancelled}, closed={closed_tickets}, failed={failed_tickets}",
    )
    return {
        "ok": not flatten_failed,
        "scope": scope,
        "mode": mode,
        "bridge_state": bridge_state.state,
        "cancelled_orders": cancelled,
        "closed_tickets": closed_tickets,
        "failed_tickets": failed_tickets,
        "risk_snapshot": exec_ledger.get_risk_snapshot(),
    }


@app.post("/exec/kill-switch")
async def exec_kill_switch(
    request: Request,
    x_exec_timestamp: str | None = Header(default=None),
    x_exec_signature: str | None = Header(default=None),
) -> dict[str, Any]:
    """紧急熔断开关：支持 scope=magic|symbol|all 与 mode=freeze_only|flatten_and_freeze。"""
    body = await request.body()
    return await asyncio.to_thread(_handle_kill_switch_sync, request, body, x_exec_timestamp, x_exec_signature)


@app.get("/exec/deals")
def get_exec_deals(
    request: Request,
    from_ts: int = Query(default=0, description="起始 Unix 秒时间戳"),
    to_ts: int = Query(default=0, description="结束 Unix 秒时间戳（0 表示当前）"),
    x_exec_timestamp: str | None = Header(default=None),
    x_exec_signature: str | None = Header(default=None),
) -> dict[str, Any]:
    """按时间窗口拉取 MT5 成交历史供 NUC 执行三向对账与 TCA 分析。"""
    verify_exec_access(request, b"", x_exec_timestamp, x_exec_signature)
    end_ts = int(to_ts) if int(to_ts) > 0 else int(time.time())
    start_ts = max(0, int(from_ts))
    raw_deals = mt5.history_deals_get(start_ts, end_ts) or []
    deals = [
        {
            "ticket": int(d.ticket),
            "order": int(d.order),
            "position_id": int(getattr(d, "position_id", 0) or 0),
            "magic": int(d.magic),
            "symbol": str(d.symbol),
            "type": int(d.type),
            "entry": int(getattr(d, "entry", 0) or 0),
            "volume": float(d.volume),
            "price": float(d.price),
            "profit": float(d.profit),
            "swap": float(d.swap),
            "commission": float(getattr(d, "commission", 0.0) or 0.0),
            "time": int(d.time),
            "comment": str(getattr(d, "comment", "") or ""),
        }
        for d in raw_deals
    ]
    return {"from_ts": start_ts, "to_ts": end_ts, "count": len(deals), "deals": deals}


def _handle_admin_unlock_sync(
    request: Request, body: bytes, x_exec_timestamp: str | None, x_exec_signature: str | None
) -> dict[str, Any]:
    verify_exec_access(request, body, x_exec_timestamp, x_exec_signature)
    payload = _parse_json_strict(body)

    if payload.get("unlock_bridge"):
        bridge_state.reset_manual()
    if payload.get("unlock_daily_loss"):
        day_key = str(payload.get("day_key") or exec_risk_guard.utc_day_key(int(time.time())))
        exec_ledger.unlock_daily_loss(day_key)
    for m in payload.get("unlock_magics") or []:
        exec_ledger.unlock_magic(int(m))
    for s in payload.get("unlock_symbols") or []:
        exec_ledger.unlock_symbol(str(s))
    logger.warning("执行桥人工解锁: payload=%s", payload)
    return {
        "ok": True,
        "bridge_state": bridge_state.state,
        "risk_snapshot": exec_ledger.get_risk_snapshot(),
    }


@app.post("/exec/admin/unlock")
async def exec_admin_unlock(
    request: Request,
    x_exec_timestamp: str | None = Header(default=None),
    x_exec_signature: str | None = Header(default=None),
) -> dict[str, Any]:
    """人工显式解除执行桥冻结态、日内亏损锁或 magic/symbol 锁。"""
    body = await request.body()
    return await asyncio.to_thread(_handle_admin_unlock_sync, request, body, x_exec_timestamp, x_exec_signature)
