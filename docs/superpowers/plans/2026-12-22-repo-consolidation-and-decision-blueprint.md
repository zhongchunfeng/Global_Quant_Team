---
title: "Global Quant Team 双轨合龙与全流程决策机制总纲实施方案（Implementation Plan）"
type: synthesis
tags: [QuantTeam, ImplementationPlan, 双轨合并, L0全球风险, 动态选标, WF-10, WF-11, CISA合规]
last_updated: 2026-12-22
---

# Global Quant Team 双轨合龙与全流程决策机制总纲 Implementation Plan

> **状态**：📝 **方案待审核（Draft for Human CIO Approval）** — 严格遵循“构思方案 → 提请审核 → 分解执行”，获批准后再修改生产代码与归档旧文件。
> **For agentic workers:** REQUIRED SUB-SKILL: 获批准后按任务清单逐项执行（`superpowers:executing-plans` 或 `superpowers:subagent-driven-development`），每步具备明确测试/校验门禁。

**Goal:** 将分叉演进的 Git 仓库（`Global_Quant_Team`，含动态标的物选择与 P4 草案）与 Obsidian 目录（`Quant_Team_Blueprint`，含 L0 全球宏观风险过滤层、Mac `:8650` 动态模型切换桥、Web 指挥中心 7 菜单 L0 历史页及 Chrome DevTools QA 修复）彻底三方无损合龙至唯一代码真相源，解决 `WF-10` 撞号与 `:8703` 端口冲突，并输出涵盖系统全景基准、端到端操作流程步骤与五层核心决策原理机制的权威总纲文档，同步沉淀至 Git 仓库与 Obsidian 项目文件夹。

**Architecture:** 以 Git 仓库 `/Users/spooner/Documents/Develop/Global_Quant_Team` 为唯一可执行代码与版本控制真相源，保留 4 个受运行时硬引用的核心目录名（`p0_setup` / `p1_hk_bridge` / `p3_research_pipeline` / `p3_5_aaia_blackbox`），新增 `p3_6_global_risk_layer`；将双轨 11 组同名冲突文件按“双向特性零丢失 + 既有 34 个单测全绿 + 新增 L0/合并集成测试全绿”的标准进行语义级三方合并；权威文档双端同步落盘至 Git 与 Obsidian `Quant_Team_Blueprint/`，历史分阶段手册保留在各子目录作溯源，未跟踪的 `Quant_Ops_Backup/` 移入 `archive/`。

**Tech Stack:** Python 3.11+（标准库 + FastAPI + unittest）、Bash（`set -euo pipefail`）、PostgreSQL 16（`quant_ops`）、n8n JSON 工作流、HTML/CSS/Vanilla JS（冷钢石墨 SPA）、Markdown + Mermaid。

---

## 一、已拍板的全局约束（Global Constraints）

1. **目录运行时契约保护**：严禁重命名 `p0_setup`、`p1_hk_bridge`、`p3_research_pipeline`、`p3_5_aaia_blackbox`；新增 `p3_6_global_risk_layer` 并将其纳入 `scripts/sync_to_nuc.sh` 与 `web_console/docker-compose.yml`。
2. **统一阶段与工作流编号（顺应 n8n 实机，消除撞号）**：
   - **P3.6（L0 全球宏观风险过滤层 + Mac 动态热切）**：保留 n8n 实机已建编号 **`WF-10`**（`p3_6_global_risk_layer/n8n_workflows/WF-10_l0_global_risk_sync.json`），依赖 Global FRM V2 **`172.17.0.1:8703`** 与 Mac 白名单热切桥 **`100.91.179.27:8650`**。
   - **P3.7（动态标的物选择模块 Universe Selection）**：工作流统一重编为 **`WF-11`**（`p3_5_aaia_blackbox/n8n_workflows/WF-11_universe_admission_review.json`，Webhook 路径 `wf11/universe-propose`，AAIA 黑匣子 `workflow_id = 'WF-11'`）；`oos_backtest_service.py` 主配置变量更新为 `N8N_WF11_UNIVERSE_URL`（同时向下兼容读取旧变量 `N8N_WF10_UNIVERSE_URL` 防止未更新 `.env` 时失灵）。
   - **P4（Demo 受控执行引擎，待审规划）**：`quant-execution-engine.service` 监听端口统一由冲突的 `:8703` 改规划为 **`172.17.0.1:8704`**，并补全与 L0 Global FRM (`:8703`) 6 大资产桶风险总闸的联防逻辑。
