#!/usr/bin/env python3
"""人类 CIO 紧急熔断 CLI（直连 NUC 执行引擎 :8704，纯标准库实现）。

安全与防误触红线（CISA 零信任）：
- 严禁硬编码 EXEC_AUTH_TOKEN，写操作/对账操作必须通过环境变量提供。
- `flatten` 强制要求显式传入 `--confirm-flatten`，缺失时硬拒绝且不发任何网络请求。
- `freeze` / `flatten` / `unlock` 强制要求非空 `--reason` 与 `--operator`（缺省读 `CIO_OPERATOR`）。
- `--dry-run` 预检与所有错误输出均强制脱敏，绝不打印明文 Token。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping

DEFAULT_EXEC_ENGINE_URL = "http://172.17.0.1:8704"
DEFAULT_TIMEOUT_SEC = 15.0
MAX_REASON_LEN = 128
MAX_OPERATOR_LEN = 64

HttpOpener = Callable[..., Any]


def _redact_secret(text: str, token: str) -> str:
    if not token:
        return text
    return text.replace(token, "[REDACTED]")


def _redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    redacted: dict[str, str] = {}
    for k, v in headers.items():
        if k.lower() == "authorization":
            scheme = v.split(" ", 1)[0] if " " in v else "Bearer"
            redacted[k] = f"{scheme} [REDACTED]"
        else:
            redacted[k] = v
    return redacted


def _validate_base_url(raw_url: str) -> str:
    base = raw_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"非法 EXEC_ENGINE_URL（仅允许 http/https 且需含主机名）: {raw_url!r}")
    return base


def _require_token(env: Mapping[str, str]) -> str:
    token = (env.get("EXEC_AUTH_TOKEN") or "").strip()
    if not token:
        raise ValueError("缺少环境变量 EXEC_AUTH_TOKEN，拒绝执行受保护操作。")
    return token


def _require_operator(raw_operator: str | None, env: Mapping[str, str]) -> str:
    op = (raw_operator if raw_operator is not None else env.get("CIO_OPERATOR", "")).strip()
    if not op:
        raise ValueError("缺少非空 --operator（或环境变量 CIO_OPERATOR），拒绝留痕不全的状态变更。")
    return op[:MAX_OPERATOR_LEN]


def _require_reason(raw_reason: str | None) -> str:
    reason = (raw_reason or "").strip()
    if not reason:
        raise ValueError("缺少非空 --reason，拒绝无审计理由的状态变更。")
    return reason[:MAX_REASON_LEN]


def _build_kill_switch_payload(args: argparse.Namespace, mode: str, env: Mapping[str, str]) -> dict[str, Any]:
    if mode == "flatten_and_freeze" and not bool(getattr(args, "confirm_flatten", False)):
        raise ValueError("高危操作硬拒绝：flatten 必须显式传入 --confirm-flatten 才能执行全平/强平。")
    scope = args.scope
    if scope == "magic" and (args.magic is None or args.magic <= 0):
        raise ValueError("scope=magic 时必须提供正整数 --magic。")
    if scope == "symbol" and not (args.symbol or "").strip():
        raise ValueError("scope=symbol 时必须提供非空 --symbol。")

    payload: dict[str, Any] = {
        "scope": scope,
        "mode": mode,
        "reason": _require_reason(args.reason),
        "operator": _require_operator(args.operator, env),
    }
    if args.magic is not None:
        payload["magic"] = int(args.magic)
    if args.symbol is not None and args.symbol.strip():
        payload["symbol"] = args.symbol.strip()
    if args.strategy_id is not None and args.strategy_id.strip():
        payload["strategy_id"] = args.strategy_id.strip()
    return payload


def _build_unlock_payload(args: argparse.Namespace, env: Mapping[str, str]) -> dict[str, Any]:
    magics = [int(m) for m in (args.unlock_magic or [])]
    symbols = [s.strip() for s in (args.unlock_symbol or []) if s.strip()]
    strategies = [s.strip() for s in (args.unlock_strategy or []) if s.strip()]
    unlock_bridge = bool(args.unlock_bridge)
    unlock_daily_loss = bool(args.unlock_daily_loss)

    if not any((unlock_bridge, unlock_daily_loss, magics, symbols, strategies)):
        raise ValueError(
            "至少需要指定一项解锁目标（--unlock-bridge / --unlock-daily-loss / --unlock-magic / --unlock-symbol / --unlock-strategy）。"
        )

    payload: dict[str, Any] = {
        "operator": _require_operator(args.operator, env),
        "reason": _require_reason(args.reason),
        "unlock_bridge": unlock_bridge,
        "unlock_daily_loss": unlock_daily_loss,
        "unlock_magics": magics,
        "unlock_symbols": symbols,
        "unlock_strategies": strategies,
    }
    if args.day_key:
        payload["day_key"] = args.day_key.strip()
    return payload


def _build_request_spec(
    args: argparse.Namespace,
    env: Mapping[str, str],
) -> tuple[str, str, dict[str, str], dict[str, Any] | None, str]:
    base_url = _validate_base_url(args.url or env.get("EXEC_ENGINE_URL") or DEFAULT_EXEC_ENGINE_URL)
    cmd = args.command

    if cmd == "status":
        return "GET", f"{base_url}/health", {}, None, ""

    token = _require_token(env)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    if cmd == "freeze":
        body = _build_kill_switch_payload(args, "freeze_only", env)
        return "POST", f"{base_url}/exec/kill-switch", headers, body, token
    if cmd == "flatten":
        body = _build_kill_switch_payload(args, "flatten_and_freeze", env)
        return "POST", f"{base_url}/exec/kill-switch", headers, body, token
    if cmd == "unlock":
        body = _build_unlock_payload(args, env)
        return "POST", f"{base_url}/exec/unlock", headers, body, token
    if cmd == "reconcile":
        body = {"now_ts": int(args.now_ts)} if args.now_ts is not None else {}
        return "POST", f"{base_url}/exec/reconcile", headers, body, token
    raise ValueError(f"未知子命令: {cmd}")


def _add_common_options(parser: argparse.ArgumentParser, *, is_subparser: bool) -> None:
    default_val: Any = argparse.SUPPRESS if is_subparser else None
    parser.add_argument(
        "--url",
        default=default_val,
        help=f"执行引擎地址（默认读取 EXEC_ENGINE_URL，回退 {DEFAULT_EXEC_ENGINE_URL}）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=argparse.SUPPRESS if is_subparser else DEFAULT_TIMEOUT_SEC,
        help=f"HTTP 超时秒数（默认 {DEFAULT_TIMEOUT_SEC}）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=argparse.SUPPRESS if is_subparser else False,
        help="仅预检并脱敏打印待发送请求，不发起真实网络调用",
    )


def _add_kill_switch_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--scope", choices=("all", "magic", "symbol"), default="all", help="熔断作用域")
    parser.add_argument("--magic", type=int, default=None, help="scope=magic 时的 MT5 Magic Number")
    parser.add_argument("--symbol", type=str, default=None, help="scope=symbol 时的品种名")
    parser.add_argument("--strategy-id", type=str, default=None, help="可选策略 ID，用于同步更新 PG 风控态")
    parser.add_argument("--reason", type=str, default="", help="必填：审计原因（最长 128 字符）")
    parser.add_argument("--operator", type=str, default=None, help="操作者 ID（默认读取 CIO_OPERATOR）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="02_kill_switch_cli.py",
        description="人类 CIO 紧急熔断、解锁与三向对账 CLI（NUC :8704）",
    )
    _add_common_options(parser, is_subparser=False)
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="查询执行引擎健康状态 (GET /health)")
    _add_common_options(p_status, is_subparser=True)

    p_freeze = sub.add_parser("freeze", help="冻结新开仓 (POST /exec/kill-switch mode=freeze_only)")
    _add_common_options(p_freeze, is_subparser=True)
    _add_kill_switch_options(p_freeze)

    p_flatten = sub.add_parser("flatten", help="强平并冻结 (需显式 --confirm-flatten)")
    _add_common_options(p_flatten, is_subparser=True)
    _add_kill_switch_options(p_flatten)
    p_flatten.add_argument(
        "--confirm-flatten",
        action="store_true",
        help="显式二次确认执行强平并冻结（缺失时硬拒绝）",
    )

    p_unlock = sub.add_parser("unlock", help="人工解锁风控锁 (POST /exec/unlock)")
    _add_common_options(p_unlock, is_subparser=True)
    p_unlock.add_argument("--unlock-bridge", action="store_true", help="解锁 HK Bridge 与 PORTFOLIO 全局锁")
    p_unlock.add_argument("--unlock-daily-loss", action="store_true", help="解锁当日亏损熔断锁")
    p_unlock.add_argument("--unlock-magic", action="append", type=int, default=[], help="待解锁 Magic（可重复传）")
    p_unlock.add_argument("--unlock-symbol", action="append", type=str, default=[], help="待解锁品种（可重复传）")
    p_unlock.add_argument("--unlock-strategy", action="append", type=str, default=[], help="待解锁策略 ID（可重复传）")
    p_unlock.add_argument("--day-key", type=str, default=None, help="可选日锚键（如 YYYY-MM-DD）")
    p_unlock.add_argument("--reason", type=str, default="", help="必填：解锁审计原因（最长 128 字符）")
    p_unlock.add_argument("--operator", type=str, default=None, help="操作者 ID（默认读取 CIO_OPERATOR）")

    p_reconcile = sub.add_parser("reconcile", help="手动触发 WF-08 三向对账 (POST /exec/reconcile)")
    _add_common_options(p_reconcile, is_subparser=True)
    p_reconcile.add_argument("--now-ts", type=int, default=None, help="可选指定 Unix 秒时间戳")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    opener: HttpOpener | None = None,
) -> int:
    active_env = os.environ if env is None else env
    http_open = urllib.request.urlopen if opener is None else opener
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        method, url, headers, body, token = _build_request_spec(args, active_env)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    timeout = float(args.timeout if args.timeout is not None else DEFAULT_TIMEOUT_SEC)
    if timeout <= 0:
        print("[ERROR] --timeout 必须为正数。", file=sys.stderr)
        return 2

    if args.dry_run:
        preview = {
            "dry_run": True,
            "method": method,
            "url": url,
            "headers": _redact_headers(headers),
            "body": body,
        }
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0

    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with http_open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status_code = int(getattr(resp, "status", 200))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        print(
            f"[ERROR] HTTP {exc.code}: {_redact_secret(detail, token)}",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # noqa: BLE001
        print(
            f"[ERROR] 请求执行引擎失败: {_redact_secret(str(exc), token)}",
            file=sys.stderr,
        )
        return 1

    try:
        parsed_resp = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        print(_redact_secret(raw, token))
        return 0 if 200 <= status_code < 300 else 1

    print(_redact_secret(json.dumps(parsed_resp, ensure_ascii=False, indent=2), token))
    failed_tickets: list[object] = []
    if isinstance(parsed_resp, dict):
        raw_failed = parsed_resp.get("failed_tickets")
        if not raw_failed and isinstance(parsed_resp.get("hk_resp"), dict):
            raw_failed = parsed_resp["hk_resp"].get("failed_tickets")
        if isinstance(raw_failed, (list, tuple, set)):
            failed_tickets = list(raw_failed)
        elif raw_failed:
            failed_tickets = [raw_failed]
    if failed_tickets:
        print(
            _redact_secret(f"[ERROR] 强平存在失败票据 failed_tickets={failed_tickets}，请立即登录 MT5 人工处置！", token),
            file=sys.stderr,
        )
        return 1
    if status_code >= 400 or (isinstance(parsed_resp, dict) and parsed_resp.get("ok") is False):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
