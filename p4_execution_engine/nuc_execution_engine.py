#!/usr/bin/env python3
"""P4 Task 4：NUC :8704 同源信号执行引擎、L0/L2 组合风控与三向对账服务（纯标准库）。

核心红线:
1. 端口严格绑定 172.17.0.1:8704，硬禁止占用 FRM :8703。
2. 独立写签名严格读取 BRIDGE_EXEC_HMAC_SECRET，严禁读取/复用只读 BRIDGE_HMAC_SECRET；
   签名原文严格为 {ts}.{METHOD}.{path[?query]}.{body}。
3. HK 终态写回 PG exec_intent.status 前一律转小写，其中 EMERGENCY_CLOSE_FAILED
   强制映射为 reconcile_mismatch 并写入 reconcile_audit + 触发 P0 紧急告警。
4. L2 组合最大回撤触及 -6.0% 时默认仅触发 freeze_only（绝不自动 flatten_and_freeze）。
5. L2 敞口核算与落库阶段使用 pg_advisory_xact_lock(9041003) 串行化防止并发穿透。
6. 所有外部 JSON 解析严禁 NaN/Infinity；所有落库 JSONB 强制使用 Hex Guard 防注入。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import logging
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

ENGINE_DIR = Path(__file__).resolve().parent
BT_ENGINE_DIR = ENGINE_DIR.parent / "p3_research_pipeline" / "backtest_engine"

for _p in (str(ENGINE_DIR), str(BT_ENGINE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from engine_core import (  # noqa: E402
    _apply_l0_gate_to_risk_fraction,
    _asset_class_to_bucket,
    _build_risk_timeline,
    _calc_lots,
)
from eval_latest_signal import evaluate_latest_signal  # noqa: E402
from strategy_sdk import SymbolSpec  # noqa: E402

DEFAULT_BIND_HOST = "172.17.0.1"
DEFAULT_PORT = 8704
FORBIDDEN_PORTS = frozenset({8703})
ADVISORY_LOCK_KEY = 9041003

EXEC_INTENT_VALID_STATUSES = frozenset(
    {
        "pending",
        "sent",
        "filled",
        "partial",
        "rejected",
        "expired",
        "reconcile_mismatch",
        "emergency_closed",
    }
)

TIMEFRAME_SECONDS: dict[str, int] = {
    "M1": 60,
    "M5": 300,
    "M15": 900,
    "H1": 3600,
    "H4": 14400,
    "D1": 86400,
}

# 忽略不代表宏观事件共振方向的通用运维禁交标签
IGNORED_MACRO_TAGS = frozenset({"DAILY_ROLLOVER", "WEEKEND_GAP", "MAINTENANCE"})

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,96}$")
SYMBOL_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
DEAL_INTENT_COMMENT_RE = re.compile(r"int(?:ent)?:([A-Za-z0-9_-]{6,64})")

DEFAULT_INTENT_TTL_SEC = 300
DANGLING_SENT_TIMEOUT_SEC = 120
PORTFOLIO_WARN_DD_PCT = -4.0
PORTFOLIO_FREEZE_DD_PCT = -6.0
STRATEGY_DD_HARD_CAP_PCT = 3.0
STRATEGY_BT_DD_MULTIPLIER = 1.5
SAME_DIR_MACRO_RISK_CAP_PCT = 1.0
TOTAL_OPEN_RISK_CAP_PCT = 2.5

logger = logging.getLogger("nuc_execution_engine")


def _reject_non_finite_json(token: str) -> Any:
    raise ValueError(f"JSON 含非法非有限数值: {token}")


def parse_json_strict(raw: bytes | str) -> dict[str, Any]:
    """严格解析 JSON 对象，拒收 NaN/Infinity/-Infinity。"""
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    parsed = json.loads(text, parse_constant=_reject_non_finite_json)
    if not isinstance(parsed, dict):
        raise ValueError("JSON 顶层必须为对象")
    return parsed


def _hex_jsonb_expr(obj: Any) -> str:
    encoded = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8").hex()
    return f"convert_from(decode('{encoded}', 'hex'), 'UTF8')::jsonb"


def _hex_text_expr(value: str) -> str:
    encoded = str(value).encode("utf-8").hex()
    return f"convert_from(decode('{encoded}', 'hex'), 'UTF8')"


def _safe_identifier(value: str, label: str) -> str:
    text = str(value).strip()
    if not SAFE_ID_RE.match(text):
        raise ValueError(f"非法 {label}: {text!r}")
    return text


def _safe_symbol(value: str) -> str:
    text = str(value).strip()
    if not SYMBOL_RE.match(text):
        raise ValueError(f"非法 symbol: {text!r}")
    return text


def _to_unix_ts(raw: Any) -> int:
    if isinstance(raw, (int, float)):
        if not math.isfinite(float(raw)):
            raise ValueError(f"非法非有限时间戳: {raw!r}")
        return int(raw)
    text = str(raw).strip()
    if text.isdigit():
        return int(text)
    normalized = text.replace("Z", "+00:00")
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return int(parsed.timestamp())


def build_deterministic_intent_id(
    strategy_id: str,
    magic: int,
    symbol: str,
    timeframe: str,
    bar_time: int,
    action: str,
    target_direction: int,
    target_lots: float,
) -> str:
    """生成 24 位小写十六进制确定性 intent_id，确保同一收盘柱重试完全幂等。"""
    raw = (
        f"{strategy_id}:{int(magic)}:{symbol}:{timeframe}:"
        f"{int(bar_time)}:{action}:{int(target_direction)}:{target_lots}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def filter_closed_bars(bars: list[dict[str, Any]], timeframe: str, now_ts: int) -> list[dict[str, Any]]:
    """严格剔除 bar_time + interval_sec > now_ts 的未收盘当前柱并按时间升序返回。"""
    if timeframe not in TIMEFRAME_SECONDS:
        raise ValueError(f"不支持的周期: {timeframe}")
    interval = TIMEFRAME_SECONDS[timeframe]
    closed: list[dict[str, Any]] = []
    for bar in bars:
        raw_ts = bar["time"] if "time" in bar else bar["bar_time"]
        bar_ts = _to_unix_ts(raw_ts)
        if bar_ts + interval <= int(now_ts):
            item = dict(bar)
            item["time"] = bar_ts
            closed.append(item)
    closed.sort(key=lambda b: int(b["time"]))
    return closed


def load_exec_hmac_secret(env: dict[str, str] | None = None) -> bytes:
    """仅读取独立写密钥 BRIDGE_EXEC_HMAC_SECRET，严禁复用只读 BRIDGE_HMAC_SECRET。"""
    src = os.environ if env is None else env
    exec_secret = src.get("BRIDGE_EXEC_HMAC_SECRET", "").strip()
    if not exec_secret:
        raise ValueError("缺少独立执行写密钥 BRIDGE_EXEC_HMAC_SECRET")
    readonly_secret = src.get("BRIDGE_HMAC_SECRET", "").strip()
    if readonly_secret and hmac.compare_digest(exec_secret, readonly_secret):
        raise ValueError("严禁将只读 BRIDGE_HMAC_SECRET 复用为 BRIDGE_EXEC_HMAC_SECRET")
    return exec_secret.encode("utf-8")


def build_exec_hmac_headers(
    exec_secret: bytes,
    method: str,
    path_and_query: str,
    body: bytes = b"",
    timestamp: int | None = None,
) -> dict[str, str]:
    """按权威写签名原文 {ts}.{METHOD}.{path[?query]}.{body} 构造请求头。"""
    if not exec_secret:
        raise ValueError("exec_secret 不能为空")
    ts = str(int(time.time() if timestamp is None else timestamp))
    signing_payload = f"{ts}.{method.upper()}.{path_and_query}.".encode("utf-8") + body
    sig = hmac.new(exec_secret, signing_payload, hashlib.sha256).hexdigest()
    return {
        "X-Exec-Timestamp": ts,
        "X-Exec-Signature": sig,
    }


def normalize_hk_status(raw_status: Any) -> tuple[str, bool]:
    """将 HK 大写终态映射为 PG 8 状态小写枚举；返回 (pg_status, needs_p0_audit)。"""
    lowered = str(raw_status or "").strip().lower()
    if lowered == "emergency_close_failed":
        return "reconcile_mismatch", True
    if lowered in EXEC_INTENT_VALID_STATUSES:
        return lowered, (lowered == "reconcile_mismatch")
    return "reconcile_mismatch", True


def validate_service_config(bind_host: str, port: int, auth_token: str, exec_secret: bytes) -> None:
    """启动前配置红线校验：严禁占用 FRM :8703，且鉴权密钥非空。"""
    if not bind_host.strip():
        raise ValueError("EXEC_BIND_HOST 不能为空")
    if int(port) in FORBIDDEN_PORTS or not (1 <= int(port) <= 65535):
        raise ValueError(f"非法或受保护端口: {port}（严禁占用 FRM :8703）")
    if not auth_token.strip():
        raise ValueError("EXEC_AUTH_TOKEN 不能为空")
    if not exec_secret:
        raise ValueError("BRIDGE_EXEC_HMAC_SECRET 不能为空")


def _extract_macro_tags(symbol_spec: dict[str, Any]) -> set[str]:
    raw_tags = symbol_spec.get("blackout_tags") or []
    tags = {str(t).strip().upper() for t in raw_tags if str(t).strip()}
    macro = tags - IGNORED_MACRO_TAGS
    if macro:
        return macro
    asset_class = str(symbol_spec.get("asset_class") or "").strip().upper()
    return {f"ASSET:{asset_class}"} if asset_class else set()


def _is_valid_hitl_signoff(hitl_signoff: dict[str, Any] | None) -> bool:
    """校验来自权威只追加表 agent_decision_log 的最新 HITL_HUMAN 签字记录。"""
    if not hitl_signoff or not isinstance(hitl_signoff, dict):
        return False
    if str(hitl_signoff.get("actor") or "") != "human_cio":
        return False
    if str(hitl_signoff.get("defense_line") or "") != "HITL_HUMAN":
        return False
    if bool(hitl_signoff.get("veto_flag", False)):
        return False
    return str(hitl_signoff.get("hitl_status") or "") == "approved_by_human"


def _has_hitl_signoff(
    gate_artifact: dict[str, Any] | None,
    hitl_signoff: dict[str, Any] | None = None,
) -> bool:
    """优先依据 agent_decision_log 权威记录校验，不再仅信任可 UPDATE 的 gate_artifact.payload。"""
    if hitl_signoff is not None:
        return _is_valid_hitl_signoff(hitl_signoff)
    if not gate_artifact or not isinstance(gate_artifact, dict):
        return False
    payload = gate_artifact.get("payload") if isinstance(gate_artifact.get("payload"), dict) else {}
    defense_line = str(payload.get("defense_line") or gate_artifact.get("defense_line") or "")
    hitl_status = str(payload.get("hitl_status") or gate_artifact.get("hitl_status") or "")
    if defense_line != "HITL_HUMAN":
        return False
    return hitl_status == "approved_by_human"


def _parse_persist_gate(raw: str) -> str:
    """容错解析 psql 事务输出（跳过 BEGIN/COMMIT/空行/命令标签），识别锁内门禁判定结果。"""
    ignored_exact = {"BEGIN", "COMMIT", "ROLLBACK", "DO", "SELECT"}
    for line in reversed((raw or "").splitlines()):
        cleaned = line.strip()
        if not cleaned or cleaned.upper() in ignored_exact:
            continue
        if cleaned.startswith(("INSERT ", "UPDATE ", "DELETE ", "SELECT ")):
            continue
        if cleaned == "BLOCKED_CONCURRENT_CAP":
            return "BLOCKED_CONCURRENT_CAP"
        if cleaned == "ACQUIRED":
            return "ACQUIRED"
        if cleaned.startswith("TERMINAL:"):
            return cleaned
        if cleaned in ("filled", "partial", "rejected", "expired", "reconcile_mismatch", "emergency_closed"):
            return f"TERMINAL:{cleaned}"
        if cleaned in ("pending", "sent", "1"):
            return "ACQUIRED"
    return "BLOCKED_CONCURRENT_CAP"


def _calc_dd_pct(state: dict[str, Any] | None, current_equity: float) -> float:
    stored = state.get("current_dd_pct") if state else None
    dd_val = float(stored) if stored is not None else 0.0
    hwm = float((state or {}).get("hwm_equity") or 0.0)
    if hwm > 0.0 and current_equity > 0.0:
        live_dd = ((current_equity - hwm) / hwm) * 100.0
        dd_val = min(dd_val, live_dd)
    return round(dd_val, 4)


def _extract_bucket_scales(risk_gate: dict[str, Any]) -> dict[str, float]:
    scales: dict[str, float] = {}
    raw_dict = risk_gate.get("bucket_scales")
    if isinstance(raw_dict, dict):
        for k, v in raw_dict.items():
            if v is not None:
                scales[str(k).strip().upper()] = float(v)
    raw_list = risk_gate.get("bucket_risk_gates")
    if isinstance(raw_list, list):
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            bucket = str(item.get("bucket") or item.get("asset_bucket") or "").strip().upper()
            val = item.get("bucket_position_scale")
            if val is None:
                val = item.get("position_scale", item.get("scale"))
            if bucket and val is not None:
                scales[bucket] = float(val)
    return scales


def _normalize_positions_by_magic(raw: Any) -> dict[int, list[dict[str, Any]]]:
    result: dict[int, list[dict[str, Any]]] = {}
    if not isinstance(raw, dict):
        return result
    for magic_key, items in raw.items():
        try:
            magic_int = int(magic_key)
        except (TypeError, ValueError):
            continue
        if isinstance(items, list):
            result[magic_int] = [dict(p) for p in items if isinstance(p, dict)]
    return result


def _signed_volume_from_position(pos: dict[str, Any]) -> float:
    vol = float(pos.get("volume", 0.0) or 0.0)
    ptype = pos.get("type")
    if isinstance(ptype, str):
        sign = 1.0 if ptype.upper() == "BUY" else -1.0
    else:
        sign = 1.0 if int(ptype or 0) == 0 else -1.0
    return round(sign * vol, 8)


def _calc_arrival_slippage_points(
    side: str,
    exec_price: float,
    expected_price: float | None,
    point: float,
) -> float | None:
    if expected_price is None or point <= 0.0:
        return None
    diff = (exec_price - expected_price) if side == "BUY" else (expected_price - exec_price)
    return round(diff / point, 2)


def _calc_position_risk_pct(lots: float, sl_points: float, spec: SymbolSpec, equity: float) -> float:
    """按实际目标手数与止损点数反算占实时净值的风险百分比(%)，供 reduce 剩余敞口精准落库。"""
    if lots <= 0.0 or sl_points <= 0.0 or equity <= 0.0 or spec.trade_tick_size <= 0.0:
        return 0.0
    val_per_point = (spec.point / spec.trade_tick_size) * spec.trade_tick_value
    return round((lots * sl_points * val_per_point / equity) * 100.0, 4)


class L2PortfolioRiskGuard:
    """NUC 侧 L2 组合风控闸门（所有回撤与风险字段单位均为百分比数值 %，如 -6.0 代表 -6.0%）。"""

    def evaluate(
        self,
        *,
        strategy: dict[str, Any],
        gate_artifact: dict[str, Any] | None,
        symbol_spec: dict[str, Any],
        action: str,
        reduce_only: bool,
        candidate_risk_pct: float,
        target_direction: int,
        portfolio_state: dict[str, Any] | None,
        strategy_state: dict[str, Any] | None,
        open_exposures: list[dict[str, Any]],
        backtest_max_dd_pct: float | None = None,
        equity: float = 0.0,
        hitl_signoff: dict[str, Any] | None = None,
    ) -> tuple[bool, list[str], dict[str, Any]]:
        reasons: list[str] = []
        warnings: list[str] = []
        recommended_action = "none"
        recommended_strategy_status: str | None = None

        port_dd_pct = _calc_dd_pct(portfolio_state, equity)
        strat_dd_pct = _calc_dd_pct(strategy_state, 0.0)
        port_status = str((portfolio_state or {}).get("status") or "ACTIVE").upper()
        strat_status = str((strategy_state or {}).get("status") or "ACTIVE").upper()

        # 组合回撤硬限 -6.0%：默认动作固定 freeze_only（绝不自动全平）
        if port_dd_pct <= PORTFOLIO_FREEZE_DD_PCT:
            recommended_action = "freeze_only"
            reasons.append("PORTFOLIO_MAX_DD_BREACH")
        elif port_dd_pct <= PORTFOLIO_WARN_DD_PCT:
            warnings.append("PORTFOLIO_DD_WARN")

        # 单策略失效熔断：回撤幅度超 1.5× 回测 MaxDD 或超 3.0% 净值
        strat_dd_mag = max(0.0, -strat_dd_pct)
        bt_dd_limit = (
            abs(float(backtest_max_dd_pct)) * STRATEGY_BT_DD_MULTIPLIER
            if backtest_max_dd_pct is not None and float(backtest_max_dd_pct) > 0.0
            else None
        )
        if strat_dd_mag > STRATEGY_DD_HARD_CAP_PCT or (bt_dd_limit is not None and strat_dd_mag > bt_dd_limit):
            recommended_strategy_status = "PAUSED"
            reasons.append("STRATEGY_DD_BREACH")

        if not reduce_only:
            self._check_entry_gates(
                strategy=strategy,
                gate_artifact=gate_artifact,
                symbol_spec=symbol_spec,
                port_status=port_status,
                strat_status=strat_status,
                reasons=reasons,
                hitl_signoff=hitl_signoff,
            )
            total_risk, corr_risk = self._check_exposure_caps(
                strategy=strategy,
                symbol_spec=symbol_spec,
                target_direction=target_direction,
                candidate_risk_pct=candidate_risk_pct,
                open_exposures=open_exposures,
                reasons=reasons,
            )
        else:
            total_risk = sum(float(e.get("risk_pct", 0.0) or 0.0) for e in open_exposures)
            corr_risk = 0.0

        meta = {
            "action": action,
            "reduce_only": reduce_only,
            "portfolio_dd_pct": port_dd_pct,
            "strategy_dd_pct": strat_dd_pct,
            "backtest_max_dd_limit_pct": bt_dd_limit,
            "total_risk_after_pct": round(total_risk, 4),
            "correlated_macro_risk_after_pct": round(corr_risk, 4),
            "warnings": warnings,
            "recommended_action": recommended_action,
            "recommended_strategy_status": recommended_strategy_status,
        }
        # 纯减仓/平仓不受 L2 冻结与敞口拦截，保证危机下风险可收敛
        if reduce_only:
            return True, [], meta
        return (len(reasons) == 0), reasons, meta

    def _check_entry_gates(
        self,
        *,
        strategy: dict[str, Any],
        gate_artifact: dict[str, Any] | None,
        symbol_spec: dict[str, Any],
        port_status: str,
        strat_status: str,
        reasons: list[str],
        hitl_signoff: dict[str, Any] | None = None,
    ) -> None:
        if str(strategy.get("stage") or "").upper() != "G5":
            reasons.append("STRATEGY_STAGE_NOT_G5")
        if not _has_hitl_signoff(gate_artifact, hitl_signoff=hitl_signoff):
            reasons.append("MISSING_HITL_SIGN_OFF")
        if str(symbol_spec.get("status") or "").lower() not in ("paper_demo", "live"):
            reasons.append("SYMBOL_NOT_TRADEABLE")
        if port_status == "FROZEN":
            reasons.append("PORTFOLIO_FROZEN")
        if strat_status in ("PAUSED", "FROZEN"):
            reasons.append("STRATEGY_PAUSED")

    def _check_exposure_caps(
        self,
        *,
        strategy: dict[str, Any],
        symbol_spec: dict[str, Any],
        target_direction: int,
        candidate_risk_pct: float,
        open_exposures: list[dict[str, Any]],
        reasons: list[str],
    ) -> tuple[float, float]:
        cand_tags = _extract_macro_tags(symbol_spec)
        cand_sid = str(strategy.get("strategy_id") or "")
        cand_magic = int(strategy.get("magic") or 0)
        cand_symbol = str(symbol_spec.get("symbol") or "")
        total_open = 0.0
        same_dir_macro = 0.0
        for exp in open_exposures:
            # 仅扣除即将被本次新目标总敞口替换的同一 (strategy_id, magic, symbol) 旧仓位，保留同策略跨品种敞口
            exp_sid = str(exp.get("strategy_id") or "")
            exp_symbol = str(exp.get("symbol") or "")
            exp_magic = int(exp.get("magic")) if exp.get("magic") is not None else cand_magic
            if cand_sid and cand_symbol and exp_sid == cand_sid and exp_symbol == cand_symbol and exp_magic == cand_magic:
                continue
            r_pct = float(exp.get("risk_pct", 0.0) or 0.0)
            total_open += r_pct
            if int(exp.get("direction", 0) or 0) != int(target_direction):
                continue
            exp_tags = _extract_macro_tags(exp)
            if cand_tags & exp_tags:
                same_dir_macro += r_pct
        total_after = total_open + float(candidate_risk_pct)
        corr_after = same_dir_macro + float(candidate_risk_pct)
        if corr_after > SAME_DIR_MACRO_RISK_CAP_PCT + 1e-9:
            reasons.append("CORRELATED_MACRO_RISK_CAP_EXCEEDED")
        if total_after > TOTAL_OPEN_RISK_CAP_PCT + 1e-9:
            reasons.append("TOTAL_RISK_CAP_EXCEEDED")
        return total_after, corr_after


def _default_pg_query(sql: str, psql_vars: dict[str, str] | None = None) -> str:
    pg_container = os.environ.get("PG_CONTAINER", "n8n_postgres")
    # CISA 最小特权：默认固定最小权限应用账号 quant_app，严禁回落读取容器 POSTGRES_USER 超级用户
    pg_user = os.environ.get("PG_USER", "quant_app").strip() or "quant_app"
    cmd = [
        "docker", "exec", "-i", pg_container,
        "psql", "-q", "-v", "ON_ERROR_STOP=1",
        "-U", pg_user, "-d", "quant_ops",
        "-t", "-A",
    ]
    for k, v in (psql_vars or {}).items():
        cmd.extend(["-v", f"{k}={v}"])
    res = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(f"psql 执行失败 (exit {res.returncode}): {res.stderr.strip()}")
    return res.stdout.strip()


def _default_gitea_fetcher(file_path: str, ref: str) -> str:
    gitea_url = os.environ.get("GITEA_URL", "http://127.0.0.1:3001").rstrip("/")
    gitea_repo = os.environ.get("GITEA_REPO", "quant_cio/quant-strategies")
    gitea_token = os.environ.get("GITEA_TOKEN", "").strip()
    clean_path = file_path.lstrip("/")
    url = f"{gitea_url}/api/v1/repos/{gitea_repo}/raw/{urllib.parse.quote(clean_path)}?ref={urllib.parse.quote(ref)}"
    headers = {"Authorization": f"token {gitea_token}"} if gitea_token else {}
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read().decode("utf-8")


def _default_gitea_branch_checker(git_commit: str) -> bool:
    """校验 git_commit 是否属于 Gitea 受保护 main 分支历史（Fail-closed）。"""
    commit = str(git_commit or "").strip()
    if not re.match(r"^[0-9a-fA-F]{7,64}$", commit):
        return False
    gitea_url = os.environ.get("GITEA_URL", "http://127.0.0.1:3001").rstrip("/")
    gitea_repo = os.environ.get("GITEA_REPO", "quant_cio/quant-strategies")
    gitea_token = os.environ.get("GITEA_TOKEN", "").strip()
    headers = {"Authorization": f"token {gitea_token}"} if gitea_token else {}

    branch_url = f"{gitea_url}/api/v1/repos/{gitea_repo}/branches/main"
    try:
        req = urllib.request.Request(branch_url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            branch_info = parse_json_strict(resp.read())
        head_id = str((branch_info.get("commit") or {}).get("id") or "").lower()
        if head_id and (head_id == commit.lower() or head_id.startswith(commit.lower())):
            return True
        cmp_url = f"{gitea_url}/api/v1/repos/{gitea_repo}/compare/main...{urllib.parse.quote(commit)}"
        req_cmp = urllib.request.Request(cmp_url, headers=headers, method="GET")
        with urllib.request.urlopen(req_cmp, timeout=10) as resp:
            cmp_info = parse_json_strict(resp.read())
        total_commits = cmp_info.get("total_commits")
        return isinstance(total_commits, int) and total_commits == 0
    except Exception as exc:  # noqa: BLE001
        logger.warning("校验 Gitea main 分支归属失败（Fail-closed 拒单）: commit=%s err=%s", commit, exc)
        return False


def _default_frm_fetcher() -> dict[str, Any]:
    frm_url = os.environ.get("FRM_RISK_GATE_URL", "http://172.17.0.1:8703/api/v1/quant-team/risk-gate")
    frm_token = (os.environ.get("FRM_QUANT_SERVICE_TOKEN") or os.environ.get("FRM_SERVICE_TOKEN") or "").strip()
    headers = {"Accept": "application/json"}
    if frm_token:
        headers["X-FRM-Service-Token"] = frm_token
    req = urllib.request.Request(frm_url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=8) as resp:
        return parse_json_strict(resp.read())


def _default_hk_request_factory(exec_secret: bytes) -> Callable[[str, str, bytes], tuple[int, dict[str, Any]]]:
    hk_base = os.environ.get("HK_BRIDGE_URL", "http://100.84.210.46:8700").rstrip("/")

    def _send(method: str, path_and_query: str, body: bytes = b"") -> tuple[int, dict[str, Any]]:
        headers = build_exec_hmac_headers(exec_secret, method, path_and_query, body)
        if body:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{hk_base}{path_and_query}",
            data=body if body else None,
            headers=headers,
            method=method.upper(),
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                return resp.status, (parse_json_strict(raw) if raw.strip() else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            detail = parse_json_strict(raw) if raw.strip().startswith(b"{") else {"detail": raw.decode("utf-8", "replace")}
            return exc.code, detail

    return _send


def _default_alert_sender(title: str, body: str) -> None:
    logger.critical("ALERT | %s | %s", title, body)
    webhook = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
    if not webhook:
        return
    payload = json.dumps(
        {"msg_type": "text", "content": {"text": f"[P4-EXEC] {title}\n{body}"}},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(webhook, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp.read()
    except Exception as exc:  # noqa: BLE001
        logger.error("飞书告警发送失败: %s", exc)


class ExecutionEngineService:
    """P4 NUC 执行引擎核心编排（全部外部 I/O 依赖注入，零耦合易测试）。"""

    def __init__(
        self,
        *,
        pg_query: Callable[[str, dict[str, str] | None], str],
        gitea_fetcher: Callable[[str, str], str],
        frm_fetcher: Callable[[], dict[str, Any]],
        hk_request: Callable[[str, str, bytes], tuple[int, dict[str, Any]]],
        sandbox_evaluator: Callable[[dict[str, Any]], dict[str, Any]],
        hk_snapshot_fetcher: Callable[[], dict[str, Any]],
        alert_sender: Callable[[str, str], None] | None = None,
        clock: Callable[[], int] | None = None,
        exec_hmac_secret: bytes | None = None,
        gitea_branch_checker: Callable[[str], bool] | None = None,
    ) -> None:
        self._pg_query = pg_query
        self._gitea_fetcher = gitea_fetcher
        self._gitea_branch_checker = gitea_branch_checker or _default_gitea_branch_checker
        self._frm_fetcher = frm_fetcher
        self._hk_request = hk_request
        self._sandbox_evaluator = sandbox_evaluator
        self._hk_snapshot_fetcher = hk_snapshot_fetcher
        self._alert = alert_sender or _default_alert_sender
        self._clock = clock or (lambda: int(time.time()))
        self._exec_hmac_secret = exec_hmac_secret
        self._l2_guard = L2PortfolioRiskGuard()

    def _query_json(self, sql: str, psql_vars: dict[str, str] | None = None, default: Any = None) -> Any:
        out = self._pg_query(sql, psql_vars)
        if not out or not out.strip():
            return default
        return json.loads(out.strip(), parse_constant=_reject_non_finite_json)

    def _record_audit(
        self,
        *,
        trace_id: str,
        workflow_id: str,
        ref_id: str,
        actor: str,
        action: str,
        strategy_id: str | None,
        defense_line: str,
        verdict: dict[str, Any],
        veto_flag: bool = False,
        hitl_status: str = "not_required",
        input_snapshot: dict[str, Any] | None = None,
        output_text: str = "",
    ) -> None:
        detail_expr = _hex_jsonb_expr(verdict)
        input_expr = _hex_jsonb_expr(input_snapshot or {})
        out_expr = _hex_text_expr(output_text or json.dumps(verdict, ensure_ascii=False))
        actor_expr = _hex_text_expr(actor)
        action_expr = _hex_text_expr(action)
        trace_expr = _hex_text_expr(trace_id)
        wf_expr = _hex_text_expr(workflow_id)
        ref_expr = _hex_text_expr(ref_id)
        sid_expr = _hex_text_expr(strategy_id) if strategy_id else "NULL"

        if defense_line not in ("OPS_EXEC", "HITL_HUMAN"):
            raise ValueError(f"非法 defense_line: {defense_line}")
        if hitl_status not in ("not_required", "pending_human", "approved_by_human", "rejected_by_human"):
            raise ValueError(f"非法 hitl_status: {hitl_status}")

        sql = f"""
