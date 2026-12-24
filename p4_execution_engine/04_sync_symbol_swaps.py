#!/usr/bin/env python3
"""
P4 运维工具: 同步 HK MT5 券商真实隔夜掉期规格至 quant_ops.symbol_registry。

设计原则：
- 零外部依赖（纯 Python 标准库），支持 QUANT_PG_HOST 直连或 docker exec n8n_postgres
- 认证 Token 仅从环境变量 RELAY_AUTH_TOKEN 或 /etc/quant-bridge/relay.env 读取，严禁打印或落库
- CISA 零信任校验：严格校验 swap_long/swap_short 为有限浮点、swap_mode >= 0、swap_rollover3days in 0..6
- 所有参数与 JSON 经 Hex 编码传给 PostgreSQL decode(..., 'hex')，单事务原子更新 + audit_log 留痕
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_RELAY_URL = "http://172.17.0.1:8701"
DEFAULT_ASSET_CLASSES = "FX,METAL,INDEX,ENERGY"
DEFAULT_CONTAINER = "n8n_postgres"
DEFAULT_RELAY_ENV = "/etc/quant-bridge/relay.env"

VALID_ASSET_CLASSES = frozenset({"FX", "METAL", "INDEX", "ENERGY", "CRYPTO", "OTHER"})
SYMBOL_RE = re.compile(r"^[A-Za-z0-9._-]+$")
FLOAT_TOL = 1e-9


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"禁止非有限 JSON 数值: {token}")


def redact_secret(text: str, secret: str) -> str:
    """脱敏输出文本中的认证密钥，确保零明文泄露。"""
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def to_hex(text: str) -> str:
    return text.encode("utf-8").hex()


def validate_relay_url(raw: str) -> str:
    url = str(raw or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"--relay-url 非法，必须为 http(s) URL: {raw!r}")
    return url


def validate_asset_classes(raw: str) -> str:
    cleaned = str(raw or "").strip().upper()
    if not cleaned:
        raise ValueError("--asset-classes 不能为空")
    parts = [part.strip() for part in cleaned.split(",")]
    if any(not part for part in parts):
        raise ValueError(f"--asset-classes 包含空项: {raw!r}")
    unknown = [part for part in parts if part not in VALID_ASSET_CLASSES]
    if unknown:
        raise ValueError(f"--asset-classes 包含不支持的资产类: {unknown}")
    deduped = list(dict.fromkeys(parts))
    return ",".join(deduped)


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1].strip()
    return value


def _extract_env_value(raw_line: str, key: str) -> str | None:
    line = raw_line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("export "):
        line = line[len("export "):].strip()
    prefix = f"{key}="
    if not line.startswith(prefix):
        return None
    val = _strip_quotes(line[len(prefix):].strip())
    return val or None


def load_relay_token(env_path: str = DEFAULT_RELAY_ENV) -> str:
    env_token = os.environ.get("RELAY_AUTH_TOKEN", "").strip()
    if env_token:
        return env_token
    if not os.path.exists(env_path):
        raise RuntimeError(f"未设置 RELAY_AUTH_TOKEN 且文件不存在: {env_path}")
    with open(env_path, encoding="utf-8") as fh:
        for raw_line in fh:
            token = _extract_env_value(raw_line, "RELAY_AUTH_TOKEN")
            if token:
                return token
    raise RuntimeError(f"无法从环境变量或 {env_path} 读取 RELAY_AUTH_TOKEN")


def get_pg_user(container: str = DEFAULT_CONTAINER) -> str:
    """严格遵循 CISA 最小特权：无论直连还是 docker exec 均固定使用 quant_app（禁止回退超级用户）。"""
    _ = container
    return os.environ.get("QUANT_PG_USER", "quant_app").strip() or "quant_app"


def run_psql_json(container: str, pg_user: str, sql: str) -> Any:
    pg_host = os.environ.get("QUANT_PG_HOST", "").strip()
    pg_port = os.environ.get("QUANT_PG_PORT", "5432").strip()
    pg_db = os.environ.get("QUANT_PG_DB", "quant_ops").strip()
    if pg_host:
        cmd = [
            "psql", "-v", "ON_ERROR_STOP=1",
            "-h", pg_host, "-p", pg_port, "-U", pg_user, "-d", pg_db,
            "-t", "-A", "-c", sql,
        ]
    else:
        cmd = [
            "docker", "exec", "-i", container,
            "psql", "-v", "ON_ERROR_STOP=1",
            "-U", pg_user, "-d", pg_db,
            "-t", "-A", "-c", sql,
        ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    raw = res.stdout.strip()
    if not raw:
        return None
    return json.loads(raw, parse_constant=_reject_non_finite)


def fetch_catalog(relay_url: str, asset_classes: str, token: str, timeout: int = 30) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({"asset_classes": asset_classes})
    url = f"{relay_url}/symbols/catalog?{query}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        exc.close()
        raise RuntimeError(redact_secret(f"请求 /symbols/catalog 失败: HTTP {exc.code} {err_body}", token)) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(redact_secret(f"连接 relay 失败: {exc.reason}", token)) from exc

    parsed = json.loads(raw, parse_constant=_reject_non_finite)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("symbols"), list):
        raise ValueError("/symbols/catalog 返回结构非法，缺少 symbols 列表")
    return parsed["symbols"]


def fetch_registered_symbols(container: str, pg_user: str) -> list[dict[str, Any]]:
    sql = """
    SELECT coalesce(json_agg(row_to_json(t) ORDER BY t.symbol ASC), '[]'::json)::text
    FROM (
      SELECT symbol,
             swap_long::float8 AS swap_long,
             swap_short::float8 AS swap_short,
             swap_mode,
             swap_rollover3days
      FROM symbol_registry
      ORDER BY symbol ASC
    ) t;
    """
    rows = run_psql_json(container, pg_user, sql)
    if not isinstance(rows, list):
        raise RuntimeError("读取 symbol_registry 返回非列表结果")
    return rows


def _validate_finite_float(raw: Any, field: str, symbol: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"品种 {symbol} 字段 {field} 必须为有限浮点数，当前值: {raw!r}")
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"品种 {symbol} 字段 {field} 必须为有限浮点数，当前值: {raw!r}")
    return val


def _validate_int_range(raw: Any, field: str, symbol: str, *, min_val: int, max_val: int | None = None) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"品种 {symbol} 字段 {field} 必须为整数，当前值: {raw!r}")
    if raw < min_val:
        raise ValueError(f"品种 {symbol} 字段 {field} 不能小于 {min_val}，当前值: {raw}")
    if max_val is not None and raw > max_val:
        raise ValueError(f"品种 {symbol} 字段 {field} 不能大于 {max_val}，当前值: {raw}")
    return raw


def validate_swap_entry(symbol: str, item: dict[str, Any]) -> dict[str, Any]:
    """零信任校验 HK 目录返回的四项掉期字段。"""
    if not SYMBOL_RE.fullmatch(symbol):
        raise ValueError(f"非法 symbol 标识: {symbol!r}")
    return {
        "symbol": symbol,
        "swap_long": _validate_finite_float(item.get("swap_long"), "swap_long", symbol),
        "swap_short": _validate_finite_float(item.get("swap_short"), "swap_short", symbol),
        "swap_mode": _validate_int_range(item.get("swap_mode"), "swap_mode", symbol, min_val=0),
        "swap_rollover3days": _validate_int_range(
            item.get("swap_rollover3days"), "swap_rollover3days", symbol, min_val=0, max_val=6
        ),
    }


def _swap_changed(before: dict[str, Any], after: dict[str, Any]) -> bool:
    for fkey in ("swap_long", "swap_short"):
        old_val = before.get(fkey)
        if old_val is None or abs(float(old_val) - float(after[fkey])) > FLOAT_TOL:
            return True
    for ikey in ("swap_mode", "swap_rollover3days"):
        if before.get(ikey) is None or int(before[ikey]) != int(after[ikey]):
            return True
    return False


def compute_swap_diff(
    registered_rows: list[dict[str, Any]],
    catalog_symbols: list[dict[str, Any]],
) -> dict[str, Any]:
    catalog_by_symbol = {
        str(entry.get("symbol", "")).strip(): entry
        for entry in catalog_symbols
        if isinstance(entry, dict) and str(entry.get("symbol", "")).strip()
    }

    changes: list[dict[str, Any]] = []
    unchanged: list[str] = []
    missing_in_catalog: list[str] = []
    matched_count = 0

    for reg in registered_rows:
        sym = str(reg.get("symbol", "")).strip()
        if not sym or not SYMBOL_RE.fullmatch(sym):
            raise ValueError(f"symbol_registry 存在非法 symbol: {reg!r}")
        cat = catalog_by_symbol.get(sym)
        if cat is None:
            missing_in_catalog.append(sym)
            continue

        matched_count += 1
        validated = validate_swap_entry(sym, cat)
        before = {
            "swap_long": reg.get("swap_long"),
            "swap_short": reg.get("swap_short"),
            "swap_mode": reg.get("swap_mode"),
            "swap_rollover3days": reg.get("swap_rollover3days"),
        }
        after = {
            "swap_long": validated["swap_long"],
            "swap_short": validated["swap_short"],
            "swap_mode": validated["swap_mode"],
            "swap_rollover3days": validated["swap_rollover3days"],
        }
        if _swap_changed(before, after):
            changes.append({"symbol": sym, "before": before, "after": after})
        else:
            unchanged.append(sym)

    return {
        "registered_count": len(registered_rows),
        "matched_count": matched_count,
        "changed_count": len(changes),
        "missing_in_catalog": missing_in_catalog,
        "unchanged": unchanged,
        "changes": changes,
    }


def build_sync_sql(
    diff: dict[str, Any],
    *,
    relay_url: str,
    asset_classes: str,
) -> str:
    """构建单事务幂等更新 symbol_registry + 写入 audit_log 的 Hex 编码 SQL。"""
    update_rows = [
        {
            "symbol": item["symbol"],
            "swap_long": item["after"]["swap_long"],
            "swap_short": item["after"]["swap_short"],
            "swap_mode": item["after"]["swap_mode"],
            "swap_rollover3days": item["after"]["swap_rollover3days"],
        }
        for item in diff["changes"]
    ]
    rows_hex = to_hex(json.dumps(update_rows, ensure_ascii=False))
    audit_detail = {
        "relay_url": relay_url,
        "asset_classes": asset_classes,
        "registered_count": diff["registered_count"],
        "matched_count": diff["matched_count"],
        "changed_count": diff["changed_count"],
        "missing_in_catalog": diff["missing_in_catalog"],
        "changes": diff["changes"],
    }
    detail_hex = to_hex(json.dumps(audit_detail, ensure_ascii=False))

    return f"""
    WITH incoming AS (
      SELECT symbol, swap_long, swap_short, swap_mode, swap_rollover3days
      FROM jsonb_to_recordset(convert_from(decode('{rows_hex}', 'hex'), 'UTF8')::jsonb) AS x(
        symbol TEXT,
        swap_long DOUBLE PRECISION,
        swap_short DOUBLE PRECISION,
        swap_mode INT,
        swap_rollover3days INT
      )
    ),
    upd AS (
      UPDATE symbol_registry AS sr
      SET swap_long = inc.swap_long,
          swap_short = inc.swap_short,
          swap_mode = inc.swap_mode,
          swap_rollover3days = inc.swap_rollover3days,
          updated_at = now()
      FROM incoming AS inc
      WHERE sr.symbol = inc.symbol
      RETURNING sr.symbol
    ),
    aud AS (
      INSERT INTO audit_log (actor, action, strategy_id, detail)
      VALUES (
        'ops_sync_swaps',
        'SYNC_SYMBOL_SWAPS',
        NULL,
        convert_from(decode('{detail_hex}', 'hex'), 'UTF8')::jsonb
      )
      RETURNING id AS audit_id, ts
    )
    SELECT json_build_object(
      'updated_symbols', COALESCE((SELECT json_agg(symbol ORDER BY symbol) FROM upd), '[]'::json),
      'updated_count', (SELECT count(*) FROM upd),
      'audit_id', (SELECT audit_id FROM aud),
      'ts', (SELECT ts FROM aud)
    )::text;
    """


def sync_symbol_swaps(
    *,
    relay_url: str,
    asset_classes: str,
    container: str,
    dry_run: bool,
    token: str,
) -> dict[str, Any]:
    clean_url = validate_relay_url(relay_url)
    clean_classes = validate_asset_classes(asset_classes)
    pg_user = get_pg_user(container)
    registered_rows = fetch_registered_symbols(container, pg_user)
    catalog_symbols = fetch_catalog(clean_url, clean_classes, token)
    diff = compute_swap_diff(registered_rows, catalog_symbols)

    base_out: dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "relay_url": clean_url,
        "asset_classes": clean_classes,
        "registered_count": diff["registered_count"],
        "matched_count": diff["matched_count"],
        "changed_count": diff["changed_count"],
        "missing_in_catalog": diff["missing_in_catalog"],
        "unchanged": diff["unchanged"],
        "changes": diff["changes"],
    }
    if dry_run:
        base_out["updated_count"] = 0
        base_out["updated_symbols"] = []
        base_out["audit_id"] = None
        return base_out

    sql = build_sync_sql(diff, relay_url=clean_url, asset_classes=clean_classes)
    db_res = run_psql_json(container, pg_user, sql)
    if not isinstance(db_res, dict):
        raise RuntimeError("数据库更新返回空或非对象结果")
    base_out["updated_count"] = int(db_res.get("updated_count", 0))
    base_out["updated_symbols"] = list(db_res.get("updated_symbols") or [])
    base_out["audit_id"] = db_res.get("audit_id")
    base_out["ts"] = db_res.get("ts")
    return base_out


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="从 HK /symbols/catalog 同步真实 Swap 掉期规格至 quant_ops.symbol_registry")
    parser.add_argument("--relay-url", default=DEFAULT_RELAY_URL, help=f"NUC relay 地址，默认 {DEFAULT_RELAY_URL}")
    parser.add_argument("--asset-classes", default=DEFAULT_ASSET_CLASSES, help=f"资产类过滤列表，默认 {DEFAULT_ASSET_CLASSES}")
    parser.add_argument("--container", default=DEFAULT_CONTAINER, help=f"PostgreSQL 容器名，默认 {DEFAULT_CONTAINER}")
    parser.add_argument("--dry-run", action="store_true", help="仅比对并打印差异 JSON，不写入数据库")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    token = ""
    try:
        validate_relay_url(args.relay_url)
        validate_asset_classes(args.asset_classes)
        token = load_relay_token()
        out = sync_symbol_swaps(
            relay_url=args.relay_url,
            asset_classes=args.asset_classes,
            container=args.container,
            dry_run=args.dry_run,
            token=token,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"错误: {redact_secret(str(exc), token)}", file=sys.stderr)
        return 2

    print(redact_secret(json.dumps(out, ensure_ascii=False, indent=2), token))
    return 0


if __name__ == "__main__":
    sys.exit(main())
