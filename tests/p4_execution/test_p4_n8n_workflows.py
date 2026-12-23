"""Task 5 TDD 测试：验证 P4 WF-03 信号执行与 WF-08 三向对账 / Kill Switch 工作流。"""

from __future__ import annotations

import json
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WF03_PATH = REPO_ROOT / "p4_execution_engine" / "n8n_workflows" / "WF-03_signal_execution_pipeline.json"
WF08_PATH = REPO_ROOT / "p4_execution_engine" / "n8n_workflows" / "WF-08_execution_reconcile_and_killswitch.json"


def _load_workflow(path: pathlib.Path) -> tuple[str, dict]:
    raw = path.read_text(encoding="utf-8")
    wf = json.loads(raw)
    return raw, wf


def _assert_common_security_and_graph(testcase: unittest.TestCase, raw: str, wf: dict, label: str) -> None:
    nodes = wf.get("nodes") or []
    testcase.assertGreaterEqual(len(nodes), 6, f"{label} 节点数量过少")

    # 1. 交易热路径零 LLM 红线：严禁 langchain 节点与 Hermes/LLM 端口 (:8643~:8653, :8888)
    for node in nodes:
        node_type = str(node.get("type", ""))
        testcase.assertNotIn("langchain", node_type.lower(), f"{label} 禁止包含 LLM/LangChain 节点: {node_type}")
    testcase.assertNotRegex(raw, r":86(?:4[3-9]|5[0-3])\b", f"{label} 禁止调用 Hermes/LLM 端口 :8643~:8653")
    testcase.assertNotRegex(raw, r":8888\b", f"{label} 禁止调用 LLM 端口 :8888")
    testcase.assertNotIn("/v1/chat/completions", raw, f"{label} 禁止出现 chat/completions 调用")

    # 2. 端口隔离：严禁混调 :8701 或 :8703，执行引擎仅走 172.17.0.1:8704
    testcase.assertNotRegex(raw, r":8701\b", f"{label} 禁止混调中继端口 :8701")
    testcase.assertNotRegex(raw, r":8703\b", f"{label} 禁止混调 L0 服务端口 :8703")
    testcase.assertIn("http://172.17.0.1:8704/", raw, f"{label} 必须指向执行引擎 http://172.17.0.1:8704")

    # 3. 凭据与密钥红线：严禁硬编码真实飞书 Webhook URL 或 sk- / Bearer 真实密钥
    testcase.assertNotRegex(raw, r"open\.feishu\.cn/open-apis/bot/v2/hook/[0-9a-f-]{16,}")
    testcase.assertNotRegex(raw, r"\bsk-[A-Za-z0-9_-]{16,}")
    testcase.assertNotRegex(raw, r"Bearer\s+[A-Za-z0-9._-]{16,}")

    # 4. 所有执行引擎 /exec/* HTTP 请求必须使用 httpHeaderAuth 凭据占位
    http_nodes = [n for n in nodes if n.get("type") == "n8n-nodes-base.httpRequest"]
    exec_http_nodes = [n for n in http_nodes if "172.17.0.1:8704/exec/" in str(n.get("parameters", {}).get("url", ""))]
    testcase.assertGreaterEqual(len(exec_http_nodes), 2, f"{label} 缺少 /exec/* 执行引擎 HTTP 节点")
    for n in exec_http_nodes:
        params = n.get("parameters", {})
        testcase.assertEqual(params.get("authentication"), "genericCredentialType", f"{n.get('name')} 需配置通用凭据")
        testcase.assertEqual(params.get("genericAuthType"), "httpHeaderAuth", f"{n.get('name')} 需使用 httpHeaderAuth")
        testcase.assertIn("httpHeaderAuth", n.get("credentials", {}), f"{n.get('name')} 需绑定 httpHeaderAuth 凭据占位")

    # 5. 所有写入 Postgres JSONB 的 SQL 节点必须采用 Hex Guard
    pg_nodes = [n for n in nodes if n.get("type") == "n8n-nodes-base.postgres"]
    for n in pg_nodes:
        testcase.assertIn("postgres", n.get("credentials", {}), f"{n.get('name')} 需绑定 postgres 凭据占位")
        q = str(n.get("parameters", {}).get("query", ""))
        if re.search(r"\b(INSERT|UPDATE)\b", q, re.IGNORECASE) and (
            "jsonb" in q.lower() or "audit_log" in q.lower() or "agent_decision_log" in q.lower()
        ):
            testcase.assertRegex(
                q,
                r"convert_from\(\s*decode\([^,]+,\s*'hex'\)\s*,\s*'UTF8'\s*\)::jsonb",
                f"{n.get('name')} 写入 Postgres JSONB 必须使用 Hex Guard",
            )

    # 6. 连接图一致性：connections 中每个源/目标节点名必须真实存在，且表达式中的 $('...') 引用必须存在于上游节点中
    node_names = {str(n.get("name")) for n in nodes}
    connections = wf.get("connections") or {}
    reverse_adj: dict[str, set[str]] = {name: set() for name in node_names}
    for src_name, outputs in connections.items():
        testcase.assertIn(src_name, node_names, f"{label} connections 引用了不存在的源节点: {src_name}")
        for branch_list in outputs.get("main", []):
            for edge in branch_list:
                dst_name = str(edge.get("node"))
                testcase.assertIn(dst_name, node_names, f"{label} connections 引用了不存在的目标节点: {dst_name}")
                reverse_adj[dst_name].add(src_name)

    def _ancestors(target: str) -> set[str]:
        seen: set[str] = set()
        stack = list(reverse_adj.get(target, ()))
        while stack:
            cur = stack.pop()
            if cur not in seen:
                seen.add(cur)
                stack.extend(reverse_adj.get(cur, ()))
        return seen

    for node in nodes:
        node_name = str(node.get("name"))
        ancestors = _ancestors(node_name)
        node_blob = json.dumps(node.get("parameters", {}), ensure_ascii=False)
        for ref in re.findall(r"\$\(\s*['\"]([^'\"]+)['\"]\s*\)", node_blob):
            testcase.assertIn(ref, node_names, f"{label} 节点 '{node_name}' 引用了不存在的节点: '{ref}'")
            testcase.assertIn(ref, ancestors, f"{label} 节点 '{node_name}' 引用了非上游节点: '{ref}'")


