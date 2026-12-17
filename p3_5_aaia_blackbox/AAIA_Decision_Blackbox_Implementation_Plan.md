---
title: "P3.5 Implementation Plan：基于 ISACA AAIA 框架的 agent_decision_log 决策黑匣子与自动化审计体系"
type: synthesis
tags: [AAIA, CISA, 量化交易, 审计黑匣子, PostgreSQL, n8n, 可解释性AI, 实施计划]
sources:
  - wiki/concepts/AAIA.md
  - wiki/concepts/AAIA_Audit_Mental_Models.md
  - wiki/concepts/AAIA_Evidence_Severity.md
  - wiki/concepts/AI_Model_Audit_Evidence.md
last_updated: 2026-12-09
---

# P3.5 Implementation Plan：基于 AAIA 框架的 `agent_decision_log` 决策黑匣子与自动化审计体系

> **阶段定位**：在进入 P4（模拟盘实弹下单）之前，补齐多智能体量化团队的最后一块合规拼图——将所有 LLM 角色的**输入上下文快照、思维链（`reasoning_content`）、最终回复、结构化表决与模型供应链元数据**沉淀为防篡改、哈希链保护、可 100% 历史重放的 **AAIA 审计黑匣子**，并配套自动化 AAIA 审计底稿生成器。

---

## 一、ISACA AAIA 框架精准映射设计

严格对照知识库 [[AAIA_Audit_Mental_Models]]、[[AAIA_Evidence_Severity]] 与 [[AI_Model_Audit_Evidence]]，不搞形式主义堆砌，每一项字段都对应一条真实审计控制目标：

| AAIA 核心框架要素 | 在本量化系统的工程落地点 | 解决的现存审计缺口 |
| :--- | :--- | :--- |
| **思维模型 2：从“看结果”转向“问过程”** | 单条记录同时固化 `input_snapshot`（精确 Prompt + 数据快照）+ `input_sha256` + `reasoning_text`（`reasoning_content`）+ `output_text` + `verdict` | 解决当前 `WF-04`/`WF-06` 丢失输入快照与 DeepSeek Reasoner 思考链、7 天后 n8n 日志被删无法重放的问题 |
| **思维模型 4：基础模型供应链与基因遗传控制** | 强制记录 `model_provider`、`model_id`、`temperature`、`token_usage`、`latency_ms` | 切换模型（如 `Qwen4-35B-A3B-4bit` / `gemini-4-carbon`）后，可量化审计不同基座的否决率、延迟与异常漂移 |
| **思维模型 5：人机回环（HITL）授权分级** | 引入 `hitl_required`、`hitl_status` 字段；人类 CIO 终审时以 `actor='human_cio'` 追加不可变签字记录 | 物理证明无任何策略绕过人类 CIO 拍板直冲 G5/实盘 |
| **思维模型 6：三道防线独立验证与“有效挑战”** | 标注 `defense_line`（`L1_RESEARCH` / `L2_CHALLENGE` / `L3_AUDIT` / `HITL_ADVISORY` / `HITL_HUMAN`），用 `trace_id` 串联同一次评审全链，记录 `veto_flag` 与 `challenge_count` | 杜绝二防沦为橡皮图章；每次重审追加新 `trace_id`，彻底根除 `gate_artifact` `DO UPDATE` 覆写旧 G4 纪要的隐患 |
| **证据可信度层级（Tier 1 ~ Tier 5）** | 显式标注 `evidence_tier`（`TIER_1_REEXEC` / `TIER_2_EXTERNAL` / `TIER_3_SYSTEM_LOG` / `TIER_4_AGENT_REPORT`），并与 `oos_eval_log`（Tier 1）三角互证 | 审计报告严格区分“客观确定性重算”与“大模型主观陈述”的证据力 |
| **防篡改取证基线（CISA）** | 数据库层 `REVOKE UPDATE, DELETE, TRUNCATE` + PG16 原生 `sha256()` **防篡改哈希链（`prev_hash` → `record_hash`）** | 连具备高权限的异常误操作/暗改历史行都能被审计器 1 秒验出断链 |