3. **现行生效的 9 条 n8n 工作流唯一总账**：
   - `WF-01 v3`：`p2_n8n_workflows/WF-01_market_bars_ingest_v3_dynamic_selfheal.json`
   - `WF-02 v3`：`p3_5_aaia_blackbox/n8n_workflows/WF-02_macro_blackout_events_v3_dynamic_aaia.json`
   - `WF-04 v3`：`p3_6_global_risk_layer/n8n_workflows/WF-04_pm_daily_report_v3_l0_risk.json`（原 `WF-04_pm_daily_report_v2_aaia.json` 归档至 `archive/n8n_workflows_legacy/`）
   - `WF-05`：`p3_research_pipeline/n8n_workflows/WF-05_strategy_gate_fsm.json`
   - `WF-06 v3`：`p3_6_global_risk_layer/n8n_workflows/WF-06_ic_committee_review_v3_l0_risk.json`（原 `WF-06_ic_committee_review_v2_aaia.json` 归档至 `archive/n8n_workflows_legacy/`）
   - `WF-07 v2`：`p2_n8n_workflows/WF-07_heartbeat_watchdog_v2_selfheal.json`
   - `WF-09 v2`：`p3_5_aaia_blackbox/n8n_workflows/WF-09_mac_queue_dispatcher_v2_aaia.json`（保留 Git 侧含 Gemini Neon 供应链防污染的版本）
   - `WF-10`：`p3_6_global_risk_layer/n8n_workflows/WF-10_l0_global_risk_sync.json`
   - `WF-11`：`p3_5_aaia_blackbox/n8n_workflows/WF-11_universe_admission_review.json`
4. **CISA 合规与界面规范红线**：
   - 严禁任何明文密钥、密码或 Token 进入 Git 或 Obsidian 文档/JSON；
   - `web_console/app/job_runner.py` 脱敏正则必须补齐 `FRM_QUANT_SERVICE_TOKEN` 与 `MAC_LLM_ADMIN_TOKEN`；
   - `web_console` 前端保持去 `n8n` / `Hermes` 可见文案、冷钢石墨视觉、Chrome DevTools 7/7 Bug 修复，同时保留动态选标“空输入不强制硬填 `XAUUSD-ECN`/`NAS100.`”契约。
5. **文档交付落盘规范**：
   - 新版权威总纲与全流程/决策原理手册同步写入 Git 仓库根目录与 `/Users/spooner/Library/Mobile Documents/iCloud~md~obsidian/Documents/SecondBrain/07-public/Antigravity Projects/Quant_Team_Blueprint/`，并更新 SecondBrain `wiki/index.md` 与 `wiki/log.md`。

---

## 二、全仓文件差异与三方合并处置矩阵（零盲区盘点）

基于对双目录 SHA-256 逐文件比对（`SAME=57 | DIFF=24 | ONLY_GIT=49 | ONLY_OBS=23`），精确处置策略如下：

### 2.1 Obsidian 独有文件（23 个）处置清单
| 类别 | 文件清单 | 处置方式 |
| :--- | :--- | :--- |
| **A. P3.6 新核心交付物（12 个）** | `p0_setup/05_switch_mac_hermes_llm.sh`<br>`p0_setup/mac_llm_admin_agent.py`<br>`p3_6_global_risk_layer/{01_init_p3_6_global_risk_tables.sql, 01_run_p3_6_db_init.sh, 02_sync_frm_global_risk.py, ChromeDevTools_QA_Bug_Log.md, L0_Global_Risk_Filter_Implementation_Plan.md, README_P3_6_部署与实弹验收手册.md}`<br>`p3_6_global_risk_layer/n8n_workflows/{WF-04_pm_daily_report_v3_l0_risk.json, WF-06_ic_committee_review_v3_l0_risk.json, WF-10_l0_global_risk_sync.json}`<br>`p3_research_pipeline/mac_dev_kit/template_macro_filtered_strategy.py` | **完整并入 Git 仓库对应路径**，并审查清理可能存在的硬编码旧路径/密钥占位 |
| **B. 已被新版替代的旧 n8n JSON（9 个）** | `p2_n8n_workflows/WF-{01,01_v2_selfheal,02,04,07}.json`、`p3_5_aaia_blackbox/n8n_workflows/WF-02_v2.json`、`p3_research_pipeline/{WF-01_v2, n8n_workflows/WF-06, WF-09}.json` | **Git 仓库 `archive/n8n_workflows_legacy/` 已完整归档**，不重复拷贝至活跃目录 |
| **C. 临时随手笔记（2 个）** | `p1_hk_bridge/tailscale info.md`（仅 1 行 IP）、`p3_research_pipeline/未命名.md`（12-08 一次 WF-06 实测 JSON 草稿） | **不并入代码仓库主路径**；`未命名.md` 中的四方对抗实弹片段提炼进权威文档作真实案例剖析 |

