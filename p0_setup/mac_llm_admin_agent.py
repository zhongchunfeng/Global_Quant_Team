#!/usr/bin/env python3
"""Mac 3 席智能体 LLM 白名单受控切换桥（运行于 Mac Tailscale 内网 :8650）。

CISA 零信任安全边界:
1. 仅绑定 Mac Tailscale IP（默认 100.91.179.27:8650），严禁 0.0.0.0。
2. 所有读写请求强制 Bearer Token 恒定时间鉴权（环境变量 MAC_LLM_ADMIN_TOKEN）。
3. 严禁任意 Shell 执行：仅接受白名单角色 (researcher|constructor|quantdev)、白名单 Provider、
   白名单 Model 与白名单 reasoning_effort，仅改写 ~/.hermes/profiles/<role>/config.yaml。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any
import urllib.parse

BIND_HOST = os.environ.get("MAC_LLM_ADMIN_HOST", "100.91.179.27").strip()
BIND_PORT = int(os.environ.get("MAC_LLM_ADMIN_PORT", "8650"))
ADMIN_TOKEN = os.environ.get("MAC_LLM_ADMIN_TOKEN", "").strip()
PROFILES_DIR = Path(os.environ.get("HERMES_PROFILES_DIR", str(Path.home() / ".hermes" / "profiles")))

ALLOWED_ROLES = ("researcher", "constructor", "quantdev")
ALLOWED_EFFORTS = ("low", "medium", "high", "xhigh")

MODEL_PRESETS: dict[str, dict[str, str]] = {
    "gemini-neon-high": {
        "label": "Gemini 4 Neon (High)",
        "provider": "google-ai-ultra",
        "model": "gemini-4-neon",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "reasoning_effort": "high",
    },
    "gemini-neon-xhigh": {
        "label": "Gemini 4 Neon (XHigh)",
        "provider": "google-ai-ultra",
        "model": "gemini-4-neon",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "reasoning_effort": "xhigh",
    },
    "gemini-carbon-high": {
        "label": "Gemini 4 Carbon (High)",
        "provider": "google-ai-ultra",
        "model": "gemini-4-carbon",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "reasoning_effort": "high",
    },
    "gemini-hydrogen-high": {
        "label": "Gemini 4 Hydrogen (High)",
        "provider": "google-ai-ultra",
        "model": "gemini-4-hydrogen",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "reasoning_effort": "high",
    },
    "gemini-api-neon-high": {
        "label": "Gemini 4 Neon (High · API Key)",
        "provider": "gemini",
        "model": "gemini-4-neon",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "reasoning_effort": "high",
    },
    "omlx-qwen4": {
        "label": "本地 oMLX · Qwen4-35B-A3B-4bit",
        "provider": "openai-api",
        "model": "Qwen4-35B-A3B-4bit",
        "base_url": "http://127.0.0.1:8888/v1",
        "reasoning_effort": "medium",
    },
}

ALLOWED_PROVIDERS = {"google-ai-ultra", "gemini", "openai-api", "deepseek"}
ALLOWED_MODELS = {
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
PROVIDER_BASE_URLS = {
    "google-ai-ultra": "https://generativelanguage.googleapis.com/v1beta",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "openai-api": "http://127.0.0.1:8888/v1",
    "deepseek": "https://api.deepseek.com/v1",
}


def read_profile_model(role: str) -> dict[str, str]:
    cfg = PROFILES_DIR / role / "config.yaml"
    res = {"role": role, "provider": "unknown", "model": "unknown", "base_url": "", "reasoning_effort": "high"}
    if not cfg.exists():
        return res
    section = ""
    for raw in cfg.read_text(encoding="utf-8").splitlines():
        if raw and not raw.startswith((" ", "\t")) and raw.endswith(":"):
            section = raw[:-1].strip()
            continue
        if not raw.startswith((" ", "\t")) or ":" not in raw:
            continue
        k, v = [p.strip().strip("'\"") for p in raw.split(":", 1)]
        if section == "model":
            if k == "default":
                res["model"] = v
            elif k == "provider":
                res["provider"] = v
            elif k == "base_url":
                res["base_url"] = v
        elif section == "agent" and k == "reasoning_effort":
            res["reasoning_effort"] = v
    return res


def _upsert_yaml_section(lines: list[str], section: str, updates: dict[str, str]) -> list[str]:
    out: list[str] = []
    in_sec = False
    found_sec = False
    written: set[str] = set()
    for line in lines:
        if line.startswith(f"{section}:"):
            found_sec = True
            in_sec = True
            out.append(line)
            continue
        if in_sec:
            if line and not line.startswith((" ", "\t")):
                for k, v in updates.items():
                    if k not in written:
                        out.append(f"  {k}: {v}")
                in_sec = False
                out.append(line)
                continue
            stripped = line.strip()
            matched = next((k for k in updates if stripped.startswith(f"{k}:")), None)
            if matched is not None:
                out.append(f"  {matched}: {updates[matched]}")
                written.add(matched)
            else:
                out.append(line)
            continue
        out.append(line)
    if in_sec:
        for k, v in updates.items():
            if k not in written:
                out.append(f"  {k}: {v}")
    if not found_sec:
        if out and out[-1].strip():
            out.append("")
        out.append(f"{section}:")
        for k, v in updates.items():
            out.append(f"  {k}: {v}")
    return out


def apply_profile_model(
    role: str,
    provider: str,
    model: str,
    base_url: str,
    effort: str,
    restart: bool = True,
) -> dict[str, Any]:
    cfg = PROFILES_DIR / role / "config.yaml"
    lines = cfg.read_text(encoding="utf-8").splitlines() if cfg.exists() else []
    lines = _upsert_yaml_section(lines, "model", {"default": model, "provider": provider, "base_url": base_url})
    lines = _upsert_yaml_section(lines, "agent", {"reasoning_effort": effort})
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")

    restarted = False
    restart_note = "skip"
    if restart:
        hermes_bin = shutil.which("hermes")
        if hermes_bin:
            try:
                proc = subprocess.run(
                    [hermes_bin, "-p", role, "gateway", "restart"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                restarted = proc.returncode == 0
                restart_note = "ok" if restarted else (proc.stderr.strip()[:200] or f"exit {proc.returncode}")
            except subprocess.TimeoutExpired:
                restarted = False
                restart_note = "已写盘 config.yaml（网关重启耗时 >15s 已在后台继续）"
        else:
            restart_note = "hermes CLI 未在 PATH 中，已写盘 config.yaml"

    return {
        "role": role,
        "provider": provider,
        "model": model,
        "base_url": base_url,
        "reasoning_effort": effort,
        "restarted": restarted,
        "restart_note": restart_note,
    }


class MacLlmAdminHandler(BaseHTTPRequestHandler):
    server_version = "MacLlmAdminBridge/1.0"

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self) -> bool:
        if not ADMIN_TOKEN:
            return False
        hdr = self.headers.get("Authorization", "")
        return hmac.compare_digest(hdr.encode("utf-8"), f"Bearer {ADMIN_TOKEN}".encode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            self._send_json(200, {"ok": True, "roles": list(ALLOWED_ROLES)})
            return
        if not self._check_auth():
            self._send_json(401, {"detail": "Unauthorized"})
            return
        if path == "/models/status":
            self._send_json(
                200,
                {
                    "ok": True,
                    "roles": {r: read_profile_model(r) for r in ALLOWED_ROLES},
                    "presets": MODEL_PRESETS,
                    "allowed_models": sorted(ALLOWED_MODELS),
                    "allowed_efforts": list(ALLOWED_EFFORTS),
                },
            )
            return
        self._send_json(404, {"detail": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_auth():
            self._send_json(401, {"detail": "Unauthorized"})
            return
        path = urllib.parse.urlparse(self.path).path
        if path != "/models/switch":
            self._send_json(404, {"detail": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            role_arg = str(body.get("role", "all")).strip()
            preset = str(body.get("preset", "")).strip()
            restart = bool(body.get("restart", True))

            targets = list(ALLOWED_ROLES) if role_arg == "all" else [role_arg]
            if any(r not in ALLOWED_ROLES for r in targets):
                self._send_json(400, {"detail": f"非法角色: {role_arg}"})
                return

            if preset:
                if preset not in MODEL_PRESETS:
                    self._send_json(400, {"detail": f"非法预设: {preset}"})
                    return
                p = MODEL_PRESETS[preset]
                provider, model, base_url, effort = p["provider"], p["model"], p["base_url"], p["reasoning_effort"]
            else:
                provider = str(body.get("provider", "google-ai-ultra")).strip()
                model = str(body.get("model", "gemini-4-neon")).strip()
                effort = str(body.get("reasoning_effort", "high")).strip()
                if provider not in ALLOWED_PROVIDERS:
                    self._send_json(400, {"detail": f"不允许的 provider: {provider}"})
                    return
                if model not in ALLOWED_MODELS:
                    self._send_json(400, {"detail": f"不允许的 model: {model}"})
                    return
                if effort not in ALLOWED_EFFORTS:
                    self._send_json(400, {"detail": f"不允许的 reasoning_effort: {effort}"})
                    return
                base_url = PROVIDER_BASE_URLS[provider]

            if len(targets) > 1:
                with ThreadPoolExecutor(max_workers=len(targets)) as pool:
                    results = list(
                        pool.map(
                            lambda r: apply_profile_model(r, provider, model, base_url, effort, restart=restart),
                            targets,
                        )
                    )
            else:
                results = [apply_profile_model(r, provider, model, base_url, effort, restart=restart) for r in targets]
            self._send_json(200, {"ok": True, "updated": results})
        except Exception as exc:
            self._send_json(400, {"detail": str(exc)})


def main() -> None:
    if len(ADMIN_TOKEN) < 16:
        raise SystemExit("[ERROR] 请先 export MAC_LLM_ADMIN_TOKEN=<不少于16位强随机密钥>")
    if BIND_HOST in ("0.0.0.0", "::", ""):
        raise SystemExit("[ERROR] CISA 红线：禁止绑定 0.0.0.0，请绑定 Mac Tailscale IP")
    srv = ThreadingHTTPServer((BIND_HOST, BIND_PORT), MacLlmAdminHandler)
    print(f"[OK] Mac LLM Admin Bridge listening on http://{BIND_HOST}:{BIND_PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