---

## 二、核心表结构与哈希链架构（KISS 单表设计）

在 `quant_ops` 数据库中仅新增 **1 张核心只追加表 `agent_decision_log`**（天然自动纳入现有 P2 的 4TB 每日备份 + Synology NAS 每周归档，零额外运维负担）：

```mermaid
flowchart LR
    WF["n8n 工作流<br/>WF-02 / WF-04 / WF-06 / WF-09<br/>(未来 P4 WF-03)"] -->|"Hex 编码防逗号拆参<br/>仅传 messages/reasoning/output/usage<br/>严禁含任何 Header/Key"| INS["INSERT INTO agent_decision_log"]
    INS --> TRG["PG16 BEFORE INSERT 触发器<br/>pg_advisory_xact_lock 串行防分叉<br/>原生 sha256() 计算 prev_hash → record_hash"]
    TRG --> TBL[("agent_decision_log<br/>只追加不可篡改<br/>REVOKE UPDATE/DELETE/TRUNCATE")]
    TBL --> AUD["03_aaia_audit_runner.py<br/>7 域自动化 AAIA 合规审计器"]
    OOS[("oos_eval_log (Tier 1)")] --> AUD
    AL[("audit_log / gate_artifact")] --> AUD
    AUD --> RPT["AAIA 审计工作底稿<br/>(Critical/High/Medium/Low 分级报告)"]
    TBL --> EXP["04_explain_decision.py<br/>人类问询决策溯源收集器 (Task 5)"]
    OOS --> EXP
    AL --> EXP
    CTX[("strategy / research_queue<br/>blackout_events")] --> EXP
    EXP --> DOS["决策溯源卷宗 (MD + JSON)<br/>时间线 × 角色 × 证据等级 × 哈希验真"]
```

### `agent_decision_log` 字段契约
- **主键与链路定位**：`id BIGSERIAL PRIMARY KEY`、`ts TIMESTAMPTZ NOT NULL DEFAULT now()`、`trace_id TEXT NOT NULL`（一次完整评审/任务的全局追踪 ID）、`workflow_id TEXT NOT NULL`（`WF-02`/`WF-04`/`WF-06`/`WF-09`/`HITL`）、`ref_id TEXT NOT NULL`（关联的 `strategy_id`/`job_id`/`intent_id` 或日期键）。
- **AAIA 治理标签**：`actor TEXT NOT NULL`（角色名或 `human_cio`）、`defense_line TEXT NOT NULL`（`L1_RESEARCH`/`L2_CHALLENGE`/`L3_AUDIT`/`HITL_ADVISORY`/`HITL_HUMAN`）、`evidence_tier TEXT NOT NULL`（`TIER_1_REEXEC`/`TIER_2_EXTERNAL`/`TIER_3_SYSTEM_LOG`/`TIER_4_AGENT_REPORT`）。
- **供应链元数据**：`model_provider TEXT NOT NULL`、`model_id TEXT NOT NULL`、`temperature NUMERIC`、`latency_ms INT`、`token_usage JSONB NOT NULL DEFAULT '{}'::jsonb`。
- **可重放过程证据（核心黑匣子）**：`input_snapshot JSONB NOT NULL`、`input_sha256 TEXT NOT NULL`、`reasoning_text TEXT NOT NULL DEFAULT ''`（捕获 `reasoning_content`）、`output_text TEXT NOT NULL`、`output_sha256 TEXT NOT NULL`。
- **结构化判决与 HITL**：`verdict JSONB NOT NULL DEFAULT '{}'::jsonb`、`veto_flag BOOLEAN`、`hitl_required BOOLEAN NOT NULL DEFAULT false`、`hitl_status TEXT NOT NULL DEFAULT 'not_required'`（`not_required`/`pending_human`/`approved_by_human`/`rejected_by_human`）。
- **密码学防篡改链**：`prev_hash TEXT NOT NULL`、`record_hash TEXT NOT NULL`（由 PG16 原生 `sha256()` 触发器自动计算，应用层无法伪造）。