### 2.2 同名异容文件（24 个）精确合并清单
| 类别 | 文件清单 | 合并策略 |
| :--- | :--- | :--- |
| **A. 保留 Git 最新版（3 个）** | `p1_hk_bridge/mt5_bridge.py`（含 `/symbols/catalog`）<br>`p2_n8n_workflows/nuc_bridge_relay.py`（含 `/symbols/catalog` 白名单）<br>`p3_5_aaia_blackbox/n8n_workflows/WF-09_mac_queue_dispatcher_v2_aaia.json`（含 Gemini Neon 供应链防污染） | **严格以 Git 版为准**（Obsidian 侧缺 P3.7 动态选标特性） |
| **B. 吸收 Obsidian 升级版并验证向后兼容（4 个）** | `p3_research_pipeline/backtest_engine/{strategy_sdk.py, engine_core.py, sandbox_runner.py}`<br>`p3_research_pipeline/mac_dev_kit/local_is_research.py` | **吸收 Obsidian L0 PIT 升级版**，确保 `SymbolSpec` 兼容 P3.7 新增字段、旧策略零改造可跑、并补齐单元测试 |
| **C. 语义级三方合并（11 个核心冲突文件）** | 1. `p3_research_pipeline/backtest_engine/oos_backtest_service.py`：保留 Git 全套 `/universe/*` 端点（路由改指向 `WF-11` 并向下兼容 `N8N_WF10_UNIVERSE_URL`）+ 合入 Obsidian `global_risk_regime_history` 70% IS 物理截断查询、`l0_risk_gate_mode` 与分体制归因<br>2. `p0_setup/02_init_nuc_hermes_profiles.sh`：合并 Git 去双品种硬编码 SOUL + Obsidian L0 `Snapshot #hash` 与 6 大资产桶审查契约<br>3. `p0_setup/03_init_mac_hermes_profiles.sh`：合并 Git Google OAuth 保护与去硬编码 SOUL + Obsidian `gemini-4-neon (high)` 默认基准与 Top-Down Risk-First 契约<br>4. `p3_5_aaia_blackbox/web_console/app/config.py`：合并 `gemini-4-neon (high)`、动态品种配置与 `frm_bridge_url` / `mac_llm_admin_url` / `p36_dir`<br>5. `p3_5_aaia_blackbox/web_console/app/db_client.py`：保留 Git `fetch_active_symbols` 去硬编码 + 合入 Obsidian `/api/l0/*` 全套查询函数 + `WF-10`/`WF-11` 遥测统计<br>6. `p3_5_aaia_blackbox/web_console/app/main.py`：以 Obsidian 1076 行（含 L0 视图 API、Mac 热切桥 API、QA 7/7 修复）为骨架，合入 Git 动态品种加载与 `WF-11` 状态兼容，并补齐 `job_runner.py` 新 Token 脱敏正则<br>7–9. `p3_5_aaia_blackbox/web_console/app/static/{index.html, app.js, styles.css}`：以 Obsidian 7 菜单 L0 历史页 + Mac 热切面板 + Chrome QA 7/7 修复版为骨架，合入 Git “空输入不硬填 `XAUUSD-ECN`/`NAS100.`” 防护，并在自动化拓扑视图补齐 `WF-10`（L0 同步）与 `WF-11`（动态选标）展示<br>10–11. `p3_5_aaia_blackbox/web_console/{docker-compose.yml, .env.example}`：合并 `HOST_P36_DIR`、`FRM_BRIDGE_URL`、`FRM_QUANT_SERVICE_TOKEN`、`MAC_LLM_ADMIN_TOKEN` | **逐文件精读双源 diff 后人工语义合并**，每个合并点均配自动化单测验证双向功能不丢 |
| **D. 文档升级与统一（6 个 + 根目录总纲）** | `Quant_Team_系统全景架构与P0-P3里程碑总览.md`、`README.md`、`Hermes+n8n量化团队编排实施方案.md`、`p4_execution_engine/P4_Implementation_Plan.md` 及 5 份子目录说明文档 | 统一口径至 **P0–P3.7 + P4(:8704)**，新增核心权威手册 **`Quant_Team_全链路流程步骤与决策原理机制手册.md`** 并双端落盘至 Git 与 Obsidian |

