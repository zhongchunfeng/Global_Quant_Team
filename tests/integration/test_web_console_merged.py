"""Task 4 TDD 集成测试：验证 Web 指挥中心 V3 (:8710) 双轨合龙（P3.6 L0/Mac热切 + P3.7 动态选标 + WF-11 + 脱敏）。"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WC_DIR = REPO_ROOT / "p3_5_aaia_blackbox" / "web_console"
APP_DIR = WC_DIR / "app"


def _load_wc_module(mod_name: str, file_name: str) -> object:
    old_path = list(sys.path)
    try:
        sys.path.insert(0, str(APP_DIR))
        spec = importlib.util.spec_from_file_location(mod_name, APP_DIR / file_name)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path[:] = old_path


class TestWebConsoleMerged(unittest.TestCase):
    def test_job_runner_redacts_p36_frm_and_mac_admin_tokens(self) -> None:
        cfg_mod = _load_wc_module("config", "config.py")
        self.assertTrue(hasattr(cfg_mod, "get_settings"))
        jr = _load_wc_module("test_wc_job_runner", "job_runner.py")
        redact = getattr(jr, "redact_line")
        line = "FRM_QUANT_SERVICE_TOKEN=frm_super_secret_123 MAC_LLM_ADMIN_TOKEN=mac_secret_987"
        redacted = redact(line)
        self.assertNotIn("frm_super_secret_123", redacted)
        self.assertNotIn("mac_secret_987", redacted)
        self.assertIn("FRM_QUANT_SERVICE_TOKEN=[REDACTED]", redacted)
        self.assertIn("MAC_LLM_ADMIN_TOKEN=[REDACTED]", redacted)

    def test_config_and_compose_merge_p36_and_p37_contracts(self) -> None:
        cfg_mod = _load_wc_module("config", "config.py")
        settings = getattr(cfg_mod, "get_settings")()
        self.assertTrue(hasattr(settings, "frm_bridge_url"), "缺少 P3.6 frm_bridge_url")
        self.assertTrue(hasattr(settings, "mac_llm_admin_url"), "缺少 P3.6 mac_llm_admin_url")
        self.assertIn(":8703", settings.frm_bridge_url)
        self.assertIn(":8650", settings.mac_llm_admin_url)

        compose = (WC_DIR / "docker-compose.yml").read_text(encoding="utf-8")
        env_ex = (WC_DIR / ".env.example").read_text(encoding="utf-8")
        self.assertIn("HOST_P36_DIR", compose)
        self.assertIn("FRM_BRIDGE_URL", compose)
        self.assertIn("FRM_QUANT_SERVICE_TOKEN", env_ex)
        self.assertIn("MAC_LLM_ADMIN_TOKEN", env_ex)

    def test_backend_merges_l0_endpoints_qa_fixes_and_dynamic_symbols(self) -> None:
        _load_wc_module("config", "config.py")
        db_mod = _load_wc_module("test_wc_db_merged", "db_client.py")
        self.assertTrue(hasattr(db_mod, "fetch_active_symbols"), "丢失 P3.7 fetch_active_symbols")
        self.assertTrue(hasattr(db_mod, "fetch_l0_regime_history"), "缺少 P3.6 fetch_l0_regime_history")
        self.assertTrue(hasattr(db_mod, "fetch_l0_snapshot_logs"), "缺少 P3.6 fetch_l0_snapshot_logs")

        main_src = (APP_DIR / "main.py").read_text(encoding="utf-8")
        self.assertIn("/api/l0/summary", main_src)
        self.assertIn("/api/mac/llm/switch", main_src)
        self.assertIn("/favicon.ico", main_src)
        self.assertIn("fetch_active_symbols", main_src)
        self.assertIn('"authenticated": False', main_src)

    def test_frontend_merges_l0_view_wf11_and_removes_hardcoded_symbols(self) -> None:
        html = (APP_DIR / "static" / "index.html").read_text(encoding="utf-8")
        js = (APP_DIR / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="view-global-risk"', html)
        self.assertIn("WF-10", html)
        self.assertIn("WF-11", html)
        self.assertNotIn('value="XAUUSD-ECN,NAS100."', html)
        self.assertNotIn('|| "XAUUSD-ECN,NAS100."', js)
        self.assertNotIn("Mac 算力 (Qwen4-35B-A3B-4bit)", html)
        self.assertIn('id="svg-wf10-meta"', html, "拓扑视图 SVG 缺少 WF-10 节点")
        self.assertIn('id="svg-wf11-meta"', html, "拓扑视图 SVG 缺少 WF-11 节点")
        self.assertIn("svg-wf10-meta", js, "app.js 缺少 WF-10 遥测渲染")
        self.assertIn("svg-wf11-meta", js, "app.js 缺少 WF-11 遥测渲染")
        self.assertIn("frm_l0_sync_", js, "L0 同步作业完成后应刷新 L0 页面数据")
        self.assertNotIn("核验 XAUUSD-ECN / NAS100. 订阅与最新 K 线", html)

    def test_frm_sync_uses_real_async_job_manager_api_and_no_brand_leak(self) -> None:
        _load_wc_module("config", "config.py")
        jr = _load_wc_module("test_wc_job_runner_api", "job_runner.py")
        self.assertFalse(hasattr(jr.JobManager, "start_job"))
        self.assertTrue(hasattr(jr.JobManager, "start_subprocess_job"))

        main_src = (APP_DIR / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("manager.start_job(", main_src, "Critical: manager.start_job 不存在，必现 HTTP 500")
        self.assertIn("await manager.start_subprocess_job(", main_src)
        self.assertIn('action=f"frm_l0_sync_{body.mode}"', main_src)
        self.assertNotIn("读取 n8n 遥测失败", main_src)

    def test_job_runner_and_db_client_redact_all_sensitive_keys_and_errors(self) -> None:
        from unittest import mock

        cfg_mod = _load_wc_module("config", "config.py")
        jr = _load_wc_module("job_runner", "job_runner.py")
        db_mod = _load_wc_module("test_wc_db_redact", "db_client.py")

        sample = (
            "QUANT_DB_PASSWORD=pg_secret_1 "
            "CONSOLE_SESSION_SECRET=sess_secret_2 "
            "SMOKE_API_KEY=smoke_secret_3 "
            "CIO_ADVISOR_API_KEY=cio_secret_4 "
            "BACKTEST_AUTH_TOKEN=bt_secret_5 "
            "X-FRM-Service-Token: frm_hdr_6 "
            "X-WF11-Token: wf11_hdr_7 "
            "X-WF10-Token: wf10_hdr_8"
        )
        redacted = jr.redact_line(sample)
        for leaked in (
            "pg_secret_1",
            "sess_secret_2",
            "smoke_secret_3",
            "cio_secret_4",
            "bt_secret_5",
            "frm_hdr_6",
            "wf11_hdr_7",
            "wf10_hdr_8",
        ):
            self.assertNotIn(leaked, redacted, f"敏感凭据未被脱敏: {leaked}")

        settings = cfg_mod.get_settings()
        with mock.patch.object(db_mod, "run_psql_json", side_effect=RuntimeError("QUANT_DB_PASSWORD=super_pg_pw_999 failed")):
            res1 = db_mod.fetch_l0_db_summary(settings)
            res2 = db_mod.fetch_l0_regime_history(settings)
            res3 = db_mod.fetch_l0_snapshot_logs(settings)
        for res in (res1, res2, res3):
            self.assertNotIn("super_pg_pw_999", res.get("error", ""), "db_client L0 异常未脱敏")
            self.assertIn("[REDACTED]", res.get("error", ""))

    def test_n8n_status_telemetry_includes_wf10_and_wf11(self) -> None:
        from unittest import mock

        cfg_mod = _load_wc_module("config", "config.py")
        _load_wc_module("job_runner", "job_runner.py")
        db_mod = _load_wc_module("test_wc_db_wf10_11", "db_client.py")
        settings = cfg_mod.get_settings()

        seen_sqls: list[str] = []

        def _fake_psql(_settings: object, sql: str) -> dict[str, object]:
            seen_sqls.append(sql)
            if "global_risk_snapshot_log" in sql:
                return {"wf10_last_sync": "12-22 14:30", "wf10_regime": "NORMAL"}
            return {"wf01_total_bars": 100, "wf11_last_review": "12-22 14:00", "wf11_active_symbols": 4}

        with mock.patch.object(db_mod, "run_psql_json", side_effect=_fake_psql):
            data = db_mod.fetch_n8n_and_strategies(settings)
        self.assertIn("wf10_last_sync", data)
        self.assertIn("wf10_regime", data)
        self.assertIn("wf11_last_review", data)
        self.assertIn("wf11_active_symbols", data)
        self.assertTrue(any("WF-11" in s for s in seen_sqls))

    def test_manual_aaia_domains_match_audit_runner_source(self) -> None:
        manual = (REPO_ROOT / "Quant_Team_全链路流程步骤与决策原理机制手册.md").read_text(encoding="utf-8")
        self.assertIn("A3 审计中被标红复盘", manual)
        self.assertIn("A3 三道防线独立性与有效挑战", manual)
        self.assertIn("A4 IS/OOS 隔离与门禁防跳关", manual)
        self.assertIn("A5 HITL 人机回环签字闭环", manual)
        self.assertIn("A6 输入快照与思维链（CoT）留痕完整度", manual)
        self.assertIn("A7 基础模型供应链统计与漂移监测", manual)
        self.assertNotIn("A3 模型供应链完整性", manual)

    def test_v4_risk_control_plane_backend_and_frontend_contracts(self) -> None:
        from unittest import mock

        cfg_mod = _load_wc_module("config", "config.py")
        jr = _load_wc_module("job_runner", "job_runner.py")
        db_mod = _load_wc_module("test_wc_db_v4", "db_client.py")

        # 1. CISA 脱敏覆盖新增 FRM_API_TOKEN 及新 DB 函数异常处理
        self.assertNotIn("frm_write_secret_888", jr.redact_line("FRM_API_TOKEN=frm_write_secret_888"))
        settings = cfg_mod.get_settings()
        with mock.patch.object(db_mod, "run_psql_json", side_effect=RuntimeError("PGPASSWORD=pg_leak_v4 fail")):
            r_snaps = db_mod.fetch_risk_model_snapshots(settings)
            r_vert = db_mod.fetch_risk_vertex_history(settings, "SPY")
        self.assertNotIn("pg_leak_v4", r_snaps.get("error", ""))
        self.assertNotIn("pg_leak_v4", r_vert.get("error", ""))
        with self.assertRaises(ValueError):
            db_mod.fetch_risk_vertex_history(settings, "SPY; DROP TABLE x")

        # 2. 后端包含 V4.0 全套 /api/risk-model/* 接口
        main_src = (APP_DIR / "main.py").read_text(encoding="utf-8")
        for route in (
            "/api/risk-model/terminal",
            "/api/risk-model/seats",
            "/api/risk-model/seat/{seat_name}",
            "/api/risk-model/snapshots",
            "/api/risk-model/snapshots/diff",
            "/api/risk-model/vertex/{symbol}/history",
            "/api/risk-model/credit/{symbol}",
            "/api/risk-model/portfolio/analyze",
            "/api/jobs/frm_upstream_sync",
        ):
            self.assertIn(route, main_src, f"缺少 V4.0 后端路由: {route}")

        # 3. 前端包含 7 大子面板、8 KPI 容器、原生 <dialog>、登录 <form>、v=4.0 且修复已知 Bug
        html = (APP_DIR / "static" / "index.html").read_text(encoding="utf-8")
        risk_js = (APP_DIR / "static" / "risk_module.js").read_text(encoding="utf-8")
        app_js = (APP_DIR / "static" / "app.js").read_text(encoding="utf-8")

        for panel_id in (
            'id="frm-panel-TAIL"',
            'id="frm-panel-CONTAGION"',
            'id="frm-panel-CREDIT"',
            'id="frm-panel-SANDBOX"',
            'id="frm-panel-HISTORY"',
            'id="frm-panel-SEATS"',
            'id="frm-panel-SECURITY"',
        ):
            self.assertIn(panel_id, html, f"缺少风险模块子面板: {panel_id}")

        self.assertIn('id="frm-kpi-grid-8"', html)
        self.assertIn('id="overview-l0-card"', html)
        self.assertIn('id="risk-detail-dialog"', html)
        self.assertIn('id="sr26-models-dialog"', html)
        self.assertIn('id="login-form"', html)
        self.assertIn('styles.css?v=4.3', html)
        self.assertIn('risk_module.js?v=4.3', html)
        self.assertIn('app.js?v=4.3', html)
        self.assertIn("GZipMiddleware", main_src)
        self.assertIn("/api/risk-model/models", main_src)
        self.assertIn("no-store, no-cache, must-revalidate", main_src, "首页 HTML 必须禁用启发式缓存防止发版后继续命中旧版")
        css = (APP_DIR / "static" / "styles.css").read_text(encoding="utf-8")
        self.assertIn("[hidden]", css)
        self.assertIn("minmax(0, 1fr)", css)
        self.assertNotIn('preserveAspectRatio="none"', html, "SVG 禁止使用 preserveAspectRatio=none 压扁变形")
        self.assertNotIn('r.stress_slope_5d >= 0 ? "+" : ""', app_js, "旧版 null>=0 显示 +-- 的 Bug 必须清除")
        self.assertIn("window.RiskControlModule", risk_js)
        self.assertIn("window.QuantConsoleHost", app_js)
        self.assertNotIn("parents[3]", main_src, "容器内 /app/main.py 深度不足 3 层，严禁硬索引 parents[3]")


if __name__ == "__main__":
    unittest.main()