---

## 三、自动化 AAIA 审计器（`aaia_audit_runner.py`）七大核查域

按 [[AAIA_Evidence_Severity]] 定义的 **Critical / High / Medium / Low** 四级缺陷输出结构化审计工作底稿（支持定期跑或投委会前一键跑）：

| 编号 | 审计控制域 | 缺陷严重级 | 自动化核查逻辑 |
| :---: | :--- | :---: | :--- |
| **A1** | **密码学哈希链与表权限完整性** | **Critical** | 逐行重算 `record_hash` 校验 `prev_hash` 连续性；查 `pg_catalog` 验证 `quant_app` 对 `audit_log` / `oos_eval_log` / `agent_decision_log` 无 `UPDATE/DELETE/TRUNCATE` 权限 |
| **A2** | **敏感凭据防外泄扫描** | **Critical** | 正则扫描 `input_snapshot` / `output_text` 是否误入 `Bearer `、`API_SERVER_KEY`、`sk-`、密码串或完整策略源码外发 |
| **A3** | **三道防线独立性与“有效挑战”** | **High** | 核查每个 `WF-06` `trace_id` 是否四席齐全（`validator`/`risk`/`compliance`/`cio-advisor`），统计 `validator` 挑刺输出完整性与 `risk` 否决率（警惕 0% 否决沦为橡皮图章） |
| **A4** | **IS/OOS 隔离与门禁防跳关互证** | **High** | 交叉核对 `oos_eval_log`（Tier 1）与 `strategy` / `gate_artifact` / `agent_decision_log`（Tier 3），揪出跳关、刷榜（单策略 OOS 次数超限）或口径冲突 |
| **A5** | **HITL 人机回环签字闭环** | **High** | 核查所有 `stage >= G5` 策略是否存在 `actor='human_cio'` 且 `hitl_status='approved_by_human'` 的不可变签字记录 |
| **A6** | **输入快照与思维链（CoT）留痕完整度** | **Medium** | 检查 `input_snapshot` 空值率、`input_sha256` 匹配度，以及 `deepseek-reasoner` 等思考模型的 `reasoning_text` 捕获覆盖率 |
| **A7** | **基础模型供应链漂移与异常统计** | **Medium / Low** | 按 `model_id` 分组输出调用量、平均/P95 延迟、Token 消耗、上游故障重试率及否决率趋势对比表 |

---

## 三点五、人类决策问询与溯源解释机制（`04_explain_decision.py` / Task 5）

解决的不是“系统是否合规”，而是人类 CIO 或事后复盘者最常问的业务问题：**“这个决策究竟是怎么做出来的？在什么时间、由哪些角色、基于什么输入与推理、凭什么得出这个结论？”**

### 1. 多入口精准检索（只读 `quant_ops`，零副作用）
- `--strategy-id <id>`：按策略 ID 串联全生命周期（G0 立项 → G1 AST 门禁 → G2 IS 回测 → G3 OOS 盲测 → G4 投委会四席表决 → HITL 人类 CIO 签字）。
- `--trace-id <id>`：按单次工作流追踪 ID 精确还原同一次评审或任务的全链路。
- `--job-id <id>`：按 Mac 异步研究队列 `research_queue` 任务 ID 溯源。
- `--date <YYYY-MM-DD>` / `--window <hours>`（可叠加 `--actor` / `--workflow`）：按时间窗口还原某日宏观黑名单（`WF-02`）、日报（`WF-04`）或指定角色的决策轨迹。
- `--latest [N]`：免查 ID，直接拉取最近 N 次关键决策。

