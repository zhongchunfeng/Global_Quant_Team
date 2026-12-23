"""Quant Team 全栈指挥中心 (V3) — FastAPI 安全控制后端。

安全特性（CISA 零信任基线）：
- 零 /var/run/docker.sock 挂载，全脚本直连 PG16 quant_ops（quant_app 最小特权）
- 强制登录认证（HMAC-SHA256 HttpOnly Cookie + Basic Auth 兼容），未配 CONSOLE_PASSWORD 拒绝裸奔
- 全部按钮触发强类型白名单 Pydantic 校验 + subprocess exec (shell=False) + A2 输出脱敏
"""

import asyncio
import base64
import csv
import hashlib
import hmac
import importlib.util
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.gzip import GZipMiddleware

from config import HERMES_AGENTS, Settings, get_settings
from db_client import (
    enqueue_wf09_job,
    fetch_active_symbols,
    fetch_l0_db_summary,
    fetch_l0_regime_history,
    fetch_l0_snapshot_logs,
    fetch_n8n_and_strategies,
    fetch_overview_daily,
    fetch_p4_execution_summary,
    fetch_risk_model_snapshot_detail,
    fetch_risk_model_snapshots,
    fetch_risk_vertex_history,
    record_ops_audit_log,
)
from job_runner import JobManager, redact_line

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,80}$")
SAFE_SYMBOLS_RE = re.compile(r"^[A-Za-z0-9_.,\-]{1,256}$")
SAFE_TICKER_RE = re.compile(r"^[A-Z0-9.\-]{1,12}$")
SAFE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _load_risk_data_model(cfg: Settings) -> Any:
    """单源加载 p3_6_global_risk_layer/risk_data_model.py（同时兼容容器挂载 /scripts 与本地源码目录）。"""
    cached = sys.modules.get("quant_team_risk_data_model")
    if cached is not None:
        return cached
    candidates = [cfg.scripts_root / "p3_6_global_risk_layer" / "risk_data_model.py"]
    for parent in Path(__file__).resolve().parents:
        candidates.append(parent / "p3_6_global_risk_layer" / "risk_data_model.py")
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("quant_team_risk_data_model", path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules["quant_team_risk_data_model"] = mod
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError("未找到统一风险数据模型模块 p3_6_global_risk_layer/risk_data_model.py")


# ---- Pydantic 请求模型（必须位于模块顶层，供 from __future__ import annotations 正确解析） ----
class LoginReq(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class SmokeReq(BaseModel):
    target: Literal["mac_omlx", "validator", "risk", "pm", "compliance", "cio-advisor", "macro", "sre"] = "mac_omlx"
    rounds: int = Field(default=5, ge=1, le=30)


class BackfillReq(BaseModel):
    symbol: str = Field(default="", max_length=32)
    count: int = Field(default=500, ge=10, le=5000)


class AuditReq(BaseModel):
    days: int = Field(default=30, ge=1, le=365)


class ExplainReq(BaseModel):
    strategy_id: str = Field(default="", max_length=80)
    trace_id: str = Field(default="", max_length=100)
    job_id: str = Field(default="", max_length=80)
    date: str = Field(default="", max_length=10)
    window: int | None = Field(default=None, ge=1, le=720)
    actor: str = Field(default="", max_length=32)
    workflow: str = Field(default="", max_length=16)
    latest: int = Field(default=3, ge=1, le=20)
    ai_summary: bool = False


class SignoffReq(BaseModel):
    strategy_id: str = Field(min_length=1, max_length=80)
    decision: Literal["approve", "reject"]
    reason: str = Field(min_length=4, max_length=1000)
    trace_id: str = Field(default="", max_length=100)
    capital_cap: float | None = Field(default=None, ge=0, le=10_000_000)
    promote_g5: bool = False
    override_veto: bool = False
    confirm_phrase: str = Field(min_length=1, max_length=64)


class Wf06TriggerReq(BaseModel):
    strategy_id: str = Field(min_length=1, max_length=80)
    git_commit: str = Field(default="web_trigger", max_length=40)
    report_text: str = Field(default="由 Quant Team 全栈指挥中心发起 G4 投委会评审。", max_length=2000)


class Wf09EnqueueReq(BaseModel):
    strategy_id: str = Field(min_length=1, max_length=80)
    target_agent: Literal["researcher", "constructor", "quantdev"] = "researcher"
    stage: Literal["G0", "G1", "G2", "G3"] = "G0"
    task: str = Field(min_length=4, max_length=1000)


class HkDiagnoseReq(BaseModel):
    symbols: str = Field(default="", max_length=256)


class HkHealReq(BaseModel):
    symbols: str = Field(default="", max_length=256)
    force: bool = False
    reason: str = Field(default="web_console_manual_heal", max_length=64)


class FrmSyncReq(BaseModel):
    mode: Literal["incremental", "backfill"] = "incremental"
    days: int = Field(default=0, ge=0, le=2500)


class PortfolioAnalyzeReq(BaseModel):
    weights: dict[str, float] = Field(min_length=1, max_length=40)
    max_weight_cap: float = Field(default=0.35, ge=0.10, le=1.0)
    num_trials: int = Field(default=25, ge=2, le=5000)


class MacLlmSwitchReq(BaseModel):
    role: Literal["all", "researcher", "constructor", "quantdev"] = "all"
    preset: str = Field(default="", max_length=48)
    provider: Literal["google-ai-ultra", "gemini", "openai-api", "deepseek"] = "google-ai-ultra"
    model: str = Field(default="gemini-4-neon", max_length=64)
    reasoning_effort: Literal["low", "medium", "high", "xhigh"] = "high"
    restart: bool = True


MAC_LLM_PRESETS: dict[str, dict[str, str]] = {
    "gemini-neon-high": {
        "label": "Gemini 4 Neon (High · 推荐)",
        "provider": "google-ai-ultra",
        "model": "gemini-4-neon",
        "reasoning_effort": "high",
    },
    "gemini-neon-xhigh": {
        "label": "Gemini 4 Neon (XHigh · 深度推理)",
        "provider": "google-ai-ultra",
        "model": "gemini-4-neon",
        "reasoning_effort": "xhigh",
    },
    "gemini-carbon-high": {
        "label": "Gemini 4 Carbon (High)",
        "provider": "google-ai-ultra",
        "model": "gemini-4-carbon",
        "reasoning_effort": "high",
    },
    "gemini-hydrogen-high": {
        "label": "Gemini 4 Hydrogen (High)",
        "provider": "google-ai-ultra",
        "model": "gemini-4-hydrogen",
        "reasoning_effort": "high",
    },
    "gemini-api-neon-high": {
        "label": "Gemini 4 Neon (High · API Key)",
        "provider": "gemini",
        "model": "gemini-4-neon",
        "reasoning_effort": "high",
    },
    "omlx-qwen4": {
        "label": "本地 oMLX · Qwen4-35B-A3B-4bit",
        "provider": "openai-api",
        "model": "Qwen4-35B-A3B-4bit",
        "reasoning_effort": "medium",
    },
}

ALLOWED_MAC_MODELS = {
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-4-argon",
    "gemini-3.8-flash",
    "Qwen4-35B-A3B-4bit",
    "Gemma4-26b-a4b",
    "deepseek-chat",
    "deepseek-reasoner",
}


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    cfg.ensure_dirs()
    if not cfg.console_password and not cfg.allow_insecure_dev:
        raise RuntimeError("CISA Fail-Closed: 必须设置环境变量 CONSOLE_PASSWORD 后方可启动控制台！")
    session_secret = (cfg.session_secret or hashlib.sha256((cfg.console_password or "dev").encode()).hexdigest()).encode()

    app = FastAPI(title="Quant Team 全栈指挥中心 V4", docs_url=None, redoc_url=None)
    app.add_middleware(GZipMiddleware, minimum_size=500)
    manager = JobManager(cfg)

    def _make_session_token(username: str) -> str:
        exp = str(int(time.time()) + 43200)
        msg = f"{username}:{exp}".encode("utf-8")
        sig = hmac.new(session_secret, msg, hashlib.sha256).hexdigest()
        return f"{username}:{exp}:{sig}"

    def _verify_session_token(token: str) -> str | None:
        parts = token.split(":")
        if len(parts) != 3:
            return None
        user, exp_str, sig = parts
        if not exp_str.isdigit() or int(exp_str) < int(time.time()):
            return None
        expected = hmac.new(session_secret, f"{user}:{exp_str}".encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected) and hmac.compare_digest(user, cfg.console_user):
            return user
        return None

    def _verify_basic_header(auth_header: str) -> str | None:
        if not auth_header.startswith("Basic "):
            return None
        try:
            raw = base64.b64decode(auth_header[6:]).decode("utf-8")
            user, pwd = raw.split(":", 1)
        except Exception:
            return None
        if hmac.compare_digest(user, cfg.console_user) and hmac.compare_digest(pwd, cfg.console_password):
            return user
        return None

    def require_auth(request: Request) -> str:
        if cfg.allow_insecure_dev and not cfg.console_password:
            return cfg.console_user
        cookie_tok = request.cookies.get("quant_console_session", "")
        if cookie_tok:
            u = _verify_session_token(cookie_tok)
            if u:
                return u
        auth_hdr = request.headers.get("Authorization", "")
        u = _verify_basic_header(auth_hdr)
        if u:
            return u
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未认证，请先登录 Human CIO 账号")

    def _assert_safe_id(val: str, field_name: str) -> str:
        v = val.strip()
        if v and not SAFE_ID_RE.match(v):
            raise HTTPException(status_code=400, detail=f"{field_name} 包含非法字符")
        return v

    # ---- 健康与认证路由 ----
    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/auth/login")
    def login(body: LoginReq, response: Response) -> dict[str, Any]:
        ok_user = hmac.compare_digest(body.username.strip(), cfg.console_user)
        ok_pwd = True if (cfg.allow_insecure_dev and not cfg.console_password) else hmac.compare_digest(body.password, cfg.console_password)
        if not (ok_user and ok_pwd):
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        token = _make_session_token(cfg.console_user)
        response.set_cookie(
            key="quant_console_session",
            value=token,
            httponly=True,
            samesite="strict",
            max_age=43200,
        )
        return {"ok": True, "user": cfg.console_user}

    @app.post("/api/auth/logout")
    def logout(response: Response) -> dict[str, bool]:
        response.delete_cookie("quant_console_session")
        return {"ok": True}

    @app.get("/api/auth/me")
    def auth_me(request: Request) -> dict[str, Any]:
        cookie = request.cookies.get("quant_console_session", "")
        user = _verify_session_token(cookie) if cookie else None
        if not user:
            auth = request.headers.get("Authorization", "")
            if auth.startswith("Basic "):
                try:
                    raw = base64.b64decode(auth[6:]).decode("utf-8")
                    u, p = raw.split(":", 1)
                    if hmac.compare_digest(u, cfg.console_user) and hmac.compare_digest(p, cfg.console_password):
                        user = u
                except Exception:
                    user = None
        if not user:
            return {"authenticated": False}
        return {
            "authenticated": True,
            "user": user,
            "n8n_public_url": cfg.n8n_public_url,
            "n8n_lan_url": cfg.n8n_lan_url,
        }

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    # ---- V3 首页今日资讯与总览 ----
    @app.get("/api/overview/daily")
    async def api_overview_daily(date: str = "", user: str = Depends(require_auth)) -> dict[str, Any]:
        d = date.strip()
        if d and not SAFE_DATE_RE.match(d):
            raise HTTPException(status_code=400, detail="日期格式必须为 YYYY-MM-DD")
        try:
            data = await asyncio.to_thread(fetch_overview_daily, cfg, d or None)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"读取数据库失败: {redact_line(str(exc))}")
        data["n8n_public_url"] = cfg.n8n_public_url
        data["n8n_lan_url"] = cfg.n8n_lan_url
        return data

    # ---- Hermes 10 席 + 核心节点并发探活 ----
    async def _probe_http(url: str, timeout: float = 2.5) -> tuple[bool, int | None, str]:
        def _do() -> tuple[bool, int | None, str]:
            t0 = time.monotonic()
            try:
                req = urllib.request.Request(url, method="GET")
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    ms = int((time.monotonic() - t0) * 1000)
                    return 200 <= resp.status < 400, ms, f"HTTP {resp.status}"
            except urllib.error.HTTPError as he:
                ms = int((time.monotonic() - t0) * 1000)
                # 401/403 说明服务活着且开启了鉴权
                if he.code in (401, 403):
                    return True, ms, f"HTTP {he.code} (Auth)"
                return False, ms, f"HTTP {he.code}"
            except Exception as exc:
                return False, None, str(exc)[:60]

        return await asyncio.to_thread(_do)

    async def _http_json(
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        timeout: float = 5.0,
    ) -> tuple[bool, int, Any]:
        def _do() -> tuple[bool, int, Any]:
            req_headers = {"Accept": "application/json", **(headers or {})}
            data = None
            if payload is not None:
                req_headers["Content-Type"] = "application/json"
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    return True, resp.status, json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
                return False, exc.code, err_body
            except Exception as exc:
                return False, 0, redact_line(str(exc))

        return await asyncio.to_thread(_do)

    # 内存记住通过控制台最近确认过的 Mac 3 席模型（当 Mac :8650 离线时仍能展示最新基准）
    mac_model_fallback: dict[str, dict[str, str]] = {
        r: {
            "role": r,
            "provider": "google-ai-ultra",
            "model": "gemini-4-neon",
            "reasoning_effort": "high",
        }
        for r in ("researcher", "constructor", "quantdev")
    }

    async def _fetch_mac_llm_status() -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {cfg.mac_llm_admin_token}"} if cfg.mac_llm_admin_token else {}
        ok, code, data = await _http_json(f"{cfg.mac_llm_admin_url}/models/status", headers=headers, timeout=2.5)
        if ok and isinstance(data, dict) and isinstance(data.get("roles"), dict):
            for r, info in data["roles"].items():
                if r in mac_model_fallback and isinstance(info, dict):
                    mac_model_fallback[r] = {
                        "role": r,
                        "provider": str(info.get("provider", "google-ai-ultra")),
                        "model": str(info.get("model", "gemini-4-neon")),
                        "reasoning_effort": str(info.get("reasoning_effort", "high")),
                    }
            return {
                "admin_online": True,
                "admin_url": cfg.mac_llm_admin_url,
                "roles": mac_model_fallback,
                "presets": MAC_LLM_PRESETS,
                "allowed_models": sorted(ALLOWED_MAC_MODELS),
                "note": "已连接 Mac 白名单模型切换桥 (:8650)",
            }
        return {
            "admin_online": False,
            "admin_url": cfg.mac_llm_admin_url,
            "roles": mac_model_fallback,
            "presets": MAC_LLM_PRESETS,
            "allowed_models": sorted(ALLOWED_MAC_MODELS),
            "note": f"Mac 受控切换桥 (:8650) 未在线或未配置 Token (HTTP {code})；可在界面修改预设并复制本机一键命令，或启动 mac_llm_admin_agent.py 实现在线生效。",
        }

    @app.get("/api/hermes/health")
    async def api_hermes_health(user: str = Depends(require_auth)) -> dict[str, Any]:
        mac_llm_state = await _fetch_mac_llm_status()
        mac_roles_map = mac_llm_state.get("roles") or {}

        async def _check_agent(spec: Any) -> dict[str, Any]:
            host = os.environ.get(spec.host_env, spec.default_host).strip()
            ok, ms, msg = await _probe_http(f"http://{host}:{spec.port}/health")
            model_display = spec.model_id
            if spec.node == "MAC" and spec.name in mac_roles_map:
                rm = mac_roles_map[spec.name]
                model_display = f"{rm.get('model', spec.model_id)} ({rm.get('reasoning_effort', 'high')})"
            return {
                "name": spec.name,
                "node": spec.node,
                "host": host if spec.node == "MAC" else "172.17.0.1",
                "port": spec.port,
                "role_cn": spec.role_cn,
                "defense_line": spec.defense_line,
                "model_id": model_display,
                "online": ok,
                "latency_ms": ms,
                "detail": msg,
            }

        agent_results, relay_res, backtest_res, hk_res, frm_res = await asyncio.gather(
            asyncio.gather(*[_check_agent(s) for s in HERMES_AGENTS]),
            _probe_http(f"{cfg.relay_url}/health"),
            _probe_http(f"{cfg.backtest_url}/health"),
            _probe_http(f"{cfg.hk_bridge_url}/health"),
            _probe_http(f"{cfg.frm_bridge_url}/api/v1/health"),
        )
        online_count = sum(1 for a in agent_results if a["online"])
        mac_online = sum(1 for a in agent_results if a["node"] == "MAC" and a["online"])
        nuc_online = sum(1 for a in agent_results if a["node"] == "NUC" and a["online"])
        return {
            "agents": list(agent_results),
            "mac_llm": mac_llm_state,
            "summary": {
                "total": len(agent_results),
                "online": online_count,
                "nuc_online": nuc_online,
                "nuc_total": 7,
                "mac_online": mac_online,
                "mac_total": 3,
            },
            "infra": {
                "relay": {"online": relay_res[0], "latency_ms": relay_res[1], "detail": relay_res[2]},
                "backtest": {"online": backtest_res[0], "latency_ms": backtest_res[1], "detail": backtest_res[2]},
                "hk_bridge": {"online": hk_res[0], "latency_ms": hk_res[1], "detail": hk_res[2]},
                "frm_bridge": {"online": frm_res[0], "latency_ms": frm_res[1], "detail": frm_res[2]},
            },
        }

    @app.get("/api/mac/llm/config")
    async def api_mac_llm_config(user: str = Depends(require_auth)) -> dict[str, Any]:
        return await _fetch_mac_llm_status()

    @app.post("/api/mac/llm/switch")
    async def api_mac_llm_switch(body: MacLlmSwitchReq, user: str = Depends(require_auth)) -> dict[str, Any]:
        if body.preset:
            if body.preset not in MAC_LLM_PRESETS:
                raise HTTPException(status_code=400, detail=f"不支持的预设: {body.preset}")
            p = MAC_LLM_PRESETS[body.preset]
            provider, model, effort = p["provider"], p["model"], p["reasoning_effort"]
            cli_cmd = f"./p0_setup/05_switch_mac_hermes_llm.sh --role {body.role} --preset {body.preset}"
        else:
            if body.model not in ALLOWED_MAC_MODELS:
                raise HTTPException(status_code=400, detail=f"模型不在白名单内: {body.model}")
            provider, model, effort = body.provider, body.model, body.reasoning_effort
            base_map = {
                "google-ai-ultra": "https://generativelanguage.googleapis.com/v1beta",
                "gemini": "https://generativelanguage.googleapis.com/v1beta",
                "openai-api": "http://127.0.0.1:8888/v1",
                "deepseek": "https://api.deepseek.com/v1",
            }
            cli_cmd = (
                f"./p0_setup/05_switch_mac_hermes_llm.sh --role {body.role} --preset custom "
                f"--provider {provider} --model {model} --base-url {base_map[provider]} --effort {effort}"
            )

        target_roles = ("researcher", "constructor", "quantdev") if body.role == "all" else (body.role,)
        headers = {"Authorization": f"Bearer {cfg.mac_llm_admin_token}"} if cfg.mac_llm_admin_token else {}
        req_payload = {
            "role": body.role,
            "preset": body.preset,
            "provider": provider,
            "model": model,
            "reasoning_effort": effort,
            "restart": body.restart,
        }
        ok, code, data = await _http_json(
            f"{cfg.mac_llm_admin_url}/models/switch",
            method="POST",
            headers=headers,
            payload=req_payload,
            timeout=35.0,
        )

        if ok and isinstance(data, dict):
            for r in target_roles:
                mac_model_fallback[r] = {
                    "role": r,
                    "provider": provider,
                    "model": model,
                    "reasoning_effort": effort,
                }
            try:
                await asyncio.to_thread(
                    record_ops_audit_log,
                    cfg,
                    user,
                    "MAC_LLM_MODEL_SWITCHED",
                    {"role": body.role, "provider": provider, "model": model, "reasoning_effort": effort, "applied_remote": True},
                )
            except Exception:
                pass
            return {
                "ok": True,
                "applied_remote": True,
                "updated": data.get("updated", []),
                "roles": mac_model_fallback,
                "cli_command": cli_cmd,
                "message": f"已通过 Mac 受控切换桥完成 {body.role} -> {model} ({effort}) 并重启生效。",
            }

        # 优雅降级：记录目标配置并返回一键 CLI 命令
        for r in target_roles:
            mac_model_fallback[r] = {
                "role": r,
                "provider": provider,
                "model": model,
                "reasoning_effort": effort,
            }
        try:
            await asyncio.to_thread(
                record_ops_audit_log,
                cfg,
                user,
                "MAC_LLM_MODEL_SWITCH_REQUESTED",
                {"role": body.role, "provider": provider, "model": model, "reasoning_effort": effort, "applied_remote": False, "http_code": code},
            )
        except Exception:
            pass
        return {
            "ok": True,
            "applied_remote": False,
            "http_code": code,
            "roles": mac_model_fallback,
            "cli_command": cli_cmd,
            "message": f"Mac 受控切换桥 (:8650) 当前离线或未配 Token（HTTP {code}）。已更新控制台基准，请在 Mac 终端执行下方命令立即切换，或启动 mac_llm_admin_agent.py。",
        }

    # ---- P3.6 L0 全球宏观风险状态与历史记录查看区 ----
    @app.get("/api/l0/summary")
    async def api_l0_summary(user: str = Depends(require_auth)) -> dict[str, Any]:
        headers = {"X-FRM-Service-Token": cfg.frm_service_token} if cfg.frm_service_token else {}
        (live_ok, live_code, live_data), db_sum = await asyncio.gather(
            _http_json(f"{cfg.frm_bridge_url}/api/v1/quant-team/risk-gate", headers=headers, timeout=5.0),
            asyncio.to_thread(fetch_l0_db_summary, cfg),
        )
        live_gate = live_data if (live_ok and isinstance(live_data, dict) and live_data.get("regime")) else None
        fallback_snap = db_sum.get("latest_snapshot") or db_sum.get("latest_history")
        active = live_gate or fallback_snap
        latest_hist = db_sum.get("latest_history") or {}
        latest_mkpi = db_sum.get("latest_model_kpi") or {}
        quick_kpis: dict[str, Any] = {
            "spy_garch_evt_es_975_pct": latest_mkpi.get("spy_garch_evt_es_975_pct", latest_hist.get("spy_ewma_es_975_pct")),
            "vix_level": latest_mkpi.get("vix_level", latest_hist.get("vix")),
            "vix_term_ratio": latest_mkpi.get("vix_term_ratio", latest_hist.get("vix_term_ratio")),
            "hy_oas_pct": latest_mkpi.get("hy_oas_pct", latest_hist.get("hy_oas_pct")),
            "fed_net_liquidity_bn": latest_mkpi.get("fed_net_liquidity_bn", latest_hist.get("fed_net_liq_bn")),
        }
        if risk_model_cache["payload"] is not None:
            km = (risk_model_cache["payload"].get("kpi_map") or {})
            for k in list(quick_kpis.keys()):
                if km.get(k) is not None:
                    quick_kpis[k] = km[k]
        return {
            "live_connected": bool(live_gate),
            "live_http_code": live_code,
            "source": "FRM_LIVE_8703" if live_gate else ("PG_SNAPSHOT_FALLBACK" if fallback_snap else "UNINITIALIZED"),
            "active": active,
            "quick_kpis": quick_kpis,
            "live_gate": live_gate,
            "db": db_sum,
        }

    @app.get("/api/l0/history")
    async def api_l0_history(
        days: int = 180,
        regime: str = "ALL",
        start_date: str = "",
        end_date: str = "",
        limit: int = 100,
        offset: int = 0,
        user: str = Depends(require_auth),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            fetch_l0_regime_history, cfg, days, regime, start_date, end_date, limit, offset
        )

    @app.get("/api/l0/snapshots")
    async def api_l0_snapshots(limit: int = 100, user: str = Depends(require_auth)) -> dict[str, Any]:
        return await asyncio.to_thread(fetch_l0_snapshot_logs, cfg, limit)

    @app.get("/api/l0/history/export.csv")
    async def api_l0_export_csv(
        days: int = 365,
        regime: str = "ALL",
        start_date: str = "",
        end_date: str = "",
        user: str = Depends(require_auth),
    ) -> Response:
        data = await asyncio.to_thread(
            fetch_l0_regime_history, cfg, days, regime, start_date, end_date, 2500, 0
        )
        rows = data.get("rows") or []
        buf = io.StringIO()
        cols = [
            "ref_date", "release_time", "regime", "composite_stress_score",
            "stress_slope_5d", "global_position_scale", "spy_ewma_es_975_pct",
            "vix", "vix_term_ratio", "skew", "move", "hy_oas_pct",
            "fed_net_liq_bn", "fed_net_liq_4w_chg_pct",
            "absorption_ratio_pct", "carry_unwind_score", "snapshot_hash",
        ]
        writer = csv.writer(buf)
        writer.writerow(cols)
        for r in rows:
            out_row = []
            for c in cols:
                v = "" if r.get(c) is None else str(r.get(c))
                # CISA CSV 公式注入防护
                if v and v[0] in ("=", "+", "-", "@") and not re.match(r"^-?\d+(\.\d+)?$", v):
                    v = "'" + v
                out_row.append(v)
            writer.writerow(out_row)
        return Response(
            content=buf.getvalue().encode("utf-8-sig"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="global_risk_regime_history.csv"'},
        )

    @app.post("/api/jobs/frm_sync")
    async def api_job_frm_sync(body: FrmSyncReq, user: str = Depends(require_auth)) -> dict[str, Any]:
        script = cfg.resolve_script("p3_6_global_risk_layer/02_sync_frm_global_risk.py")
        if not script.is_file():
            raise HTTPException(
                status_code=503,
                detail="未挂载 p3_6_global_risk_layer/02_sync_frm_global_risk.py，请先同步代码并重建控制台容器",
            )
        try:
            await asyncio.to_thread(
                record_ops_audit_log,
                cfg,
                user,
                "L0_FRM_SYNC_TRIGGERED",
                {"mode": body.mode, "days": body.days},
            )
        except Exception:
            pass
        cmd = [
            sys.executable,
            str(script),
            "--mode",
            body.mode,
            "--trigger-source",
            f"web_console_{body.mode}",
            "--out-dir",
            str(cfg.task_log_dir),
        ]
        if body.days > 0:
            cmd.extend(["--days", str(body.days)])
        extra_env = {
            "FRM_BRIDGE_URL": cfg.frm_bridge_url,
            "FRM_QUANT_SERVICE_TOKEN": cfg.frm_service_token,
            "QUANT_DB_HOST": cfg.pg_host,
            "QUANT_DB_PORT": cfg.pg_port,
            "QUANT_DB_NAME": cfg.pg_db,
            "QUANT_DB_USER": cfg.pg_user,
            "QUANT_DB_PASSWORD": os.environ.get("PGPASSWORD", ""),
        }
        cmd_display = f"python3 02_sync_frm_global_risk.py --mode {body.mode}" + (
            f" --days {body.days}" if body.days > 0 else ""
        )
        rec = await manager.start_subprocess_job(
            action=f"frm_l0_sync_{body.mode}",
            title=f"同步 L0 全球风险历史 ({'全量 2019-至今' if body.mode == 'backfill' else '近 14 天增量'})",
            argv=cmd,
            cmd_display=cmd_display,
            extra_env=extra_env,
            timeout_sec=180,
            artifact_kind="task",
            serialize=True,
        )
        return rec.to_summary()

    # ---- V4.0 全栈统一全球风险控制面、历史回放与十席风险数据模型 API ----
    risk_model_cache: dict[str, Any] = {"ts": 0.0, "payload": None}
    risk_model_lock = asyncio.Lock()

    async def _fetch_live_risk_model(force: bool = False) -> tuple[dict[str, Any], bool, list[str]]:
        rm = _load_risk_data_model(cfg)
        now_t = time.monotonic()
        if not force and risk_model_cache["payload"] is not None and (now_t - float(risk_model_cache["ts"])) < 60.0:
            return risk_model_cache["payload"], True, []

        async with risk_model_lock:
            now_t = time.monotonic()
            if not force and risk_model_cache["payload"] is not None and (now_t - float(risk_model_cache["ts"])) < 60.0:
                return risk_model_cache["payload"], True, []

            q_headers = {"X-FRM-Service-Token": cfg.frm_service_token} if cfg.frm_service_token else {}
            (
                (snap_ok, snap_code, snap_data),
                (gate_ok, gate_code, gate_data),
                (wl_ok, _wl_code, wl_data),
                (md_ok, _md_code, md_data),
                (sec_ok, _sec_code, sec_data),
            ) = await asyncio.gather(
                _http_json(f"{cfg.frm_bridge_url}/api/v1/dashboard/snapshot", timeout=12.0),
                _http_json(f"{cfg.frm_bridge_url}/api/v1/quant-team/risk-gate", headers=q_headers, timeout=8.0),
                _http_json(f"{cfg.frm_bridge_url}/api/v1/credit/watchlist", timeout=30.0),
                _http_json(f"{cfg.frm_bridge_url}/api/v1/governance/models", timeout=8.0),
                _http_json(f"{cfg.frm_bridge_url}/api/v1/governance/security", timeout=8.0),
            )
            warnings: list[str] = []
            if snap_ok and isinstance(snap_data, dict) and snap_data.get("regime_banner"):
                if not (gate_ok and isinstance(gate_data, dict)):
                    warnings.append(f"risk-gate 接口响应异常 (HTTP {gate_code})，已由 snapshot 体制横幅兜底")
                    gate_data = {}
                payload = rm.normalize_risk_terminal_payload(
                    snapshot=snap_data,
                    risk_gate=gate_data if isinstance(gate_data, dict) else {},
                    watchlist=wl_data if (wl_ok and isinstance(wl_data, list)) else [],
                    models=md_data if (md_ok and isinstance(md_data, list)) else [],
                    security=sec_data if (sec_ok and isinstance(sec_data, dict)) else {},
                    source="FRM_LIVE_8703",
                )
                risk_model_cache["ts"] = time.monotonic()
                risk_model_cache["payload"] = payload
                return payload, True, warnings

            warnings.append(f"上游 FRM (:8703) 快照拉取降级 (HTTP {snap_code})，自动切换 PostgreSQL 归档回退")
            db_snap = await asyncio.to_thread(fetch_risk_model_snapshot_detail, cfg, None)
            if db_snap:
                return rm.rebuild_model_from_db_snapshot(db_snap), False, warnings

            db_l0 = await asyncio.to_thread(fetch_l0_db_summary, cfg)
            fallback_gate = (
                (gate_data if (gate_ok and isinstance(gate_data, dict)) else None)
                or db_l0.get("latest_snapshot")
                or db_l0.get("latest_history")
                or {}
            )
            payload = rm.normalize_risk_terminal_payload(
                snapshot={},
                risk_gate=fallback_gate,
                watchlist=[],
                models=[],
                security={},
                source="PG_L0_SUMMARY_FALLBACK" if fallback_gate else "UNINITIALIZED",
            )
            return payload, False, warnings

    def _strip_heavy_model_markdown(model: dict[str, Any]) -> dict[str, Any]:
        """从主终端载荷剥离 48KB 的 SR 26-2 全文 Markdown，改为点击台账弹窗时按需加载。"""
        gov = model.get("governance") or {}
        raw_models = gov.get("models") or []
        slim_models = [
            {k: v for k, v in m.items() if k != "markdown_body"}
            for m in raw_models
            if isinstance(m, dict)
        ]
        return {
            **model,
            "governance": {
                **gov,
                "models": slim_models,
            },
        }

    async def _resolve_risk_model(force: bool = False, snapshot_id: int | None = None) -> tuple[dict[str, Any], bool, list[str]]:
        rm = _load_risk_data_model(cfg)
        if snapshot_id is not None and snapshot_id > 0:
            row = await asyncio.to_thread(fetch_risk_model_snapshot_detail, cfg, snapshot_id)
            if not row:
                raise HTTPException(status_code=404, detail=f"未找到风险模型快照 #{snapshot_id}")
            return rm.rebuild_model_from_db_snapshot(row), False, []
        return await _fetch_live_risk_model(force=force)

    @app.get("/api/risk-model/terminal")
    async def api_risk_model_terminal(
        force: bool = False,
        snapshot_id: int | None = None,
        user: str = Depends(require_auth),
    ) -> dict[str, Any]:
        (model, live_ok, warnings), db_sum, model_snaps = await asyncio.gather(
            _resolve_risk_model(force=force, snapshot_id=snapshot_id),
            asyncio.to_thread(fetch_l0_db_summary, cfg),
            asyncio.to_thread(fetch_risk_model_snapshots, cfg, 30),
        )
        return {
            "live_connected": live_ok,
            "replay_snapshot_id": snapshot_id,
            "warnings": warnings,
            "model": _strip_heavy_model_markdown(model),
            "db_summary": db_sum,
            "archived_snapshots": model_snaps,
        }

    @app.get("/api/risk-model/models")
    async def api_risk_model_sr26_models(
        snapshot_id: int | None = None,
        user: str = Depends(require_auth),
    ) -> dict[str, Any]:
        model, live_ok, _warnings = await _resolve_risk_model(force=False, snapshot_id=snapshot_id)
        models = (model.get("governance") or {}).get("models") or []
        return {"live_connected": live_ok, "count": len(models), "models": models}

    @app.get("/api/risk-model/seats")
    async def api_risk_model_seats(
        snapshot_id: int | None = None,
        user: str = Depends(require_auth),
    ) -> dict[str, Any]:
        rm = _load_risk_data_model(cfg)
        (model, live_ok, warnings), db_sum = await asyncio.gather(
            _resolve_risk_model(force=False, snapshot_id=snapshot_id),
            asyncio.to_thread(fetch_l0_db_summary, cfg),
        )
        hmeta = {
            **(db_sum.get("history_meta") or {}),
            "regime_transitions": (db_sum.get("snapshot_meta") or {}).get("regime_transitions", 0),
        }
        proj = rm.build_all_seat_projections(model, history_meta=hmeta)
        proj["live_connected"] = live_ok
        proj["replay_snapshot_id"] = snapshot_id
        proj["warnings"] = warnings
        return proj

    @app.get("/api/risk-model/seat/{seat_name}")
    async def api_risk_model_seat_detail(
        seat_name: str,
        snapshot_id: int | None = None,
        user: str = Depends(require_auth),
    ) -> dict[str, Any]:
        rm = _load_risk_data_model(cfg)
        (model, live_ok, warnings), db_sum = await asyncio.gather(
            _resolve_risk_model(force=False, snapshot_id=snapshot_id),
            asyncio.to_thread(fetch_l0_db_summary, cfg),
        )
        hmeta = {
            **(db_sum.get("history_meta") or {}),
            "regime_transitions": (db_sum.get("snapshot_meta") or {}).get("regime_transitions", 0),
        }
        try:
            proj = rm.build_seat_projection(model, seat_name, history_meta=hmeta)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"未知席位: {seat_name}")
        proj["live_connected"] = live_ok
        proj["replay_snapshot_id"] = snapshot_id
        proj["warnings"] = warnings
        return proj

    @app.get("/api/risk-model/snapshots")
    async def api_risk_model_snapshots(
        limit: int = 50,
        user: str = Depends(require_auth),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(fetch_risk_model_snapshots, cfg, limit)

    @app.get("/api/risk-model/snapshots/diff")
    async def api_risk_model_snapshots_diff(
        left_id: int,
        right_id: int,
        user: str = Depends(require_auth),
    ) -> dict[str, Any]:
        if left_id <= 0 or right_id <= 0:
            raise HTTPException(status_code=400, detail="快照 ID 必须为正整数")
        rm = _load_risk_data_model(cfg)
        left_row, right_row = await asyncio.gather(
            asyncio.to_thread(fetch_risk_model_snapshot_detail, cfg, left_id),
            asyncio.to_thread(fetch_risk_model_snapshot_detail, cfg, right_id),
        )
        if not left_row or not right_row:
            raise HTTPException(status_code=404, detail="指定的历史模型快照不存在")
        left_m = rm.rebuild_model_from_db_snapshot(left_row)
        right_m = rm.rebuild_model_from_db_snapshot(right_row)
        diff = rm.diff_model_snapshots(left_m, right_m)
        diff["left_id"] = left_id
        diff["right_id"] = right_id
        diff["left_cst"] = left_row.get("observed_cst", "")
        diff["right_cst"] = right_row.get("observed_cst", "")
        return diff

    @app.get("/api/risk-model/vertex/{symbol}/history")
    async def api_risk_vertex_history(
        symbol: str,
        days: int = 180,
        user: str = Depends(require_auth),
    ) -> dict[str, Any]:
        sym = symbol.strip().upper()
        if not SAFE_TICKER_RE.match(sym):
            raise HTTPException(status_code=400, detail="非法顶点代码")
        return await asyncio.to_thread(fetch_risk_vertex_history, cfg, sym, days)

    @app.get("/api/risk-model/credit/{symbol}")
    async def api_risk_single_name_credit(
        symbol: str,
        user: str = Depends(require_auth),
    ) -> dict[str, Any]:
        sym = symbol.strip().upper()
        if not SAFE_TICKER_RE.match(sym):
            raise HTTPException(status_code=400, detail="非法证券代码（仅允许 1–12 位字母数字及 . -）")
        ok, code, data = await _http_json(
            f"{cfg.frm_bridge_url}/api/v1/credit/single-name/{sym}",
            timeout=25.0,
        )
        if not ok or not isinstance(data, dict):
            raise HTTPException(status_code=502 if code == 0 else code, detail=f"SEC 信用查询失败 (HTTP {code})")
        return data

    @app.post("/api/risk-model/portfolio/analyze")
    async def api_risk_portfolio_analyze(
        body: PortfolioAnalyzeReq,
        user: str = Depends(require_auth),
    ) -> dict[str, Any]:
        cleaned: dict[str, float] = {}
        total_w = 0.0
        for raw_sym, raw_w in body.weights.items():
            sym = str(raw_sym).strip().upper()
            if not SAFE_TICKER_RE.match(sym):
                raise HTTPException(status_code=400, detail=f"非法资产代码: {raw_sym}")
            w = float(raw_w)
            if w < 0.0 or w > 1.0:
                raise HTTPException(status_code=400, detail=f"{sym} 权重必须在 0~1 之间")
            if w > 0.0:
                cleaned[sym] = round(w, 6)
                total_w += w
        if not cleaned or total_w <= 0.0:
            raise HTTPException(status_code=400, detail="至少配置一个正权重的资产")
        try:
            await asyncio.to_thread(
                record_ops_audit_log,
                cfg,
                user,
                "RISK_PORTFOLIO_SANDBOX_ANALYZE",
                {"symbols": sorted(cleaned.keys()), "max_weight_cap": body.max_weight_cap, "num_trials": body.num_trials},
            )
        except Exception:
            pass
        ok, code, data = await _http_json(
            f"{cfg.frm_bridge_url}/api/v1/portfolio/analyze",
            method="POST",
            payload={
                "weights": cleaned,
                "max_weight_cap": body.max_weight_cap,
                "num_trials": body.num_trials,
            },
            timeout=25.0,
        )
        if not ok or not isinstance(data, dict):
            raise HTTPException(status_code=502 if code == 0 else code, detail=f"CVaR 沙盒求解失败 (HTTP {code}): {redact_line(str(data))}")
        return data

    @app.post("/api/jobs/frm_upstream_sync")
    async def api_job_frm_upstream_sync(user: str = Depends(require_auth)) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {cfg.frm_api_token}"} if cfg.frm_api_token else {}
        ok, code, data = await _http_json(
            f"{cfg.frm_bridge_url}/api/v1/system/sync",
            method="POST",
            headers=headers,
            timeout=60.0,
        )
        risk_model_cache["ts"] = 0.0
        risk_model_cache["payload"] = None
        if not ok:
            if code == 401:
                raise HTTPException(
                    status_code=401,
                    detail="上游 FRM (:8703) 已启用写保护，请在 web_console/.env 配置 FRM_API_TOKEN 后重试（仍可使用「同步归档」将当前最新快照写入 PG）",
                )
            if code == 429:
                raise HTTPException(status_code=429, detail="上游 FRM 行情同步正处于 60 秒冷却期内，请稍后重试")
            raise HTTPException(status_code=502 if code == 0 else code, detail=f"上游 FRM 行情同步失败 (HTTP {code}): {redact_line(str(data))}")
        try:
            await asyncio.to_thread(
                record_ops_audit_log,
                cfg,
                user,
                "FRM_UPSTREAM_MARKET_SYNC",
                {"snapshot_hash": data.get("snapshot_hash", "") if isinstance(data, dict) else ""},
            )
        except Exception:
            pass
        # 串联启动本地 PG 增量归档任务
        job_summary = await api_job_frm_sync(FrmSyncReq(mode="incremental", days=14), user=user)
        return {"ok": True, "upstream": data, "archive_job": job_summary}

    # ---- 自动化编排拓扑与工作流状态 ----
    @app.get("/api/n8n/status")
    async def api_n8n_status(user: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            data = await asyncio.to_thread(fetch_n8n_and_strategies, cfg)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"读取自动化编排遥测失败: {redact_line(str(exc))}")
        n8n_ok, n8n_ms, _ = await _probe_http(f"{cfg.n8n_internal_url}/healthz")
        data["n8n_health"] = {"online": n8n_ok, "latency_ms": n8n_ms}
        data["n8n_public_url"] = cfg.n8n_public_url
        data["n8n_lan_url"] = cfg.n8n_lan_url
        return data

    # ---- P4 执行与对账监控（严格纯只读 GET，零执行密钥与零写权） ----
    @app.get("/api/execution/summary")
    async def api_execution_summary(
        limit: int = 30,
        user: str = Depends(require_auth),
    ) -> dict[str, Any]:
        safe_limit = max(1, min(int(limit), 100))
        return await asyncio.to_thread(fetch_p4_execution_summary, cfg, safe_limit)

    # ---- 8 个 Python 脚本 + WF-06/WF-09 受控执行入口 ----
    @app.post("/api/jobs/smoke_tool_calling")
    async def run_smoke(body: SmokeReq, user: str = Depends(require_auth)) -> dict[str, Any]:
        script = cfg.resolve_script("p0_setup/04_smoke_test_tool_calling.py")
        if body.target == "mac_omlx":
            base_url = os.environ.get("SMOKE_BASE_URL", f"http://{cfg.mac_host}:8651/v1")
            model = os.environ.get("SMOKE_MODEL", "researcher")
            api_key = os.environ.get("SMOKE_API_KEY", "")
        else:
            spec = next(s for s in HERMES_AGENTS if s.name == body.target)
            host = os.environ.get(spec.host_env, spec.default_host)
            base_url = f"http://{host}:{spec.port}/v1"
            model = spec.name
            env_key_name = f"HERMES_KEY_{spec.name.upper().replace('-', '_')}"
            api_key = os.environ.get(env_key_name, os.environ.get("SMOKE_API_KEY", ""))
        if not api_key:
            raise HTTPException(status_code=400, detail="未在容器 .env 中配置 SMOKE_API_KEY（或对应角色 HERMES_KEY_*）")

        rec = await manager.start_subprocess_job(
            action="smoke_tool_calling",
            title=f"Tool Calling 冒烟 ({body.target} × {body.rounds})",
            argv=[sys.executable, str(script)],
            cmd_display=f"python3 04_smoke_test_tool_calling.py [target={body.target}, rounds={body.rounds}]",
            extra_env={
                "SMOKE_BASE_URL": base_url,
                "SMOKE_API_KEY": api_key,
                "SMOKE_MODEL": model,
                "SMOKE_ROUNDS": str(body.rounds),
            },
            timeout_sec=240,
        )
        return rec.to_summary()

    @app.post("/api/jobs/hk_heartbeat")
    async def run_hk_heartbeat(user: str = Depends(require_auth)) -> dict[str, Any]:
        script = cfg.resolve_script("p1_hk_bridge/02_nuc_heartbeat_test.py")
        if not os.environ.get("BRIDGE_HMAC_SECRET"):
            raise HTTPException(status_code=400, detail="未在容器 .env 中配置 BRIDGE_HMAC_SECRET")
        rec = await manager.start_subprocess_job(
            action="hk_heartbeat",
            title="HK MT5 跨境心跳与延迟探针",
            argv=[sys.executable, str(script)],
            cmd_display="python3 02_nuc_heartbeat_test.py",
            extra_env={"HK_BRIDGE_URL": cfg.hk_bridge_url},
            timeout_sec=60,
        )
        return rec.to_summary()

    @app.post("/api/jobs/hk_diagnose")
    async def run_hk_diagnose(body: HkDiagnoseReq, user: str = Depends(require_auth)) -> dict[str, Any]:
        script = cfg.resolve_script("p1_hk_bridge/03_hk_mt5_diagnose_and_heal.py")
        syms = body.symbols.strip() or ",".join(await asyncio.to_thread(fetch_active_symbols, cfg))
        if not SAFE_SYMBOLS_RE.match(syms):
            raise HTTPException(status_code=400, detail="symbols 包含非法字符")
        if not (os.environ.get("RELAY_AUTH_TOKEN") or os.environ.get("BRIDGE_HMAC_SECRET")):
            raise HTTPException(status_code=400, detail="未配置 RELAY_AUTH_TOKEN 或 BRIDGE_HMAC_SECRET")
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        out_md = cfg.task_log_dir / f"HK_MT5_Diagnose_{stamp}.md"
        out_json = cfg.task_log_dir / f"HK_MT5_Diagnose_{stamp}.json"
        rec = await manager.start_subprocess_job(
            action="hk_diagnose",
            title="HK MT5 全链路根因诊断（只读）",
            argv=[
                sys.executable,
                str(script),
                "--mode",
                "diagnose",
                "--symbols",
                syms,
                "--out-md",
                str(out_md),
                "--out-json",
                str(out_json),
            ],
            cmd_display=f"python3 03_hk_mt5_diagnose_and_heal.py --mode diagnose --symbols {syms}",
            extra_env={
                "RELAY_BASE_URL": cfg.relay_url,
                "HK_BRIDGE_URL": cfg.hk_bridge_url,
            },
            timeout_sec=60,
            artifact_kind="task",
        )
        return rec.to_summary()

    @app.post("/api/jobs/hk_heal")
    async def run_hk_heal(body: HkHealReq, user: str = Depends(require_auth)) -> dict[str, Any]:
        script = cfg.resolve_script("p1_hk_bridge/03_hk_mt5_diagnose_and_heal.py")
        syms = body.symbols.strip() or ",".join(await asyncio.to_thread(fetch_active_symbols, cfg))
        if not SAFE_SYMBOLS_RE.match(syms):
            raise HTTPException(status_code=400, detail="symbols 包含非法字符")
        if not (os.environ.get("RELAY_AUTH_TOKEN") or os.environ.get("BRIDGE_HMAC_SECRET")):
            raise HTTPException(status_code=400, detail="未配置 RELAY_AUTH_TOKEN 或 BRIDGE_HMAC_SECRET")
        reason = re.sub(r"[^A-Za-z0-9_.\-]", "_", body.reason.strip() or "web_console_manual_heal")[:64]
        try:
            await asyncio.to_thread(
                record_ops_audit_log,
                cfg,
                f"web:{user}",
                "HK_MT5_IPC_HEAL_TRIGGERED",
                {"symbols": syms, "force": bool(body.force), "reason": reason},
            )
        except Exception:
            pass
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        out_md = cfg.task_log_dir / f"HK_MT5_Heal_{stamp}.md"
        out_json = cfg.task_log_dir / f"HK_MT5_Heal_{stamp}.json"
        argv = [
            sys.executable,
            str(script),
            "--mode",
            "heal",
            "--symbols",
            syms,
            "--reason",
            reason,
            "--out-md",
            str(out_md),
            "--out-json",
            str(out_json),
        ]
        display = f"python3 03_hk_mt5_diagnose_and_heal.py --mode heal --symbols {syms}"
        if body.force:
            argv.append("--force")
            display += " --force"
        rec = await manager.start_subprocess_job(
            action="hk_heal",
            title="HK MT5 受控 IPC 重连与复检",
            argv=argv,
            cmd_display=display,
            extra_env={
                "RELAY_BASE_URL": cfg.relay_url,
                "HK_BRIDGE_URL": cfg.hk_bridge_url,
            },
            timeout_sec=90,
            artifact_kind="task",
            serialize=True,
        )
        return rec.to_summary()

    @app.post("/api/jobs/backfill_bars")
    async def run_backfill(body: BackfillReq, user: str = Depends(require_auth)) -> dict[str, Any]:
        script = cfg.resolve_script("p3_research_pipeline/02_backfill_historical_bars.py")
        sym = _assert_safe_id(body.symbol, "symbol")
        argv = [sys.executable, str(script), "--count", str(body.count)]
        display = f"python3 02_backfill_historical_bars.py --count {body.count}"
        if sym:
            argv.extend(["--symbol", sym])
            display += f" --symbol {sym}"
        rec = await manager.start_subprocess_job(
            action="backfill_bars",
            title=f"历史 K 线回补 ({sym or '全部品种'}, {body.count} 根)",
            argv=argv,
            cmd_display=display,
            timeout_sec=360,
            serialize=True,
        )
        return rec.to_summary()

    @app.post("/api/jobs/canary_traps")
    async def run_canary(user: str = Depends(require_auth)) -> dict[str, Any]:
        script = cfg.resolve_script("p3_research_pipeline/04_test_canary_traps.py")
        argv = [sys.executable, str(script), "--n8n-url", cfg.n8n_internal_url]
        rec = await manager.start_subprocess_job(
            action="canary_traps",
            title="4 大金丝雀防作弊陷阱压测 (Trap 0–3)",
            argv=argv,
            cmd_display=f"python3 04_test_canary_traps.py --n8n-url {cfg.n8n_internal_url}",
            timeout_sec=240,
            serialize=True,
        )
        return rec.to_summary()

    @app.post("/api/jobs/baseline_g0_g4")
    async def run_baseline(user: str = Depends(require_auth)) -> dict[str, Any]:
        script = cfg.resolve_script("p3_research_pipeline/05_test_baseline_g0_g4.py")
        argv = [
            sys.executable,
            str(script),
            "--n8n-url",
            cfg.n8n_internal_url,
            "--backtest-url",
            cfg.backtest_url,
        ]
        rec = await manager.start_subprocess_job(
            action="baseline_g0_g4",
            title="G0→G4 基线策略端到端流水线验收",
            argv=argv,
            cmd_display=f"python3 05_test_baseline_g0_g4.py --n8n-url {cfg.n8n_internal_url} --backtest-url {cfg.backtest_url}",
            timeout_sec=600,
            serialize=True,
        )
        return rec.to_summary()

    @app.post("/api/jobs/aaia_audit")
    async def run_aaia_audit(body: AuditReq, user: str = Depends(require_auth)) -> dict[str, Any]:
        script = cfg.resolve_script("p3_5_aaia_blackbox/03_aaia_audit_runner.py")
        argv = [
            sys.executable,
            str(script),
            "--days",
            str(body.days),
            "--out-dir",
            str(cfg.audit_dir),
        ]
        rec = await manager.start_subprocess_job(
            action="aaia_audit",
            title=f"AAIA 7 域合规审计 (近 {body.days} 天)",
            argv=argv,
            cmd_display=f"python3 03_aaia_audit_runner.py --days {body.days}",
            timeout_sec=180,
            artifact_kind="audit",
        )
        return rec.to_summary()

    @app.post("/api/jobs/explain_decision")
    async def run_explain(body: ExplainReq, user: str = Depends(require_auth)) -> dict[str, Any]:
        script = cfg.resolve_script("p3_5_aaia_blackbox/04_explain_decision.py")
        sid = _assert_safe_id(body.strategy_id, "strategy_id")
        tid = _assert_safe_id(body.trace_id, "trace_id")
        jid = _assert_safe_id(body.job_id, "job_id")
        actor = _assert_safe_id(body.actor, "actor")
        wf = _assert_safe_id(body.workflow, "workflow")
        date_s = body.date.strip()
        if date_s and not SAFE_DATE_RE.match(date_s):
            raise HTTPException(status_code=400, detail="date 格式必须为 YYYY-MM-DD")

        argv = [sys.executable, str(script), "--out-dir", str(cfg.dossier_dir)]
        display_parts = ["python3 04_explain_decision.py"]
        if sid:
            argv.extend(["--strategy-id", sid])
            display_parts.append(f"--strategy-id {sid}")
        if tid:
            argv.extend(["--trace-id", tid])
            display_parts.append(f"--trace-id {tid}")
        if jid:
            argv.extend(["--job-id", jid])
            display_parts.append(f"--job-id {jid}")
        if date_s:
            argv.extend(["--date", date_s])
            display_parts.append(f"--date {date_s}")
        if body.window is not None:
            argv.extend(["--window", str(body.window)])
            display_parts.append(f"--window {body.window}")
        if actor:
            argv.extend(["--actor", actor])
            display_parts.append(f"--actor {actor}")
        if wf:
            argv.extend(["--workflow", wf])
            display_parts.append(f"--workflow {wf}")
        if not any([sid, tid, jid, date_s, body.window, actor, wf]):
            argv.extend(["--latest", str(body.latest)])
            display_parts.append(f"--latest {body.latest}")
        if body.ai_summary:
            argv.extend(["--ai-summary", "--llm-url", f"http://{cfg.nuc_host}:8647/v1/chat/completions"])
            display_parts.append("--ai-summary")

        rec = await manager.start_subprocess_job(
            action="explain_decision",
            title=f"人类决策溯源问询 ({sid or tid or jid or date_s or f'最近 {body.latest} 次'})",
            argv=argv,
            cmd_display=" ".join(display_parts),
            timeout_sec=180,
            artifact_kind="dossier",
        )
        return rec.to_summary()

    @app.post("/api/jobs/cio_signoff")
    async def run_cio_signoff(body: SignoffReq, user: str = Depends(require_auth)) -> dict[str, Any]:
        sid = _assert_safe_id(body.strategy_id, "strategy_id")
        tid = _assert_safe_id(body.trace_id, "trace_id")
        expected_phrase = "CONFIRM" if not body.override_veto else "OVERRIDE-VETO"
        if body.confirm_phrase.strip().upper() != expected_phrase:
            raise HTTPException(status_code=400, detail=f"二次确认口令错误，请输入 {expected_phrase}")

        script = cfg.resolve_script("p3_5_aaia_blackbox/02_record_cio_signoff.py")
        argv = [
            sys.executable,
            str(script),
            "--strategy-id",
            sid,
            "--decision",
            body.decision,
            "--reason",
            body.reason.strip(),
        ]
        if tid:
            argv.extend(["--trace-id", tid])
        if body.capital_cap is not None:
            argv.extend(["--capital-cap", str(body.capital_cap)])
        if body.promote_g5:
            argv.append("--promote-g5")
        if body.override_veto:
            argv.append("--override-veto")

        rec = await manager.start_subprocess_job(
            action="cio_signoff",
            title=f"人类 CIO 终审签字 ({sid} -> {body.decision})",
            argv=argv,
            cmd_display=f"python3 02_record_cio_signoff.py --strategy-id {sid} --decision {body.decision}"
            + (" --promote-g5" if body.promote_g5 else "")
            + (" --override-veto" if body.override_veto else ""),
            timeout_sec=60,
            serialize=True,
        )
        return rec.to_summary()

    @app.post("/api/jobs/wf06_trigger")
    async def trigger_wf06(body: Wf06TriggerReq, user: str = Depends(require_auth)) -> dict[str, Any]:
        sid = _assert_safe_id(body.strategy_id, "strategy_id")
        commit = _assert_safe_id(body.git_commit, "git_commit") or "web_trigger"
        url = f"{cfg.n8n_internal_url}/webhook/wf06/ic-review"
        payload_json = json.dumps(
            {"strategy_id": sid, "git_commit": commit, "report_text": body.report_text.strip()},
            ensure_ascii=False,
        )
        # 通过标准多行内联 python 子进程复用统一的流式作业跟踪，避免 HTTP 长时间阻塞
        inline_py = """import json, sys, urllib.request, urllib.error
url = sys.argv[1]
body = sys.argv[2].encode('utf-8')
print('[INFO] POST ' + url, flush=True)
req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'}, method='POST')
try:
    with urllib.request.urlopen(req, timeout=580) as r:
        raw = r.read().decode('utf-8', 'replace')
        print('[OK] HTTP', r.status, flush=True)
        try:
            print(json.dumps(json.loads(raw), ensure_ascii=False, indent=2), flush=True)
        except Exception:
            print(raw, flush=True)
except urllib.error.HTTPError as e:
    print('[ERR] HTTP', e.code, e.read().decode('utf-8', 'replace'), flush=True)
    sys.exit(1)
"""
        rec = await manager.start_subprocess_job(
            action="wf06_trigger",
            title=f"WF-06 投委会四方对抗评审 ({sid})",
            argv=[sys.executable, "-c", inline_py, url, payload_json],
            cmd_display=f"POST {url} strategy_id={sid}",
            timeout_sec=600,
        )
        return rec.to_summary()

    @app.post("/api/jobs/wf09_enqueue")
    async def api_wf09_enqueue(body: Wf09EnqueueReq, user: str = Depends(require_auth)) -> dict[str, Any]:
        sid = _assert_safe_id(body.strategy_id, "strategy_id")
        try:
            row = await asyncio.to_thread(enqueue_wf09_job, cfg, sid, body.target_agent, body.stage, body.task.strip())
            return {"ok": True, "queued": row}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"任务入队失败: {redact_line(str(exc))}")

    # ---- 作业查询与归档报告浏览 ----
    @app.get("/api/jobs")
    def api_list_jobs(user: str = Depends(require_auth)) -> dict[str, Any]:
        return {"jobs": manager.list_jobs()}

    @app.get("/api/jobs/{job_id}")
    def api_get_job(job_id: str, user: str = Depends(require_auth)) -> dict[str, Any]:
        rec = manager.get_job(job_id)
        if not rec:
            raise HTTPException(status_code=404, detail="未找到该作业记录")
        return rec.to_detail()

    @app.get("/api/reports")
    def api_list_reports(user: str = Depends(require_auth)) -> dict[str, Any]:
        return {"reports": manager.list_archived_reports()}

    @app.get("/api/reports/{kind}/{filename}")
    def api_read_report(kind: str, filename: str, user: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            path = manager.resolve_report_path(kind, filename)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        text = path.read_text(encoding="utf-8", errors="replace")
        json_text = ""
        json_name = ""
        if path.suffix == ".md" and path.with_suffix(".json").is_file():
            json_name = path.with_suffix(".json").name
            json_text = path.with_suffix(".json").read_text(encoding="utf-8", errors="replace")
        return {
            "kind": kind,
            "filename": path.name,
            "content": text,
            "json_filename": json_name,
            "json_content": json_text,
        }

    @app.get("/api/reports/{kind}/{filename}/download")
    def api_download_report(kind: str, filename: str, user: str = Depends(require_auth)) -> FileResponse:
        try:
            path = manager.resolve_report_path(kind, filename)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        media = "application/json" if path.suffix == ".json" else "text/markdown; charset=utf-8"
        return FileResponse(path, media_type=media, filename=path.name)

    # ---- 前端静态资源托管 ----
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index() -> Response:
        idx = STATIC_DIR / "index.html"
        if not idx.is_file():
            return PlainTextResponse("Frontend not built yet.", status_code=503)
        return FileResponse(
            idx,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    return app


app = create_app()