INSERT INTO audit_log (actor, action, strategy_id, detail)
VALUES ({actor_expr}, {action_expr}, {sid_expr}, {detail_expr});

INSERT INTO agent_decision_log (
  trace_id, workflow_id, ref_id, actor, defense_line, evidence_tier,
  model_provider, model_id, input_snapshot, output_text, verdict,
  veto_flag, hitl_required, hitl_status
) VALUES (
  {trace_expr}, {wf_expr}, {ref_expr}, {actor_expr}, '{defense_line}', 'TIER_3_SYSTEM_LOG',
  'deterministic', 'nuc_execution_engine', {input_expr}, {out_expr}, {detail_expr},
  {'true' if veto_flag else 'false'}, {'true' if defense_line == 'HITL_HUMAN' else 'false'}, '{hitl_status}'
);
"""
        self._pg_query(sql, None)

    def _insert_reconcile_audit(
        self,
        *,
        reconcile_id: str,
        drift_count: int,
        naked_sl_count: int,
        orphan_count: int,
        detail: dict[str, Any],
        auto_action: str,
        resolved: bool = False,
    ) -> None:
        rid = _safe_identifier(reconcile_id, "reconcile_id")
        detail_expr = _hex_jsonb_expr(detail)
        action_expr = _hex_text_expr(auto_action)
        sql = f"""
