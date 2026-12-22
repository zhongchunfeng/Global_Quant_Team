"""Task 5 (及 P3.6/P3.7 合龙) TDD 测试：验证 WF-11 动态选标与 WF-10 L0 全球风险等全量工作流结构与安全约束。"""

from __future__ import annotations

import json
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WF11_PATH = REPO_ROOT / "p3_5_aaia_blackbox" / "n8n_workflows" / "WF-11_universe_admission_review.json"
WF10_L0_PATH = REPO_ROOT / "p3_6_global_risk_layer" / "n8n_workflows" / "WF-10_l0_global_risk_sync.json"
WF04_V3_PATH = REPO_ROOT / "p3_6_global_risk_layer" / "n8n_workflows" / "WF-04_pm_daily_report_v3_l0_risk.json"
WF06_V3_PATH = REPO_ROOT / "p3_6_global_risk_layer" / "n8n_workflows" / "WF-06_ic_committee_review_v3_l0_risk.json"


class TestUniverseN8nWorkflows(unittest.TestCase):
    def test_wf11_structure_security_and_aaia_fail_closed(self) -> None:
        self.assertTrue(WF11_PATH.exists(), f"缺少重编后的 WF-11 工作流文件: {WF11_PATH}")
        raw = WF11_PATH.read_text(encoding="utf-8")
        wf = json.loads(raw)
        nodes = wf.get("nodes") or []
        self.assertGreaterEqual(len(nodes), 9)

        # 1. Webhook 路径正确（已统一重编为 WF-11，消除与 L0 风险同步 WF-10 撞号）
        webhooks = [n for n in nodes if n.get("type") == "n8n-nodes-base.webhook"]
        self.assertEqual(len(webhooks), 1)
        self.assertEqual(webhooks[0]["parameters"]["path"], "wf11/universe-propose")
        self.assertIn("workflow_id: 'WF-11'", raw)
        self.assertNotIn("workflow_id: 'WF-10'", raw)

        # 2. 包含独立调用 :8701/symbols/catalog 复核节点与二防 risk (:8644) 节点
        http_nodes = [n for n in nodes if n.get("type") == "n8n-nodes-base.httpRequest"]
        urls = [str(n["parameters"].get("url", "")) for n in http_nodes]
        self.assertTrue(any(":8701/symbols/catalog" in u for u in urls), "缺少 HK 目录独立复核 HTTP 节点")
        risk_nodes = [n for n in http_nodes if ":8644/v1/chat/completions" in str(n["parameters"].get("url", ""))]
        self.assertEqual(len(risk_nodes), 1, "缺少二防 risk (:8644) 对抗审查节点")
        self.assertGreaterEqual(int(risk_nodes[0]["parameters"].get("options", {}).get("timeout", 0)), 180000)

        # 3. 写入 universe_proposals 与 Fail-Closed 写入 agent_decision_log（Hex 编码防逗号拆参）
        pg_nodes = [n for n in nodes if n.get("type") == "n8n-nodes-base.postgres"]
        queries = [str(n["parameters"].get("query", "")) for n in pg_nodes]
        self.assertTrue(any("INSERT INTO universe_proposals" in q and "decode(" in q for q in queries), "缺少 Hex 写入 universe_proposals 节点")
        aaia_nodes = [n for n in pg_nodes if "INSERT INTO agent_decision_log" in str(n["parameters"].get("query", ""))]
        self.assertEqual(len(aaia_nodes), 1, "缺少 AAIA 黑匣子落库节点")
        self.assertIn("decode(", aaia_nodes[0]["parameters"]["query"])
        # Fail-Closed：不得设置 continueErrorOutput 吞掉黑匣子失败
        self.assertNotEqual(aaia_nodes[0].get("onError"), "continueErrorOutput")

        # 4. 记录 L1_RESEARCH + L2_CHALLENGE 且零真实凭据/飞书真实 hook
        self.assertIn("L1_RESEARCH", raw)
        self.assertIn("L2_CHALLENGE", raw)
        self.assertIn("gemini-4-neon", raw)
        self.assertIn("deepseek-reasoner", raw)
        self.assertNotRegex(raw, r"open\.feishu\.cn/open-apis/bot/v2/hook/[0-9a-f-]{16,}")
        self.assertNotRegex(raw, r"\bsk-[A-Za-z0-9_-]{16,}")
        # 5. 终审回归：Webhook 开启 headerAuth、上限/错误必抛错、retire 校验活跃池、不覆写已终审提案、取最后 veto JSON
        self.assertEqual(webhooks[0]["parameters"].get("authentication"), "headerAuth")
        self.assertIn("verificationErrors.length > 0", raw)
        self.assertIn("activeSet.has(sym)", raw)
        self.assertIn("WHERE universe_proposals.status IN ('pending_risk', 'pending_cio')", raw)
        self.assertIn("matchAll", raw)
        self.assertTrue(any(n.get("type") == "n8n-nodes-base.respondToWebhook" and "error" in str(n.get("id", "")).lower() for n in nodes))

    def test_wf01_v3_merges_dynamic_symbol_registry_and_selfheal(self) -> None:
        wf01_v3 = REPO_ROOT / "p2_n8n_workflows" / "WF-01_market_bars_ingest_v3_dynamic_selfheal.json"
        self.assertTrue(wf01_v3.exists(), f"缺少 WF-01 v3: {wf01_v3}")
        raw = wf01_v3.read_text(encoding="utf-8")
        wf = json.loads(raw)
        nodes = wf.get("nodes") or []
        self.assertIn("symbol_registry", raw)
        self.assertIn("/diagnose", raw)
        self.assertIn("/admin/reconnect-mt5", raw)
        self.assertNotIn("构造双品种双周期任务", raw)
        self.assertGreaterEqual(len(nodes), 11)
        # 终审回归：审计落库走 Hex 防逗号拆参、首 PG 节点带 credentials、HTTP 启用 batching 限流
        audit_nodes = [n for n in nodes if n.get("name") == "写入WF01故障审计"]
        self.assertEqual(len(audit_nodes), 1)
        self.assertIn("decode($1, 'hex')", audit_nodes[0]["parameters"]["query"])
        reg_nodes = [n for n in nodes if n.get("name") == "从symbol_registry读取活跃品种"]
        self.assertIn("postgres", reg_nodes[0].get("credentials", {}))
        fetch_nodes = [n for n in nodes if n.get("name") == "从NUC中继拉取K线"]
        self.assertIn("batching", fetch_nodes[0]["parameters"].get("options", {}))

    def test_wf02_v3_dynamically_reads_symbol_registry_and_blackout_tags(self) -> None:
        wf02_v3 = REPO_ROOT / "p3_5_aaia_blackbox" / "n8n_workflows" / "WF-02_macro_blackout_events_v3_dynamic_aaia.json"
        self.assertTrue(wf02_v3.exists(), f"缺少 WF-02 v3: {wf02_v3}")
        raw = wf02_v3.read_text(encoding="utf-8")
        wf = json.loads(raw)
        self.assertIn("symbol_registry", raw)
        self.assertIn("blackout_tags", raw)
        self.assertIn("agent_decision_log", raw)
        self.assertNotIn("针对 XAUUSD-ECN 与 NAS100. 的高危财经事件", raw)
        # 终审回归：blackout_events 写入改用 Hex 防事件名含逗号拆参，且前置校验 end_ts > start_ts
        upsert_nodes = [n for n in wf["nodes"] if n.get("name") == "写入blackout_events"]
        self.assertEqual(len(upsert_nodes), 1)
        self.assertIn("decode($1, 'hex')", upsert_nodes[0]["parameters"]["query"])
        self.assertIn("Date.parse", raw)

    def test_wf09_resolves_mac_gemini_neon_and_blocks_alias_pollution(self) -> None:
        wf09 = REPO_ROOT / "p3_5_aaia_blackbox" / "n8n_workflows" / "WF-09_mac_queue_dispatcher_v2_aaia.json"
        raw = wf09.read_text(encoding="utf-8")
        _wf = json.loads(raw)
        self.assertIn("google-oauth", raw)
        self.assertIn("gemini-4-neon", raw)
        self.assertNotIn("model_provider: 'omlx-local'", raw)

    def test_p36_wf10_and_v3_workflows_security_and_structure(self) -> None:
        for path in (WF10_L0_PATH, WF04_V3_PATH, WF06_V3_PATH):
            self.assertTrue(path.exists(), f"缺少 P3.6 工作流文件: {path}")
            raw = path.read_text(encoding="utf-8")
            _wf = json.loads(raw)
            self.assertIn(":8703/api/v1/quant-team/", raw)
            self.assertNotRegex(raw, r"open\.feishu\.cn/open-apis/bot/v2/hook/[0-9a-f-]{16,}")
            self.assertNotRegex(raw, r"\bsk-[A-Za-z0-9_-]{16,}")
        self.assertIn("global_risk_regime_history", WF10_L0_PATH.read_text(encoding="utf-8"))
        self.assertIn("cro-brief", WF06_V3_PATH.read_text(encoding="utf-8"))
        self.assertIn("cro-brief", WF04_V3_PATH.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
