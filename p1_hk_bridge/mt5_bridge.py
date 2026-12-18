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
import re
import threading
import time
import urllib.request
from collections.abc import AsyncIterator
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

    def reset_manual(self) -> str:
        with self._lock:
            self.manual_frozen = False
            self.frozen_alert_sent = False
            self.last_nuc_heartbeat = time.time()
            self.state = "Normal"
            return self.state


bridge_state = BridgeState()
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


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    if not HMAC_SECRET:
        raise RuntimeError("必须设置环境变量 BRIDGE_HMAC_SECRET")
    if not _init_mt5_sdk():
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