INSERT INTO reconcile_audit (
  reconcile_id, drift_count, naked_sl_count, orphan_count, drift_detail, auto_action, resolved
) VALUES (
  '{rid}', {int(drift_count)}, {int(naked_sl_count)}, {int(orphan_count)},
  {detail_expr}, {action_expr}, {'true' if resolved else 'false'}
)
ON CONFLICT (reconcile_id) DO UPDATE SET
  drift_count = EXCLUDED.drift_count,
  naked_sl_count = EXCLUDED.naked_sl_count,
  orphan_count = EXCLUDED.orphan_count,
  drift_detail = EXCLUDED.drift_detail,
  auto_action = EXCLUDED.auto_action,
  resolved = EXCLUDED.resolved;
"""
        self._pg_query(sql, None)

    def _update_risk_state(
        self,
        *,
        scope_key: str,
        status: str,
        reason: str,
        hwm_equity: float | None = None,
        day_start_equity: float | None = None,
        day_anchor_date: str | None = None,
        current_dd_pct: float | None = None,
    ) -> None:
        if status not in ("ACTIVE", "WARN", "PAUSED", "FROZEN"):
            raise ValueError(f"非法风控状态: {status}")
        safe_scope = _safe_identifier(scope_key, "scope_key")
        reason_expr = _hex_text_expr(reason[:256])
        hwm_val = "EXCLUDED.hwm_equity" if hwm_equity is not None else "portfolio_risk_state.hwm_equity"
        day_val = "EXCLUDED.day_start_equity" if day_start_equity is not None else "portfolio_risk_state.day_start_equity"
        date_val = "EXCLUDED.day_anchor_date" if day_anchor_date is not None else "portfolio_risk_state.day_anchor_date"
        dd_val = "EXCLUDED.current_dd_pct" if current_dd_pct is not None else "portfolio_risk_state.current_dd_pct"
        anchor_sql = f"'{day_anchor_date}'::date" if day_anchor_date else "NULL"

        sql = f"""
INSERT INTO portfolio_risk_state (
  scope_key, hwm_equity, day_start_equity, day_anchor_date, current_dd_pct, status, reason, updated_at
) VALUES (
  '{safe_scope}', {float(hwm_equity or 0.0)}, {float(day_start_equity or 0.0)},
  {anchor_sql}, {float(current_dd_pct or 0.0)}, '{status}', {reason_expr}, now()
)
ON CONFLICT (scope_key) DO UPDATE SET
  hwm_equity = {hwm_val},
  day_start_equity = {day_val},
  day_anchor_date = {date_val},
  current_dd_pct = {dd_val},
  status = '{status}',
  reason = {reason_expr},
  updated_at = now();
"""
        self._pg_query(sql, None)

    def _fetch_l0_risk_gate(self, now_ts: int) -> dict[str, Any]:
        """优先读取 FRM :8703，超时/失败优雅降级至 PG global_risk_regime_history 最新行。"""
        try:
            live = self._frm_fetcher()
            if isinstance(live, dict) and live.get("regime"):
                return {
                    "source": "frm_live",
                    "regime": str(live["regime"]).upper(),
                    "composite_stress_score": float(live.get("composite_stress_score", 0.0) or 0.0),
                    "stress_slope_5d": float(live.get("stress_slope_5d", 0.0) or 0.0),
                    "global_position_scale": float(live.get("global_position_scale", 1.0) if live.get("global_position_scale") is not None else 1.0),
                    "trading_halt_recommended": bool(live.get("trading_halt_recommended", False)),
                    "bucket_scales": _extract_bucket_scales(live),
                    "release_time": _to_unix_ts(live["release_time"]) if live.get("release_time") is not None else now_ts,
                    "ref_date": str(live.get("ref_date") or dt.datetime.fromtimestamp(now_ts, tz=dt.timezone.utc).date().isoformat()),
                }
        except Exception as exc:  # noqa: BLE001
            logger.warning("FRM :8703 不可达，降级查询 PG global_risk_regime_history: %s", exc)

        sql = """
SELECT /* L0_LATEST */ row_to_json(t)::text FROM (
  SELECT ref_date::text AS ref_date,
         EXTRACT(EPOCH FROM release_time)::bigint AS release_time,
         regime,
         composite_stress_score::float8 AS composite_stress_score,
         stress_slope_5d::float8 AS stress_slope_5d,
         global_position_scale::float8 AS global_position_scale,
         bucket_scales
  FROM global_risk_regime_history
  WHERE model_version = 'causal_v1'
  ORDER BY release_time DESC
  LIMIT 1
) t;
"""
        pg_row = self._query_json(sql, None, default=None)
        if isinstance(pg_row, dict) and pg_row.get("regime"):
            regime = str(pg_row["regime"]).upper()
            return {
                "source": "pg_fallback",
                "regime": regime,
                "composite_stress_score": float(pg_row.get("composite_stress_score", 0.0) or 0.0),
                "stress_slope_5d": float(pg_row.get("stress_slope_5d", 0.0) or 0.0),
                "global_position_scale": float(pg_row.get("global_position_scale", 1.0) if pg_row.get("global_position_scale") is not None else 1.0),
                "trading_halt_recommended": regime == "CRISIS",
                "bucket_scales": _extract_bucket_scales(pg_row),
                "release_time": _to_unix_ts(pg_row.get("release_time", now_ts)),
                "ref_date": str(pg_row.get("ref_date") or ""),
            }

        # 双失联 Fail-closed：阻断新开，仅放行 reduce_only 平仓
        return {
            "source": "fail_closed",
            "regime": "CRISIS",
            "composite_stress_score": 100.0,
            "stress_slope_5d": 0.0,
            "global_position_scale": 0.0,
            "trading_halt_recommended": True,
            "bucket_scales": {},
            "release_time": now_ts,
            "ref_date": dt.datetime.fromtimestamp(now_ts, tz=dt.timezone.utc).date().isoformat(),
        }

    def sync_risk_context(self) -> dict[str, Any]:
        """滚动刷新近 30 日 M15 微观结构基线，并将三类风控上下文同步至 HK。"""
        now_ts = self._clock()
        refresh_sql = """
WITH u AS (
  INSERT INTO symbol_microstructure (
    symbol, hour_utc, window_days, median_spread, p95_spread, avg_tick_volume, sample_count, updated_at
  )
  SELECT
    mb.symbol,
    EXTRACT(HOUR FROM mb.bar_time AT TIME ZONE 'UTC')::int AS hour_utc,
    30 AS window_days,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY mb.spread)::numeric AS median_spread,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY mb.spread)::numeric AS p95_spread,
    AVG(mb.tick_volume)::numeric AS avg_tick_volume,
    COUNT(*)::int AS sample_count,
    now() AS updated_at
  FROM market_bars mb
  JOIN symbol_registry sr ON sr.symbol = mb.symbol
  WHERE mb.timeframe = 'M15'
    AND mb.bar_time >= now() - INTERVAL '30 days'
  GROUP BY mb.symbol, EXTRACT(HOUR FROM mb.bar_time AT TIME ZONE 'UTC')::int
  ON CONFLICT (symbol, hour_utc, window_days) DO UPDATE SET
    median_spread = EXCLUDED.median_spread,
    p95_spread = EXCLUDED.p95_spread,
    avg_tick_volume = EXCLUDED.avg_tick_volume,
    sample_count = EXCLUDED.sample_count,
    updated_at = now()
  RETURNING 1
)
SELECT /* REFRESH_MICROSTRUCTURE */ count(*) FROM u;
"""
        refreshed_raw = self._pg_query(refresh_sql, None)
        refreshed_rows = int((refreshed_raw or "0").splitlines()[-1].strip())

        symbols = self._query_json(
            """
