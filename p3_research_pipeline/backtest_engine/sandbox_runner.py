#!/usr/bin/env python3
"""P3 断网 Docker 沙箱执行器（先过 AST 审计，再进 --network=none 隔离容器跑回测）。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from typing import Any

from ast_auditor import audit_strategy_source

SANDBOX_IMAGE = os.environ.get("SANDBOX_IMAGE", "python:3.12-alpine")
ENGINE_DIR = os.path.dirname(os.path.abspath(__file__))


def execute_in_sandbox(
    strategy_source: str,
    spec: dict[str, Any],
    bars: list[dict[str, Any]],
    params: dict[str, Any] | None = None,
    initial_equity: float = 100000.0,
    n_trials: int = 1,
    min_trades: int = 30,
    timeout_sec: int = 60,
    risk_history: list[dict[str, Any]] | None = None,
    l0_risk_gate_mode: str = "scale_and_halt_crisis",
    allow_local_fallback: bool = False,
    global_risk_history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """执行 AST 静态检查并在断网只读 Docker 容器中完成确定性回测。"""
    ok, violations = audit_strategy_source(strategy_source)
    if not ok:
        return {
            "audit_passed": False,
            "violations": violations,
            "metrics": None,
        }

    effective_risk_history = risk_history if risk_history is not None else (global_risk_history or [])
    effective_n_trials = max(1, int(n_trials))

    tmpdir = tempfile.mkdtemp(prefix="quant_sbx_")
    try:
        os.chmod(tmpdir, 0o755)
        for fname in ("strategy_sdk.py", "engine_core.py"):
            dst = os.path.join(tmpdir, fname)
            shutil.copy2(os.path.join(ENGINE_DIR, fname), dst)
            os.chmod(dst, 0o644)

        strategy_path = os.path.join(tmpdir, "candidate_strategy.py")
        with open(strategy_path, "w", encoding="utf-8") as fh:
            fh.write(strategy_source)
        os.chmod(strategy_path, 0o644)

        use_local = allow_local_fallback and (shutil.which("docker") is None)
        job_input = {
            "strategy_file": strategy_path if use_local else "/work/candidate_strategy.py",
            "params": params or {},
            "spec": spec,
            "bars": bars,
            "initial_equity": float(initial_equity),
            "n_trials": effective_n_trials,
            "min_trades": int(min_trades),
            "risk_history": effective_risk_history,
            "l0_risk_gate_mode": str(l0_risk_gate_mode or "scale_and_halt_crisis").strip().lower(),
        }
        input_path = os.path.join(tmpdir, "job_input.json")
        with open(input_path, "w", encoding="utf-8") as fh:
            json.dump(job_input, fh)
        os.chmod(input_path, 0o644)

        if use_local:
            cmd = [
                shutil.which("python3") or "python3",
                "-B",
                os.path.join(tmpdir, "engine_core.py"),
                input_path,
            ]
        else:
            cmd = [
                "docker", "run", "--rm",
                "--network=none",
                "--read-only",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
                "--memory=1g",
                "--cpus=1",
                "--pids-limit=64",
                "-e", "PYTHONDONTWRITEBYTECODE=1",
                "-v", f"{tmpdir}:/work:ro",
                SANDBOX_IMAGE,
                "python3", "/work/engine_core.py", "/work/job_input.json",
            ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
        if res.returncode != 0:
            raise RuntimeError(f"沙箱执行失败 (exit {res.returncode}): {res.stderr.strip()}")
        metrics = json.loads(res.stdout.strip())
        return {
            "audit_passed": True,
            "violations": [],
            "metrics": metrics,
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