### 2.3 未跟踪文件收纳与旧工作流归档
- `Quant_Ops_Backup/`（11 月初 WinServer 初始加固脚本与旧 P1 备份）→ 移入 `archive/Quant_Ops_Backup/` 并写明归档说明；
- `p3_5_aaia_blackbox/n8n_workflows/WF-04_pm_daily_report_v2_aaia.json` 与 `WF-06_ic_committee_review_v2_aaia.json` → 移入 `archive/n8n_workflows_legacy/`（已被 `v3_l0_risk` 超集替代）；
- `p3_5_aaia_blackbox/n8n_workflows/WF-10_universe_admission_review.json` → 重命名升级为 `WF-11_universe_admission_review.json`（内部 `name`、Webhook `wf11/universe-propose`、AAIA `workflow_id='WF-11'` 同步修改）；
- `p4_execution_engine/P4_Implementation_Plan.md` → 修正执行引擎端口 `:8703` → `:8704`、补齐 L0 Global FRM (`:8703`) 风险总闸前置联动，纳入 Git 版本管理。

---

## 三、Review Focus（高危隐蔽缺陷防线）

以下 5 类最容易在“双轨合并”中隐蔽炸雷的场景，每个都必须在对应 Task 的单元测试中锁死验证：

1. **IS 风险切片泄露 OOS（`oos_backtest_service.py` 合并回归）**：合并 `/universe/*` 与 `global_risk_regime_history` 查询后，必须确保 `/data/is_bars`、`/evaluate/is` 及 `/universe/is_snapshot` 物理截断在 `is_cutoff_ts`，任何 `release_time > is_cutoff_ts` 的 L0 风险行绝不能泄露至 IS 沙箱或 Mac 端。
2. **动态选标去硬编码被 Obsidian 旧模板覆盖（`web_console` & `02/03_init_*`）**：Obsidian 侧是在未合入 P3.7 的旧基线上开发的，若直接覆盖会重新引入 `XAUUSD-ECN`/`NAS100.` 硬编码或覆盖 Mac Google OAuth 保护，导致既有 `test_decoupling_and_supply_chain.py` 失败。
3. **`WF-10` → `WF-11` 重编号断链**：若只改文件名不改 JSON 内 Webhook path (`wf11/universe-propose`)、`workflow_id ('WF-11')`、`oos_backtest_service.py` 代理目标或 `05_approve_universe_proposal.py` 关联查询，会导致提案提交 404 或 AAIA 黑匣子断链。
4. **Web 控制台去品牌文案与 7/7 QA 修复回退**：在给 `index.html`/`app.js` 补 `WF-11` 与动态品种兼容时，必须确保不重新引入可见文案中的 `n8n` / `Hermes` 字样、不破坏 `/api/auth/me` 200 探活与 `/favicon.ico` 204 路由、不破坏 `job_runner.py` 脱敏。
5. **`scripts/sync_to_nuc.sh` 漏同步新目录导致线上 500**：`web_console/docker-compose.yml` 挂载 `HOST_P36_DIR`，若 `sync_to_nuc.sh` 未新增 `p3_6_global_risk_layer` 或未更新 `.gitignore`，推送 NUC 后点击「L0 同步」按钮将直接报脚本不存在。

---

## 四、二阶思维风险评估矩阵（CISA & 运维双视角）