SELECT /* SYNC_SYMBOLS */ coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM (
  SELECT symbol, asset_class, digits, point::float8, trade_contract_size::float8,
         trade_tick_value::float8, trade_tick_size::float8, volume_min::float8,
         volume_max::float8, volume_step::float8, trade_stops_level,
         default_slippage_points, max_lots_cap::float8, blackout_tags, status
  FROM symbol_registry
  WHERE status <> 'disabled'
) t;
""",
            default=[],
        )
        micro = self._query_json(
            """
SELECT /* SYNC_MICRO */ coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM (
  SELECT symbol, hour_utc, window_days,
         median_spread::float8 AS median_spread,
         p95_spread::float8 AS p95_spread
  FROM symbol_microstructure
  WHERE window_days = 30
) t;
""",
            default=[],
        )
        blackouts = self._query_json(
            """
SELECT /* SYNC_BLACKOUT */ coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM (
  SELECT event_id, symbol, event_name, impact,
         EXTRACT(EPOCH FROM start_ts)::bigint AS start_ts,
         EXTRACT(EPOCH FROM end_ts)::bigint AS end_ts
  FROM blackout_events
  WHERE end_ts >= now() - INTERVAL '1 hour'
    AND start_ts <= now() + INTERVAL '24 hours'
  ORDER BY start_ts ASC
) t;
""",
            default=[],
        )

        body = json.dumps(
            {
                "symbol_registry": symbols,
                "symbol_microstructure": micro,
                "blackout_events": blackouts,
                "ts": now_ts,
            },
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
        status_code, hk_resp = self._hk_request("POST", "/exec/sync-risk-context", body)
        ok = 200 <= status_code < 300 and bool(hk_resp.get("ok", True))

        self._record_audit(
            trace_id=f"sync-{now_ts}",
            workflow_id="WF-03",
            ref_id="sync-risk-context",
            actor="nuc_execution_engine",
            action="sync_risk_context",
            strategy_id=None,
            defense_line="OPS_EXEC",
            veto_flag=not ok,
            verdict={
                "ok": ok,
                "http_status": status_code,
                "refreshed_micro_rows": refreshed_rows,
                "counts": {
                    "symbol_registry": len(symbols),
                    "symbol_microstructure": len(micro),
                    "blackout_events": len(blackouts),
                },
                "hk_resp": hk_resp,
            },
        )
        return {
            "ok": ok,
            "http_status": status_code,
            "refreshed_micro_rows": refreshed_rows,
            "hk_resp": hk_resp,
        }

    def _load_strategy_context(self, strategy_id: str, request: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None, str, str]:
        sid = _safe_identifier(strategy_id, "strategy_id")
        strategy = self._query_json(
            """
SELECT /* STRATEGY */ row_to_json(t)::text FROM (
  SELECT strategy_id, magic, symbols, stage, version, capital_cap::float8, kill_criteria
  FROM strategy
  WHERE strategy_id = :'sid'
) t;
""",
            {"sid": sid},
        )
        gate_artifact = self._query_json(
            """
SELECT /* GATE_ARTIFACT */ row_to_json(t)::text FROM (
  SELECT strategy_id, stage, kind, git_commit, author, payload
  FROM gate_artifact
  WHERE strategy_id = :'sid' AND stage = 'G4' AND (payload ? 'source_sha256')
  ORDER BY created_at DESC
  LIMIT 1
) t;
""",
            {"sid": sid},
        )
        ga_payload = (gate_artifact or {}).get("payload") if isinstance((gate_artifact or {}).get("payload"), dict) else {}
        raw_symbol = ga_payload.get("symbol") or request.get("symbol") or ((strategy or {}).get("symbols") or [""])[0]
        symbol = _safe_symbol(str(raw_symbol)) if raw_symbol else ""
        timeframe = str(ga_payload.get("timeframe") or request.get("timeframe") or "H1").upper()
        if timeframe not in TIMEFRAME_SECONDS:
            raise ValueError(f"非法 timeframe: {timeframe}")

        spec = (
            self._query_json(
                """
SELECT /* SYMBOL_SPEC */ row_to_json(t)::text FROM (
  SELECT symbol, asset_class, digits, point::float8, trade_contract_size::float8,
         trade_tick_value::float8, trade_tick_size::float8, volume_min::float8,
         volume_max::float8, volume_step::float8, trade_stops_level,
         default_slippage_points, max_lots_cap::float8, blackout_tags, status,
         COALESCE(swap_long, 0)::float8 AS swap_long,
         COALESCE(swap_short, 0)::float8 AS swap_short,
         COALESCE(swap_mode, 0) AS swap_mode,
         COALESCE(swap_rollover3days, 3) AS swap_rollover3days
  FROM symbol_registry
  WHERE symbol = :'sym'
) t;
""",
                {"sym": symbol},
            )
            if symbol
            else None
        )
        return strategy, gate_artifact, spec, symbol, timeframe

    def _verify_and_fetch_source(
        self,
        *,
        strategy_id: str,
        gate_artifact: dict[str, Any],
        trace_id: str,
    ) -> tuple[str | None, str | None]:
        ga_payload = gate_artifact.get("payload") if isinstance(gate_artifact.get("payload"), dict) else {}
        file_path = str(ga_payload.get("file_path") or ga_payload.get("source_path") or "").strip()
        git_commit = str(gate_artifact.get("git_commit") or "").strip()
        expected_sha = str(ga_payload.get("source_sha256") or ga_payload.get("code_sha256") or "").strip().lower()
        if not file_path or not git_commit or len(expected_sha) != 64:
            self._record_audit(
                trace_id=trace_id,
                workflow_id="WF-03",
                ref_id=strategy_id,
                actor="nuc_execution_engine",
                action="verify_source_sha256",
                strategy_id=strategy_id,
                defense_line="OPS_EXEC",
                veto_flag=True,
                verdict={"reason": "SOURCE_SHA256_MISMATCH", "detail": "缺少 file_path/git_commit/expected_sha256"},
            )
            return None, "SOURCE_SHA256_MISMATCH"

        if not self._gitea_branch_checker(git_commit):
            self._record_audit(
                trace_id=trace_id,
                workflow_id="WF-03",
                ref_id=strategy_id,
                actor="nuc_execution_engine",
                action="verify_main_branch",
                strategy_id=strategy_id,
                defense_line="OPS_EXEC",
                veto_flag=True,
                verdict={"reason": "COMMIT_NOT_IN_MAIN", "git_commit": git_commit, "file_path": file_path},
            )
            self._alert("非法分支源码拦截 (P0)", f"strategy={strategy_id} commit={git_commit} 不在受保护 main 分支")
            return None, "COMMIT_NOT_IN_MAIN"

        source = self._gitea_fetcher(file_path, git_commit)
        actual_sha = hashlib.sha256(source.encode("utf-8")).hexdigest().lower()
        if not hmac.compare_digest(actual_sha, expected_sha):
            self._record_audit(
                trace_id=trace_id,
                workflow_id="WF-03",
                ref_id=strategy_id,
                actor="nuc_execution_engine",
                action="verify_source_sha256",
                strategy_id=strategy_id,
                defense_line="OPS_EXEC",
                veto_flag=True,
                verdict={
                    "reason": "SOURCE_SHA256_MISMATCH",
                    "expected_sha256": expected_sha,
                    "actual_sha256": actual_sha,
                    "git_commit": git_commit,
                    "file_path": file_path,
                },
            )
            self._alert("策略源码哈希不一致 (P0)", f"strategy={strategy_id} expected={expected_sha[:12]} actual={actual_sha[:12]}")
            return None, "SOURCE_SHA256_MISMATCH"
        return source, None

    def _compute_current_signed_lots(self, snapshot: dict[str, Any], magic: int, symbol: str) -> float:
        by_magic = _normalize_positions_by_magic(snapshot.get("positions_by_magic"))
        total = 0.0
        for pos in by_magic.get(int(magic), []):
            if str(pos.get("symbol") or "") == symbol:
                total += _signed_volume_from_position(pos)
        return round(total, 8)

    def _fetch_l0_history(self, max_bar_ts: int) -> list[dict[str, Any]]:
        """读取截至 last_closed_bar_time 的 PIT 因果风险历史，保证策略 self.risk_state 与回测同源。"""
        sql = """
SELECT /* L0_HISTORY */ coalesce(json_agg(row_to_json(r) ORDER BY r.release_time ASC), '[]'::json)::text
FROM (
  SELECT ref_date::text AS ref_date,
         EXTRACT(EPOCH FROM release_time)::bigint AS release_time,
         regime,
         composite_stress_score::float8 AS composite_stress_score,
         stress_slope_5d::float8 AS stress_slope_5d,
         global_position_scale::float8 AS global_position_scale,
         bucket_scales
  FROM global_risk_regime_history
  WHERE model_version = 'causal_v1'
    AND release_time <= to_timestamp(:'max_ts'::bigint)
  ORDER BY release_time ASC
) r;
"""
        try:
            rows = self._query_json(sql, {"max_ts": str(int(max_bar_ts))}, default=[])
            return rows if isinstance(rows, list) else []
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 PIT L0 历史失败（降级空列表）: %s", exc)
            return []

    def _fetch_latest_hitl_signoff(self, strategy_id: str) -> dict[str, Any] | None:
        """从权威不可篡改表 agent_decision_log 查询最新人类 CIO 签字判决。"""
        sid = _safe_identifier(strategy_id, "strategy_id")
        sql = """
SELECT /* HITL_SIGNOFF */ row_to_json(t)::text FROM (
  SELECT id, trace_id, ref_id, actor, defense_line, hitl_status, veto_flag, ts
  FROM agent_decision_log
  WHERE ref_id = :'sid'
    AND actor = 'human_cio'
    AND defense_line = 'HITL_HUMAN'
  ORDER BY ts DESC, id DESC
  LIMIT 1
) t;
"""
        row = self._query_json(sql, {"sid": sid}, default=None)
        return row if isinstance(row, dict) else None

    def _persist_pending_intent_locked(
        self,
        intent: dict[str, Any],
        l2_meta: dict[str, Any],
        reduce_only: bool,
        symbol_spec: dict[str, Any],
    ) -> str:
        """在事务锁 pg_advisory_xact_lock(9041003) 内二次校验活跃敞口并单步原子以 status='sent' 落库。"""
        intent_id = _safe_identifier(intent["intent_id"], "intent_id")
        strategy_id = _safe_identifier(intent["strategy_id"], "strategy_id")
        symbol = _safe_symbol(intent["symbol"])
        action = _safe_identifier(intent["action"], "action")
        timeframe = _safe_identifier(intent["timeframe"], "timeframe")
        trace_id = _safe_identifier(intent["trace_id"], "trace_id")
        magic = int(intent["magic"])
        payload_expr = _hex_jsonb_expr(intent)
        l2_expr = _hex_jsonb_expr(l2_meta)
        bar_ts = int(intent["bar_time"])
        valid_until = int(intent["valid_until"])
        target_dir = int(intent["target_direction"])
        cand_risk = float(l2_meta.get("candidate_risk_pct", 0.0) or 0.0)
        cand_tags_expr = _hex_jsonb_expr(sorted(_extract_macro_tags(symbol_spec)))
        ignored_expr = _hex_jsonb_expr(sorted(IGNORED_MACRO_TAGS))

        if reduce_only:
            cap_check_sql = "TRUE"
        else:
            # 仅统计真实活跃敞口（最新 filled/partial 为开/加/反手且 target_lots>0 + 在途 pending/sent），
            # 仅排除即将被本条新目标总敞口替换的同 (strategy_id, magic, symbol)，保留同策略跨品种敞口。
            active_cte = f"""(
  WITH latest_filled AS (
    SELECT DISTINCT ON (ei.strategy_id, ei.magic, ei.symbol)
      ei.strategy_id, ei.magic, ei.symbol, ei.status, ei.action,
      ei.target_direction, ei.target_lots, ei.l2_check
    FROM exec_intent ei
    WHERE ei.status IN ('filled', 'partial', 'emergency_closed')
    ORDER BY ei.strategy_id, ei.magic, ei.symbol, ei.bar_time DESC, ei.updated_at DESC
  ),
  active_open AS (
    SELECT strategy_id, magic, symbol, target_direction, target_lots, l2_check
    FROM latest_filled
    WHERE status <> 'emergency_closed'
      AND COALESCE(target_lots, 0) > 0
      AND action IN ('open', 'add', 'reverse', 'reduce')
      AND CASE WHEN target_direction ~ '^-?[0-9]+$' THEN target_direction::int ELSE 0 END <> 0
    UNION ALL
    SELECT ei.strategy_id, ei.magic, ei.symbol, ei.target_direction, ei.target_lots, ei.l2_check
    FROM exec_intent ei
    WHERE ei.status IN ('pending', 'sent')
      AND ei.action IN ('open', 'add', 'reverse', 'reduce')
      AND COALESCE(ei.target_lots, 0) > 0
      AND ei.intent_id <> '{intent_id}'
  ),
  other_open AS (
    SELECT * FROM active_open
    WHERE NOT (strategy_id = '{strategy_id}' AND magic = {magic} AND symbol = '{symbol}')
  )
  SELECT
    (SELECT COALESCE(SUM(COALESCE((l2_check->>'candidate_risk_pct')::float8, 0.5)), 0) FROM other_open) + {cand_risk} <= {TOTAL_OPEN_RISK_CAP_PCT + 1e-9}
    AND (
      SELECT COALESCE(SUM(COALESCE((oo.l2_check->>'candidate_risk_pct')::float8, 0.5)), 0)
      FROM other_open oo
      JOIN symbol_registry sr ON sr.symbol = oo.symbol
      WHERE CASE WHEN oo.target_direction ~ '^-?[0-9]+$' THEN oo.target_direction::int ELSE 0 END = {target_dir}
        AND EXISTS (
          SELECT 1
          FROM jsonb_array_elements_text({cand_tags_expr}) ct(tag)
          WHERE (
            (ct.tag = ANY(COALESCE(sr.blackout_tags, ARRAY[]::text[]))
              AND NOT (ct.tag = ANY(ARRAY(SELECT jsonb_array_elements_text({ignored_expr})))))
            OR ct.tag = ('ASSET:' || upper(COALESCE(sr.asset_class, '')))
          )
        )
    ) + {cand_risk} <= {SAME_DIR_MACRO_RISK_CAP_PCT + 1e-9}
)"""
            cap_check_sql = active_cte

        sql = f"""
