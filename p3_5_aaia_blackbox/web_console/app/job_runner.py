"""受控白名单异步 Python 作业执行引擎（零 shell=True、实时行脱敏、产物自动解析与归档）。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from config import Settings

CST = timezone(timedelta(hours=8))

REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"Bearer\s+[A-Za-z0-9._\-]{8,}", re.IGNORECASE), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}"), "sk-[REDACTED]"),
    (
        re.compile(
            r"(API_SERVER_KEY|OPENAI_API_KEY|DEEPSEEK_API_KEY|GEMINI_API_KEY|POSTGRES_PASSWORD|PGPASSWORD|QUANT_DB_PASSWORD|RELAY_AUTH_TOKEN|BRIDGE_HMAC_SECRET|CONSOLE_PASSWORD|CONSOLE_SESSION_SECRET|SMOKE_API_KEY|CIO_ADVISOR_API_KEY|BACKTEST_AUTH_TOKEN|FRM_QUANT_SERVICE_TOKEN|FRM_API_TOKEN|MAC_LLM_ADMIN_TOKEN|WF10_WEBHOOK_TOKEN|WF11_WEBHOOK_TOKEN|X-FRM-Service-Token|X-WF10-Token|X-WF11-Token)\s*[:=]\s*\S+",
            re.IGNORECASE,
        ),
        r"\1=[REDACTED]",
    ),
)

SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,120}\.(md|json|log)$")


def redact_line(text: str) -> str:
    out = text
    for pat, repl in REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


@dataclass
class JobRecord:
    job_id: str
    action: str
    title: str
    cmd_display: str
    status: str = "running"  # running | succeeded | failed
    exit_code: int | None = None
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int | None = None
    lines: list[str] = field(default_factory=list)
    md_filename: str = ""
    md_kind: str = ""
    md_content: str = ""
    json_filename: str = ""
    json_kind: str = ""
    json_content: str = ""
    log_filename: str = ""

    def to_summary(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "action": self.action,
            "title": self.title,
            "cmd_display": self.cmd_display,
            "status": self.status,
            "exit_code": self.exit_code,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "md_filename": self.md_filename,
            "md_kind": self.md_kind,
            "json_filename": self.json_filename,
            "json_kind": self.json_kind,
            "log_filename": self.log_filename,
            "line_count": len(self.lines),
        }

    def to_detail(self) -> dict[str, Any]:
        d = self.to_summary()
        d["output"] = "\n".join(self.lines)
        d["md_content"] = self.md_content
        d["json_content"] = self.json_content
        return d


class JobManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.jobs: dict[str, JobRecord] = {}
        self.job_order: list[str] = []
        self._exec_lock = asyncio.Lock()

    async def start_subprocess_job(
        self,
        action: str,
        title: str,
        argv: list[str],
        cmd_display: str,
        extra_env: dict[str, str] | None = None,
        timeout_sec: int = 300,
        artifact_kind: str = "",
        serialize: bool = False,
    ) -> JobRecord:
        self.settings.ensure_dirs()
        job_id = f"job_{datetime.now(CST).strftime('%H%M%S')}_{uuid.uuid4().hex[:6]}"
        rec = JobRecord(
            job_id=job_id,
            action=action,
            title=title,
            cmd_display=cmd_display,
            status="running",
            started_at=datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S +08:00"),
            lines=[f"$ {cmd_display}"],
        )
        self.jobs[job_id] = rec
        self.job_order.insert(0, job_id)
        if len(self.job_order) > 50:
            old_id = self.job_order.pop()
            self.jobs.pop(old_id, None)

        asyncio.create_task(
            self._run_worker(rec, argv, extra_env or {}, timeout_sec, artifact_kind, serialize)
        )
        return rec

    async def _run_worker(
        self,
        rec: JobRecord,
        argv: list[str],
        extra_env: dict[str, str],
        timeout_sec: int,
        artifact_kind: str,
        serialize: bool,
    ) -> None:
        t0 = time.monotonic()
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env.update(extra_env)

        async def _execute() -> None:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            assert proc.stdout is not None
            try:
                async def _pump() -> None:
                    while True:
                        raw_line = await proc.stdout.readline()
                        if not raw_line:
                            break
                        decoded = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        rec.lines.append(redact_line(decoded))
                        if len(rec.lines) > 4000:
                            rec.lines = rec.lines[-4000:]

                await asyncio.wait_for(_pump(), timeout=timeout_sec)
                rc = await asyncio.wait_for(proc.wait(), timeout=10)
                rec.exit_code = rc
                # AAIA 审计退出码 0/1/2 均代表脚本正常跑完（1=High, 2=Critical），其余脚本 0 为成功
                if rec.action == "aaia_audit" and rc in (0, 1, 2):
                    rec.status = "succeeded"
                else:
                    rec.status = "succeeded" if rc == 0 else "failed"
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                rec.exit_code = 124
                rec.status = "failed"
                rec.lines.append(f"[TIMEOUT] 执行超过 {timeout_sec}s 已强制终止。")

        try:
            if serialize:
                async with self._exec_lock:
                    await _execute()
            else:
                await _execute()
        except Exception as exc:
            rec.exit_code = -1
            rec.status = "failed"
            rec.lines.append(f"[ERROR] 无法启动子进程: {redact_line(str(exc))}")

        rec.duration_ms = int((time.monotonic() - t0) * 1000)
        rec.finished_at = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S +08:00")
        rec.lines.append(f"[DONE] exit_code={rec.exit_code} duration={rec.duration_ms / 1000:.2f}s")

        # 持久化执行日志
        stamp = datetime.now(CST).strftime("%Y%m%d_%H%M%S")
        log_name = f"{rec.action}_{stamp}_{rec.job_id[-6:]}.log"
        (self.settings.task_log_dir / log_name).write_text("\n".join(rec.lines) + "\n", encoding="utf-8")
        rec.log_filename = log_name

        # 自动捕获产出的 Markdown 与 JSON 报告供前端直接渲染
        self._attach_generated_artifacts(rec, artifact_kind)

    def _attach_generated_artifacts(self, rec: JobRecord, artifact_kind: str) -> None:
        if not artifact_kind:
            return
        if artifact_kind == "audit":
            base_dir = self.settings.audit_dir
        elif artifact_kind == "task":
            base_dir = self.settings.task_log_dir
        else:
            base_dir = self.settings.dossier_dir
        for line in rec.lines:
            if "Markdown 底稿:" in line or "Markdown 卷宗:" in line:
                raw_path = line.split(":", 1)[1].strip()
                p = Path(raw_path).resolve()
                if p.is_file() and p.is_relative_to(base_dir):
                    rec.md_filename = p.name
                    rec.md_kind = artifact_kind
                    rec.md_content = p.read_text(encoding="utf-8", errors="replace")
            elif "JSON 证据包:" in line:
                raw_path = line.split(":", 1)[1].strip()
                p = Path(raw_path).resolve()
                if p.is_file() and p.is_relative_to(base_dir):
                    rec.json_filename = p.name
                    rec.json_kind = artifact_kind
                    rec.json_content = p.read_text(encoding="utf-8", errors="replace")

    def list_jobs(self) -> list[dict[str, Any]]:
        return [self.jobs[jid].to_summary() for jid in self.job_order if jid in self.jobs]

    def get_job(self, job_id: str) -> JobRecord | None:
        return self.jobs.get(job_id)

    def list_archived_reports(self, limit: int = 30) -> list[dict[str, Any]]:
        self.settings.ensure_dirs()
        entries: list[tuple[float, dict[str, Any]]] = []
        mapping = [
            ("audit", self.settings.audit_dir, "AAIA 审计底稿"),
            ("dossier", self.settings.dossier_dir, "决策溯源卷宗"),
            ("task", self.settings.task_log_dir, "脚本执行日志"),
        ]
        for kind, folder, label in mapping:
            if not folder.exists():
                continue
            for p in folder.iterdir():
                if not p.is_file() or not SAFE_FILENAME_RE.match(p.name):
                    continue
                if kind in ("audit", "dossier") and p.suffix != ".md":
                    continue
                st = p.stat()
                mtime_cst = datetime.fromtimestamp(st.st_mtime, tz=CST).strftime("%m-%d %H:%M")
                json_pair = p.with_suffix(".json").name if (p.suffix == ".md" and p.with_suffix(".json").is_file()) else ""
                entries.append(
                    (
                        st.st_mtime,
                        {
                            "kind": kind,
                            "label": label,
                            "filename": p.name,
                            "json_filename": json_pair,
                            "size_bytes": st.st_size,
                            "mtime_cst": mtime_cst,
                        },
                    )
                )
        entries.sort(key=lambda x: x[0], reverse=True)
        return [item for _, item in entries[:limit]]

    def resolve_report_path(self, kind: str, filename: str) -> Path:
        if not SAFE_FILENAME_RE.match(filename):
            raise ValueError("非法文件名格式")
        dir_map = {
            "audit": self.settings.audit_dir,
            "dossier": self.settings.dossier_dir,
            "task": self.settings.task_log_dir,
        }
        if kind not in dir_map:
            raise ValueError("非法归档类别")
        base_dir = dir_map[kind].resolve()
        target = (base_dir / filename).resolve()
        if not target.is_relative_to(base_dir) or not target.is_file():
            raise FileNotFoundError("文件不存在或越界")
        return target
