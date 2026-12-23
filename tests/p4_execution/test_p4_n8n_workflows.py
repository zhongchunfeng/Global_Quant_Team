"""Task 5 TDD 测试：验证 P4 WF-03 信号执行与 WF-08 三向对账 / Kill Switch 工作流。"""

from __future__ import annotations

import json
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WF03_PATH = REPO_ROOT / "p4_execution_engine" / "n8n_workflows" / "WF-03_signal_execution_pipeline.json"
WF08_PATH = REPO_ROOT / "p4_execution_engine" / "n8n_workflows" / "WF-08_execution_reconcile_and_killswitch.json"
FEISHU_PLACEHOLDER = "https://open.feishu.cn/open-apis/bot/v2/hook/REPLACE_WITH_YOUR_FEISHU_WEBHOOK"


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

    # 3. 凭据与密钥红线：严禁硬编码真实飞书 Webhook URL 或 sk- / Bearer 真实密钥，且禁依赖 $env.FEISHU_WEBHOOK_URL
    testcase.assertFalse("$env.FEISHU_WEBHOOK_URL" in raw, f"{label} 禁止依赖 $env.FEISHU_WEBHOOK_URL")
    testcase.assertNotRegex(raw, r"open\.feishu\.cn/open-apis/bot/v2/hook/[0-9a-f-]{16,}")
    testcase.assertNotRegex(raw, r"\bsk-[A-Za-z0-9_-]{16,}")
    testcase.assertNotRegex(raw, r"Bearer\s+[A-Za-z0-9._-]{16,}")

    # 4. 所有执行引擎 :8704 HTTP 请求必须配置 continueErrorOutput；/exec/* 请求必须使用 httpHeaderAuth 凭据占位
    http_nodes = [n for n in nodes if n.get("type") == "n8n-nodes-base.httpRequest"]
    engine_http_nodes = [n for n in http_nodes if "172.17.0.1:8704" in str(n.get("parameters", {}).get("url", ""))]
    testcase.assertGreaterEqual(len(engine_http_nodes), 2, f"{label} 缺少 172.17.0.1:8704 HTTP 节点")
    for n in engine_http_nodes:
        testcase.assertEqual(n.get("onError"), "continueErrorOutput", f"{label} '{n.get('name')}' 必须配置 continueErrorOutput")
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

    # 6. 连接图一致性：connections 中每个源/目标节点名必须真实存在，且所有 continueErrorOutput 必有非空 main[1] 出边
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

    for node in nodes:
        if node.get("onError") == "continueErrorOutput":
            n_name = str(node.get("name"))
            main_branches = (connections.get(n_name) or {}).get("main") or []
            testcase.assertGreaterEqual(len(main_branches), 2, f"{label} '{n_name}' 启用 continueErrorOutput 但缺少 main[1] 出边")
            testcase.assertGreaterEqual(len(main_branches[1]), 1, f"{label} '{n_name}' 的 main[1] 错误出边为空")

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
        connections = wf["connections"]

        # 1. Schedule (15分钟) + Webhook (wf03/run-cycle, 独立 headerAuth, responseNode)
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
        self.assertEqual(
            webhooks[0].get("credentials", {}).get("httpHeaderAuth", {}).get("id"),
            "WF03_WEBHOOK_HEADER_AUTH_ID",
            "WF-03 Webhook 必须使用独立最小特权凭据 WF03_WEBHOOK_HEADER_AUTH_ID",
        )

        # 2. 必须调用 /health, /exec/sync-risk-context, /exec/evaluate-and-dispatch
        http_nodes = [n for n in nodes if n.get("type") == "n8n-nodes-base.httpRequest"]
        urls = [str(n.get("parameters", {}).get("url", "")) for n in http_nodes]
        self.assertTrue(any("172.17.0.1:8704/health" in u for u in urls), "WF-03 缺少 /health 健康检查")
        sync_nodes = [n for n in http_nodes if "172.17.0.1:8704/exec/sync-risk-context" in str(n.get("parameters", {}).get("url", ""))]
        self.assertEqual(len(sync_nodes), 1, "WF-03 缺少 /exec/sync-risk-context")
        eval_nodes = [n for n in http_nodes if "172.17.0.1:8704/exec/evaluate-and-dispatch" in str(n.get("parameters", {}).get("url", ""))]
        self.assertEqual(len(eval_nodes), 1, "WF-03 缺少 /exec/evaluate-and-dispatch")

        # 2.1 sync-risk-context 必须校验响应体 ok === true（不可只看 HTTP 200）
        sync_out0 = [e["node"] for e in connections[sync_nodes[0]["name"]]["main"][0]]
        self.assertEqual(len(sync_out0), 1)
        sync_gate_node = next(n for n in nodes if n["name"] == sync_out0[0])
        self.assertEqual(sync_gate_node["type"], "n8n-nodes-base.if", "sync-risk-context 后必须接 IF 节点校验 ok === true")
        self.assertIn(".ok", json.dumps(sync_gate_node["parameters"], ensure_ascii=False))
        sync_gate_branches = connections[sync_gate_node["name"]]["main"]
        self.assertEqual(len(sync_gate_branches), 2)
        self.assertIn("构造WF03异常审计载荷", [e["node"] for e in sync_gate_branches[1]])

        # 2.2 evaluate-and-dispatch 必须启用 neverError + fullResponse，并通过循环/单汇总消除双 Respond 竞态
        eval_resp_opts = eval_nodes[0].get("parameters", {}).get("options", {}).get("response", {}).get("response", {})
        self.assertTrue(eval_resp_opts.get("neverError"), "evaluate-and-dispatch 须启用 neverError: true")
        self.assertTrue(eval_resp_opts.get("fullResponse"), "evaluate-and-dispatch 须启用 fullResponse: true")
        eval_out0 = [e["node"] for e in connections[eval_nodes[0]["name"]]["main"][0]]
        eval_out1 = [e["node"] for e in connections[eval_nodes[0]["name"]]["main"][1]]
        self.assertNotIn("构造WF03异常审计载荷", eval_out1, "evaluate-and-dispatch 的 main[1] 禁止绕开汇总直接抢占 Respond")
        split_loops = [n for n in nodes if n.get("type") == "n8n-nodes-base.splitInBatches"]
        self.assertEqual(len(split_loops), 1, "WF-03 需使用 Loop Over Items (splitInBatches) 单汇总逐策略绑定 strategy_id")
        self.assertEqual(len(eval_out0), 1)
        loop_node = split_loops[0]
        loop_name = loop_node["name"]
        loop_branches = connections[loop_name]["main"]
        self.assertEqual(len(loop_branches), 2, "splitInBatches 必须同时连接 main[0] (done) 与 main[1] (loop)")
        self.assertEqual([e["node"] for e in loop_branches[0]], ["汇总执行结果与飞书静默判定"], "splitInBatches main[0] (done) 必须指向汇总节点")
        self.assertEqual([e["node"] for e in loop_branches[1]], [eval_nodes[0]["name"]], "splitInBatches main[1] (loop) 必须指向下单节点")
        for norm_name in (eval_out0[0], eval_out1[0]):
            norm_node = next(n for n in nodes if n["name"] == norm_name)
            norm_code = str(norm_node.get("parameters", {}).get("jsCode", ""))
            self.assertIn(".first(1)", norm_code, f"循环体标准化节点 '{norm_name}' 必须使用 .first(1) 读取 splitInBatches loop 分支")
            norm_out = [e["node"] for e in connections[norm_name]["main"][0]]
            self.assertIn(loop_name, norm_out, f"循环体标准化节点 '{norm_name}' 必须回流至 '{loop_name}'")
        summary_node = next(n for n in nodes if n["name"] == "汇总执行结果与飞书静默判定")
        self.assertFalse(summary_node.get("executeOnce", False), "汇总 Code 节点禁止设置 executeOnce: true 以免截断多策略输入")

        # 3. 查询 stage='G5' 活跃策略，且检查全局风控非 FROZEN 与心跳 < 120s
        pg_queries = "\n".join(str(n.get("parameters", {}).get("query", "")) for n in nodes if n.get("type") == "n8n-nodes-base.postgres")
        self.assertIn("stage = 'G5'", pg_queries)
        self.assertIn("portfolio_risk_state", pg_queries)
        self.assertIn("account_snapshot", pg_queries)
        self.assertIn("heartbeat_age_sec", pg_queries)
        self.assertIn("120", raw)

        # 4. 飞书推送使用标准占位符，且无信号/noop 静默不推飞书
        feishu_nodes = [n for n in http_nodes if FEISHU_PLACEHOLDER == str(n.get("parameters", {}).get("url", ""))]
        self.assertGreaterEqual(len(feishu_nodes), 2, "WF-03 飞书推送节点须使用标准占位 URL")
        self.assertIn("noop", raw)

        # 5. Webhook 成功与失败均收口到 Respond to Webhook
        responds = [n for n in nodes if n.get("type") == "n8n-nodes-base.respondToWebhook"]
        self.assertGreaterEqual(len(responds), 3, "WF-03 需包含执行汇总、空策略及前置异常 Respond to Webhook 节点")
        resp_codes_json = json.dumps([r.get("parameters", {}).get("options", {}).get("responseCode", 200) for r in responds])
        self.assertIn("502", resp_codes_json)

    def test_wf08_reconcile_and_killswitch(self) -> None:
        self.assertTrue(WF08_PATH.exists(), f"缺少 WF-08 工作流文件: {WF08_PATH}")
        raw, wf = _load_workflow(WF08_PATH)
        _assert_common_security_and_graph(self, raw, wf, "WF-08")
        nodes = wf["nodes"]

        # 1. Schedule (5分钟) + Webhook (wf08/kill-switch, 独立 headerAuth, responseNode)
        schedules = [n for n in nodes if n.get("type") == "n8n-nodes-base.scheduleTrigger"]
        self.assertEqual(len(schedules), 1, "WF-08 必须有且仅有 1 个 Schedule 触发器")
        self.assertIn('"minutesInterval": 5', json.dumps(schedules[0]))

        webhooks = [n for n in nodes if n.get("type") == "n8n-nodes-base.webhook"]
        self.assertEqual(len(webhooks), 1, "WF-08 必须有且仅有 1 个 Webhook 触发器")
        wh_params = webhooks[0].get("parameters", {})
        self.assertEqual(wh_params.get("path"), "wf08/kill-switch")
        self.assertEqual(wh_params.get("authentication"), "headerAuth")
        self.assertEqual(wh_params.get("responseMode"), "responseNode")
        self.assertEqual(
            webhooks[0].get("credentials", {}).get("httpHeaderAuth", {}).get("id"),
            "WF08_KS_WEBHOOK_HEADER_AUTH_ID",
            "WF-08 Webhook 必须使用独立高危凭据 WF08_KS_WEBHOOK_HEADER_AUTH_ID",
        )

        # 1.1 WF-03 与 WF-08 入站凭据 ID 必须严格隔离
        wf03_raw = WF03_PATH.read_text(encoding="utf-8") if WF03_PATH.exists() else "{}"
        wf03_wh = [n for n in json.loads(wf03_raw).get("nodes", []) if n.get("type") == "n8n-nodes-base.webhook"]
        if wf03_wh:
            self.assertNotEqual(
                wf03_wh[0].get("credentials", {}).get("httpHeaderAuth", {}).get("id"),
                webhooks[0].get("credentials", {}).get("httpHeaderAuth", {}).get("id"),
                "WF-03 与 WF-08 Webhook 凭据 ID 必须隔离",
            )

        # 2. 必须调用 /exec/reconcile 与 /exec/kill-switch
        http_nodes = [n for n in nodes if n.get("type") == "n8n-nodes-base.httpRequest"]
        urls = [str(n.get("parameters", {}).get("url", "")) for n in http_nodes]
        self.assertTrue(any("172.17.0.1:8704/exec/reconcile" in u for u in urls), "WF-08 缺少 /exec/reconcile")
        self.assertTrue(any("172.17.0.1:8704/exec/kill-switch" in u for u in urls), "WF-08 缺少 /exec/kill-switch")
        reconcile_node = next(n for n in http_nodes if "172.17.0.1:8704/exec/reconcile" in str(n.get("parameters", {}).get("url", "")))
        self.assertFalse(reconcile_node.get("retryOnFail", False), "WF-08 有副作用 /exec/reconcile 严禁开启 retryOnFail")

        # 3. 对账 15 分钟冷却防风暴 + 校验 r.ok === true + P0 对齐真实字段 + 稳定冷却键
        self.assertRegex(raw, r"15\s*\*\s*60\s*\*\s*1000", "WF-08 必须内置 15 分钟同类告警冷却")
        self.assertIn("naked_sl_count", raw)
        self.assertIn("EMERGENCY_CLOSE_FAILED", raw)
        self.assertIn("$getWorkflowStaticData('global')", raw)

        classify_node = next(n for n in nodes if n.get("name") == "对账结果分级与15分钟冷却判定")
        classify_code = str(classify_node.get("parameters", {}).get("jsCode", ""))
        self.assertIn("r.ok === true", classify_code, "WF-08 必须显式校验 r.ok === true，防止 ok=false 误报 RECOVERY")
        self.assertIn("WARN:reconcile_not_ok", classify_code)
        self.assertNotIn("WARN:drift=${", classify_code, "WARN 冷却键禁止拼入动态计数防止抖动击穿冷却")
        self.assertNotIn("LIVE_ACCOUNT_BREACH", classify_code, "应剔除与后端不匹配的死代码正则")

        err_cd_node = next(n for n in nodes if n.get("name") == "对账接口异常冷却判定")
        err_cd_code = str(err_cd_node.get("parameters", {}).get("jsCode", ""))
        self.assertNotIn("errMsg.slice", err_cd_code.split("errKey")[1].split("\n")[0], "HTTP 故障冷却键禁止拼入动态错误文案")

        # 4. Kill Switch Webhook 校验 scope/mode/reason/operator 与 400 / 200 / 5xx Respond
        for field in ("scope", "mode", "reason", "operator", "freeze_only", "flatten_and_freeze"):
            self.assertIn(field, raw, f"WF-08 Kill Switch 缺少字段或校验枚举: {field}")

        responds = [n for n in nodes if n.get("type") == "n8n-nodes-base.respondToWebhook"]
        self.assertGreaterEqual(len(responds), 3, "WF-08 需包含 200 成功、400 校验错、5xx 执行失败三类 Respond to Webhook")
        resp_codes = {int(r.get("parameters", {}).get("options", {}).get("responseCode", 200)) for r in responds}
        self.assertIn(200, resp_codes)
        self.assertIn(400, resp_codes)
        self.assertTrue(any(c >= 500 for c in resp_codes), "WF-08 缺少 5xx 错误 Respond to Webhook")

        # 5. 飞书推送使用标准占位符
        feishu_nodes = [n for n in http_nodes if FEISHU_PLACEHOLDER == str(n.get("parameters", {}).get("url", ""))]
        self.assertGreaterEqual(len(feishu_nodes), 4, "WF-08 飞书推送节点须全部使用标准占位 URL")


if __name__ == "__main__":
    unittest.main()