BEGIN;
DO $$ BEGIN PERFORM pg_advisory_xact_lock({ADVISORY_LOCK_KEY}); END $$;
INSERT INTO exec_intent (
  intent_id, strategy_id, magic, symbol, timeframe, bar_time,
  action, target_direction, target_lots, sl_points, tp_points,
  expected_price, valid_until, trace_id, payload, status, l2_check, updated_at
)
SELECT
  '{intent_id}', '{strategy_id}', {magic}, '{symbol}', '{timeframe}',
  to_timestamp({bar_ts}), '{action}', '{target_dir}', {float(intent['target_lots'])},
  {float(intent['sl_points'])}, {float(intent['tp_points'])}, {float(intent['expected_price'])},
  to_timestamp({valid_until}), '{trace_id}', {payload_expr}, 'sent', {l2_expr}, now()
WHERE {cap_check_sql}
ON CONFLICT (intent_id) DO UPDATE SET
  status = CASE WHEN exec_intent.status IN ('pending','sent') THEN 'sent' ELSE exec_intent.status END,
  l2_check = EXCLUDED.l2_check,
  updated_at = now();
SELECT CASE
  WHEN NOT EXISTS (SELECT 1 FROM exec_intent WHERE intent_id = '{intent_id}')
    THEN 'BLOCKED_CONCURRENT_CAP'
  WHEN (SELECT status FROM exec_intent WHERE intent_id = '{intent_id}')
       IN ('filled','partial','rejected','expired','reconcile_mismatch','emergency_closed')
    THEN 'TERMINAL:' || (SELECT status FROM exec_intent WHERE intent_id = '{intent_id}')
  ELSE 'ACQUIRED'
END;
COMMIT;
"""
        raw = self._pg_query(sql, None)
        return _parse_persist_gate(raw)

    @staticmethod
    def _is_hk_ok(code: int, resp: Any) -> bool:
        return 200 <= code < 300 and isinstance(resp, dict) and bool(resp.get("ok"))

    def _apply_l2_freeze_actions(
        self,
        *,
        strategy_id: str,
        magic: int,
        trace_id: str,
        l2_meta: dict[str, Any],
        reasons: list[str],
    ) -> None:
        if l2_meta.get("recommended_action") == "freeze_only":
            self._update_risk_state(
                scope_key="PORTFOLIO",
                status="FROZEN",
                reason="L2_PORTFOLIO_MAX_DD_BREACH",
                current_dd_pct=float(l2_meta["portfolio_dd_pct"]),
            )
            ks_body = json.dumps(
                {
                    "scope": "all",
                    "mode": "freeze_only",
                    "reason": "L2_PORTFOLIO_MAX_DD_BREACH",
                    "operator": "l2_guard",
                },
                ensure_ascii=False,
            ).encode("utf-8")
            ks_code, ks_resp = self._hk_request("POST", "/exec/kill-switch", ks_body)
            hk_ok = self._is_hk_ok(ks_code, ks_resp)
            freeze_action = "portfolio_freeze_only" if hk_ok else f"freeze_failed:portfolio_l2_dd:{ks_code}"
            if hk_ok:
                self._alert(
                    "L2 组合最大回撤触线冻结 (freeze_only)",
                    f"dd={l2_meta['portfolio_dd_pct']}% <= {PORTFOLIO_FREEZE_DD_PCT}%，已撤挂单禁开新仓（保留带 SL 持仓）。",
                )
            else:
                self._alert(
                    "L2 组合最大回撤自动冻结失败 (P0 最高紧急)",
                    f"dd={l2_meta['portfolio_dd_pct']}% <= {PORTFOLIO_FREEZE_DD_PCT}%，HK /exec/kill-switch 失败 status={ks_code} resp={ks_resp}，请立即人工介入！",
                )
            self._record_audit(
                trace_id=trace_id,
                workflow_id="WF-03",
                ref_id=strategy_id,
                actor="l2_guard",
                action=freeze_action,
                strategy_id=strategy_id,
                defense_line="OPS_EXEC",
                veto_flag=True,
                verdict={
                    "reasons": reasons,
                    "l2_meta": l2_meta,
                    "mode": "freeze_only",
                    "hk_freeze_ok": hk_ok,
                    "hk_status": ks_code,
                    "hk_resp": ks_resp,
                },
            )

        if l2_meta.get("recommended_strategy_status") == "PAUSED":
            self._update_risk_state(
                scope_key=f"STRAT:{strategy_id}",
                status="PAUSED",
                reason="L2_STRATEGY_DD_BREACH",
                current_dd_pct=float(l2_meta["strategy_dd_pct"]),
            )
            self._alert(
                f"L2 单策略失效熔断 PAUSED (magic={magic})",
                f"strategy={strategy_id} dd={l2_meta['strategy_dd_pct']}%",
            )

    def _classify_signal_action(
        self,
        *,
        target_direction: int,
        current_signed: float,
        suggested_lots: float,
    ) -> tuple[str, bool, float]:
        if target_direction == 0:
            if abs(current_signed) <= 1e-9:
                return "noop", True, 0.0
            return "close", True, 0.0
        if abs(current_signed) <= 1e-9:
            return "open", False, suggested_lots
        current_dir = 1 if current_signed > 0 else -1
        if current_dir != target_direction:
            return "reverse", False, suggested_lots
        if suggested_lots < abs(current_signed) - 1e-9:
            return "reduce", True, suggested_lots
        if suggested_lots > abs(current_signed) + 1e-9:
            return "add", False, suggested_lots
        return "noop", True, suggested_lots

    def evaluate_and_dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        """端到端执行单策略信号评估、SHA256 核验、L0/L2 风控与确定性意图下发。"""
        now_ts = int(request.get("now_ts") or self._clock())
        strategy_id = _safe_identifier(str(request.get("strategy_id", "")), "strategy_id")
        trace_id = _safe_identifier(str(request.get("trace_id") or f"wf03-{strategy_id}-{now_ts}"), "trace_id")

        strategy, gate_artifact, spec, symbol, timeframe = self._load_strategy_context(strategy_id, request)
        if not strategy or not spec:
            return {"ok": False, "reason": "STRATEGY_OR_SYMBOL_NOT_FOUND", "reasons": ["STRATEGY_OR_SYMBOL_NOT_FOUND"]}

        # 前置准入门禁检查（HITL 签字严格查权威只追加表 agent_decision_log）
        hitl_signoff = self._fetch_latest_hitl_signoff(strategy_id)
        pre_reasons: list[str] = []
        if str(strategy.get("stage") or "").upper() != "G5":
            pre_reasons.append("STRATEGY_STAGE_NOT_G5")
        if not _is_valid_hitl_signoff(hitl_signoff):
            pre_reasons.append("MISSING_HITL_SIGN_OFF")
        if str(spec.get("status") or "").lower() not in ("paper_demo", "live"):
            pre_reasons.append("SYMBOL_NOT_TRADEABLE")
        if pre_reasons:
            self._record_audit(
                trace_id=trace_id,
                workflow_id="WF-03",
                ref_id=strategy_id,
                actor="nuc_execution_engine",
                action="l2_entry_gate_reject",
                strategy_id=strategy_id,
                defense_line="OPS_EXEC",
                veto_flag=True,
                verdict={"reasons": pre_reasons},
            )
            return {"ok": False, "reason": pre_reasons[0], "reasons": pre_reasons}

        assert gate_artifact is not None
        source, src_err = self._verify_and_fetch_source(
            strategy_id=strategy_id, gate_artifact=gate_artifact, trace_id=trace_id
        )
        if src_err or source is None:
            return {"ok": False, "reason": src_err or "SOURCE_FETCH_FAILED", "reasons": [src_err or "SOURCE_FETCH_FAILED"]}

        raw_bars = self._query_json(
            """
