#!/usr/bin/env python3
"""Mac 研究面动态标的物选择 CLI（路径 3 混合架构：MT5 硬围栏 + 可降级 OpenBB + Gemini Neon）。

工作流:
1. 从 NUC :8702 拉取 VTMarkets 全量可交易目录（带 15m 缓存）与可降级宏观上下文。
2. 对静态硬筛后候选拉取服务端强制 70% 截断的 IS D1 快照，在本地运行 100% 确定性 5 维打分与相关性矩阵。
3. 依次调用 Mac 本地 Hermes 网关 researcher (:8651) 与 constructor (:8652)（Google OAuth / gemini-4-neon）产出结构化提案。
4. 防 LLM 幻觉校验：仅允许推荐确定性 shortlist 内的真实合约，经 POST :8702/universe/propose 零信任提交至 NUC WF-10。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from universe_scoring import (  # noqa: E402
    MAX_ACTIVE_SYMBOLS,
    rank_active_pool_for_strategy,
    score_universe_candidates,
)

ROLE_ALIASES = {"", "researcher", "constructor", "quantdev"}
DEFAULT_BLACKOUT_BY_CLASS = {
    "FX": ["USD_MACRO", "DAILY_ROLLOVER", "WEEKEND_GAP"],
    "METAL": ["USD_MACRO", "DAILY_ROLLOVER", "WEEKEND_GAP"],
    "INDEX": ["USD_MACRO", "US_OPEN", "DAILY_ROLLOVER", "WEEKEND_GAP"],
    "ENERGY": ["USD_MACRO", "EIA_INVENTORY", "DAILY_ROLLOVER", "WEEKEND_GAP"],
}


def resolve_mac_model_identity(role: str, gateway_response_model: str | None) -> tuple[str, str]:
    """解析真实上游模型供应链元数据，防止 Hermes 角色别名污染 AAIA agent_decision_log。"""
    raw = (gateway_response_model or "").strip()
    role_l = role.strip().lower()
    if role_l == "quantdev":
        default_provider = os.environ.get("MAC_QUANTDEV_PROVIDER", "omlx-local").strip() or "omlx-local"
        default_model = os.environ.get("MAC_QUANTDEV_MODEL_ID", "Qwen4-35B-A3B-4bit").strip() or "Qwen4-35B-A3B-4bit"
    else:
        default_provider = os.environ.get("MAC_RESEARCHER_PROVIDER", "google-oauth").strip() or "google-oauth"
        default_model = os.environ.get("MAC_RESEARCHER_MODEL_ID", "gemini-4-neon").strip() or "gemini-4-neon"

    if raw.lower() in ROLE_ALIASES:
        return default_provider, default_model
    return default_provider, raw


def _http_json(
    url: str,
    method: str = "GET",
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    timeout: int = 120,
) -> tuple[int, dict[str, Any]]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            txt = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(txt) if txt.strip() else {}
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(err)
        except Exception:
            return exc.code, {"detail": err or str(exc)}


def _extract_json_block(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.S)
    if fence:
        cleaned = fence.group(1)
    else:
        first, last = cleaned.find("{"), cleaned.rfind("}")
        if first != -1 and last > first:
            cleaned = cleaned[first : last + 1]
    return json.loads(cleaned)


def _call_mac_hermes(
    role: str,
    base_url: str,
    api_key: str,
    prompt: str,
    timeout: int = 180,
) -> dict[str, Any]:
    started = time.time()
    code, resp = _http_json(
        f"{base_url.rstrip('/')}/v1/chat/completions",
        method="POST",
        token=api_key,
        payload={
            "model": role,
            "temperature": 0.2,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=timeout,
    )
    latency_ms = int((time.time() - started) * 1000)
    if code != 200:
        raise RuntimeError(f"Mac Hermes {role} 调用失败 (HTTP {code}): {resp}")
    choice = (resp.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = str(msg.get("content") or "")
    reasoning = str(msg.get("reasoning_content") or "")
    if "didn't answer after" in content or "Provider said:" in content:
        raise RuntimeError(f"Mac Hermes {role} 上游模型异常: {content[:300]}")
    provider, model_id = resolve_mac_model_identity(role, resp.get("model"))
    return {
        "role": role,
        "model_provider": provider,
        "model_id": model_id,
        "latency_ms": latency_ms,
        "token_usage": resp.get("usage") or {},
        "reasoning_text": reasoning,
        "output_text": content,
    }


def sanitize_proposed_symbols(
    raw_items: list[dict[str, Any]],
    allowed_onboard: set[str],
    active_symbols: set[str],
    max_new: int,
    pool_cap_remaining: int,
) -> list[dict[str, Any]]:
    """过滤 LLM 幻觉生成的虚假合约名，并强制遵守新增数量与池容量护栏。"""
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    onboard_count = 0
    onboard_limit = min(max_new, max(0, pool_cap_remaining))

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        sym = str(item.get("symbol", "")).strip()
        action = str(item.get("action", "onboard")).strip().lower()
        if not sym or sym in seen:
            continue
        if action == "onboard":
            if sym not in allowed_onboard or onboard_count >= onboard_limit:
                continue
            onboard_count += 1
        elif action == "retire":
            if sym not in active_symbols:
                continue
        else:
            continue

        tags = item.get("blackout_tags")
        if not isinstance(tags, list) or not tags:
            tags = ["USD_MACRO", "DAILY_ROLLOVER", "WEEKEND_GAP"]
        timeframes = item.get("ingest_timeframes")
        if not isinstance(timeframes, list) or not timeframes:
            timeframes = ["M15", "H1", "H4", "D1"]
        cleaned.append(
            {
                "symbol": sym,
                "action": action,
                "recommended_style": str(item.get("recommended_style", "hybrid")),
                "recommended_timeframes": [str(tf) for tf in timeframes],
                "blackout_tags": [str(t) for t in tags],
                "max_lots_cap": float(item.get("max_lots_cap") or 0.10),
                "rationale": str(item.get("rationale", "")).strip()[:500],
            }
        )
        seen.add(sym)
    return cleaned


def derive_action_type(items: list[dict[str, Any]]) -> str:
    """根据最终提案明细的实际动作集合派生 action_type。"""
    actions = {str(x.get("action", "onboard")).strip().lower() for x in items}
    if actions == {"retire"}:
        return "retire"
    if "onboard" in actions and "retire" in actions:
        return "rebalance_pool"
    return "onboard"


def _pre_filter_catalog_for_snapshot(
    catalog_symbols: list[dict[str, Any]],
    active_set: set[str],
    limit: int = 25,
    now_ts: int | None = None,
) -> list[dict[str, Any]]:
    """静态规格预筛（前置剔除僵尸报价与无效规格，按相对点差排序），限制拉取 HK D1 快照 <= 25。"""
    ref_now = int(now_ts if now_ts is not None else time.time())
    valid: list[tuple[float, dict[str, Any]]] = []
    for s in catalog_symbols:
        sym = str(s.get("symbol", "")).strip()
        bid = float(s.get("bid") or 0.0)
        point = float(s.get("point") or 0.0)
        spread = float(s.get("spread") or 0.0)
        tick_time = int(s.get("tick_time") or 0)
        vol_min = float(s.get("volume_min") or 0.0)
        tick_val = float(s.get("trade_tick_value") or 0.0)
        if (
            not sym
            or sym in active_set
            or bid <= 0
            or point <= 0
            or tick_time <= 0
            or (ref_now - tick_time) > 72 * 3600
            or vol_min <= 0
            or tick_val <= 0
        ):
            continue
        rel_spread = (spread * point) / bid
        valid.append((rel_spread, s))
    valid.sort(key=lambda x: x[0])
    return [s for _, s in valid[:limit]]


def run_propose_mode(args: argparse.Namespace, token: str) -> int:
    bt_url = args.backtest_url.rstrip("/")
    qs = urllib.parse.urlencode(
        {"asset_classes": args.include_asset_classes, "refresh": "true" if args.refresh_catalog else "false"}
    )
    code, cat_resp = _http_json(f"{bt_url}/universe/catalog?{qs}", token=token, timeout=30)
    if code != 200:
        print(f"[ERROR] 拉取 /universe/catalog 失败 (HTTP {code}): {cat_resp}", file=sys.stderr)
        return 1

    catalog_symbols = list((cat_resp.get("catalog") or {}).get("symbols") or [])
    registry = list(cat_resp.get("current_registry") or [])
    active_symbols = [r["symbol"] for r in registry if r.get("ingest_enabled") and r.get("status") != "disabled"]
    active_set = set(active_symbols)

    code_m, macro_ctx = _http_json(f"{bt_url}/universe/macro_context", token=token, timeout=20)
    if code_m != 200:
        macro_ctx = {"macro_source_mode": "mt5_only_fallback", "openbb_status": "degraded_fallback", "db_macro_indicators": [], "recent_blackouts": [], "openbb_data": {}}

    pre_candidates = _pre_filter_catalog_for_snapshot(catalog_symbols, active_set, limit=args.max_snapshot_candidates)
    target_syms = list(active_symbols) + [c["symbol"] for c in pre_candidates]
    bars_by_symbol: dict[str, list[dict[str, Any]]] = {}
    for sym in target_syms:
        snap_qs = urllib.parse.urlencode({"symbol": sym, "timeframe": "D1", "count": "500"})
        s_code, s_resp = _http_json(f"{bt_url}/universe/is_snapshot?{snap_qs}", token=token, timeout=25)
        if s_code == 200 and s_resp.get("bars"):
            bars_by_symbol[sym] = list(s_resp["bars"])

    scoring = score_universe_candidates(
        catalog_symbols=pre_candidates,
        bars_by_symbol=bars_by_symbol,
        active_symbols=active_symbols,
        reference_equity=args.reference_equity,
        small_account_equity=args.small_account_equity,
    )
    shortlist = scoring["shortlist"]
    if not shortlist:
        print("[WARN] 无通过确定性硬门槛的新候选标的。")
        print(json.dumps(scoring, ensure_ascii=False, indent=2))
        return 0

    shortlist_summary = [
        {k: row[k] for k in ("symbol", "asset_class", "total_score", "subscores", "spread_atr_ratio", "min_lot_risk_usd", "small_account_warning", "best_fit_style", "max_abs_corr", "correlations")}
        for row in shortlist
    ]
    shortlist_by_sym = {row["symbol"]: row for row in shortlist}

    researcher_url = os.environ.get("MAC_RESEARCHER_URL", "http://127.0.0.1:8651")
    constructor_url = os.environ.get("MAC_CONSTRUCTOR_URL", "http://127.0.0.1:8652")
    researcher_key = os.environ.get("MAC_RESEARCHER_API_KEY", "").strip()
    constructor_key = os.environ.get("MAC_CONSTRUCTOR_API_KEY", "").strip()

    agent_traces: list[dict[str, Any]] = []
    if args.skip_llm:
        proposed_items = [
            {
                "symbol": row["symbol"],
                "action": "onboard",
                "recommended_style": row["best_fit_style"],
                "blackout_tags": DEFAULT_BLACKOUT_BY_CLASS.get(row["asset_class"], ["USD_MACRO"]),
                "max_lots_cap": 0.10,
                "rationale": f"确定性总分 {row['total_score']}，max_abs_corr={row['max_abs_corr']}",
            }
            for row in shortlist[: min(args.max_new, scoring["pool_capacity_remaining"])]
        ]
        model_provider, model_id = resolve_mac_model_identity("researcher", None)
        rationale_text = "skip-llm 确定性 Top 提案"
    else:
        r_prompt = (
            "严禁调用任何外部工具或终端命令，直接作答。"
            f"当前活跃标的池：{active_symbols}（上限 {MAX_ACTIVE_SYMBOLS}，剩余容量 {scoring['pool_capacity_remaining']}）。\n"
            f"宏观上下文（模式={macro_ctx.get('macro_source_mode')}）：{json.dumps(macro_ctx, ensure_ascii=False)[:3000]}\n"
            f"通过硬门槛的确定性 Top 候选清单：{json.dumps(shortlist_summary, ensure_ascii=False)}\n"
            f"请作为量化研究员从上述候选中精选 1~{args.max_new} 个最具宏观互补性与低摩擦的新标的，严格输出纯 JSON 对象："
            '{"selected":[{"symbol":"...","action":"onboard","recommended_style":"trend|mean_reversion|hybrid","blackout_tags":["USD_MACRO"],"max_lots_cap":0.1,"rationale":"..."}],"summary":"..."}'
        )
        r_out = _call_mac_hermes("researcher", researcher_url, researcher_key, r_prompt)
        agent_traces.append(r_out)

        c_prompt = (
            "严禁调用任何外部工具或终端命令，直接作答。"
            f"当前活跃池：{active_symbols}；确定性相关性与指标：{json.dumps(shortlist_summary, ensure_ascii=False)}\n"
            f"研究员提案：{r_out['output_text'][:4000]}\n"
            "请作为组合构建师复核相关性矩阵、亚欧美交易时段互补与风险预算，给出最终精简提案（只能从 shortlist 中选择），严格输出纯 JSON："
            '{"selected":[{"symbol":"...","action":"onboard","recommended_style":"trend|mean_reversion|hybrid","blackout_tags":["USD_MACRO"],"max_lots_cap":0.1,"rationale":"..."}],"portfolio_rationale":"..."}'
        )
        c_out = _call_mac_hermes("constructor", constructor_url, constructor_key, c_prompt)
        agent_traces.append(c_out)

        parsed_c = _extract_json_block(c_out["output_text"])
        proposed_items = sanitize_proposed_symbols(
            list(parsed_c.get("selected") or []),
            allowed_onboard=set(shortlist_by_sym.keys()),
            active_symbols=active_set,
            max_new=args.max_new,
            pool_cap_remaining=scoring["pool_capacity_remaining"],
        )
        model_provider, model_id = c_out["model_provider"], c_out["model_id"]
        rationale_text = str(parsed_c.get("portfolio_rationale") or c_out["output_text"][:2000])

    # 附带每个提案品种的 HK 真实合约规格供 NUC WF-10 复核
    enriched_symbols = []
    for item in proposed_items:
        row = shortlist_by_sym.get(item["symbol"], {})
        enriched_symbols.append({**item, "asset_class": row.get("asset_class", "OTHER"), "spec": row.get("spec", {}), "score": row.get("total_score", 0.0)})

    stamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    proposal_payload = {
        "proposal_id": f"univ_{stamp}",
        "trace_id": f"trace_univ_{stamp}",
        "action_type": derive_action_type(enriched_symbols),
        "proposed_by": "mac_selector+researcher+constructor",
        "model_provider": model_provider,
        "model_id": model_id,
        "macro_source_mode": macro_ctx.get("macro_source_mode", "mt5_only_fallback"),
        "deterministic_metrics": {
            "reference_equity": scoring["reference_equity"],
            "small_account_equity": scoring["small_account_equity"],
            "current_active_count": scoring["current_active_count"],
            "pool_capacity_remaining": scoring["pool_capacity_remaining"],
            "shortlist": shortlist_summary,
            "rejected_count": scoring["rejected_count"],
        },
        "proposed_symbols": enriched_symbols,
        "research_rationale": rationale_text,
        "agent_traces": agent_traces,
    }

    if args.dry_run:
        print(json.dumps(proposal_payload, ensure_ascii=False, indent=2))
        return 0

    if not enriched_symbols:
        print("[WARN] 经防幻觉校验后无有效提案品种，取消提交。", file=sys.stderr)
        return 1

    p_code, p_resp = _http_json(f"{bt_url}/universe/propose", method="POST", token=token, payload=proposal_payload, timeout=240)
    print(json.dumps({"http_status": p_code, "response": p_resp}, ensure_ascii=False, indent=2))
    return 0 if 200 <= p_code < 300 else 1


def run_rank_mode(args: argparse.Namespace, token: str) -> int:
    bt_url = args.backtest_url.rstrip("/")
    code, cat_resp = _http_json(f"{bt_url}/universe/catalog", token=token, timeout=30)
    if code != 200:
        print(f"[ERROR] 拉取活跃标的池失败 (HTTP {code}): {cat_resp}", file=sys.stderr)
        return 1
    active_specs = [r for r in (cat_resp.get("current_registry") or []) if r.get("ingest_enabled") and r.get("status") != "disabled"]
    bars_by_symbol: dict[str, list[dict[str, Any]]] = {}
    for spec in active_specs:
        qs = urllib.parse.urlencode({"symbol": spec["symbol"], "timeframe": "D1", "count": "250"})
        s_code, s_resp = _http_json(f"{bt_url}/universe/is_snapshot?{qs}", token=token, timeout=25)
        if s_code == 200 and s_resp.get("bars"):
            bars_by_symbol[spec["symbol"]] = list(s_resp["bars"])
    ranked = rank_active_pool_for_strategy(active_specs, bars_by_symbol, style=args.style)
    print(json.dumps({"style": args.style, "ranked": ranked}, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Mac 研究面动态标的物选择与风格适配 CLI")
    parser.add_argument("--mode", choices=["propose", "rank-for-strategy"], default="propose")
    parser.add_argument("--backtest-url", default=os.environ.get("BACKTEST_URL", "http://127.0.0.1:8702"))
    parser.add_argument("--include-asset-classes", default="FX,METAL,INDEX,ENERGY")
    parser.add_argument("--reference-equity", type=float, default=100000.0)
    parser.add_argument("--small-account-equity", type=float, default=10000.0)
    parser.add_argument("--max-new", type=int, default=3)
    parser.add_argument("--max-snapshot-candidates", type=int, default=25)
    parser.add_argument("--refresh-catalog", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-llm", action="store_true")
    parser.add_argument("--style", choices=["trend", "mean_reversion", "volatility"], default="trend")
    args = parser.parse_args()

    token = os.environ.get("BACKTEST_AUTH_TOKEN", "").strip()
    if not token:
        print("[ERROR] 请先 export BACKTEST_AUTH_TOKEN", file=sys.stderr)
        return 1

    if args.mode == "rank-for-strategy":
        return run_rank_mode(args, token)
    return run_propose_mode(args, token)


if __name__ == "__main__":
    raise SystemExit(main())