| 风险项 | 一阶故障表现 | 二阶连锁后果 | 工程级防御 / 缓解手段 |
| :--- | :--- | :--- | :--- |
| **1. 三方代码合并破坏既有能力** | `oos_backtest_service.py` 或 `web_console` 合并漏分支 | 回测沙箱崩溃、动态选标接口 500 或 L0 历史页空白 | 分 Task 逐模块合并，每步执行 `py_compile` + `unittest` 全量回归（原 34 项 + 新增合并专项单测） |
| **2. 重编 `WF-11` 导致旧环境变量失效** | NUC 既有 `.env` 里配的仍是 `N8N_WF10_UNIVERSE_URL` | `:8702` 代理转发 `universe/propose` 找不到目标地址 | `oos_backtest_service.py` 优先读 `N8N_WF11_UNIVERSE_URL`，缺省时自动兼容回退 `N8N_WF10_UNIVERSE_URL`，并在日志发出迁移提示 |
| **3. 双端同步覆盖引发 iCloud 冲突或密钥外泄** | 把含 `.env` 或运行产物同步进 Obsidian，或回写旧 JSON 覆盖 NUC | 凭证进入 iCloud 违反 CISA 红线，或回滚线上修复 | Obsidian 仅沉淀**纯文档与脱敏权威总纲**，代码与可执行脚本唯一收敛在 Git 仓库；同步前强制跑全仓敏感正则扫描（`sk-` / `Bearer` / 密码 / Webhook 真 URL） |
| **4. 归档 `Quant_Ops_Backup/` 误删有用基线** | 误用 `rm -rf` 清除未跟踪目录 | 丢失早期 WinServer 2022 电源/Defender 加固 PowerShell 脚本参考 | 仅使用 `mv` 迁入 `archive/Quant_Ops_Backup/` 并写 `README.md` 标明只读归档，零物理删除 |
| **5. 文档过于抽象或与真实代码脱节** | 流程与决策原理只抄 11 月初始理论蓝图 | 读者按文档找不到真实端口、真实表名、真实 CLI 与真实算法 | 《全链路流程步骤与决策原理机制手册》全部以合并后**真实源码、真实 SQL 表、真实端口与真实工作流节点**为依据逐一交叉核验 |

---

## 五、分阶段可执行任务清单（Task List）

### Task 1：并入 P3.6 新交付物、归档历史冗余与修复 `sync_to_nuc.sh` / P4 端口冲突
**Files:**
- Create: `p0_setup/05_switch_mac_hermes_llm.sh`, `p0_setup/mac_llm_admin_agent.py`, `p3_6_global_risk_layer/*`, `p3_research_pipeline/mac_dev_kit/template_macro_filtered_strategy.py`
- Move: `Quant_Ops_Backup/` → `archive/Quant_Ops_Backup/`, `p3_5_aaia_blackbox/n8n_workflows/WF-{04,06}_*_v2_aaia.json` → `archive/n8n_workflows_legacy/`
- Modify: `scripts/sync_to_nuc.sh`（新增 `p3_6_global_risk_layer`）, `p4_execution_engine/P4_Implementation_Plan.md`（`:8703` → `:8704` + 补齐 L0 Global FRM 联防衔接）, `.gitignore`（确保运行产物与 `.env` 受保护）
- Verify: `bash -n scripts/sync_to_nuc.sh p0_setup/05_switch_mac_hermes_llm.sh p3_6_global_risk_layer/01_run_p3_6_db_init.sh` 与 `python3 -m py_compile` 全绿。

### Task 2：语义级三方合并回测引擎与研发套件（P3.6 L0 PIT 风险 + P3.7 动态选标 + `WF-11`）
**Files:**
- Modify: `p3_research_pipeline/backtest_engine/{strategy_sdk.py, engine_core.py, sandbox_runner.py, oos_backtest_service.py}`, `p3_research_pipeline/mac_dev_kit/local_is_research.py`
- Interfaces:
  - `strategy_sdk.py` 暴露 `GlobalRiskState` 与向后兼容的 `SymbolSpec` / `BaseStrategy.risk_state`；
  - `oos_backtest_service.py` 同时提供 `/data/is_bars`（含截断后 PIT 风险）、`/evaluate/is`、`/evaluate/oos`（含 `l0_risk_gate_mode` 与 `regime_breakdown`）、以及 `/universe/catalog`、`/universe/is_snapshot`、`/universe/macro_context`、`/universe/propose`（转发 `N8N_WF11_UNIVERSE_URL`，兼容 `N8N_WF10_UNIVERSE_URL`）。