SELECT /* MARKET_BARS */ coalesce(json_agg(row_to_json(b) ORDER BY b.time ASC), '[]'::json)::text FROM (
  SELECT EXTRACT(EPOCH FROM bar_time)::bigint AS time,
         open::float8 AS open, high::float8 AS high, low::float8 AS low, close::float8 AS close,
         tick_volume::bigint AS tick_volume, spread::int AS spread
  FROM market_bars
  WHERE symbol = :'sym' AND timeframe = :'tf'
  ORDER BY bar_time DESC
  LIMIT 500
) b;
""",
            {"sym": symbol, "tf": timeframe},
            default=[],
        )
        closed_bars = filter_closed_bars(raw_bars, timeframe, now_ts)
        if not closed_bars:
            return {"ok": True, "action": "noop", "reason": "NO_CLOSED_BARS"}

        l0_gate = self._fetch_l0_risk_gate(now_ts)
        last_bar_ts = int(closed_bars[-1]["time"])
        pit_risk_history = self._fetch_l0_history(last_bar_ts)
        snapshot = self._hk_snapshot_fetcher()
        equity = float(snapshot.get("equity") or strategy.get("capital_cap") or 10000.0)
        ga_payload = gate_artifact.get("payload") if isinstance(gate_artifact.get("payload"), dict) else {}

        eval_res = self._sandbox_evaluator(
            {
                "strategy_source": source,
                "spec": spec,
                "bars": closed_bars,
                "params": dict(ga_payload.get("params") or {}),
                "initial_equity": equity,
                "risk_history": pit_risk_history,
                "l0_risk_gate_mode": "off",
            }
        )
        if not eval_res.get("audit_passed", False):
            self._record_audit(
                trace_id=trace_id,
                workflow_id="WF-03",
                ref_id=strategy_id,
                actor="nuc_execution_engine",
                action="ast_audit_reject",
                strategy_id=strategy_id,
                defense_line="OPS_EXEC",
                veto_flag=True,
                verdict={"violations": eval_res.get("violations", [])},
            )
            return {"ok": False, "reason": "AST_AUDIT_FAILED", "violations": eval_res.get("violations", [])}

        sig = eval_res.get("signal")
        if not sig:
            return {"ok": True, "action": "noop", "reason": "NO_SIGNAL", "l0_source": l0_gate["source"]}

        magic = int(strategy["magic"])
        current_signed = self._compute_current_signed_lots(snapshot, magic, symbol)
        target_direction = int(sig["direction"])
        sl_points = float(sig.get("stop_loss_points", 0.0) or 0.0)
        tp_points = float(sig.get("take_profit_points", 0.0) or 0.0)
        base_risk_frac = float(sig.get("risk_fraction", 0.005) or 0.005)

        # 使用与回测引擎 100% 同源的 L0 风险时间轴与手数换算函数
        timeline = _build_risk_timeline(
            [
                {
                    "ref_date": l0_gate["ref_date"],
                    "release_time": l0_gate["release_time"],
                    "regime": l0_gate["regime"],
                    "composite_stress_score": l0_gate["composite_stress_score"],
                    "stress_slope_5d": l0_gate["stress_slope_5d"],
                    "global_position_scale": l0_gate["global_position_scale"],
                    "bucket_scales": l0_gate["bucket_scales"],
                }
            ],
            str(spec.get("asset_class") or "METAL"),
        )
        risk_obj = timeline[-1] if timeline else None
        spec_obj = SymbolSpec(
            symbol=str(spec["symbol"]),
            digits=int(spec["digits"]),
            point=float(spec["point"]),
            trade_contract_size=float(spec["trade_contract_size"]),
            trade_tick_value=float(spec["trade_tick_value"]),
            trade_tick_size=float(spec["trade_tick_size"]),
            volume_min=float(spec["volume_min"]),
            volume_max=float(spec["volume_max"]),
            volume_step=float(spec["volume_step"]),
            trade_stops_level=int(spec.get("trade_stops_level", 0) or 0),
            default_slippage_points=int(spec.get("default_slippage_points", 30) or 30),
            max_lots_cap=float(spec.get("max_lots_cap", 0.1) or 0.1),
            asset_class=str(spec.get("asset_class", "METAL")),
            swap_long=float(spec.get("swap_long", 0.0) or 0.0),
            swap_short=float(spec.get("swap_short", 0.0) or 0.0),
            swap_mode=int(spec.get("swap_mode", 0) or 0),
            swap_rollover3days=int(spec.get("swap_rollover3days", 3) if spec.get("swap_rollover3days") is not None else 3),
        )

        # L0 分支判定：
        # 1) target_direction == 0 为纯平仓，始终放行；
        # 2) CRISIS / trading_halt_recommended 下仅允许合法同向 reduce（严禁 raw_lots < volume_min 误落 reduce 变相全平）；
        # 3) 非 CRISIS（含 STRESS scale < 1）统一先经过 L0 缩放后再分类，杜绝提前短路吞掉缩仓。
        is_halt = l0_gate["regime"] == "CRISIS" or bool(l0_gate["trading_halt_recommended"])
        if target_direction == 0:
            action, reduce_only, target_lots = self._classify_signal_action(
                target_direction=0,
                current_signed=current_signed,
                suggested_lots=0.0,
            )
            if action == "noop":
                return {"ok": True, "action": "noop", "reason": "NO_DELTA", "l0_source": l0_gate["source"]}
            eff_risk_frac = 0.0
        elif is_halt:
            raw_lots = _calc_lots(equity, base_risk_frac, sl_points, spec_obj)
            if raw_lots < spec_obj.volume_min:
                return {"ok": False, "reason": "LOTS_BELOW_MIN", "l0_source": l0_gate["source"], "l0_gate": l0_gate}
            action, reduce_only, target_lots = self._classify_signal_action(
                target_direction=target_direction,
                current_signed=current_signed,
                suggested_lots=raw_lots,
            )
            if action == "noop":
                return {"ok": True, "action": "noop", "reason": "NO_DELTA", "l0_source": l0_gate["source"]}
            if not reduce_only:
                self._record_audit(
                    trace_id=trace_id,
                    workflow_id="WF-03",
                    ref_id=strategy_id,
                    actor="l0_global_gate",
                    action="l0_halt_block",
                    strategy_id=strategy_id,
                    defense_line="OPS_EXEC",
                    veto_flag=True,
                    verdict={"l0_gate": l0_gate, "target_direction": target_direction, "current_signed": current_signed, "action": action},
                )
                return {"ok": False, "reason": "L0_HALT_BLOCKED", "l0_source": l0_gate["source"], "l0_gate": l0_gate}
            eff_risk_frac = 0.0
        else:
            eff_risk_frac, halted_by_scale = _apply_l0_gate_to_risk_fraction(
                base_risk_frac, risk_obj, "scale_and_halt_crisis"
            )
            if halted_by_scale:
                return {"ok": False, "reason": "L0_HALT_BLOCKED", "l0_source": l0_gate["source"], "l0_gate": l0_gate}
            suggested_lots = _calc_lots(equity, eff_risk_frac, sl_points, spec_obj)
            if suggested_lots < spec_obj.volume_min:
                return {"ok": False, "reason": "LOTS_BELOW_MIN", "l0_source": l0_gate["source"], "l0_gate": l0_gate}
            action, reduce_only, target_lots = self._classify_signal_action(
                target_direction=target_direction,
                current_signed=current_signed,
                suggested_lots=suggested_lots,
            )
            if action == "noop":
                return {"ok": True, "action": "noop", "reason": "NO_DELTA", "l0_source": l0_gate["source"]}

        portfolio_state = self._query_json(
            "SELECT /* RISK_STATE */ row_to_json(t)::text FROM portfolio_risk_state t WHERE scope_key = :'scope_key';",
            {"scope_key": "PORTFOLIO"},
        )
        strategy_state = self._query_json(
            "SELECT /* RISK_STATE */ row_to_json(t)::text FROM portfolio_risk_state t WHERE scope_key = :'scope_key';",
            {"scope_key": f"STRAT:{strategy_id}"},
        )
        open_exposures = self._query_json(
            """
SELECT /* OPEN_EXPOSURES */ coalesce(json_agg(row_to_json(e)), '[]'::json)::text FROM (
  WITH latest_filled AS (
    SELECT DISTINCT ON (ei.strategy_id, ei.magic, ei.symbol)
      ei.strategy_id, ei.magic, ei.symbol, ei.status, ei.action,
      ei.target_direction, ei.target_lots, ei.l2_check
    FROM exec_intent ei
    WHERE ei.status IN ('filled', 'partial', 'emergency_closed')
    ORDER BY ei.strategy_id, ei.magic, ei.symbol, ei.bar_time DESC, ei.updated_at DESC
  ),
  active_open AS (
    SELECT strategy_id, magic, symbol, target_direction, target_lots, l2_check
    FROM latest_filled
    WHERE status <> 'emergency_closed'
      AND COALESCE(target_lots, 0) > 0
      AND action IN ('open', 'add', 'reverse', 'reduce')
      AND CASE WHEN target_direction ~ '^-?[0-9]+$' THEN target_direction::int ELSE 0 END <> 0
    UNION ALL
    SELECT ei.strategy_id, ei.magic, ei.symbol, ei.target_direction, ei.target_lots, ei.l2_check
    FROM exec_intent ei
    WHERE ei.status IN ('pending', 'sent')
      AND ei.action IN ('open', 'add', 'reverse', 'reduce')
      AND COALESCE(ei.target_lots, 0) > 0
  )
  SELECT ao.strategy_id, ao.magic, ao.symbol,
         CASE WHEN ao.target_direction ~ '^-?[0-9]+$' THEN ao.target_direction::int ELSE 0 END AS direction,
         COALESCE((ao.l2_check->>'candidate_risk_pct')::float8, 0.5) AS risk_pct,
         sr.asset_class, sr.blackout_tags
  FROM active_open ao
  JOIN symbol_registry sr ON sr.symbol = ao.symbol
  WHERE NOT (ao.strategy_id = :'sid' AND ao.magic = :'magic'::int AND ao.symbol = :'sym')
) e;
""",
            {"sid": strategy_id, "magic": str(magic), "sym": symbol},
            default=[],
        )
        bt_max_dd = ga_payload.get("backtest_max_dd_pct")
        if bt_max_dd is None:
            bt_max_dd = (strategy.get("kill_criteria") or {}).get("backtest_max_dd_pct")

        # 部分减仓 reduce 落库真实剩余仓位风险，确保其他策略在 OPEN_EXPOSURES/锁内校验中不漏算剩余敞口
        if action == "close" or target_lots <= 0.0:
            candidate_risk_pct = 0.0
        elif action == "reduce":
            candidate_risk_pct = _calc_position_risk_pct(target_lots, sl_points, spec_obj, equity)
        else:
            candidate_risk_pct = round(eff_risk_frac * 100.0, 4)
        l2_ok, l2_reasons, l2_meta = self._l2_guard.evaluate(
            strategy=strategy,
            gate_artifact=gate_artifact,
            symbol_spec=spec,
            action=action,
            reduce_only=reduce_only,
            candidate_risk_pct=candidate_risk_pct,
            target_direction=target_direction,
            portfolio_state=portfolio_state,
            strategy_state=strategy_state,
            open_exposures=open_exposures,
            backtest_max_dd_pct=float(bt_max_dd) if bt_max_dd is not None else None,
            equity=equity,
            hitl_signoff=hitl_signoff,
        )
        l2_meta["candidate_risk_pct"] = candidate_risk_pct
        l2_meta["l0_source"] = l0_gate["source"]
        l2_meta["l0_regime"] = l0_gate["regime"]

        if not l2_ok:
            self._apply_l2_freeze_actions(
                strategy_id=strategy_id, magic=magic, trace_id=trace_id, l2_meta=l2_meta, reasons=l2_reasons
            )
            self._record_audit(
                trace_id=trace_id,
                workflow_id="WF-03",
                ref_id=strategy_id,
                actor="l2_guard",
                action="l2_reject",
                strategy_id=strategy_id,
                defense_line="OPS_EXEC",
                veto_flag=True,
                verdict={"reasons": l2_reasons, "l2_meta": l2_meta},
            )
            return {"ok": False, "reason": l2_reasons[0], "reasons": l2_reasons, "l2_meta": l2_meta}

        bar_time = int(sig["bar_time"])
        intent_id = build_deterministic_intent_id(
            strategy_id, magic, symbol, timeframe, bar_time, action, target_direction, target_lots
        )
        intent = {
            "intent_id": intent_id,
            "trace_id": trace_id,
            "strategy_id": strategy_id,
            "magic": magic,
            "symbol": symbol,
            "action": action,
            "target_direction": target_direction,
            "target_lots": target_lots,
            "sl_points": sl_points,
            "tp_points": tp_points,
            "max_slippage_points": int(spec.get("default_slippage_points", 30) or 30),
            "reduce_only": reduce_only,
            "valid_until": now_ts + DEFAULT_INTENT_TTL_SEC,
            "bar_time": bar_time,
            "timeframe": timeframe,
            "expected_price": float(sig["expected_price"]),
        }
        persist_gate = self._persist_pending_intent_locked(intent, l2_meta, reduce_only=reduce_only, symbol_spec=spec)
        if persist_gate == "BLOCKED_CONCURRENT_CAP":
            self._record_audit(
                trace_id=trace_id,
                workflow_id="WF-03",
                ref_id=intent_id,
                actor="l2_guard",
                action="l2_concurrent_cap_reject",
                strategy_id=strategy_id,
                defense_line="OPS_EXEC",
                veto_flag=True,
                verdict={"reason": "CONCURRENT_EXPOSURE_CAP_EXCEEDED", "l2_meta": l2_meta},
            )
            return {
                "ok": False,
                "reason": "CONCURRENT_EXPOSURE_CAP_EXCEEDED",
                "reasons": ["CONCURRENT_EXPOSURE_CAP_EXCEEDED"],
                "l2_meta": l2_meta,
            }
        if persist_gate.startswith("TERMINAL:"):
            prev_status = persist_gate.split(":", 1)[1]
            return {
                "ok": prev_status in ("filled", "partial"),
                "intent_id": intent_id,
                "action": action,
                "status": prev_status,
                "idempotent_replay": True,
                "l0_source": l0_gate["source"],
                "l2_meta": l2_meta,
            }

        body = json.dumps(intent, ensure_ascii=False, allow_nan=False).encode("utf-8")
        try:
            http_status, hk_resp = self._hk_request("POST", "/exec/intent", body)
        except Exception as exc:  # noqa: BLE001
            # 保持 exec_intent.status='sent' 留待 reconcile 查 /exec/intent/{id} 收敛终态，绝不裸抛 500
            err_detail = {"error": f"HK_DISPATCH_ERROR:{type(exc).__name__}", "message": str(exc)[:256]}
            self._pg_query(
                f"""
UPDATE exec_intent
SET broker_ret = {_hex_jsonb_expr(err_detail)},
    updated_at = now()
WHERE intent_id = '{intent_id}';
""",
                None,
            )
            self._record_audit(
                trace_id=trace_id,
                workflow_id="WF-03",
                ref_id=intent_id,
                actor="nuc_execution_engine",
                action="hk_dispatch_exception",
                strategy_id=strategy_id,
                defense_line="OPS_EXEC",
                veto_flag=True,
                input_snapshot={"intent": intent},
                verdict=err_detail,
            )
            self._alert(
                "HK 发单通信异常（意图保持 sent 待对账收敛）",
                f"intent_id={intent_id}, strategy={strategy_id}, err={type(exc).__name__}: {exc}",
            )
            return {
                "ok": False,
                "http_status": 502,
                "intent_id": intent_id,
                "action": action,
                "status": "sent",
                "reason": "HK_DISPATCH_ERROR",
                "error": str(exc)[:256],
                "l0_source": l0_gate["source"],
                "l2_meta": l2_meta,
            }

        raw_hk_status = str(hk_resp.get("status") or ("REJECTED" if http_status >= 400 else "SENT"))
        pg_status, needs_p0 = normalize_hk_status(raw_hk_status)

        self._pg_query(
            f"""
UPDATE exec_intent
SET status = '{pg_status}',
    broker_ret = {_hex_jsonb_expr(hk_resp)},
    l1_check = {_hex_jsonb_expr(hk_resp.get('risk_meta') or {})},
    updated_at = now()