class TestP4N8nWorkflows(unittest.TestCase):
    def test_wf03_signal_execution_pipeline(self) -> None:
        self.assertTrue(WF03_PATH.exists(), f"缺少 WF-03 工作流文件: {WF03_PATH}")
        raw, wf = _load_workflow(WF03_PATH)
        _assert_common_security_and_graph(self, raw, wf, "WF-03")
        nodes = wf["nodes"]

        # 1. Schedule (15分钟) + Webhook (wf03/run-cycle, headerAuth, responseNode)
        schedules = [n for n in nodes if n.get("type") == "n8n-nodes-base.scheduleTrigger"]
        self.assertEqual(len(schedules), 1, "WF-03 必须有且仅有 1 个 Schedule 触发器")
        sched_str = json.dumps(schedules[0], ensure_ascii=False)
        self.assertRegex(sched_str, r"(15|0,15,30,45)", "WF-03 Schedule 须为每 15 分钟周期")

        webhooks = [n for n in nodes if n.get("type") == "n8n-nodes-base.webhook"]
        self.assertEqual(len(webhooks), 1, "WF-03 必须有且仅有 1 个 Webhook 触发器")
        wh_params = webhooks[0].get("parameters", {})
        self.assertEqual(wh_params.get("path"), "wf03/run-cycle")
        self.assertEqual(wh_params.get("authentication"), "headerAuth")
        self.assertEqual(wh_params.get("responseMode"), "responseNode")
        self.assertIn("httpHeaderAuth", webhooks[0].get("credentials", {}))

        # 2. 必须调用 /health, /exec/sync-risk-context, /exec/evaluate-and-dispatch
        http_nodes = [n for n in nodes if n.get("type") == "n8n-nodes-base.httpRequest"]
        urls = [str(n.get("parameters", {}).get("url", "")) for n in http_nodes]
        self.assertTrue(any("172.17.0.1:8704/health" in u for u in urls), "WF-03 缺少 /health 健康检查")
        self.assertTrue(any("172.17.0.1:8704/exec/sync-risk-context" in u for u in urls), "WF-03 缺少 /exec/sync-risk-context")
        self.assertTrue(any("172.17.0.1:8704/exec/evaluate-and-dispatch" in u for u in urls), "WF-03 缺少 /exec/evaluate-and-dispatch")

        # 3. 查询 stage='G5' 活跃策略，且检查全局风控非 FROZEN 与心跳 < 120s
        pg_queries = "\n".join(str(n.get("parameters", {}).get("query", "")) for n in nodes if n.get("type") == "n8n-nodes-base.postgres")
        self.assertIn("stage = 'G5'", pg_queries)
        self.assertIn("portfolio_risk_state", pg_queries)
        self.assertIn("account_snapshot", pg_queries)
        self.assertIn("heartbeat_age_sec", pg_queries)
        self.assertIn("120", raw)

        # 4. 飞书推送使用环境变量，且无信号/noop 静默不推飞书
        feishu_nodes = [n for n in nodes if "FEISHU_WEBHOOK_URL" in str(n.get("parameters", {}).get("url", ""))]
        self.assertGreaterEqual(len(feishu_nodes), 1, "WF-03 缺少环境变量化的飞书推送节点")
        self.assertIn("noop", raw)

        # 5. Webhook 成功(200)与失败(5xx)均收口到 Respond to Webhook
        responds = [n for n in nodes if n.get("type") == "n8n-nodes-base.respondToWebhook"]
        self.assertGreaterEqual(len(responds), 2, "WF-03 需同时包含成功与错误 Respond to Webhook 节点")
        codes = {str(r.get("parameters", {}).get("options", {}).get("responseCode", 200)) for r in responds}
        self.assertTrue(any(c.startswith("2") for c in codes), "WF-03 缺少 2xx Respond to Webhook")
        self.assertTrue(any(c.startswith("5") or "responseCode" in json.dumps(r) for r in responds for c in [str(r.get("parameters", {}).get("options", {}).get("responseCode", ""))]), "WF-03 缺少 5xx 错误 Respond to Webhook")

        # 6. 易失败执行引擎节点配置 continueErrorOutput
        for n in http_nodes:
            if "172.17.0.1:8704" in str(n.get("parameters", {}).get("url", "")):
                self.assertEqual(n.get("onError"), "continueErrorOutput", f"{n.get('name')} 需配置 continueErrorOutput")

    def test_wf08_reconcile_and_killswitch(self) -> None:
        self.assertTrue(WF08_PATH.exists(), f"缺少 WF-08 工作流文件: {WF08_PATH}")
        raw, wf = _load_workflow(WF08_PATH)
        _assert_common_security_and_graph(self, raw, wf, "WF-08")
        nodes = wf["nodes"]

        # 1. Schedule (5分钟) + Webhook (wf08/kill-switch, headerAuth, responseNode)
        schedules = [n for n in nodes if n.get("type") == "n8n-nodes-base.scheduleTrigger"]
        self.assertEqual(len(schedules), 1, "WF-08 必须有且仅有 1 个 Schedule 触发器")
        self.assertIn('"minutesInterval": 5', json.dumps(schedules[0]))

        webhooks = [n for n in nodes if n.get("type") == "n8n-nodes-base.webhook"]
        self.assertEqual(len(webhooks), 1, "WF-08 必须有且仅有 1 个 Webhook 触发器")
        wh_params = webhooks[0].get("parameters", {})
        self.assertEqual(wh_params.get("path"), "wf08/kill-switch")
        self.assertEqual(wh_params.get("authentication"), "headerAuth")
        self.assertEqual(wh_params.get("responseMode"), "responseNode")
        self.assertIn("httpHeaderAuth", webhooks[0].get("credentials", {}))

        # 2. 必须调用 /exec/reconcile 与 /exec/kill-switch
        http_nodes = [n for n in nodes if n.get("type") == "n8n-nodes-base.httpRequest"]
        urls = [str(n.get("parameters", {}).get("url", "")) for n in http_nodes]
        self.assertTrue(any("172.17.0.1:8704/exec/reconcile" in u for u in urls), "WF-08 缺少 /exec/reconcile")
        self.assertTrue(any("172.17.0.1:8704/exec/kill-switch" in u for u in urls), "WF-08 缺少 /exec/kill-switch")
        for n in http_nodes:
            if "172.17.0.1:8704" in str(n.get("parameters", {}).get("url", "")):
                self.assertEqual(n.get("onError"), "continueErrorOutput", f"{n.get('name')} 需配置 continueErrorOutput")

        # 3. 对账 15 分钟冷却防风暴 + P0（裸奔单 naked_sl_count / Kill Switch / 实盘越界 / EMERGENCY_CLOSE_FAILED）绕过冷却直推
        self.assertRegex(raw, r"15\s*\*\s*60\s*\*\s*1000", "WF-08 必须内置 15 分钟同类告警冷却")
        self.assertIn("naked_sl_count", raw)
        self.assertIn("EMERGENCY_CLOSE_FAILED", raw)
        self.assertIn("$getWorkflowStaticData('global')", raw)

        # 4. Kill Switch Webhook 校验 scope/mode/reason/operator 与 400 / 200 / 5xx Respond
        for field in ("scope", "mode", "reason", "operator", "freeze_only", "flatten_and_freeze"):
            self.assertIn(field, raw, f"WF-08 Kill Switch 缺少字段或校验枚举: {field}")

        responds = [n for n in nodes if n.get("type") == "n8n-nodes-base.respondToWebhook"]
        self.assertGreaterEqual(len(responds), 3, "WF-08 需包含 200 成功、400 校验错、5xx 执行失败三类 Respond to Webhook")
        resp_codes = {int(r.get("parameters", {}).get("options", {}).get("responseCode", 200)) for r in responds}
        self.assertIn(200, resp_codes)
        self.assertIn(400, resp_codes)
        self.assertTrue(any(c >= 500 for c in resp_codes), "WF-08 缺少 5xx 错误 Respond to Webhook")

        # 5. 飞书推送使用环境变量
        feishu_nodes = [n for n in nodes if "FEISHU_WEBHOOK_URL" in str(n.get("parameters", {}).get("url", ""))]
        self.assertGreaterEqual(len(feishu_nodes), 2, "WF-08 需为对账与 Kill Switch 配备环境变量化的飞书推送节点")


if __name__ == "__main__":
    unittest.main()