- Test: 跑通 `tests/universe_selection/test_oos_universe_endpoints.py` + 新增 `tests/integration/test_backtest_l0_and_universe_merge.py` 验证：① 旧策略零改造通过；② L0 A/B 开关与分体制拆解输出正确；③ IS 物理截断不泄露 OOS 风险行；④ `/universe/*` 端点与 `WF-11` 代理正常。

### Task 3：重编动态选标为 `WF-11`（P3.7）并合并 Hermes 10 席初始化脚本
**Files:**
- Move & Modify: `p3_5_aaia_blackbox/n8n_workflows/WF-10_universe_admission_review.json` → `p3_5_aaia_blackbox/n8n_workflows/WF-11_universe_admission_review.json`（更新名称、Webhook `wf11/universe-propose`、`workflow_id='WF-11'`）
- Modify: `p3_5_aaia_blackbox/05_approve_universe_proposal.py`（关联提示与文档引用对齐 `WF-11`）、`p0_setup/02_init_nuc_hermes_profiles.sh`（合并去双品种硬编码 + L0 `Snapshot #hash` 与 6 桶契约）、`p0_setup/03_init_mac_hermes_profiles.sh`（合并 Google OAuth 保护 + 去双品种硬编码 + `gemini-4-neon (high)` + Top-Down Risk-First 契约）
- Test: 更新并跑通 `tests/universe_selection/test_n8n_workflows_universe.py`、`test_approve_universe_proposal.py`、`test_decoupling_and_supply_chain.py`。

### Task 4：语义级三方合并 Web 指挥中心 V3（`:8710`）与补齐脱敏规则
**Files:**
- Modify: `p3_5_aaia_blackbox/web_console/{docker-compose.yml, .env.example}`
- Modify: `p3_5_aaia_blackbox/web_console/app/{config.py, db_client.py, job_runner.py, main.py}`
- Modify: `p3_5_aaia_blackbox/web_console/app/static/{index.html, app.js, styles.css}`
- Key Checks:
  - 完整保留 Obsidian 7 菜单「全球风险历史(L0)」、Mac `:8650` 在线模型热切面板及 Chrome QA 7/7 修复；
  - 完整保留 Git `fetch_active_symbols` 去硬编码与前端“空输入不强制硬填 `XAUUSD-ECN`/`NAS100.`”；
  - 自动化编排拓扑视图更新为 `WF-01 ~ WF-11`（清晰区分 `WF-10` L0 全球风险同步 与 `WF-11` 动态标的选标评审），且保持零 `n8n` / `Hermes` 可见文案泄露；
  - `job_runner.py` 脱敏正则补全 `FRM_QUANT_SERVICE_TOKEN`、`MAC_LLM_ADMIN_TOKEN`。
- Test: 跑通 `test_decoupling_and_supply_chain.py` + 新增 `tests/integration/test_web_console_merged.py`（验证脱敏、去品牌文案、空输入保护、`WF-10`/`WF-11` 配置、`/favicon.ico` 204 与 `/api/auth/me` 非报错探活）。

### Task 5：编写权威深度手册《Quant Team 全链路流程、步骤与决策原理机制手册》
**Files:**
- Create (双端同步落盘):
  - Git: `Quant_Team_全链路流程步骤与决策原理机制手册.md`
  - Obsidian: `/Users/spooner/Library/Mobile Documents/iCloud~md~obsidian/Documents/SecondBrain/07-public/Antigravity Projects/Quant_Team_Blueprint/Quant_Team_全链路流程步骤与决策原理机制手册.md`