WHERE intent_id = '{intent_id}';
""",
            None,
        )

        if needs_p0:
            self._insert_reconcile_audit(
                reconcile_id=f"rec-{intent_id}-{now_ts}",
                drift_count=1,
                naked_sl_count=1 if raw_hk_status.upper() == "EMERGENCY_CLOSE_FAILED" else 0,
                orphan_count=0,
                detail={"intent_id": intent_id, "hk_status": raw_hk_status, "hk_resp": hk_resp},
                auto_action="p0_alert_manual_intervention_required",
                resolved=False,
            )
            self._alert(
                f"HK 执行异常需要人工介入 ({raw_hk_status})",
                f"intent_id={intent_id}, strategy={strategy_id}, symbol={symbol}, status={pg_status}",
            )

        ok_final = (200 <= http_status < 300) and (pg_status in ("filled", "partial"))
        self._record_audit(
            trace_id=trace_id,
            workflow_id="WF-03",
            ref_id=intent_id,
            actor="nuc_execution_engine",
            action=f"dispatch_{action}",
            strategy_id=strategy_id,
            defense_line="OPS_EXEC",
            veto_flag=not ok_final,
            input_snapshot={"intent": intent, "l0_source": l0_gate["source"]},
            verdict={"ok": ok_final, "pg_status": pg_status, "hk_status": raw_hk_status, "http_status": http_status},
        )
        return {
            "ok": ok_final,
            "intent_id": intent_id,
            "action": action,
            "status": pg_status,
            "hk_status": raw_hk_status,
            "l0_source": l0_gate["source"],
            "l2_meta": l2_meta,
            "hk_resp": hk_resp,
        }

    def _ingest_tca_deals(self, deals: list[dict[str, Any]], now_ts: int) -> list[dict[str, Any]]:
        if not deals:
            return []
        intent_rows = self._query_json(
            """
SELECT /* INTENT_PRICES */ coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM (
  SELECT intent_id, strategy_id, expected_price::float8 AS expected_price,
         broker_ret->>'order_ticket' AS order_ticket,
         broker_ret->>'deal_ticket' AS deal_ticket
  FROM exec_intent
  WHERE expected_price IS NOT NULL
) t;
""",
            default=[],
        )
        price_by_intent = {str(r["intent_id"]): r for r in intent_rows if isinstance(r, dict)}
        price_by_order: dict[str, dict[str, Any]] = {}
        price_by_deal: dict[str, dict[str, Any]] = {}
        for r in intent_rows:
            if not isinstance(r, dict):
                continue
            if r.get("order_ticket") not in (None, "", 0, "0"):
                price_by_order[str(r["order_ticket"])] = r
            if r.get("deal_ticket") not in (None, "", 0, "0"):
                price_by_deal[str(r["deal_ticket"])] = r
        sym_rows = self._query_json(
            "SELECT /* ALL_SYMBOL_POINTS */ coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM (SELECT symbol, point::float8 FROM symbol_registry) t;",
            default=[],
        )
        point_by_symbol = {str(r["symbol"]): float(r["point"]) for r in sym_rows if isinstance(r, dict)}
        magic_rows = self._query_json(
            "SELECT /* STRATEGY_MAGIC_MAP */ coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM (SELECT strategy_id, magic, stage FROM strategy) t;",
            default=[],
        )
        strat_by_magic = {int(r["magic"]): str(r["strategy_id"]) for r in magic_rows if r.get("magic") is not None}

        entry_map = {0: "IN", 1: "OUT", 2: "INOUT", 3: "OUT_BY"}
        tca_rows: list[dict[str, Any]] = []
        sql_parts: list[str] = []

        for d in deals:
            deal_ticket = int(d["ticket"])
            order_ticket = int(d.get("order", 0) or 0)
            magic = int(d.get("magic", 0) or 0)
            symbol = str(d.get("symbol") or "")
            side = "BUY" if int(d.get("type", 0) or 0) == 0 else "SELL"
            entry_type = entry_map.get(int(d.get("entry", 0) or 0), "UNKNOWN")
            exec_price = float(d.get("price", 0.0) or 0.0)
            comment = str(d.get("comment") or "")
            intent_id = str(d.get("intent_id") or "")
            if not intent_id:
                m = DEAL_INTENT_COMMENT_RE.search(comment)
                intent_id = m.group(1) if m else ""
            matched = price_by_intent.get(intent_id) if intent_id else None
            if matched is None and order_ticket > 0:
                matched = price_by_order.get(str(order_ticket))
            if matched is None and deal_ticket > 0:
                matched = price_by_deal.get(str(deal_ticket))
            if matched is not None and not intent_id:
                intent_id = str(matched["intent_id"])
            expected_price = float(matched["expected_price"]) if matched and matched.get("expected_price") is not None else None
            strategy_id = str(matched["strategy_id"]) if matched else strat_by_magic.get(magic)
            slippage_pts = _calc_arrival_slippage_points(side, exec_price, expected_price, point_by_symbol.get(symbol, 0.0))
            deal_time = int(d.get("time", now_ts) or now_ts)

            tca_rows.append(
                {
                    "deal_ticket": deal_ticket,
                    "intent_id": intent_id or None,
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                    "side": side,
                    "expected_price": expected_price,
                    "exec_price": exec_price,
                    "slippage_points": slippage_pts,
                    "swap": float(d.get("swap", 0.0) or 0.0),
                    "commission": float(d.get("commission", 0.0) or 0.0),
                    "profit": float(d.get("profit", 0.0) or 0.0),
                }
            )
            intent_sql = _hex_text_expr(intent_id) if intent_id else "NULL"
            strat_sql = _hex_text_expr(strategy_id) if strategy_id else "NULL"
            exp_sql = str(expected_price) if expected_price is not None else "NULL"
            slip_sql = str(slippage_pts) if slippage_pts is not None else "NULL"
            sql_parts.append(
                f"""
INSERT INTO execution_deals (
  deal_ticket, order_ticket, position_ticket, intent_id, strategy_id, magic,
  symbol, side, entry_type, volume, expected_price, exec_price, slippage_points,
  commission, swap, profit, deal_time
) VALUES (
  {deal_ticket}, {int(d.get('order', 0) or 0)}, {int(d.get('position_id', 0) or 0)},
  {intent_sql}, {strat_sql}, {magic}, {_hex_text_expr(symbol)}, '{side}', '{entry_type}',
  {float(d.get('volume', 0.0) or 0.0)}, {exp_sql}, {exec_price}, {slip_sql},
  {float(d.get('commission', 0.0) or 0.0)}, {float(d.get('swap', 0.0) or 0.0)},
  {float(d.get('profit', 0.0) or 0.0)}, to_timestamp({deal_time})
)
ON CONFLICT (deal_ticket) DO NOTHING;
"""
            )
        self._pg_query("\n".join(sql_parts), None)
        return tca_rows

    def _resolve_dangling_intents(self, now_ts: int) -> tuple[int, list[dict[str, Any]]]:
        dangling = self._query_json(
            """
SELECT /* DANGLING_INTENTS */ coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM (
  SELECT intent_id, strategy_id, magic, symbol,
         EXTRACT(EPOCH FROM created_at)::bigint AS created_ts
  FROM exec_intent
  WHERE status IN ('pending', 'sent')
    AND created_at < now() - INTERVAL '120 seconds'
) t;
""",
            default=[],
        )
        resolved = 0
        unresolved: list[dict[str, Any]] = []
        for item in dangling:
            iid = _safe_identifier(str(item["intent_id"]), "intent_id")
            code, resp = self._hk_request("GET", f"/exec/intent/{iid}", b"")
            if code == 200 and str(resp.get("status", "")).upper() != "IN_FLIGHT":
                pg_status, _ = normalize_hk_status(resp.get("status"))
                self._pg_query(
                    f"""
UPDATE exec_intent
SET status = '{pg_status}',
    broker_ret = {_hex_jsonb_expr(resp)},
    reconciled_at = now(),
    updated_at = now()
WHERE intent_id = '{iid}';
""",
                    None,
                )
                resolved += 1
            else:
                self._pg_query(
                    f"""
UPDATE exec_intent
SET status = 'reconcile_mismatch',
    broker_ret = {_hex_jsonb_expr(resp)},
    reconciled_at = now(),
    updated_at = now()
WHERE intent_id = '{iid}';
""",
                    None,
                )
                unresolved.append({"intent_id": iid, "http_status": code, "resp": resp, "ts": now_ts})
        return resolved, unresolved

    def reconcile(self, now_ts: int | None = None) -> dict[str, Any]:
        """三向对账（预期持仓 vs MT5 实盘持仓 vs SL 完整性）+ TCA + 悬空意图收敛 + L2 回撤更新。"""
        ts = int(now_ts if now_ts is not None else self._clock())
        snapshot = self._hk_snapshot_fetcher()
        equity = float(snapshot.get("equity", 0.0) or 0.0)
        by_magic = _normalize_positions_by_magic(snapshot.get("positions_by_magic"))

        from_ts = max(0, ts - 86400)
        deals_code, deals_resp = self._hk_request("GET", f"/exec/deals?from_ts={from_ts}&to_ts={ts}", b"")
        deals = list(deals_resp.get("deals") or []) if deals_code == 200 else []
        tca_deals = self._ingest_tca_deals(deals, ts)

        resolved_dangling, unresolved_dangling = self._resolve_dangling_intents(ts)

        expected_rows = self._query_json(
            """