### 2. 跨表证据全量收集与现场验真
单次查询自动聚合 5 类只读数据源，并在输出中显式标注 AAIA 证据等级与密码学验真状态：
1. **`agent_decision_log`（Tier 3/4）**：精确时间戳（`Asia/Shanghai` + `UTC`）、`trace_id`、`workflow_id`、`actor`、`defense_line`、`model_provider`/`model_id`、`latency_ms`、`token_usage`、`input_snapshot`（当时看到的数据快照与 Prompt）、`reasoning_text`（思考链 CoT）、`output_text`、`verdict`、`veto_flag`、`hitl_status`。
2. **`oos_eval_log`（Tier 1 独立确定性重算）**：IS/OOS 夏普、最大回撤、交易笔数、策略参数与代码哈希、OOS 盲测消耗次数。
3. **`gate_artifact`（Tier 1/3）**：各阶段门禁产出、AST 静态安全审计结果与历史纪要。
4. **`audit_log`（Tier 3）**：底层引擎状态流转、拒绝原因码与系统事件。
5. **`strategy` / `research_queue` / `blackout_events`（Tier 3）**：策略元数据、异步任务上下文或宏观禁交窗口。
- **现场防篡改核验**：对命中的每一条 `agent_decision_log` 实时重算 `record_hash` 并校验与前驱行 `prev_hash` 的衔接，卷宗内直接盖章 `HASH_VERIFIED` 或 `TAMPER_ALERT`，杜绝“拿着被改过的日志向人类作证”。

### 3. 决策溯源卷宗结构（Markdown + JSON 双输出）
- **一页式归因结论（Why This Decision）**：最终状态/决议、关键决定性因素（如谁投了 `veto_flag=true`、哪项 Tier 1 指标未过线、人类 CIO 是否及何时拍板）、证据链验真结果。
- **精确时间线与多角色决策账本**：按 `ts ASC` 逐条列出 `[时间戳] | [角色 & 防线] | [证据等级] | [基座模型 & 耗时] | [看到的输入摘要] | [核心推理过程] | [表决结论] | [哈希指纹前 12 位]`。
- **分歧与有效挑战对照表**：自动提取同 `trace_id` / 同 `strategy_id` 下各角色之间的冲突意见（如 `validator` 挑刺、`risk` 一票否决、`compliance` 放行与 `cio-advisor` 综合建议的差异）。
- **防“二次幻觉”硬约束**：核心取证与卷宗组装 **100% 由确定性 SQL + Python 完成**，不依赖 LLM 编造；如需可选的自然语言压缩摘要（`--ai-summary`，默认关闭），只允许基于已验真的 JSON 证据包生成，且强制每句归因携带 `[log_id#xxx]` / `[oos_id#xxx]` 锚点以便人类秒级回查原文。

---

## 四、二阶思维风险评估与缓解

| 潜在风险 | 二阶后果 | 缓解措施 |
| :--- | :--- | :--- |
| 触发器并发写哈希链引发锁争用或哈希分叉 | 高并发瞬间产生两条相同 `prev_hash` 导致链验签误报断链 | 触发器首行加事务级轻量锁 `pg_advisory_xact_lock(9041001)`（单次插入 `<1ms`），100% 保证严格线性单链 |
| 单个大上下文（如误塞全量 K 线）撑爆数据库与 NAS 备份 | 备份耗时飙升、查询变慢 | 只写入喂给模型的摘要与 Prompt（绝不塞原始 K 线数组）；对超长文本设 64 KB 截断保护但先对全文计算 `sha256` 保取证 |
| `n8n` 工作流改造引入新故障点 | 正常日报/投委会流程被日志节点拖垮 | 全部沿用已实弹验证的 **Hex 编码防逗号拆参** 模式；`WF-06`（G4 高危门禁）采用 **Fail-Closed**（留痕失败阻断放行），`WF-02`/`WF-04` 保持轻量单步入库 |
| `HTTP Header` 中的 `Authorization` Token 被误录入 `input_snapshot` | 凭据随 4TB/NAS 备份扩散（AAIA Critical 级事故） | 编码节点严格白名单构造 `input_snapshot`（只取业务 JSON 与 Prompt 字符串），并由审计器 A2 持续扫描 |
| 人类问询时若直接让 LLM 自由总结日志，可能“用新幻觉解释旧幻觉”或把脱敏前字段导出 | 误导 CIO 复盘决策或导致卷宗二次泄密 | `04_explain_decision.py` 将**确定性取证层**与可选摘要层物理隔离：默认 100% 输出经哈希验真的结构化原始时间线卷宗，输出前复用 A2 正则做二次脱敏门禁，可选 `--ai-summary` 强制附带 `[log_id#xxx]` 原文锚点 |

