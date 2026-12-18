"""Quant Team 全栈指挥中心 (V3) — FastAPI 安全控制后端。

安全特性（CISA 零信任基线）：
- 零 /var/run/docker.sock 挂载，全脚本直连 PG16 quant_ops（quant_app 最小特权）
- 强制登录认证（HMAC-SHA256 HttpOnly Cookie + Basic Auth 兼容），未配 CONSOLE_PASSWORD 拒绝裸奔
- 全部按钮触发强类型白名单 Pydantic 校验 + subprocess exec (shell=False) + A2 输出脱敏
"""

import asyncio
import base64
import hashlib
import hmac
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

from config import HERMES_AGENTS, Settings, get_settings
from db_client import enqueue_wf09_job, fetch_active_symbols, fetch_n8n_and_strategies, fetch_overview_daily, record_ops_audit_log
from job_runner import JobManager, redact_line

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,80}$")
SAFE_SYMBOLS_RE = re.compile(r"^[A-Za-z0-9_.,\-]{1,256}$")
SAFE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STATIC_DIR = Path(__file__).resolve().parent / "static"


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


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    cfg.ensure_dirs()
    if not cfg.console_password and not cfg.allow_insecure_dev:
        raise RuntimeError("CISA Fail-Closed: 必须设置环境变量 CONSOLE_PASSWORD 后方可启动控制台！")
    session_secret = (cfg.session_secret or hashlib.sha256((cfg.console_password or "dev").encode()).hexdigest()).encode()

    app = FastAPI(title="Quant Team 全栈指挥中心 V3", docs_url=None, redoc_url=None)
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
    def auth_me(user: str = Depends(require_auth)) -> dict[str, Any]:
        return {
            "authenticated": True,
            "user": user,
            "n8n_public_url": cfg.n8n_public_url,
            "n8n_lan_url": cfg.n8n_lan_url,
        }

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

    @app.get("/api/hermes/health")
    async def api_hermes_health(user: str = Depends(require_auth)) -> dict[str, Any]:
        async def _check_agent(spec: Any) -> dict[str, Any]:
            host = os.environ.get(spec.host_env, spec.default_host).strip()
            ok, ms, msg = await _probe_http(f"http://{host}:{spec.port}/health")
            return {
                "name": spec.name,
                "node": spec.node,
                "host": host if spec.node == "MAC" else "172.17.0.1",
                "port": spec.port,
                "role_cn": spec.role_cn,
                "defense_line": spec.defense_line,
                "model_id": spec.model_id,
                "online": ok,
                "latency_ms": ms,
                "detail": msg,
            }

        agent_results, relay_res, backtest_res, hk_res = await asyncio.gather(
            asyncio.gather(*[_check_agent(s) for s in HERMES_AGENTS]),
            _probe_http(f"{cfg.relay_url}/health"),
            _probe_http(f"{cfg.backtest_url}/health"),
            _probe_http(f"{cfg.hk_bridge_url}/health"),
        )
        online_count = sum(1 for a in agent_results if a["online"])
        mac_online = sum(1 for a in agent_results if a["node"] == "MAC" and a["online"])
        nuc_online = sum(1 for a in agent_results if a["node"] == "NUC" and a["online"])
        return {
            "agents": list(agent_results),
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
            },
        }

    # ---- n8n 编排拓扑与工作流状态 ----
    @app.get("/api/n8n/status")
    async def api_n8n_status(user: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            data = await asyncio.to_thread(fetch_n8n_and_strategies, cfg)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"读取 n8n 遥测失败: {redact_line(str(exc))}")
        n8n_ok, n8n_ms, _ = await _probe_http(f"{cfg.n8n_internal_url}/healthz")
        data["n8n_health"] = {"online": n8n_ok, "latency_ms": n8n_ms}
        data["n8n_public_url"] = cfg.n8n_public_url
        data["n8n_lan_url"] = cfg.n8n_lan_url
        return data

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
        return FileResponse(idx)

    return app


app = create_app()