- Structure（全部以合并后源码与数据库表为事实依据，含 Mermaid 流程图/时序图与数学公式）：
  1. **核心架构第一性原理与五层分权制衡模型**（研究/裁判/审裁/执行/终审分离 + 异构多模型防盲区共振）；
  2. **六大端到端业务流程与精确执行步骤**（① L0 全球宏观风险 `WF-10`；② 动态选标与准入/退役 `WF-11`；③ 策略研发与 G0–G4 投委会表决 `WF-09→WF-05→WF-06`；④ 24×7 数据/心跳自愈/禁交/日报与 3-2-1 灾备 `WF-01/02/04/07`；⑤ AAIA 黑匣子审计、溯源与 `:8710`/`:8650` 运维；⑥ P4 Demo/实盘受控执行与危机处置 `:8704` + `WF-03/08` + G5–G9）；
  3. **五大决策引擎的底层原理与数学/工程机制剖析**（L0 因果零前视与 6 桶闸门原理、动态选标 5 维打分与正交惩罚算法、回测三层防作弊与 DSR 统计防刷榜原理、投委会四方对抗博弈与 AAIA PG16 哈希链/5 级证据链原理、目标仓位幂等协议与 L1/L2/L3 + Dead-man Switch 容灾原理，并附 12-08 真实投委会对抗否决案例解剖）；
  4. **10 席智能体 + 确定性引擎现行角色矩阵、SOUL 铁律与 RACI 权责表**；
  5. **CIO 日常运维与审批速查 SOP**（精确到行、可直接执行的 CLI/API 命令）。

### Task 6：统一更新顶层总纲文档并双端沉淀至 Obsidian 与 SecondBrain Wiki
**Files:**
- Modify (Git + Obsidian 双端同步):
  - `Quant_Team_系统全景架构与P0-P3里程碑总览.md`（合并双线事实，更新至 P0–P3.7 + P4`:8704`、9 条工作流、15+ 张核心表、最新模型与端口基准）
  - `README.md`（Git 仓库入口总账同步升级至 9 条工作流与 P3.6/P3.7 清晰分工）
  - `Hermes+n8n量化团队编排实施方案.md`（顶部增补版本演进基准声明，消除旧图 `Gemma 4 26B` / `Qwen4` 误导，指向最新全景总账）
  - `p3_research_pipeline/README_Universe_Selection_部署与验收手册.md` 与 `p3_6_global_risk_layer/README_P3_6_部署与实弹验收手册.md`（对齐 `WF-10` / `WF-11` 与 `scripts/sync_to_nuc.sh`）
- Update SecondBrain Wiki:
  - `/Users/spooner/Library/Mobile Documents/iCloud~md~obsidian/Documents/SecondBrain/wiki/index.md`
  - `/Users/spooner/Library/Mobile Documents/iCloud~md~obsidian/Documents/SecondBrain/wiki/log.md`

### Task 7：全量自动化验证、CISA 安全审计与 Git 规范化提交
- 运行全量单元测试：`python3 -m unittest discover -s tests -p 'test_*.py' -v`（预期 100% PASS，无跳过）；
- 运行全仓 Python 语法编译与 Shell 语法检查（`py_compile` + `bash -n`）；
- 运行 CISA 密钥防泄露静态扫描（确认零明文 Token/密码/真实飞书 Webhook URL 写入仓库或 Obsidian）；
- 运行 `DRY_RUN=1 ./scripts/sync_to_nuc.sh` 验证 6 大核心目录同步清单准确且排除 `.env` / 缓存；
- 按逻辑分批或汇总完成本地 Git commit（不擅自 push 远端），并输出验收总账报告。

---

## 六、验收标准（Definition of Done）

1. **零脑裂**：Git 仓库包含 P0 → P3.6（L0 FRM）→ P3.7（动态选标）全部功能代码与单测，且无任何特性丢失；
2. **零撞号与零撞端口**：全仓及所有文档中 `WF-10` 唯一对应 L0 全球风险同步、`WF-11` 唯一对应动态标的准入复核、`:8703` 唯一对应 Global FRM V2、`:8704` 唯一对应 P4 执行引擎；
3. **测试全绿**：既有 `tests/universe_selection/`（34+ 项，已对齐 `WF-11`）与新增合并集成测试 100% 通过，Shell/Python 语法检查零报错，CISA 敏感信息扫描零命中；
4. **文档双端落盘**：核心权威文档 `Quant_Team_全链路流程步骤与决策原理机制手册.md` 与更新后的 `Quant_Team_系统全景架构与P0-P3里程碑总览.md` 在 Git 仓库与 Obsidian `Quant_Team_Blueprint/` 中完全一致，并登记至 SecondBrain Wiki。
