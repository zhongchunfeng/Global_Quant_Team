"""Quant Team 全栈指挥中心后端配置（零硬编码密钥，全部从环境变量加载）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class HermesAgentSpec:
    name: str
    node: str  # "NUC" | "MAC"
    host_env: str
    default_host: str
    port: int
    role_cn: str
    defense_line: str
    model_id: str


HERMES_AGENTS: tuple[HermesAgentSpec, ...] = (
    # NUC 24x7 控制与审计面 (7 席)
    HermesAgentSpec("validator", "NUC", "NUC_HERMES_HOST", "host.docker.internal", 8643, "二防盲审", "L2_CHALLENGE", "deepseek-reasoner"),
    HermesAgentSpec("risk", "NUC", "NUC_HERMES_HOST", "host.docker.internal", 8644, "二防风控", "L2_CHALLENGE", "deepseek-reasoner"),
    HermesAgentSpec("pm", "NUC", "NUC_HERMES_HOST", "host.docker.internal", 8645, "运营日结", "OPS_EXEC", "deepseek-chat"),
    HermesAgentSpec("compliance", "NUC", "NUC_HERMES_HOST", "host.docker.internal", 8646, "三防合规", "L3_AUDIT", "deepseek-chat"),
    HermesAgentSpec("cio-advisor", "NUC", "NUC_HERMES_HOST", "host.docker.internal", 8647, "投委顾问", "HITL_ADVISORY", "gemini-4-carbon"),
    HermesAgentSpec("macro", "NUC", "NUC_HERMES_HOST", "host.docker.internal", 8648, "宏观禁交", "L1_RESEARCH", "deepseek-chat"),
    HermesAgentSpec("sre", "NUC", "NUC_HERMES_HOST", "host.docker.internal", 8649, "运维值守", "OPS_EXEC", "deepseek-chat"),
    # Mac M5 Pro 本地研发面 (3 席，支持动态切换 LLM，现行基准 Gemini 4 Neon High)
    HermesAgentSpec("researcher", "MAC", "MAC_HERMES_HOST", "100.91.179.27", 8651, "一防策略研究", "L1_RESEARCH", "gemini-4-neon (high)"),
    HermesAgentSpec("constructor", "MAC", "MAC_HERMES_HOST", "100.91.179.27", 8652, "一防组合构建", "L1_RESEARCH", "gemini-4-neon (high)"),
    HermesAgentSpec("quantdev", "MAC", "MAC_HERMES_HOST", "100.91.179.27", 8653, "一防策略编码", "L1_RESEARCH", "gemini-4-neon (high)"),
)


class Settings:
    def __init__(self) -> None:
        self.console_user: str = os.environ.get("CONSOLE_USER", "cio").strip()
        self.console_password: str = os.environ.get("CONSOLE_PASSWORD", "").strip()
        self.session_secret: str = os.environ.get("CONSOLE_SESSION_SECRET", "").strip()
        self.allow_insecure_dev: bool = os.environ.get("CONSOLE_DEV_MODE", "false").lower() == "true"

        self.pg_host: str = os.environ.get("QUANT_PG_HOST", "").strip()
        self.pg_port: str = os.environ.get("QUANT_PG_PORT", "5432").strip()
        self.pg_db: str = os.environ.get("QUANT_PG_DB", "quant_ops").strip()
        self.pg_user: str = os.environ.get("QUANT_PG_USER", "quant_app").strip()
        self.pg_container: str = os.environ.get("PG_CONTAINER", "n8n_postgres").strip()

        self.n8n_internal_url: str = os.environ.get("N8N_INTERNAL_URL", "http://n8n_app:5678").rstrip("/")
        self.n8n_public_url: str = os.environ.get("N8N_PUBLIC_URL", "https://n8n.quuda.com").rstrip("/")
        self.n8n_lan_url: str = os.environ.get("N8N_LAN_URL", "http://100.75.93.73:5678").rstrip("/")
        self.backtest_url: str = os.environ.get("BACKTEST_BASE_URL", "http://host.docker.internal:8702").rstrip("/")
        self.relay_url: str = os.environ.get("RELAY_BASE_URL", "http://host.docker.internal:8701").rstrip("/")
        self.hk_bridge_url: str = os.environ.get("HK_BRIDGE_URL", "http://100.84.210.46:8700").rstrip("/")
        self.frm_bridge_url: str = os.environ.get("FRM_BRIDGE_URL", "http://host.docker.internal:8703").rstrip("/")
        self.frm_service_token: str = os.environ.get("FRM_QUANT_SERVICE_TOKEN", "").strip()
        self.frm_api_token: str = os.environ.get("FRM_API_TOKEN", "").strip()
        self.mac_host: str = os.environ.get("MAC_HERMES_HOST", "100.91.179.27").strip()
        self.mac_llm_admin_url: str = os.environ.get("MAC_LLM_ADMIN_URL", f"http://{self.mac_host}:8650").rstrip("/")
        self.mac_llm_admin_token: str = os.environ.get("MAC_LLM_ADMIN_TOKEN", "").strip()
        self.nuc_host: str = os.environ.get("NUC_HERMES_HOST", "host.docker.internal").strip()

        self.scripts_root: Path = Path(os.environ.get("SCRIPTS_ROOT", "/scripts")).resolve()
        self.data_root: Path = Path(os.environ.get("CONSOLE_DATA_DIR", "/data")).resolve()
        self.audit_dir: Path = self.data_root / "audit_reports"
        self.dossier_dir: Path = self.data_root / "decision_dossiers"
        self.task_log_dir: Path = self.data_root / "task_logs"

    def ensure_dirs(self) -> None:
        self.audit_dir.mkdir(parents=True, exist_ok=True)
        self.dossier_dir.mkdir(parents=True, exist_ok=True)
        self.task_log_dir.mkdir(parents=True, exist_ok=True)

    def resolve_script(self, rel_path: str) -> Path:
        candidate = (self.scripts_root / rel_path).resolve()
        if not candidate.is_relative_to(self.scripts_root):
            raise ValueError(f"非法脚本路径: {rel_path}")
        return candidate


def get_settings() -> Settings:
    return Settings()
