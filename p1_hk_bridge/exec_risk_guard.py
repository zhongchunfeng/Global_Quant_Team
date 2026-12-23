#!/usr/bin/env python3
"""HK 执行桥本地 SQLite WAL 幂等账本与 L1 本地硬风控守卫。

安全与设计说明:
1. 仅使用 Python 标准库（sqlite3 / decimal / zoneinfo），零外部依赖，可在脱网环境下独立运行。
2. local_intents 表通过 BEGIN IMMEDIATE + 主键冲突严格区分 ACQUIRED / IN_FLIGHT / TERMINAL，
   彻底消除并发重试引起的双开仓竞态。
3. 结构化禁交易窗口与点差兜底均在本地硬算，确保 NUC 失联或基线为空时仍 Fail-Closed 保护资金。
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger("hk_mt5_bridge.exec_risk_guard")

TERMINAL_STATUSES = frozenset(
    {"FILLED", "PARTIAL", "REJECTED", "EXPIRED", "EMERGENCY_CLOSED", "EMERGENCY_CLOSE_FAILED"}
)
DEFAULT_MAX_RISK_PCT = 0.005
DEFAULT_DAILY_WARN_PCT = -0.012
DEFAULT_DAILY_LOCK_PCT = -0.020
DEFAULT_MARGIN_WARN_LEVEL = 500.0
DEFAULT_MARGIN_BLOCK_OPEN = 300.0
DEFAULT_MARGIN_FORCE_REDUCE = 150.0
DEFAULT_RATE_LIMIT_PER_MIN = 3
DEFAULT_RATE_LIMIT_PER_DAY = 30
DEFAULT_INTENT_MAX_TTL_SEC = 300
DEFAULT_SPREAD_MULTIPLIER = 3.0
DEFAULT_SPREAD_HARD_CAPS: dict[str, float] = {
    "XAUUSD-ECN": 45.0,
    "XAUUSD": 45.0,
}
DEFAULT_FALLBACK_SPREAD_CAP = 50.0
DEFAULT_MAX_LOTS_CAP_FALLBACK = 0.10
MACRO_BLACKOUT_PAD_SEC = 900  # 高危宏观事件前后 15 分钟
INDEX_HINT_KEYWORDS = ("NAS100", "US100", "US30", "SPX", "US500", "DJ30", "NDX")


@lru_cache(maxsize=1)
def get_ny_tz() -> ZoneInfo:
    """延迟解析 America/New_York 时区，避免缺 tzdata 时拖垮只读桥；缺失时显式报错禁止退化固定偏移。"""
    try:
        return ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError as exc:
        raise RuntimeError("缺少 tzdata 时区数据库，无法解析 America/New_York；请在 HK 节点安装 tzdata") from exc


def _to_finite_float(value: Any, default: float | None = None) -> tuple[float, bool]:
    if value is None:
        if default is None:
            return 0.0, False
        return float(default), math.isfinite(default)
    if isinstance(value, bool):
        return 0.0, False
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0, False
    if not math.isfinite(num):
        return 0.0, False
    return num, True


def utc_day_key(ts: int) -> str:
    """将 Unix 秒级时间戳转为 UTC 日期键 YYYY-MM-DD。"""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _floor_to_step(value: float, step: float) -> float:
    """使用 Decimal 按 volume_step 向下取整，规避 IEEE-754 二进制舍入越界。"""
    d_step = Decimal(str(step if step > 0 else 0.01))
    d_val = Decimal(str(max(0.0, value)))
    units = (d_val / d_step).to_integral_value(rounding=ROUND_FLOOR)
    return float(units * d_step)


def _normalize_symbol_limits(raw: Any) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for sym, cfg in raw.items():
            if isinstance(cfg, dict):
                result[str(sym)] = dict(cfg)
        return result
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("symbol"):
                result[str(item["symbol"])] = dict(item)
    return result


def _normalize_microstructure(raw: Any) -> dict[str, dict[str, float]]:
    """归一化品种点差中位数为 {symbol: {"*": val, "12": val, ...}}。"""
    result: dict[str, dict[str, float]] = {}
    if isinstance(raw, dict):
        for sym, cfg in raw.items():
            sym_key = str(sym)
            if isinstance(cfg, (int, float)):
                result.setdefault(sym_key, {})["*"] = float(cfg)
            elif isinstance(cfg, dict):
                val = _extract_median_spread(cfg)
                if val is not None:
                    result.setdefault(sym_key, {})["*"] = val
        return result
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict) or not item.get("symbol"):
                continue
            val = _extract_median_spread(item)
            if val is None:
                continue
            hour = item.get("hour_utc")
            bucket = "*" if hour is None else str(int(hour))
            result.setdefault(str(item["symbol"]), {})[bucket] = val
    return result


def _extract_median_spread(item: dict[str, Any]) -> float | None:
    for key in ("median_spread_points", "spread_median_points", "median_spread"):
        raw_val = item.get(key)
        if raw_val is not None:
            return float(raw_val)
    return None


def _try_chmod_private(path: str) -> None:
    """尽力收紧 SQLite 文件权限为 0600（Windows 等非 POSIX 文件系统安全忽略）。"""
    if path == ":memory:" or not os.path.exists(path):
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        return


class ExecLedgerDB:
    """HK 本地 SQLite WAL 幂等账本与风控状态持久化层。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            os.makedirs(parent, exist_ok=True)
        # isolation_level=None 配合显式 BEGIN IMMEDIATE，保证多连接竞争时的写事务原子性。
        self._conn = sqlite3.connect(db_path, timeout=10.0, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        _try_chmod_private(db_path)

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=FULL;")
            cur.execute("PRAGMA busy_timeout=5000;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS local_intents (
                    intent_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    result_json TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS risk_context (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rate_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    magic INTEGER NOT NULL,
                    ts INTEGER NOT NULL,
                    day_key TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_rate_log_magic_ts ON rate_log(magic, ts);
                CREATE INDEX IF NOT EXISTS idx_rate_log_magic_day ON rate_log(magic, day_key);
                CREATE TABLE IF NOT EXISTS magic_locks (
                    magic INTEGER PRIMARY KEY,
                    reason TEXT NOT NULL,
                    locked_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS symbol_locks (
                    symbol TEXT PRIMARY KEY,
                    reason TEXT NOT NULL,
                    locked_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS daily_risk_state (
                    day_key TEXT PRIMARY KEY,
                    day_start_equity REAL NOT NULL,
                    current_equity REAL NOT NULL,
                    drawdown_pct REAL NOT NULL,
                    warning_triggered INTEGER NOT NULL DEFAULT 0,
                    locked INTEGER NOT NULL DEFAULT 0,
                    lock_reason TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL
                );
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def try_acquire_intent(self, intent_id: str, payload: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        """原子抢占意图执行权；返回 ('ACQUIRED', None) | ('IN_FLIGHT', None) | ('TERMINAL', result)。"""
        now_ts = int(time.time())
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                cur.execute(
                    """
                    INSERT INTO local_intents (intent_id, status, payload_json, result_json, created_at, updated_at)
                    VALUES (?, 'IN_FLIGHT', ?, NULL, ?, ?)
                    """,
                    (intent_id, encoded, now_ts, now_ts),
                )
                cur.execute("COMMIT;")
                return "ACQUIRED", None
            except sqlite3.IntegrityError:
                row = cur.execute(
                    "SELECT status, result_json FROM local_intents WHERE intent_id = ?",
                    (intent_id,),
                ).fetchone()
                cur.execute("COMMIT;")
                if row is None or str(row["status"]) == "IN_FLIGHT":
                    return "IN_FLIGHT", None
                parsed = json.loads(row["result_json"]) if row["result_json"] else {}
                return "TERMINAL", parsed
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    def finalize_intent(self, intent_id: str, status: str, result: dict[str, Any]) -> None:
        """落盘意图终态；状态码强制大写并约束在预定义集合内。"""
        upper_status = status.strip().upper()
        if upper_status not in TERMINAL_STATUSES:
            raise ValueError(f"非法意图终态: {upper_status}")
        now_ts = int(time.time())
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                "UPDATE local_intents SET status = ?, result_json = ?, updated_at = ? WHERE intent_id = ?",
                (upper_status, encoded, now_ts, intent_id),
            )

    def get_intent(self, intent_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT intent_id, status, payload_json, result_json, created_at, updated_at FROM local_intents WHERE intent_id = ?",
                (intent_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "intent_id": str(row["intent_id"]),
            "status": str(row["status"]),
            "payload": json.loads(row["payload_json"]),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    def sync_risk_context(self, context: dict[str, Any]) -> dict[str, int]:
        """覆盖更新本地缓存的品种上限、点差中位数基线与宏观禁交事件。"""
        now_ts = int(time.time())
        counts: dict[str, int] = {}
        raw_limits = context.get("symbol_registry", context.get("symbol_limits"))
        raw_micro = context.get("symbol_microstructure", context.get("spread_medians"))
        raw_events = context.get("blackout_events")

        updates: list[tuple[str, str, int]] = []
        if raw_limits is not None:
            norm_limits = _normalize_symbol_limits(raw_limits)
            updates.append(("symbol_limits", json.dumps(norm_limits, ensure_ascii=False), now_ts))
            counts["symbol_limits"] = len(norm_limits)
        if raw_micro is not None:
            norm_micro = _normalize_microstructure(raw_micro)
            updates.append(("symbol_microstructure", json.dumps(norm_micro, ensure_ascii=False), now_ts))
            counts["symbol_microstructure"] = sum(len(v) for v in norm_micro.values())
        if raw_events is not None and isinstance(raw_events, list):
            clean_events = [e for e in raw_events if isinstance(e, dict)]
            updates.append(("blackout_events", json.dumps(clean_events, ensure_ascii=False), now_ts))
            counts["blackout_events"] = len(clean_events)

        if updates:
            with self._lock:
                cur = self._conn.cursor()
                cur.execute("BEGIN IMMEDIATE;")
                try:
                    cur.executemany(
                        """
                        INSERT INTO risk_context (key, value_json, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                        """,
                        updates,
                    )
                    cur.execute("COMMIT;")
                except Exception:
                    cur.execute("ROLLBACK;")
                    raise
        return counts

    def get_risk_context(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value_json FROM risk_context").fetchall()
        data: dict[str, Any] = {
            "symbol_limits": {},
            "symbol_microstructure": {},
            "blackout_events": [],
        }
        for row in rows:
            data[str(row["key"])] = json.loads(row["value_json"])
        return data

    def record_order_attempt(self, magic: int, ts: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO rate_log (magic, ts, day_key) VALUES (?, ?, ?)",
                (int(magic), int(ts), utc_day_key(int(ts))),
            )

    def count_rate(self, magic: int, now_ts: int) -> tuple[int, int]:
        """统计单 magic 近 60 秒（含边界）与当日 UTC 报单次数。"""
        day_key = utc_day_key(int(now_ts))
        window_start = int(now_ts) - 60
        with self._lock:
            min_row = self._conn.execute(
                "SELECT COUNT(1) AS cnt FROM rate_log WHERE magic = ? AND ts >= ? AND ts <= ?",
                (int(magic), window_start, int(now_ts)),
            ).fetchone()
            day_row = self._conn.execute(
                "SELECT COUNT(1) AS cnt FROM rate_log WHERE magic = ? AND day_key = ?",
                (int(magic), day_key),
            ).fetchone()
        return int(min_row["cnt"]), int(day_row["cnt"])

    def lock_magic(self, magic: int, reason: str) -> None:
        now_ts = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO magic_locks (magic, reason, locked_at) VALUES (?, ?, ?)
                ON CONFLICT(magic) DO UPDATE SET reason = excluded.reason, locked_at = excluded.locked_at
                """,
                (int(magic), reason[:128], now_ts),
            )

    def unlock_magic(self, magic: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM magic_locks WHERE magic = ?", (int(magic),))
        return cur.rowcount > 0

    def is_magic_locked(self, magic: int) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM magic_locks WHERE magic = ?", (int(magic),)).fetchone()
        return row is not None

    def lock_symbol(self, symbol: str, reason: str) -> None:
        now_ts = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO symbol_locks (symbol, reason, locked_at) VALUES (?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET reason = excluded.reason, locked_at = excluded.locked_at
                """,
                (str(symbol), reason[:128], now_ts),
            )

    def unlock_symbol(self, symbol: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM symbol_locks WHERE symbol = ?", (str(symbol),))
        return cur.rowcount > 0

    def is_symbol_locked(self, symbol: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM symbol_locks WHERE symbol = ?", (str(symbol),)).fetchone()
        return row is not None

    def update_daily_equity(self, day_key: str, equity: float) -> tuple[float, bool, str]:
        """更新当日净值并判定日内回撤；保留既有手动日损锁，且触发 -2.0% 后反弹不自动解锁。"""
        eq_val, eq_ok = _to_finite_float(equity)
        if not eq_ok or eq_val <= 0:
            raise ValueError(f"非法权益数值: {equity!r}")
        now_ts = int(time.time())
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                row = cur.execute(
                    "SELECT day_start_equity, warning_triggered, locked, lock_reason FROM daily_risk_state WHERE day_key = ?",
                    (day_key,),
                ).fetchone()
                if row is None:
                    start_eq = eq_val
                    warn, locked, lock_reason = 0, 0, ""
                else:
                    # 关键防绕过：首日先手动 set_daily_loss_lock (day_start_equity==0) 时，必须保留原锁状态与告警位。
                    existing_start = float(row["day_start_equity"])
                    start_eq = existing_start if existing_start > 0 else eq_val
                    warn = int(row["warning_triggered"])
                    locked = int(row["locked"])
                    lock_reason = str(row["lock_reason"])

                dd_pct = (eq_val - start_eq) / start_eq if start_eq > 0 else 0.0
                if dd_pct <= DEFAULT_DAILY_WARN_PCT:
                    warn = 1
                if not locked and dd_pct <= DEFAULT_DAILY_LOCK_PCT:
                    locked = 1
                    lock_reason = f"DAILY_LOSS_LIMIT:{dd_pct:.4%}"

                cur.execute(
                    """
                    INSERT INTO daily_risk_state (
                        day_key, day_start_equity, current_equity, drawdown_pct,
                        warning_triggered, locked, lock_reason, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(day_key) DO UPDATE SET
                        day_start_equity = excluded.day_start_equity,
                        current_equity = excluded.current_equity,
                        drawdown_pct = excluded.drawdown_pct,
                        warning_triggered = excluded.warning_triggered,
                        locked = excluded.locked,
                        lock_reason = excluded.lock_reason,
                        updated_at = excluded.updated_at
                    """,
                    (day_key, start_eq, eq_val, dd_pct, warn, locked, lock_reason, now_ts),
                )
                cur.execute("COMMIT;")
                return dd_pct, bool(locked), lock_reason
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    def set_daily_loss_lock(self, day_key: str, reason: str) -> None:
        now_ts = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO daily_risk_state (
                    day_key, day_start_equity, current_equity, drawdown_pct,
                    warning_triggered, locked, lock_reason, updated_at
                ) VALUES (?, 0.0, 0.0, 0.0, 1, 1, ?, ?)
                ON CONFLICT(day_key) DO UPDATE SET
                    locked = 1, warning_triggered = 1, lock_reason = excluded.lock_reason, updated_at = excluded.updated_at
                """,
                (day_key, reason[:128], now_ts),
            )

    def unlock_daily_loss(self, day_key: str) -> None:
        now_ts = int(time.time())
        with self._lock:
            self._conn.execute(
                "UPDATE daily_risk_state SET locked = 0, lock_reason = '', updated_at = ? WHERE day_key = ?",
                (now_ts, day_key),
            )

    def get_risk_snapshot(self) -> dict[str, Any]:
        today_key = utc_day_key(int(time.time()))
        with self._lock:
            daily_row = self._conn.execute(
                "SELECT * FROM daily_risk_state WHERE day_key = ?", (today_key,)
            ).fetchone()
            magic_rows = self._conn.execute("SELECT magic, reason, locked_at FROM magic_locks").fetchall()
            sym_rows = self._conn.execute("SELECT symbol, reason, locked_at FROM symbol_locks").fetchall()
            in_flight = self._conn.execute(
                "SELECT COUNT(1) AS cnt FROM local_intents WHERE status = 'IN_FLIGHT'"
            ).fetchone()
            total = self._conn.execute("SELECT COUNT(1) AS cnt FROM local_intents").fetchone()
        ctx = self.get_risk_context()
        return {
            "today_day_key": today_key,
            "daily_risk_state": dict(daily_row) if daily_row else None,
            "locked_magics": {str(r["magic"]): str(r["reason"]) for r in magic_rows},
            "locked_symbols": {str(r["symbol"]): str(r["reason"]) for r in sym_rows},
            "context_counts": {
                "symbol_limits": len(ctx["symbol_limits"]),
                "symbol_microstructure": len(ctx["symbol_microstructure"]),
                "blackout_events": len(ctx["blackout_events"]),
            },
            "in_flight_intents": int(in_flight["cnt"]),
            "total_intents": int(total["cnt"]),
        }


def _classify_exposure(intent: dict[str, Any]) -> tuple[bool, bool, float, list[str]]:
    """判定意图是否为纯平仓/纯减仓（逃生放行），并拒绝非法/非有限手数或 reduce_only 反手。"""
    try:
        direction = int(intent.get("target_direction", 0))
    except (TypeError, ValueError):
        return False, False, 0.0, ["INVALID_VOLUME_FIELDS"]
    target_lots, lots_ok = _to_finite_float(intent.get("target_lots", 0.0))
    current_signed, cur_ok = _to_finite_float(intent.get("current_signed_lots", 0.0))
    if not lots_ok or not cur_ok:
        return False, False, 0.0, ["INVALID_VOLUME_FIELDS"]

    if direction not in (-1, 0, 1) or target_lots < 0:
        return False, False, 0.0, ["INVALID_TARGET_EXPOSURE"]
    if direction == 0 and target_lots > 1e-9:
        return False, False, 0.0, ["INVALID_TARGET_EXPOSURE"]

    target_signed = direction * target_lots
    reduce_only = bool(intent.get("reduce_only", False))
    same_or_flat = current_signed == 0.0 or (target_signed * current_signed >= -1e-12)
    is_pure_reduction = reduce_only and (
        abs(target_signed) <= 1e-9 or (same_or_flat and abs(target_signed) <= abs(current_signed) + 1e-9)
    )
    if reduce_only and not is_pure_reduction:
        return False, False, target_signed, ["REDUCE_ONLY_VIOLATION"]
    return is_pure_reduction, True, target_signed, []


def _is_us_equity_index(symbol: str, sym_limit: dict[str, Any]) -> bool:
    if str(sym_limit.get("asset_class", "")).upper() == "INDEX":
        return True
    upper_sym = symbol.upper()
    return any(kw in upper_sym for kw in INDEX_HINT_KEYWORDS)


def _check_structural_blackout(symbol: str, sym_limit: dict[str, Any], now_ts: int) -> list[str]:
    reasons: list[str] = []
    utc_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    utc_mins = utc_dt.hour * 60 + utc_dt.minute
    if utc_mins >= 23 * 60 + 50 or utc_mins <= 15:
        reasons.append("BLACKOUT_ROLLOVER")

    # 延迟加载纽约时区处理夏/冬令时下的 FX 周末与美股开盘；缺 tzdata 时 Fail-Closed。
    try:
        ny_tz = get_ny_tz()
    except RuntimeError:
        logger.error("tzdata 缺失，Fail-Closed 拦截开仓")
        reasons.append("NY_TZDATA_MISSING")
        return reasons

    ny_dt = datetime.fromtimestamp(now_ts, tz=ny_tz)
    ny_mins = ny_dt.hour * 60 + ny_dt.minute
    is_fri_close = ny_dt.weekday() == 4 and ny_mins >= 16 * 60 + 30
    is_sat = ny_dt.weekday() == 5
    is_sun_open = ny_dt.weekday() == 6 and ny_mins <= 17 * 60 + 30
    if is_fri_close or is_sat or is_sun_open:
        reasons.append("BLACKOUT_WEEKEND")

    if _is_us_equity_index(symbol, sym_limit) and ny_dt.weekday() < 5:
        if 9 * 60 + 25 <= ny_mins <= 9 * 60 + 35:
            reasons.append("BLACKOUT_US_EQUITY_OPEN")
    return reasons


def _parse_event_ts(raw: Any) -> int | None:
    """兼容 Unix 秒时间戳与 ISO-8601 TIMESTAMPTZ 字符串；非法项返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return int(raw) if math.isfinite(float(raw)) and float(raw) > 0 else None
    text = str(raw).strip()
    if not text:
        return None
    try:
        num = float(text)
        return int(num) if math.isfinite(num) and num > 0 else None
    except ValueError:
        pass
    try:
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _event_matches_symbol(event: dict[str, Any], symbol: str, sym_limit: dict[str, Any]) -> bool:
    ev_symbols = {str(s).strip() for s in (event.get("symbols") or []) if s}
    single_sym = str(event.get("symbol") or "").strip()
    if single_sym:
        ev_symbols.add(single_sym)
    ev_tags = {str(t).upper() for t in (event.get("tags") or event.get("blackout_tags") or []) if t}
    if not ev_symbols and not ev_tags:
        return True
    if "*" in ev_tags or "ALL" in ev_tags or symbol in ev_symbols:
        return True
    sym_tags = {str(t).upper() for t in (sym_limit.get("blackout_tags") or []) if t}
    asset_class = str(sym_limit.get("asset_class", "")).upper()
    if asset_class:
        sym_tags.add(asset_class)
    return bool(sym_tags & ev_tags)


def _check_macro_blackout(
    events: list[dict[str, Any]], symbol: str, sym_limit: dict[str, Any], now_ts: int
) -> bool:
    for event in events:
        raw_start = event.get("start_ts") if event.get("start_ts") is not None else event.get("event_ts")
        start_ts = _parse_event_ts(raw_start)
        if start_ts is None:
            logger.warning("跳过非法 blackout_events 时间项: %r", raw_start)
            continue
        raw_end = event.get("end_ts")
        parsed_end = _parse_event_ts(raw_end) if raw_end is not None else None
        end_ts = parsed_end if parsed_end is not None else start_ts
        if not (start_ts - MACRO_BLACKOUT_PAD_SEC <= now_ts <= end_ts + MACRO_BLACKOUT_PAD_SEC):
            continue
        if _event_matches_symbol(event, symbol, sym_limit):
            return True
    return False


class L1RiskGuard:
    """HK 本地 L1 10 项硬风控评估器与保证金强减排序器。"""

    def __init__(self, ledger: ExecLedgerDB) -> None:
        self.ledger = ledger

    def _evaluate_spread(
        self,
        symbol: str,
        symbol_info: dict[str, Any],
        tick: dict[str, Any],
        sym_limit: dict[str, Any],
        micro_map: dict[str, dict[str, float]],
        now_ts: int,
    ) -> tuple[bool, float, float, str]:
        """校验点差是否触发熔断；基线缺失或为 0 时绝不除零，退化到保守品种硬上限。"""
        point, point_ok = _to_finite_float(symbol_info.get("point", 0.0), default=0.0)
        bid, bid_ok = _to_finite_float(tick.get("bid", 0.0), default=0.0)
        ask, ask_ok = _to_finite_float(tick.get("ask", 0.0), default=0.0)
        if not (point_ok and bid_ok and ask_ok):
            return False, -1.0, 0.0, "invalid_tick"
        if bid > 0 and ask >= bid and point > 0:
            spread_pts = (ask - bid) / point
        elif "spread" in symbol_info and symbol_info.get("spread") is not None:
            spread_pts, sp_ok = _to_finite_float(symbol_info["spread"])
            if not sp_ok or spread_pts < 0:
                return False, -1.0, 0.0, "invalid_tick"
        else:
            return False, -1.0, 0.0, "invalid_tick"

        hour_key = str(datetime.fromtimestamp(now_ts, tz=timezone.utc).hour)
        sym_buckets = micro_map.get(symbol) or {}
        median_raw = sym_buckets.get(hour_key, sym_buckets.get("*", 0.0))
        median, med_ok = _to_finite_float(median_raw, default=0.0)
        if med_ok and median > 0:
            limit = median * DEFAULT_SPREAD_MULTIPLIER
            explicit_cap, cap_ok = _to_finite_float(sym_limit.get("max_spread_points", 0.0), default=0.0)
            if cap_ok and explicit_cap > 0:
                limit = min(limit, explicit_cap)
            return spread_pts <= limit + 1e-9, spread_pts, limit, "microstructure_3x"

        fallback_raw = (
            sym_limit.get("max_spread_points")
            or DEFAULT_SPREAD_HARD_CAPS.get(symbol)
            or DEFAULT_FALLBACK_SPREAD_CAP
        )
        fallback_cap, fb_ok = _to_finite_float(fallback_raw, default=DEFAULT_FALLBACK_SPREAD_CAP)
        if not fb_ok or fallback_cap <= 0:
            fallback_cap = DEFAULT_FALLBACK_SPREAD_CAP
        return spread_pts <= fallback_cap + 1e-9, spread_pts, fallback_cap, "hard_cap_fallback"

    def _evaluate_open_risk(
        self,
        intent: dict[str, Any],
        symbol: str,
        equity: float,
        symbol_info: dict[str, Any],
        sym_limit: dict[str, Any],
        meta: dict[str, Any],
    ) -> list[str]:
        reasons: list[str] = []
        target_lots, lots_ok = _to_finite_float(intent.get("target_lots", 0.0), default=0.0)
        sl_points, sl_ok = _to_finite_float(intent.get("sl_points", 0.0), default=0.0)
        tp_points, tp_ok = _to_finite_float(intent.get("tp_points", 0.0), default=0.0)
        stops_level, stops_ok = _to_finite_float(symbol_info.get("trade_stops_level", 0.0), default=0.0)
        if not lots_ok or target_lots < 0:
            reasons.append("INVALID_VOLUME_FIELDS")
        if not sl_ok or not tp_ok or tp_points < 0 or not stops_ok:
            reasons.append("INVALID_SL_TP")
        elif sl_points <= 0:
            reasons.append("SL_REQUIRED")
        elif sl_points < stops_level:
            reasons.append("SL_BELOW_STOPS_LEVEL")

        max_lots_cap, cap_ok = _to_finite_float(sym_limit.get("max_lots_cap"), default=DEFAULT_MAX_LOTS_CAP_FALLBACK)
        if not cap_ok or max_lots_cap <= 0:
            max_lots_cap = DEFAULT_MAX_LOTS_CAP_FALLBACK
        meta["max_lots_cap"] = max_lots_cap
        meta["max_lots_cap_source"] = "symbol_limits" if sym_limit.get("max_lots_cap") else "fallback"
        if lots_ok and target_lots > max_lots_cap + 1e-9:
            reasons.append("MAX_LOTS_CAP_EXCEEDED")

        volume_max, vmax_ok = _to_finite_float(symbol_info.get("volume_max", 0.0), default=0.0)
        if vmax_ok and volume_max > 0 and lots_ok and target_lots > volume_max + 1e-9:
            reasons.append("VOLUME_MAX_EXCEEDED")

        tick_value, tv_ok = _to_finite_float(symbol_info.get("trade_tick_value", 0.0), default=0.0)
        tick_size, ts_ok = _to_finite_float(symbol_info.get("trade_tick_size", 0.0), default=0.0)
        point, pt_ok = _to_finite_float(symbol_info.get("point", 0.0), default=0.0)
        if not (tv_ok and ts_ok and pt_ok) or tick_value <= 0 or tick_size <= 0 or point <= 0 or not math.isfinite(equity) or equity <= 0:
            reasons.append("SYMBOL_RISK_SPEC_INVALID")
            return reasons
        if not (lots_ok and sl_ok and sl_points > 0):
            return reasons

        point_value = tick_value * (point / tick_size)
        risk_usd = target_lots * sl_points * point_value
        max_risk_usd = equity * DEFAULT_MAX_RISK_PCT
        if not math.isfinite(risk_usd) or not math.isfinite(max_risk_usd):
            reasons.append("SINGLE_TRADE_RISK_EXCEEDED")
            return reasons
        meta["risk_usd"] = round(risk_usd, 4)
        meta["max_risk_usd"] = round(max_risk_usd, 4)
        if risk_usd > max_risk_usd + 1e-9:
            reasons.append("SINGLE_TRADE_RISK_EXCEEDED")
        return reasons

    def evaluate_intent(
        self,
        intent: dict[str, Any],
        account: dict[str, Any],
        symbol_info: dict[str, Any],
        tick: dict[str, Any],
        bridge_state_name: str,
        now_ts: int,
    ) -> tuple[bool, list[str], dict[str, Any]]:
        """执行 L1 全部硬风控校验；纯平仓/纯减仓在冻结/黑窗/危机态下放行逃生。"""
        reasons: list[str] = []
        meta: dict[str, Any] = {"expired": False, "is_pure_reduction": False}
        symbol = str(intent.get("symbol", ""))
        magic = int(intent.get("magic", 0))
        valid_until = int(intent.get("valid_until", 0))

        # 1) TTL 校验：无论开仓或平仓均拦截僵尸意图。
        if now_ts > valid_until:
            reasons.append("INTENT_EXPIRED")
            meta["expired"] = True
        elif valid_until - now_ts > DEFAULT_INTENT_MAX_TTL_SEC:
            reasons.append("TTL_TOO_LONG")

        is_pure_reduction, exposure_valid, target_signed, exp_reasons = _classify_exposure(intent)
        reasons.extend(exp_reasons)
        meta["is_pure_reduction"] = is_pure_reduction
        meta["target_signed_lots"] = target_signed

        equity, eq_ok = _to_finite_float(account.get("equity", 0.0), default=0.0)
        day_key = utc_day_key(now_ts)
        if eq_ok and equity > 0:
            dd_pct, daily_locked, lock_reason = self.ledger.update_daily_equity(day_key, equity)
        else:
            dd_pct, daily_locked, lock_reason = 0.0, False, ""
        meta["daily_drawdown_pct"] = round(dd_pct, 6)
        meta["daily_lock_reason"] = lock_reason

        if is_pure_reduction and exposure_valid:
            return len(reasons) == 0, reasons, meta

        # 2) Dead-man / 冻结态 / 锁状态拦截所有非纯平仓（含反手开新仓）。
        if bridge_state_name in ("Degraded", "Frozen"):
            reasons.append(f"BRIDGE_STATE_{bridge_state_name.upper()}")
        if self.ledger.is_magic_locked(magic):
            reasons.append("MAGIC_LOCKED")
        if self.ledger.is_symbol_locked(symbol):
            reasons.append("SYMBOL_LOCKED")
        if not eq_ok or equity <= 0:
            reasons.append("INVALID_EQUITY")
        elif daily_locked:
            reasons.append("DAILY_LOSS_LOCKED")

        # 3) 最低保证金水平（MT5 空仓时 margin==0 且 margin_level==0，不得误杀首单）。
        margin, margin_ok = _to_finite_float(account.get("margin", 0.0), default=0.0)
        margin_level, ml_ok = _to_finite_float(account.get("margin_level", 0.0), default=0.0)
        if not margin_ok or not ml_ok or margin < 0 or margin_level < 0:
            reasons.append("INVALID_MARGIN")
        elif (margin > 0 or margin_level > 0) and margin_level < DEFAULT_MARGIN_BLOCK_OPEN:
            reasons.append("MARGIN_LEVEL_LOW")

        ctx = self.ledger.get_risk_context()
        sym_limit = ctx["symbol_limits"].get(symbol, {})
        reasons.extend(self._evaluate_open_risk(intent, symbol, equity, symbol_info, sym_limit, meta))

        # 4) 动态点差熔断（无基线退化保守硬上限，绝不除零）。
        spread_ok, spread_pts, spread_limit, spread_src = self._evaluate_spread(
            symbol, symbol_info, tick, sym_limit, ctx["symbol_microstructure"], now_ts
        )
        meta["spread_points"] = round(spread_pts, 2) if math.isfinite(spread_pts) else -1.0
        meta["spread_limit_points"] = round(spread_limit, 2) if math.isfinite(spread_limit) else 0.0
        meta["spread_limit_source"] = spread_src
        if not spread_ok:
            reasons.append("SPREAD_CIRCUIT_BREAKER" if spread_src != "invalid_tick" else "INVALID_TICK")

        # 5) 报单频控防循环发疯：超限自动锁定该 magic。
        per_min, per_day = self.ledger.count_rate(magic, now_ts)
        meta["rate_per_min"] = per_min
        meta["rate_per_day"] = per_day
        if per_min >= DEFAULT_RATE_LIMIT_PER_MIN or per_day >= DEFAULT_RATE_LIMIT_PER_DAY:
            self.ledger.lock_magic(magic, f"RATE_LIMIT_EXCEEDED:min={per_min},day={per_day}")
            reasons.append("RATE_LIMIT_EXCEEDED")

        # 6) 结构窗口 + 宏观 blackout_events ±15m。
        reasons.extend(_check_structural_blackout(symbol, sym_limit, now_ts))
        if _check_macro_blackout(ctx["blackout_events"], symbol, sym_limit, now_ts):
            reasons.append("BLACKOUT_MACRO_EVENT")

        return len(reasons) == 0, reasons, meta

    def select_margin_deleveraging_candidates(
        self, positions: list[dict[str, Any]], symbol_spreads: dict[str, float]
    ) -> list[dict[str, Any]]:
        """保证金 < 150% 强减候选排序：亏损最大优先，同亏损点差占比最小优先，按 step 向下取整减 50%。"""
        ranked: list[dict[str, Any]] = []
        for pos in positions:
            symbol = str(pos.get("symbol", ""))
            pnl = float(pos.get("profit", 0.0) or 0.0) + float(pos.get("swap", 0.0) or 0.0)
            raw_spread = symbol_spreads.get(symbol)
            spread_ratio = float(raw_spread) if raw_spread is not None and float(raw_spread) > 0 else float("inf")
            volume = float(pos.get("volume", 0.0) or 0.0)
            step = float(pos.get("volume_step", 0.01) or 0.01)
            vmin = float(pos.get("volume_min", 0.01) or 0.01)
            half = _floor_to_step(volume * 0.5, step)
            close_full = half < vmin or (volume - half) < vmin
            reduce_volume = volume if close_full else half
            item = dict(pos)
            item.update(
                {
                    "pnl": round(pnl, 4),
                    "spread_ratio": spread_ratio,
                    "reduce_volume": round(reduce_volume, 8),
                    "close_full": close_full,
                }
            )
            ranked.append(item)
        ranked.sort(key=lambda p: (p["pnl"], p["spread_ratio"], int(p.get("ticket", 0))))
        return ranked