---

## 五、分阶段可执行任务清单（Task List）

- [ ] **Task 1（数据库黑匣子与防篡改哈希链落库）**：
  - 编写幂等 DDL [01_init_aaia_blackbox.sql](./01_init_aaia_blackbox.sql)（建表 `agent_decision_log`、索引、PG16 原生 `sha256` 链式触发器、`quant_app` 最小特权 `REVOKE UPDATE/DELETE/TRUNCATE`）及执行脚本 `01_run_aaia_db_init.sh`（含 `set -euo pipefail`）。
- [ ] **Task 2（升级 4 条核心 n8n 工作流接入黑匣子）**：
  - 升级 `WF-06`（一次事务/批量为四席全部写入 `agent_decision_log`，捕获 `input_snapshot` + `reasoning_content` + `output` + `usage` + `model_id`，按独立 `trace_id` 永不覆写历史重审）；
  - 升级 `WF-09`（写入 Mac `researcher/constructor/quantdev` 的输入、回复、模型与耗时）；
  - 升级 `WF-04`（将 `pm` 看到的 24h 聚合输入快照与日报绑定入库）与 `WF-02`（将 `macro` 原始输出与解析结果入库）；
  - 提供独立的人类 CIO 签字脚本 `02_record_cio_signoff.py`（支持后续 G4→G5 人工审批留痕）。
- [ ] **Task 3（开发自动化 AAIA 审计引擎）**：
  - 编写 `03_aaia_audit_runner.py`，自动执行 A1~A7 七大审计域核查，一键输出标准 Markdown + JSON 审计底稿（按 Critical/High/Medium/Low 分级，并支持直接归档至 Obsidian）。
- [ ] **Task 4（实弹压测与防篡改演练验收）**：
  - 在 NUC 执行一次完整 `WF-06` + `WF-09` 触发，验证 5 条黑匣子记录完整入库且 `reasoning_text`/`input_snapshot`/`record_hash` 非空；
  - 实弹验证 CISA 防篡改红线：以 `quant_app` 尝试 `UPDATE/DELETE agent_decision_log` 必须返回 `permission denied`，并跑通 `03_aaia_audit_runner.py` 出具首份真实 AAIA 审计底稿。
- [ ] **Task 5（人类决策问询与全链路溯源解释器开发及验收）**：
  - 编写零外部依赖只读 CLI 工具 `04_explain_decision.py`（支持 `--strategy-id` / `--trace-id` / `--job-id` / `--date` / `--window` / `--actor` / `--latest` 多维检索），跨 `agent_decision_log`、`oos_eval_log`、`gate_artifact`、`audit_log`、`strategy`、`research_queue`、`blackout_events` 收集全链路审计证据；
  - 内置实时哈希链验真（`HASH_VERIFIED` / `TAMPER_ALERT`）、AAIA 证据可信度分级标注（Tier 1 ~ Tier 4）、敏感信息导出前脱敏门禁，以及按精确时间线、角色、防线、输入快照、思维链（CoT）、表决结果与分歧对照自动生成 **Markdown 决策溯源卷宗 + JSON 原始证据包**（可选 `--ai-summary` 带 `[log_id#xxx]` 锚点，默认纯确定性输出防二次幻觉）；
  - 验收标准：针对 Task 4 刚跑出的真实 `WF-06` 策略与 `WF-09` 任务各执行一次 `04_explain_decision.py`，10 秒内产出可直接在 Obsidian 审阅的完整决策溯源卷宗，准确回答“何时、由谁、基于什么数据与推理、为何做出此决策”。
