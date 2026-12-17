#!/usr/bin/env python3
"""HK MT5 全链路根因诊断与受控 IPC 自愈脚本 (P1.1 / P3.5-Fix)。

安全与合规约束:
1. 纯 Python 标准库实现，零外部依赖、零 docker.sock、零 Windows SSH/WinRM RCE。
2. 优先经由 NUC 签名中继 (RELAY_BASE_URL + RELAY_AUTH_TOKEN) 调用，
   兼容 HMAC-SHA256 直连 HK Bridge (HK_BRIDGE_URL + BRIDGE_HMAC_SECRET)。
3. 严守 Dead-man Switch 红线：绝不自动解除 Frozen 状态，仅触发受控 MT5 IPC 重连。
4. 输出结构化 Markdown 报告与脱敏 JSON 证据包，严禁打印任何密钥或凭据。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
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

CST = dt.timezone(dt.timedelta(hours=8))
DEFAULT_SYMBOLS = "XAUUSD-ECN,NAS100."
SYMBOL_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
HK_FALLBACK_PS1 = (
    'Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like "*uvicorn*mt5_bridge*" } '
    "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force }\n"
    "C:\\Quant\\p1_hk_bridge\\start_bridge.ps1 -BindHost 100.84.210.46 -NucTailscaleIp 100.75.93.73"
)


def now_cst_iso() -> str:
    return dt.datetime.now(CST).isoformat(timespec="seconds")


def sign_hmac_headers(secret: str, body: bytes) -> dict[str, str]:
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    return {"X-Timestamp": ts, "X-Signature": sig}


def http_json(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """发起 HTTP JSON 请求并统一捕获状态码、延迟与响应体（不抛出未捕获异常）。"""
    t0 = time.perf_counter()
    req_headers = dict(headers or {})
    if body is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            try:
                parsed: Any = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                parsed = {"raw": raw[:500]}
            return {"ok": True, "status": int(resp.status), "elapsed_ms": elapsed_ms, "data": parsed, "error": ""}
    except urllib.error.HTTPError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw[:500]}
        return {
            "ok": False,
            "status": int(exc.code),
            "elapsed_ms": elapsed_ms,
            "data": parsed,
            "error": f"HTTP {exc.code}: {raw[:300]}",
        }
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "ok": False,
            "status": 0,
            "elapsed_ms": elapsed_ms,
            "data": {},
            "error": str(exc)[:300],
        }


class BridgeTransport:
    """统一封装 NUC Relay (Bearer) 与 HK Bridge (HMAC) 两种受控通道。"""

    def __init__(self) -> None:
        self.relay_url = os.environ.get("RELAY_BASE_URL", "http://host.docker.internal:8701").rstrip("/")
        self.relay_token = os.environ.get("RELAY_AUTH_TOKEN", "").strip()
        self.hk_url = os.environ.get("HK_BRIDGE_URL", "http://100.84.210.46:8700").rstrip("/")
        self.hmac_secret = os.environ.get("BRIDGE_HMAC_SECRET", "").strip()

        if self.relay_token:
            self.channel = "nuc_relay"
            self.base_url = self.relay_url
        elif self.hmac_secret:
            self.channel = "hk_direct_hmac"
            self.base_url = self.hk_url
        else:
            self.channel = "unconfigured"
            self.base_url = self.hk_url

    def _auth_headers(self, body: bytes) -> dict[str, str]:
        if self.channel == "nuc_relay":
            return {"Authorization": f"Bearer {self.relay_token}"}
        if self.channel == "hk_direct_hmac":
            return sign_hmac_headers(self.hmac_secret, body)
        return {}

    def get(self, path_and_query: str, auth: bool = True, timeout: float = 15.0) -> dict[str, Any]:
        headers = self._auth_headers(b"") if auth else {}
        return http_json("GET", f"{self.base_url}{path_and_query}", headers=headers, timeout=timeout)

    def post(self, path: str, payload: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = self._auth_headers(body)
        return http_json("POST", f"{self.base_url}{path}", headers=headers, body=body, timeout=timeout)


def _legacy_diagnose(transport: BridgeTransport, symbols: list[str]) -> dict[str, Any]:
    """当 HK 端尚未部署新版 /diagnose 接口时，自动降级用 /heartbeat + /rates 定因。"""
    hb = transport.post("/heartbeat", {"nuc_ts": int(time.time()), "note": "diagnose-fallback"})
    hb_text = json.dumps(hb.get("data", {}), ensure_ascii=False) + " " + hb.get("error", "")
    if not hb["ok"]:
        if "-10001" in hb_text or "IPC" in hb_text:
            return {
                "ok": False,
                "root_cause": "MT5_IPC_DISCONNECTED",
                "remediation": (
                    "检测到经典 (-10001, IPC send failed)，但 HK 端仍为旧版 mt5_bridge.py（缺少 /diagnose 与 /admin/reconnect-mt5）。"
                    "请先更新 HK 端 mt5_bridge.py 并重启桥进程。"
                ),
                "mt5_ipc_ok": False,
                "terminal_connected": False,
                "bridge_state": "UNKNOWN",
                "last_error": {"code": -10001, "message": hb.get("error", "")[:180]},
                "symbols": [],
                "legacy_bridge": True,
            }
        return {
            "ok": False,
            "root_cause": "HK_BRIDGE_ERROR",
            "remediation": f"旧版心跳探活失败: {hb.get('error', '')}",
            "mt5_ipc_ok": False,
            "terminal_connected": False,
            "bridge_state": "UNKNOWN",
            "last_error": {"code": hb["status"], "message": hb.get("error", "")[:180]},
            "symbols": [],
            "legacy_bridge": True,
        }

    hb_data = hb["data"] if isinstance(hb["data"], dict) else {}
    sym_checks: list[dict[str, Any]] = []
    missing: list[str] = []
    for sym in symbols:
        q = urllib.parse.urlencode({"symbol": sym, "timeframe": "M15", "count": 10})
        res = transport.get(f"/rates?{q}", auth=True)
        rates = res["data"].get("rates", []) if isinstance(res["data"], dict) else []
        latest_ts = int(rates[-1]["time"]) if rates else None
        ok_sym = bool(res["ok"] and len(rates) > 0)
        if not ok_sym:
            missing.append(sym)
        sym_checks.append({"symbol": sym, "exists": ok_sym, "selected": ok_sym, "latest_m15_bar_ts": latest_ts})

    root_cause = "OK" if not missing else "SYMBOL_NOT_FOUND"
    if root_cause == "OK" and hb_data.get("bridge_state") == "Frozen":
        root_cause = "BRIDGE_FROZEN"
    return {
        "ok": root_cause == "OK",
        "root_cause": root_cause,
        "remediation": "旧版 HK 桥兼容探活完成；建议升级 HK 端 mt5_bridge.py 以启用受控 IPC 自愈。"
        if root_cause == "OK"
        else f"品种不可用或处于 Frozen 状态: {missing or hb_data.get('bridge_state')}",
        "bridge_state": hb_data.get("bridge_state", "UNKNOWN"),
        "mt5_ipc_ok": True,
        "terminal_connected": bool(hb_data.get("terminal_connected")),
        "login": hb_data.get("login"),
        "trade_mode": hb_data.get("trade_mode"),
        "equity": hb_data.get("equity"),
        "last_error": {"code": 1, "message": "legacy_fallback_ok"},
        "symbols": sym_checks,
        "legacy_bridge": True,
    }


def run_4hop_diagnosis(transport: BridgeTransport, symbols: list[str]) -> dict[str, Any]:
    """执行 4 跳分层诊断：NUC 中继 -> HK 执行桥 -> MT5 IPC -> 核心品种。"""
    hops: list[dict[str, Any]] = []
    if transport.channel == "unconfigured":
        return {
            "ts_cst": now_cst_iso(),
            "channel": "unconfigured",
            "ok": False,
            "root_cause": "CREDENTIALS_MISSING",
            "remediation": "未检测到 RELAY_AUTH_TOKEN 或 BRIDGE_HMAC_SECRET，请核对容器 .env 配置。",
            "hops": [],
            "diagnostics": {},
        }

    # Hop 1: NUC Relay 可达性
    relay_probe = http_json("GET", f"{transport.relay_url}/health", timeout=6.0)
    relay_alive = relay_probe["status"] > 0 and relay_probe["status"] != 502
    hops.append(
        {
            "hop": "1. NUC 签名中继 (:8701)",
            "ok": relay_probe["status"] > 0,
            "status_code": relay_probe["status"],
            "elapsed_ms": relay_probe["elapsed_ms"],
            "detail": (
                "在线"
                if relay_alive
                else ("中继在线但上游 HK 不可达 (502)" if relay_probe["status"] == 502 else relay_probe["error"])
            ),
        }
    )

    # Hop 2: HK Bridge 跨境存活探针 (/health)
    hk_probe = http_json("GET", f"{transport.hk_url}/health", timeout=8.0)
    hk_data = hk_probe["data"] if isinstance(hk_probe["data"], dict) else {}
    hk_http_alive = hk_probe["status"] == 200
    hops.append(
        {
            "hop": "2. HK MT5 执行桥 (:8700)",
            "ok": hk_http_alive,
            "status_code": hk_probe["status"],
            "elapsed_ms": hk_probe["elapsed_ms"],
            "detail": (
                f"进程存活 | bridge_state={hk_data.get('bridge_state', '?')} | "
                f"mt5_ok={hk_data.get('ok')} | ipc_ok={hk_data.get('mt5_ipc_ok', 'legacy')}"
                if hk_http_alive
                else hk_probe["error"]
            ),
        }
    )

    if not hk_http_alive and not relay_alive:
        return {
            "ts_cst": now_cst_iso(),
            "channel": transport.channel,
            "ok": False,
            "root_cause": "HK_BRIDGE_UNREACHABLE",
            "remediation": "HK 执行桥进程未运行或 Tailscale 跨境隧道不可达，HTTP 无法远程自愈；请登录 HK WinServer 检查 Tailscale 与重启 mt5_bridge。",
            "hops": hops,
            "diagnostics": {},
        }

    # Hop 3: HMAC /diagnose 深度诊断（支持旧版降级）
    q = urllib.parse.urlencode({"symbols": ",".join(symbols)})
    diag_res = transport.get(f"/diagnose?{q}", auth=True, timeout=15.0)
    if diag_res["ok"] and isinstance(diag_res["data"], dict) and "root_cause" in diag_res["data"]:
        diag = diag_res["data"]
    elif diag_res["status"] in (403, 404):
        diag = _legacy_diagnose(transport, symbols)
    elif diag_res["status"] == 401:
        return {
            "ts_cst": now_cst_iso(),
            "channel": transport.channel,
            "ok": False,
            "root_cause": "AUTH_FAILED",
            "remediation": f"鉴权失败 ({diag_res['error']})，请核对 RELAY_AUTH_TOKEN / BRIDGE_HMAC_SECRET 与时钟同步。",
            "hops": hops,
            "diagnostics": {},
        }
    else:
        return {
            "ts_cst": now_cst_iso(),
            "channel": transport.channel,
            "ok": False,
            "root_cause": "HK_BRIDGE_UNREACHABLE" if diag_res["status"] in (0, 502, 504) else "DIAGNOSE_ERROR",
            "remediation": f"调用 /diagnose 异常: {diag_res['error']}",
            "hops": hops,
            "diagnostics": {},
        }

    hops.append(
        {
            "hop": "3. MT5 IPC 与账户会话",
            "ok": bool(diag.get("mt5_ipc_ok") and diag.get("terminal_connected")),
            "status_code": diag_res["status"],
            "elapsed_ms": diag_res["elapsed_ms"],
            "detail": (
                f"ipc_ok={diag.get('mt5_ipc_ok')} | connected={diag.get('terminal_connected')} | "
                f"login={diag.get('login')} | last_error={diag.get('last_error')}"
            ),
        }
    )

    sym_list = diag.get("symbols") or []
    sym_ok = bool(sym_list) and all(bool(s.get("selected")) for s in sym_list)
    sym_summary = (
        ", ".join(f"{s['symbol']}={'OK' if s.get('selected') else 'MISSING'}" for s in sym_list)
        if sym_list
        else "IPC 断线，跳过品种探测"
    )
    hops.append(
        {
            "hop": "4. 核心品种与报价校验",
            "ok": sym_ok,
            "status_code": 200 if sym_ok else 503,
            "elapsed_ms": 0.0,
            "detail": sym_summary,
        }
    )

    return {
        "ts_cst": now_cst_iso(),
        "channel": transport.channel,
        "ok": bool(diag.get("ok")),
        "root_cause": str(diag.get("root_cause", "UNKNOWN")),
        "remediation": str(diag.get("remediation", "")),
        "hops": hops,
        "diagnostics": diag,
    }


def render_markdown(
    mode: str,
    before: dict[str, Any],
    heal_action: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> str:
    final = after or before
    badge = "✅ 全链路健康 (OK)" if final["ok"] else f"🚨 异常 ({final['root_cause']})"
    lines = [
        f"# HK MT5 全链路诊断与自愈报告 ({mode.upper()})",
        "",
        f"- **巡检时间 (CST)**：`{final['ts_cst']}`",
        f"- **调用通道**：`{final['channel']}`",
        f"- **最终结论**：**{badge}**",
        f"- **处置建议**：{final['remediation']}",
        "",
        "## 一、4 跳分层链路排查（巡检结果）",
        "",
        "| 链路层级 | 状态 | HTTP | 耗时 (ms) | 详细遥测 |",
        "| :--- | :--- | :---: | :---: | :--- |",
    ]
    for h in final.get("hops", []):
        icon = "✅ OK" if h["ok"] else "❌ FAIL"
        lines.append(
            f"| {h['hop']} | {icon} | `{h['status_code']}` | `{h['elapsed_ms']}` | {str(h['detail']).replace('|', '/')} |"
        )

    diag = final.get("diagnostics") or {}
    if diag:
        lines.extend(
            [
                "",
                "## 二、MT5 会话与核心品种快照",
                "",
                f"- **Bridge 状态**：`{diag.get('bridge_state')}`（距上次心跳 `{diag.get('seconds_since_last_heartbeat', '-')}` 秒）",
                f"- **MT5 IPC / 券商连线**：`ipc_ok={diag.get('mt5_ipc_ok')}` / `connected={diag.get('terminal_connected')}`",
                f"- **账户信息**：`login={diag.get('login')}` / `trade_mode={diag.get('trade_mode')}` / `equity={diag.get('equity')}`",
                f"- **MT5 最近错误码**：`{json.dumps(diag.get('last_error', {}), ensure_ascii=False)}`",
            ]
        )
        if diag.get("symbols"):
            lines.extend(
                [
                    "",
                    "| 品种 | 市场存在 | 已订阅 | 最新 M15 K 线 (CST) |",
                    "| :--- | :---: | :---: | :--- |",
                ]
            )
            for s in diag["symbols"]:
                ts_val = s.get("latest_m15_bar_ts")
                ts_str = (
                    dt.datetime.fromtimestamp(int(ts_val), tz=CST).strftime("%Y-%m-%d %H:%M")
                    if ts_val
                    else "-"
                )
                lines.append(
                    f"| `{s['symbol']}` | {'✅' if s.get('exists') else '❌'} | "
                    f"{'✅' if s.get('selected') else '❌'} | `{ts_str}` |"
                )

    if heal_action is not None:
        lines.extend(
            [
                "",
                "## 三、受控自愈执行记录（零 RCE / 保留 Frozen 红线）",
                "",
                f"- **自愈前根因**：`{before['root_cause']}`",
                f"- **执行动作**：`{heal_action.get('action')}`",
                f"- **动作结果**：`{heal_action.get('summary')}`",
                f"- **复检后根因**：`{final['root_cause']}`",
            ]
        )

    if not final["ok"]:
        lines.extend(
            [
                "",
                "## 四、HK WinServer 2022 人工兜底恢复命令",
                "",
                "仅当 HTTP 自愈失败或 `HK_BRIDGE_UNREACHABLE` 时登录 HK 执行（先确保 MT5 桌面端已登录 `1404139`）：",
                "",
                "```powershell",
                HK_FALLBACK_PS1,
                "```",
            ]
        )
    return "\n".join(lines) + "\n"


def parse_symbols(raw: str) -> list[str]:
    items = [s.strip() for s in raw.split(",") if s.strip()][:10]
    if not items or any(not SYMBOL_RE.match(s) for s in items):
        raise SystemExit("ERROR: --symbols 包含非法字符或为空")
    return items


def main() -> int:
    parser = argparse.ArgumentParser(description="HK MT5 全链路根因诊断与受控 IPC 自愈")
    parser.add_argument("--mode", choices=["diagnose", "heal"], default="diagnose")
    parser.add_argument("--symbols", default=DEFAULT_SYMBOLS, help="逗号分隔校验品种")
    parser.add_argument("--reason", default="web_console_heal", help="自愈触发原因（审计留痕）")
    parser.add_argument("--force", action="store_true", help="将重连冷却缩短至最小安全值 5s")
    parser.add_argument("--out-md", default="", help="Markdown 报告输出路径")
    parser.add_argument("--out-json", default="", help="JSON 证据包输出路径")
    args = parser.parse_args()

    symbols = parse_symbols(args.symbols)
    transport = BridgeTransport()

    print(f"[INFO] 开始 HK MT5 {args.mode} | channel={transport.channel} | symbols={','.join(symbols)}")
    before = run_4hop_diagnosis(transport, symbols)
    print(f"[DIAGNOSE] root_cause={before['root_cause']} | ok={before['ok']} | {before['remediation']}")

    heal_action: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    exit_code = 0 if before["ok"] else 1

    if args.mode == "heal":
        rc = before["root_cause"]
        if rc == "OK":
            heal_action = {"action": "SKIP_HEALTHY", "summary": "当前全链路健康，幂等跳过重连。"}
            exit_code = 0
        elif rc == "BRIDGE_FROZEN":
            heal_action = {
                "action": "BLOCKED_FROZEN",
                "summary": "命中 Dead-man Switch Frozen 锁仓红线，拒绝自动解冻，请人工复核后显式解除。",
            }
            exit_code = 2
        elif rc in ("HK_BRIDGE_UNREACHABLE", "CREDENTIALS_MISSING", "AUTH_FAILED"):
            heal_action = {
                "action": "CANNOT_HTTP_HEAL",
                "summary": f"根因={rc}，HTTP 自愈无法触达或鉴权受阻，需按兜底命令人工处理。",
            }
            exit_code = 2
        else:
            print("[HEAL] 调用受控接口 POST /admin/reconnect-mt5 ...")
            rec_res = transport.post(
                "/admin/reconnect-mt5",
                {"reason": args.reason[:64], "force": bool(args.force)},
                timeout=25.0,
            )
            if not rec_res["ok"]:
                heal_action = {
                    "action": "RECONNECT_REQUEST_FAILED",
                    "summary": (
                        "中继或 HK 桥尚未升级支持 /admin/reconnect-mt5，请先同步部署最新代码。"
                        if rec_res["status"] in (403, 404)
                        else f"重连请求失败: {rec_res['error']}"
                    ),
                    "raw": rec_res,
                }
                exit_code = 1
            else:
                rec_info = rec_res["data"].get("reconnect", {}) if isinstance(rec_res["data"], dict) else {}
                print(
                    f"[HEAL] 重连响应: reconnected={rec_info.get('reconnected')} "
                    f"skipped_cooldown={rec_info.get('skipped_cooldown')} err={rec_info.get('last_error')}"
                )
                time.sleep(2.0)
                after = run_4hop_diagnosis(transport, symbols)
                # 若复检恢复，抽测拉取 10 根 M15 K 线验证 WF-01 链路彻底绿灯
                sample_q = urllib.parse.urlencode({"symbol": symbols[0], "timeframe": "M15", "count": 10})
                sample_res = transport.get(f"/rates?{sample_q}", auth=True, timeout=15.0)
                bars_n = len(sample_res["data"].get("rates", [])) if isinstance(sample_res["data"], dict) else 0
                heal_action = {
                    "action": "RECONNECT_EXECUTED",
                    "summary": (
                        f"reconnected={rec_info.get('reconnected')}, skipped_cooldown={rec_info.get('skipped_cooldown')}, "
                        f"复检 root_cause={after['root_cause']}, /rates 抽测={sample_res['status']} ({bars_n} bars)"
                    ),
                    "reconnect": rec_info,
                    "sample_rates_status": sample_res["status"],
                    "sample_bars": bars_n,
                }
                exit_code = 0 if (after["ok"] and sample_res["ok"] and bars_n > 0) else 1

    md_text = render_markdown(args.mode, before, heal_action, after)
    payload = {
        "mode": args.mode,
        "ts_cst": now_cst_iso(),
        "before": before,
        "heal_action": heal_action,
        "after": after,
        "final_ok": (after or before)["ok"],
        "final_root_cause": (after or before)["root_cause"],
    }

    if args.out_md:
        Path(args.out_md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_md).write_text(md_text, encoding="utf-8")
        print(f"Markdown 底稿: {args.out_md}")
    if args.out_json:
        Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_json).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON 证据包: {args.out_json}")

    print(f"[RESULT] mode={args.mode} final_ok={payload['final_ok']} root_cause={payload['final_root_cause']}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