SELECT /* EXPECTED_POSITIONS */ coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM (
  SELECT strategy_id, magic, symbol, expected_signed_lots::float8
  FROM (
    SELECT DISTINCT ON (magic, symbol)
      strategy_id, magic, symbol,
      (CASE
        WHEN status = 'emergency_closed' THEN 0::numeric
        WHEN target_direction ~ '^-?[0-9]+$' THEN target_direction::numeric * target_lots
        ELSE 0::numeric
      END) AS expected_signed_lots
    FROM exec_intent
    WHERE status IN ('filled', 'partial', 'emergency_closed')
    ORDER BY magic, symbol, bar_time DESC, updated_at DESC
  ) latest
) t;
""",
            default=[],
        )
        magic_rows = self._query_json(
            "SELECT /* STRATEGY_MAGIC_MAP */ coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM (SELECT strategy_id, magic, stage FROM strategy WHERE stage = 'G5') t;",
            default=[],
        )
        g5_magics = {int(r["magic"]): str(r["strategy_id"]) for r in magic_rows if r.get("magic") is not None}

        expected_map = {
            (int(r["magic"]), str(r["symbol"])): float(r["expected_signed_lots"])
            for r in expected_rows
            if r.get("magic") is not None
        }
        actual_map: dict[tuple[int, str], float] = {}
        naked_positions: list[dict[str, Any]] = []
        orphan_positions: list[dict[str, Any]] = []
        auto_actions: list[str] = []

        for magic_val, pos_list in by_magic.items():
            for pos in pos_list:
                sym = str(pos.get("symbol") or "")
                actual_map[(magic_val, sym)] = round(actual_map.get((magic_val, sym), 0.0) + _signed_volume_from_position(pos), 8)
                sl_val = float(pos.get("sl", 0.0) or 0.0)
                if sl_val <= 0.0:
                    naked_positions.append({"magic": magic_val, "ticket": pos.get("ticket"), "symbol": sym})
                if magic_val not in g5_magics:
                    orphan_positions.append({"magic": magic_val, "ticket": pos.get("ticket"), "symbol": sym, "volume": pos.get("volume")})

        drifts: list[dict[str, Any]] = []
        for key in sorted(set(expected_map) | set(actual_map)):
            exp_vol = expected_map.get(key, 0.0)
            act_vol = actual_map.get(key, 0.0)
            if abs(exp_vol - act_vol) > 1e-6:
                drifts.append({"magic": key[0], "symbol": key[1], "expected": exp_vol, "actual": act_vol})

        # 发现裸奔单：在 HK 既有 /exec/* 契约内冻结对应 magic (freeze_only) + 推 P0 告警
        frozen_magics: set[int] = set()
        for np_item in naked_positions:
            m_val = int(np_item["magic"])
            if m_val in frozen_magics:
                continue
            frozen_magics.add(m_val)
            ks_body = json.dumps(
                {"scope": "magic", "magic": m_val, "mode": "freeze_only", "reason": "NAKED_SL_DETECTED"},
                ensure_ascii=False,
            ).encode("utf-8")
            ks_code, ks_resp = self._hk_request("POST", "/exec/kill-switch", ks_body)
            if self._is_hk_ok(ks_code, ks_resp):
                auto_actions.append(f"hk_freeze_magic:{m_val}")
            else:
                auto_actions.append(f"freeze_failed:magic:{m_val}:{ks_code}")
                self._alert(
                    "WF-08 裸奔单自动冻结失败 (P0 最高紧急)",
                    f"magic={m_val}, http_status={ks_code}, resp={ks_resp}，请立即登录 HK MT5 人工处置！",
                )

        # 更新组合 L2 回撤状态
        dd_triggered = False
        if equity > 0.0:
            port_state = self._query_json(
                "SELECT /* RISK_STATE */ row_to_json(t)::text FROM portfolio_risk_state t WHERE scope_key = :'scope_key';",
                {"scope_key": "PORTFOLIO"},
            )
            old_hwm = float((port_state or {}).get("hwm_equity") or equity)
            new_hwm = max(old_hwm, equity)
            utc_date = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).date().isoformat()
            old_date = str((port_state or {}).get("day_anchor_date") or "")
            day_start = float((port_state or {}).get("day_start_equity") or equity) if old_date == utc_date else equity
            dd_pct = round(((equity - new_hwm) / new_hwm) * 100.0, 4) if new_hwm > 0 else 0.0
            new_status = str((port_state or {}).get("status") or "ACTIVE")
            if dd_pct <= PORTFOLIO_FREEZE_DD_PCT:
                new_status = "FROZEN"
                dd_triggered = True
                ks_body = json.dumps(
                    {"scope": "all", "mode": "freeze_only", "reason": "L2_RECONCILE_MAX_DD_BREACH"},
                    ensure_ascii=False,
                ).encode("utf-8")
                ks_code, ks_resp = self._hk_request("POST", "/exec/kill-switch", ks_body)
                if self._is_hk_ok(ks_code, ks_resp):
                    auto_actions.append("portfolio_freeze_only")
                else:
                    auto_actions.append(f"freeze_failed:portfolio:{ks_code}")
                    self._alert(
                        "WF-08 回撤触线自动冻结失败 (P0 最高紧急)",
                        f"dd={dd_pct}%, http_status={ks_code}, resp={ks_resp}，请立即登录 HK MT5 人工处置！",
                    )
            elif dd_pct <= PORTFOLIO_WARN_DD_PCT and new_status == "ACTIVE":
                new_status = "WARN"
            self._update_risk_state(
                scope_key="PORTFOLIO",
                status=new_status,
                reason="reconcile_update",
                hwm_equity=new_hwm,
                day_start_equity=day_start,
                day_anchor_date=utc_date,
                current_dd_pct=dd_pct,
            )

        drift_count = len(drifts) + len(unresolved_dangling)
        naked_count = len(naked_positions)
        orphan_count = len(orphan_positions)
        has_issue = (drift_count + naked_count + orphan_count) > 0 or dd_triggered

        reconcile_id = f"rec-{ts}"
        detail = {
            "drifts": drifts,
            "naked_positions": naked_positions,
            "orphan_positions": orphan_positions,
            "unresolved_dangling": unresolved_dangling,
            "deals_ingested": len(tca_deals),
            "dd_triggered": dd_triggered,
        }
        self._insert_reconcile_audit(
            reconcile_id=reconcile_id,
            drift_count=drift_count,
            naked_sl_count=naked_count,
            orphan_count=orphan_count,
            detail=detail,
            auto_action=",".join(auto_actions) if auto_actions else "none",
            resolved=not has_issue,
        )
        self._record_audit(
            trace_id=reconcile_id,
            workflow_id="WF-08",
            ref_id=reconcile_id,
            actor="nuc_reconciler",
            action="three_way_reconcile",
            strategy_id=None,
            defense_line="OPS_EXEC",
            veto_flag=has_issue,
            verdict=detail,
        )
        if has_issue:
            self._alert(
                "WF-08 三向对账发现异常 (P0)",
                f"drift={drift_count}, naked_sl={naked_count}, orphan={orphan_count}, actions={auto_actions}",
            )

        return {
            "ok": True,
            "reconcile_id": reconcile_id,
            "drift_count": drift_count,
            "naked_sl_count": naked_count,
            "orphan_count": orphan_count,
            "deals_ingested": len(tca_deals),
            "resolved_dangling": resolved_dangling,
            "auto_actions": auto_actions,
            "tca_deals": tca_deals,
        }

    def kill_switch(self, payload: dict[str, Any]) -> dict[str, Any]:
        """人工紧急熔断：透传 HK /exec/kill-switch 并以 HITL_HUMAN 留痕。"""
        now_ts = self._clock()
        scope = str(payload.get("scope", "all")).strip().lower()
        mode = str(payload.get("mode", "freeze_only")).strip().lower()
        reason = str(payload.get("reason", "manual_kill_switch"))[:128]
        operator = str(payload.get("operator", "human_operator"))[:64]
        if scope not in ("magic", "symbol", "all") or mode not in ("freeze_only", "flatten_and_freeze"):
            raise ValueError("非法 scope 或 mode")

        body = json.dumps(
            {
                "scope": scope,
                "mode": mode,
                "reason": reason,
                "magic": payload.get("magic"),
                "symbol": payload.get("symbol"),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        code, hk_resp = self._hk_request("POST", "/exec/kill-switch", body)
        raw_failed = hk_resp.get("failed_tickets") if isinstance(hk_resp, dict) else None
        if isinstance(raw_failed, (list, tuple, set)):
            failed_tickets = list(raw_failed)
        elif raw_failed:
            failed_tickets = [raw_failed]
        else:
            failed_tickets = []
        hk_ok = isinstance(hk_resp, dict) and bool(hk_resp.get("ok", True))
        ok = 200 <= code < 300 and hk_ok and not failed_tickets

        if failed_tickets:
            self._alert(
                f"Kill Switch 强平失败 (P0 {scope}/{mode})",
                f"reason={reason}, operator={operator}, http_status={code}, failed_tickets={failed_tickets}",
            )

        if 200 <= code < 300 and (ok or bool(failed_tickets)) and scope == "all":
            self._update_risk_state(scope_key="PORTFOLIO", status="FROZEN", reason=f"HITL:{reason}")
        elif 200 <= code < 300 and (ok or bool(failed_tickets)) and scope == "magic" and payload.get("strategy_id"):
            self._update_risk_state(
                scope_key=f"STRAT:{_safe_identifier(str(payload['strategy_id']), 'strategy_id')}",
                status="FROZEN",
                reason=f"HITL:{reason}",
            )

        self._record_audit(
            trace_id=f"ks-{now_ts}",
            workflow_id="WF-08",
            ref_id=f"{scope}:{mode}",
            actor=operator,
            action="manual_kill_switch",
            strategy_id=payload.get("strategy_id"),
            defense_line="HITL_HUMAN",
            hitl_status="approved_by_human",
            veto_flag=True,
            verdict={
                "ok": ok,
                "scope": scope,
                "mode": mode,
                "reason": reason,
                "failed_tickets": failed_tickets,
                "hk_resp": hk_resp,
            },
        )
        return {"ok": ok, "http_status": code, "failed_tickets": failed_tickets, "hk_resp": hk_resp}

    def unlock(self, payload: dict[str, Any]) -> dict[str, Any]:
        """人工解锁：透传 HK /exec/admin/unlock 并恢复 PG 风控状态为 ACTIVE。"""
        now_ts = self._clock()
        operator = str(payload.get("operator", "human_operator"))[:64]
        reason = str(payload.get("reason", "manual_unlock"))[:128]
        body = json.dumps(
            {
                "unlock_bridge": bool(payload.get("unlock_bridge", False)),
                "unlock_daily_loss": bool(payload.get("unlock_daily_loss", False)),
                "unlock_magics": list(payload.get("unlock_magics") or []),
                "unlock_symbols": list(payload.get("unlock_symbols") or []),
                "day_key": payload.get("day_key"),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        code, hk_resp = self._hk_request("POST", "/exec/admin/unlock", body)
        ok = 200 <= code < 300 and bool(hk_resp.get("ok", True))

        if ok and payload.get("unlock_bridge"):
            self._update_risk_state(scope_key="PORTFOLIO", status="ACTIVE", reason=f"HITL_UNLOCK:{reason}")
        for sid in payload.get("unlock_strategies") or []:
            self._update_risk_state(
                scope_key=f"STRAT:{_safe_identifier(str(sid), 'strategy_id')}",
                status="ACTIVE",
                reason=f"HITL_UNLOCK:{reason}",
            )

        self._record_audit(
            trace_id=f"unlock-{now_ts}",
            workflow_id="WF-08",
            ref_id="admin_unlock",
            actor=operator,
            action="manual_unlock",
            strategy_id=None,
            defense_line="HITL_HUMAN",
            hitl_status="approved_by_human",
            veto_flag=False,
            verdict={"ok": ok, "reason": reason, "hk_resp": hk_resp},
        )
        return {"ok": ok, "http_status": code, "hk_resp": hk_resp}


def _default_snapshot_fetcher() -> dict[str, Any]:
    """优先调用 NUC 只读中继 :8701/heartbeat（绝不触碰 BRIDGE_HMAC_SECRET），失败回退 PG account_snapshot。"""
    relay_url = os.environ.get("NUC_RELAY_URL", "http://172.17.0.1:8701").rstrip("/")
    relay_token = (os.environ.get("RELAY_AUTH_TOKEN") or os.environ.get("RELAY_TOKEN") or "").strip()
    if relay_token:
        req = urllib.request.Request(
            f"{relay_url}/heartbeat",
            data=json.dumps({"nuc_ts": int(time.time()), "note": "p4-exec"}).encode("utf-8"),
            headers={"Authorization": f"Bearer {relay_token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return parse_json_strict(resp.read())
        except Exception as exc:  # noqa: BLE001
            logger.warning("relay :8701/heartbeat 不可达，降级读 PG account_snapshot: %s", exc)

    out = _default_pg_query(
        """
SELECT row_to_json(t)::text FROM (
  SELECT equity::float8, margin_level::float8, positions AS positions_by_magic, bridge_state
  FROM account_snapshot
  ORDER BY ts DESC
  LIMIT 1
) t;
""",
        None,
    )
    if out:
        return parse_json_strict(out)
    return {"equity": 0.0, "margin_level": 0.0, "positions_by_magic": {}, "bridge_state": "Frozen"}


def create_http_server(
    bind_host: str,
    port: int,
    *,
    service: ExecutionEngineService,
    auth_token: str,
) -> ThreadingHTTPServer:
    """构造带 Bearer 鉴权的执行引擎 HTTP 服务实例（供生产入口与单测复用）。"""
    token_bytes = auth_token.encode("utf-8")

    class ExecHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            logger.info("HTTP %s - %s", self.client_address[0], format % args)

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _verify_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return False
            supplied = auth[7:].strip().encode("utf-8")
            return hmac.compare_digest(supplied, token_bytes)

        def _read_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            if length > 262_144:
                raise ValueError("请求体超过 256KB 上限")
            return parse_json_strict(self.rfile.read(length))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/health":
                self._send_json(200, {"status": "ok", "service": "nuc_execution_engine", "port": port})
                return
            self._send_json(404, {"detail": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if not self._verify_auth():
                self._send_json(401, {"detail": "Unauthorized"})
                return
            try:
                body = self._read_body()
                if parsed.path == "/exec/sync-risk-context":
                    self._send_json(200, service.sync_risk_context())
                    return
                if parsed.path == "/exec/evaluate-and-dispatch":
                    result = service.evaluate_and_dispatch(body)
                    code = int(result.get("http_status", 200)) if result.get("reason") == "HK_DISPATCH_ERROR" else 200
                    self._send_json(code, result)
                    return
                if parsed.path == "/exec/reconcile":
                    self._send_json(200, service.reconcile(body.get("now_ts")))
                    return
                if parsed.path in ("/exec/kill-switch", "/exec/unlock"):
                    res = service.kill_switch(body) if parsed.path == "/exec/kill-switch" else service.unlock(body)
                    raw_status = res.get("http_status")
                    if res.get("ok") is False:
                        resp_code = (
                            int(raw_status)
                            if isinstance(raw_status, int) and not isinstance(raw_status, bool) and 400 <= raw_status <= 599
                            else 502
                        )
                    else:
                        resp_code = 200
                    self._send_json(resp_code, res)
                    return
                self._send_json(404, {"detail": "Not found"})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "detail": str(exc)})
            except Exception as exc:  # noqa: BLE001
                logger.exception("处理请求异常: path=%s err=%s", parsed.path, exc)
                self._send_json(500, {"ok": False, "detail": f"Internal error: {type(exc).__name__}"})

    return ThreadingHTTPServer((bind_host, int(port)), ExecHandler)


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    bind_host = os.environ.get("EXEC_BIND_HOST", DEFAULT_BIND_HOST).strip()
    port = int(os.environ.get("EXEC_PORT", str(DEFAULT_PORT)))
    auth_token = os.environ.get("EXEC_AUTH_TOKEN", "").strip()
    exec_secret = load_exec_hmac_secret()
    validate_service_config(bind_host, port, auth_token, exec_secret)

    service = ExecutionEngineService(
        pg_query=_default_pg_query,
        gitea_fetcher=_default_gitea_fetcher,
        frm_fetcher=_default_frm_fetcher,
        hk_request=_default_hk_request_factory(exec_secret),
        sandbox_evaluator=evaluate_latest_signal,
        hk_snapshot_fetcher=_default_snapshot_fetcher,
        exec_hmac_secret=exec_secret,
    )
    server = create_http_server(bind_host, port, service=service, auth_token=auth_token)
    logger.info("NUC 执行引擎已监听 %s:%d (advisory_lock=%d)", bind_host, port, ADVISORY_LOCK_KEY)
    server.serve_forever()


if __name__ == "__main__":
    main()
