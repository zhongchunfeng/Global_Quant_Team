---
title: "Quant Team 系统全景架构、核心机制与 P0-P4 里程碑总览"
type: synthesis
tags: [量化交易, 系统架构, HermesAgent, n8n, MT5, Tailscale, PostgreSQL, CISA合规, AAIA, GlobalFRM, 动态选标, P4执行引擎, 里程碑总览]
sources:
  - Quant_Team_全链路流程步骤与决策原理机制手册.md
  - Hermes+n8n量化团队编排实施方案.md
  - p0_setup/P0_实施复盘与故障排查手册.md
  - p1_hk_bridge/P1_实施复盘与架构原理全解.md
  - p1_hk_bridge/HK_MT5_SelfHeal_Implementation_Plan.md
  - p2_n8n_workflows/P2_实施复盘与架构原理全解.md
  - p3_research_pipeline/P3_实施复盘与验收报告.md
  - p3_5_aaia_blackbox/AAIA_Decision_Blackbox_Implementation_Plan.md
  - p3_5_aaia_blackbox/web_console/Web_Console_Implementation_Plan.md
  - p3_6_global_risk_layer/L0_Global_Risk_Filter_Implementation_Plan.md
  - docs/superpowers/specs/2026-12-18-universe-selection-design.md
  - p4_execution_engine/P4_Implementation_Plan.md
  - p4_execution_engine/README_P4_部署与验收手册.md
last_updated: 2026-12-23
---

# Quant Team 系统全景架构、核心机制与 P0-P4 里程碑总览

> **单一真相来源（Single Source of Truth）**：本文档已彻底合龙截至 **2026-12-23** 的 **P0 → P3.6（L0 全球宏观风险过滤层 + Mac 动态切换）→ P3.7（动态标的物选择模块 `WF-11`）→ P4（Demo 受控执行引擎代码与离线演练就绪，待实机同步验收）** 全部最新配置、模块清单、**11 条工作流总账**、**21 张 PG16 核心账本（含 P4 新增 3 张）** 与里程碑实证，并严格保持 `:8703`（Global FRM）与 `:8704`（P4 执行引擎）端口零冲突。
> **深度流程与原理手册**：端到端 6 大业务操作步骤、5 大决策引擎数学/博弈/密码学机制与 CIO 日常运维 SOP 请直接查阅 [Quant_Team_全链路流程步骤与决策原理机制手册.md](./Quant_Team_全链路流程步骤与决策原理机制手册.md)。

---

## 一、现行实机配置总账（最新统一基准）

### 1.1 四节点零信任基础设施与端口分配总账

| 节点 | 硬件 / 系统 | 通信地址（现行生效） | 核心服务与监听端口（无冲突唯一基准） | 角色定位 |
| :--- | :--- | :--- | :--- | :--- |
| **Mac** | MacBook Pro M5 Pro (macOS) | Tailscale **`100.91.179.27`**<br>（已弃用易漂移局域网 DHCP IP） | • 3 席独立研发网关：`100.91.179.27:8651~8653`（现行 **`gemini-4-neon` + `reasoning_effort: high`** via `google-ai-ultra`，支持一键切 `xhigh`/`carbon`/`hydrogen`/本地 `oMLX :8888`）<br>• 白名单模型热切桥：`100.91.179.27:8650`（`mac_llm_admin_agent.py`） | 间歇在线研究算力面（仅读前 70% IS） |
| **NUC** | Intel NUC 48GB · Kali Rolling | Tailscale **`100.75.93.73`**<br>Docker 网桥 `172.17.0.1`<br>4TB 磁盘 `/mnt/toshiba` | • `n8n_app` `127.0.0.1:5678`（Cloudflare Tunnel `n8n.quuda.com`, `--protocol http2`）<br>• `n8n_postgres` PG16（`quant_ops` 库 **21 张核心账本**，含 P4 新增 3 张，最小特权 `quant_app`）<br>• `quant_gitea` `127.0.0.1:3001`（`quant-strategies`, `main` 保护）<br>• `quant-bridge-relay.service` `172.17.0.1:8701`（只读中继 + `/symbols/catalog`）<br>• `quant-backtest.service` `172.17.0.1:8702`（OOS 物理隔离沙箱 + Swap/跳空 + L0 PIT 风险注入 + `/universe/*` 选标门面）<br>• `global-frm-backend` **`172.17.0.1:8703`**（P3.6 L0 全球系统性风险确定性算核）<br>• `quant-exec.service` **`172.17.0.1:8704`**（P4 同源信号执行 + L0/L2 硬风控 + 三向对账引擎，避让 FRM `:8703`；*代码/单测就绪，待实机同步上线*）<br>• `quant_ops_console` Web 指挥中心 `100.75.93.73:8710`（7 视图 + P4 只读执行监控面板、零 `docker.sock`、UID 1000）<br>• Hermes 7 席独立监督网关：`172.17.0.1:8643~8649` | **24×7 控制面、裁判面、L0 风控与审计中枢** |
| **HK** | 腾讯云香港 WinServer 2022 | Tailscale **`100.84.210.46`**<br>公网 `124.156.103.115`（已关 3389，仅放行 `UDP:41641`） | • **MT5 Terminal**（`VTMarkets-Demo`, 账号 `1404139`, `trade_mode=0`, 100x, 净值 `~99,981.89 USD`）<br>• FastAPI 执行桥 `mt5_bridge.py` (`100.84.210.46:8700`) + `exec_risk_guard.py`（只读路由 + P4 `/exec/*` 独立写签名、四重物理防实盘锁死、L1/L3 硬风控与 SQLite WAL `bridge_exec.db`）<br>• 飞书直连告警通道（脱网保底） | **24×5 执行面（无 LLM）** |
| **NAS** | Synology NAS | 内网 **`192.168.124.13`** | • `rsync` 模块 `QuantArchive/weekly/`（最小权限账号 `quant_backup`，密钥 `/etc/quant-bridge/nas_rsync.pass`） | Tier-2 异机离线冷归档 |

### 1.2 10 席智能体 + 确定性引擎矩阵（最新融合基准）

| 岗位 | Profile / 服务 | 宿主机与监听端点 | 现行模型 / 实现 | 权限边界（CISA 最小特权） |
| :--- | :--- | :--- | :--- | :--- |
| 量化研究员 | `researcher` | Mac `100.91.179.27:8651` | **`gemini-4-neon` (`high`)**（`:8650` 可热切） | Top-Down Risk-First；只读 70% IS、PIT L0 风险与动态标的候选池 |
| 组合构建 | `constructor` | Mac `100.91.179.27:8652` | **`gemini-4-neon` (`high`)**（`:8650` 可热切） | 动态池正交性（`<=12`）、Ledoit-Wolf/t-Copula 与 6 桶风险预算 |
| 量化开发 | `quantdev` | Mac `100.91.179.27:8653` | **`gemini-4-neon` (`high`)** / 本地 `oMLX` | 实现 `BaseStrategy`、Gitea `feat/` 提 PR（物理禁合 `main`） |
| 独立复核官 | `validator` | NUC `172.17.0.1:8643` | DeepSeek · `deepseek-chat` | 禁调工具、无源码；仅凭文字描述与 `:8702` 指标盲审挑刺 |
| CRO 首席风控 | `risk` | NUC `172.17.0.1:8644` | DeepSeek · `deepseek-reasoner` | 禁调工具；结合 L0 `Snapshot #hash` 与动态池尾部审查，拥有**一票否决 (`veto`)** |
| 组合经理 PM | `pm` | NUC `172.17.0.1:8645` | DeepSeek · `deepseek-chat` | 只读 24h 数据库聚合快照与 L0 简报生成运营日结 |
| 合规审计官 | `compliance` | NUC `172.17.0.1:8646` | DeepSeek · `deepseek-chat` | 逐门核验 `gate_artifact` 与 `audit_log` 顺序完整性 |
| CIO 投委会顾问 | `cio-advisor` | NUC `172.17.0.1:8647` | Gemini · **`gemini-4-carbon`** | 汇总三方评审、执行 6 个月 Pre-mortem 事前验尸 |
| 宏观事件官 | `macro` | NUC `172.17.0.1:8648` | Gemini · `gemini-3.8-flash` (+ Grounding) | 结合 L0 体制与 `symbol_registry` 生成 `blackout_events` 高危禁交易窗 |
| SRE 运维官 | `sre` | NUC `172.17.0.1:8649` | `quick_commands` + `gemini-3.5-flash-lite` | 只读排障诊断 |
| 数据/风控/回测/执行 | 无 LLM | `:8700`/`:8701`/`:8702`/`:8703`/`:8704` | **100% 确定性 Python 代码** | 杜绝模型算术幻觉、零密钥外泄、交易热路径零 LLM |

### 1.3 初始基准交易标的规格（`symbol_registry` 动态池种子）

> P3.7 上线后，活跃标的池由 `symbol_registry` 动态驱动（容量上限 `<= 12` 品种），初始默认种子品种如下：

| 品种 (`symbol`) | 资产类 | 小数位 / Point | 合约乘数 / Tick Value | 最小手数 / 步长 | `filling_mode` | `trade_stops_level` | 滑点容忍 / 单策略手数上限 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`XAUUSD-ECN`** | `METAL` | `2` / `0.01` | `100.0` / `1.0` | `0.01` / `0.01` | `2` (IOC) | `20` (`0.20 USD`) | `30 pts` / `0.10` 手 |
| **`NAS100.`** | `INDEX` | `2` / `0.01` | `1.0` / `0.01` | `0.1` / `0.1` | `2` (IOC) | `0` | `50 pts` / `0.50` 手 |

---

## 二、已实现模块全景清单（P0 – P4 代码就绪合龙版）

### 模块 1：零信任网络、容器收敛与 Mac 模型热切（P0 / P1 / P3.6）
- **Tailscale + Surge 共存治理**：[Tailscale_零信任组网与Surge共存优化实战手册.md](./p1_hk_bridge/Tailscale_零信任组网与Surge共存优化实战手册.md)。
- **容器收敛**：[docker-compose.yaml](./p0_setup/docker-compose.yaml)、[docker-compose.override.yml](./p0_setup/docker-compose.override.yml)。
- **10 席初始化与 Mac 动态热切**：[02_init_nuc_hermes_profiles.sh](./p0_setup/02_init_nuc_hermes_profiles.sh)、[03_init_mac_hermes_profiles.sh](./p0_setup/03_init_mac_hermes_profiles.sh)、[05_switch_mac_hermes_llm.sh](./p0_setup/05_switch_mac_hermes_llm.sh)、[mac_llm_admin_agent.py](./p0_setup/mac_llm_admin_agent.py)（`:8650`）。
- **一键幂等同步（覆盖 7 大核心目录，已纳入 `p4_execution_engine`）**：[sync_to_nuc.sh](./scripts/sync_to_nuc.sh)（支持 `DRY_RUN=1`）。

### 模块 2：数据治理（PG16 21 张核心账本 + HK 本地 6 表）与 3-2-1 灾备
- **P0（[01_init_quant_ops_db.sql](./p0_setup/01_init_quant_ops_db.sql) · 5 张）**：`strategy`、`gate_artifact`、`audit_log`（只追加）、`exec_intent`（P4 扩展为 8 状态生命周期）、`account_snapshot`。
- **P2（[01_init_p2_tables.sql](./p2_n8n_workflows/01_init_p2_tables.sql) · 2 张）**：`market_bars`、`blackout_events`。
- **P3（[01_init_p3_tables.sql](./p3_research_pipeline/01_init_p3_tables.sql) · 5 张）**：`symbol_registry`（P3.7/P4 扩展）、`macro_indicators`（PIT）、`symbol_microstructure`、`research_queue`、`oos_eval_log`（只追加）。
- **P3.5（[01_init_aaia_blackbox.sql](./p3_5_aaia_blackbox/01_init_aaia_blackbox.sql) · 1 张）**：`agent_decision_log`（PG16 `sha256` 哈希链只追加）。
- **P3.6（[01_init_p3_6_global_risk_tables.sql](./p3_6_global_risk_layer/01_init_p3_6_global_risk_tables.sql) · 4 张）**：`global_risk_regime_history`（2019–至今因果日频）、`global_risk_snapshot_log`（只追加防篡改实盘快照）、`global_risk_model_snapshots`（只追加全量风险模型快照）、`global_risk_vertex_history`（24 顶点日频演化）。
- **P3.7（[06_init_universe_selection.sql](./p3_research_pipeline/06_init_universe_selection.sql) · 1 张）**：`universe_proposals` 与 `symbol_registry` Swap/动态状态元数据扩展。
- **P4（[01_init_p4_tables.sql](./p4_execution_engine/01_init_p4_tables.sql) + [01_run_p4_db_init.sh](./p4_execution_engine/01_run_p4_db_init.sh) · 新增 3 张）**：扩展 `symbol_registry.swap_rollover3days` 与 `exec_intent`（8 状态约束 + L1/L2 审计列），新建 `execution_deals`（**只追加**，禁 `UPDATE/DELETE/TRUNCATE`）、`portfolio_risk_state`、`reconcile_audit`（含 `quant_app` 防篡改实测）。
- **HK 本地状态库（[exec_risk_guard.py](./p1_hk_bridge/exec_risk_guard.py) · SQLite WAL `bridge_exec.db` 6 张表）**：`local_intents`、`risk_context`、`rate_log`、`magic_locks`、`symbol_locks`、`daily_risk_state`。
- **3-2-1 三级备份**：[daily_backup_4tb.sh](./p2_n8n_workflows/backup_archive/daily_backup_4tb.sh) + [weekly_archive_nas.sh](./p2_n8n_workflows/backup_archive/weekly_archive_nas.sh) + [install_backup_timers.sh](./p2_n8n_workflows/backup_archive/install_backup_timers.sh)。

### 模块 3：HK MT5 执行桥、IPC 自愈与 NUC 签名中继（P1 / P1.1 / P2 / P3.7 / P4）
- [mt5_bridge.py](./p1_hk_bridge/mt5_bridge.py)（只读 HMAC-SHA256、Dead-man Switch `180s/900s`、飞书直连、`/diagnose`、`/admin/reconnect-mt5`、`/symbols/catalog` + P4 四重物理防实盘锁死 `login==1404139 && trade_mode==0`、独立写签名 `/exec/*` 通道、L3 止损 3 秒补挂/强平守卫）、[exec_risk_guard.py](./p1_hk_bridge/exec_risk_guard.py)（L1 本地 10 项硬风控 + SQLite WAL 严格幂等 + `<150%` 强减）、[03_hk_mt5_diagnose_and_heal.py](./p1_hk_bridge/03_hk_mt5_diagnose_and_heal.py)、[nuc_bridge_relay.py](./p2_n8n_workflows/nuc_bridge_relay.py)（`:8701` 只读白名单转发）。

### 模块 4：L0 全球宏观风险过滤层 + 确定性回测沙箱（含 Swap/跳空）+ 动态选标与 P4 执行引擎（P3 / P3.6 / P3.7 / P4）
- **L0 同步工具与 FRM 对接**：[02_sync_frm_global_risk.py](./p3_6_global_risk_layer/02_sync_frm_global_risk.py) 对接 Global FRM V2 (`:8703`, 严格因果 `causal_regime.py` Prefix-Invariance `<1e-9`)。
- **合龙后确定性回测引擎**：[strategy_sdk.py](./p3_research_pipeline/backtest_engine/strategy_sdk.py)（含冻结 `GlobalRiskState` 与 Swap 规格扩展）、[ast_auditor.py](./p3_research_pipeline/backtest_engine/ast_auditor.py)、[engine_core.py](./p3_research_pipeline/backtest_engine/engine_core.py)（双指针 PIT 风险 + L0 A/B 开关 + **P4 Swap 隔夜掉期/三倍掉期日 + 隔夜/周末跳空穿仓滑点** + 分体制拆解 + DSR）、[sandbox_runner.py](./p3_research_pipeline/backtest_engine/sandbox_runner.py)、[oos_backtest_service.py](./p3_research_pipeline/backtest_engine/oos_backtest_service.py)（`:8702` 同时承载 IS/OOS 风险隔离与 `/universe/*` 选标门面及 `WF-11` 代理）。
- **Mac 研发与动态选标套件**：[template_strategy.py](./p3_research_pipeline/mac_dev_kit/template_strategy.py)、[template_macro_filtered_strategy.py](./p3_research_pipeline/mac_dev_kit/template_macro_filtered_strategy.py)、[local_is_research.py](./p3_research_pipeline/mac_dev_kit/local_is_research.py)（`--l0-gate compare`）、[universe_scoring.py](./p3_research_pipeline/mac_dev_kit/universe_scoring.py)、[mac_universe_selector.py](./p3_research_pipeline/mac_dev_kit/mac_universe_selector.py)。
- **P4 NUC 同源执行引擎与红蓝演练套件（`:8704`）**：[nuc_execution_engine.py](./p4_execution_engine/nuc_execution_engine.py)（Gitea `main` SHA256 核验 + 断网沙箱同源 `eval_latest_signal.py` + L0/L2 组合风控 + `pg_advisory_xact_lock` + 三向对账）、[install_execution_engine.sh](./p4_execution_engine/install_execution_engine.sh)（非 root `quant_exec` 部署 `quant-exec.service`）、[02_kill_switch_cli.py](./p4_execution_engine/02_kill_switch_cli.py)（CIO 紧急熔断/强平/解锁/对账 CLI）、[03_p4_drill_suite.py](./p4_execution_engine/03_p4_drill_suite.py)（6/6 离线红蓝演练 + `--mode demo-live` + `>=99%` 信号一致性校验）、[README_P4_部署与验收手册.md](./p4_execution_engine/README_P4_部署与验收手册.md)。

### 模块 5：n8n 11 条现行生效工作流唯一总账（旧版全部归档于 `archive/n8n_workflows_legacy/`）

| 编号 | 现行生效工作流文件 | 触发方式 | 核心职责与关键防御 |
| :--- | :--- | :--- | :--- |
| **WF-01 v3** | [WF-01_market_bars_ingest_v3_dynamic_selfheal.json](./p2_n8n_workflows/WF-01_market_bars_ingest_v3_dynamic_selfheal.json) | 每 15 分钟 | 动态读 `symbol_registry` 入库 `market_bars` + `/diagnose` 单次自愈重试 |
| **WF-02 v3** | [WF-02_macro_blackout_events_v3_dynamic_aaia.json](./p3_5_aaia_blackbox/n8n_workflows/WF-02_macro_blackout_events_v3_dynamic_aaia.json) | 每日定时 | 按 `symbol_registry` & `blackout_tags` 动态生成禁交易窗 + Hex Guard + AAIA |
| **WF-03** | [WF-03_signal_execution_pipeline.json](./p4_execution_engine/n8n_workflows/WF-03_signal_execution_pipeline.json) | 每 15m / Webhook `wf03/run-cycle` | **P4** 零 LLM 热路径：前置门禁 → `:8704/exec/sync-risk-context` → 逐策略评估下单 + Hex Guard 审计 |
| **WF-04 v3** | [WF-04_pm_daily_report_v3_l0_risk.json](./p3_6_global_risk_layer/n8n_workflows/WF-04_pm_daily_report_v3_l0_risk.json) | 周二~六 05:30 | 聚合 24h 运营指标 + 注入 FRM `/cro-brief`（超时降级）→ `pm` 日结落 AAIA 推飞书 |
| **WF-05** | [WF-05_strategy_gate_fsm.json](./p3_research_pipeline/n8n_workflows/WF-05_strategy_gate_fsm.json) | Webhook `wf05/advance` | 严格控制 `G0→G1→G2→G3` 状态流转（跳关 409、回测失败 422）+ Hex Guard |
| **WF-06 v3** | [WF-06_ic_committee_review_v3_l0_risk.json](./p3_6_global_risk_layer/n8n_workflows/WF-06_ic_committee_review_v3_l0_risk.json) | Webhook `wf06/ic-review` | 聚合审计链 + OOS + FRM `/cro-brief` (`Snapshot #hash`) → 四席串行对抗 → Fail-Closed 落 AAIA |
| **WF-07 v2** | [WF-07_heartbeat_watchdog_v2_selfheal.json](./p2_n8n_workflows/WF-07_heartbeat_watchdog_v2_selfheal.json) | 每分钟 | 经 `:8701` 心跳落 `account_snapshot`；10m 自愈冷却 + 3 次熔断 + 30m 告警防风暴 |
| **WF-08** | [WF-08_execution_reconcile_and_killswitch.json](./p4_execution_engine/n8n_workflows/WF-08_execution_reconcile_and_killswitch.json) | 每 5m / Webhook `wf08/kill-switch` | **P4** 三向对账（PG vs MT5 vs SL）+ 15m 告警冷却 + 独立高危凭据 Kill Switch P0 广播 |
| **WF-09 v2** | [WF-09_mac_queue_dispatcher_v2_aaia.json](./p3_5_aaia_blackbox/n8n_workflows/WF-09_mac_queue_dispatcher_v2_aaia.json) | 每 2 分钟 | 探测 Mac `100.91.179.27:8651/health` 派发 `research_queue`，含假阳性退回与 `gemini-4-neon` 供应链准确落库 |
| **WF-10** | [WF-10_l0_global_risk_sync.json](./p3_6_global_risk_layer/n8n_workflows/WF-10_l0_global_risk_sync.json) | 每交易日 06:30 | 同步 FRM `:8703` 14d 因果历史 + 15 条 PIT 序列 + 只追加快照留档 + 体制跃升飞书预警 |
| **WF-11** | [WF-11_universe_admission_review.json](./p3_5_aaia_blackbox/n8n_workflows/WF-11_universe_admission_review.json) | Webhook `wf11/universe-propose` | 接收 Mac 动态选标提案 → 独立重核 HK 目录与 12 上限 → 二防 `risk` 对抗 → Fail-Closed AAIA + 飞书审批卡 |

### 模块 6：AAIA 黑匣子、审批 CLI 与全栈指挥中心 V3（P3.5 / P3.6 / P3.7 / P4）
- **核心 CLI**：[02_record_cio_signoff.py](./p3_5_aaia_blackbox/02_record_cio_signoff.py)、[03_aaia_audit_runner.py](./p3_5_aaia_blackbox/03_aaia_audit_runner.py)、[04_explain_decision.py](./p3_5_aaia_blackbox/04_explain_decision.py)、[05_approve_universe_proposal.py](./p3_5_aaia_blackbox/05_approve_universe_proposal.py)、[02_kill_switch_cli.py](./p4_execution_engine/02_kill_switch_cli.py)。
- **Docker Web 指挥中心 V3（`:8710`）**：[web_console/](./p3_5_aaia_blackbox/web_console/)（7 大功能视图含「全球风险历史(L0)」+ P4 只读执行与对账监控面板 `/api/p4/execution-summary`（零写权、零 `EXEC_AUTH_TOKEN`）+ Mac `:8650` 在线模型热切 + 动态品种诊断 + Chrome DevTools 7/7 QA 清零 + 全 Token 实时脱敏）。

---

## 三、P0 ~ P5 阶段性里程碑验收总账

| 阶段 | 完成时间 | 里程碑核心交付 | 关键实证与测试指标 | 详细复盘 / 计划 |
| :--- | :---: | :--- | :--- | :--- |
| **P0 基础设施** | 2026-11-13 | `quant_ops`、`quant_gitea`、10 席独立进程、`n8n` 收敛 | 10 席独立 PID 监听；Tool Calling 20/20 (100%) | [P0_实施复盘与故障排查手册.md](./p0_setup/P0_实施复盘与故障排查手册.md) |
| **P1 / P1.1 香港执行桥与自愈** | 2026-12-10 | Tailscale+Surge 治理、`:8700` 只读桥、Dead-man Switch、`/diagnose` 与 IPC 自愈 | 断网 `Degraded→Frozen` 演练、3 组自愈 E2E 与 DOM/API 全绿 | [P1_实施复盘与架构原理全解.md](./p1_hk_bridge/P1_实施复盘与架构原理全解.md) / [HK_MT5_SelfHeal_Implementation_Plan.md](./p1_hk_bridge/HK_MT5_SelfHeal_Implementation_Plan.md) |
| **P2 只读运营 + 3-2-1 备份** | 2026-12 | `:8701` 签名中继、`WF-01/02/04/07`、4TB+Synology NAS 灾备 | 连续日结送达（心跳 `1440/1440 Normal`）；三级备份实测通过 | [P2_实施复盘与架构原理全解.md](./p2_n8n_workflows/P2_实施复盘与架构原理全解.md) |
| **P3 研发管线 + 投委会** | 2026-12-08 | `30,170+` K 线、`:8702` OOS 隔离沙箱、`WF-05/06/09` | 金丝雀 **4/4 全拦截**；基线走通 `G0→G4` 实测投委会对抗与飞书弹窗 | [P3_实施复盘与验收报告.md](./p3_research_pipeline/P3_实施复盘与验收报告.md) |
| **P3.5 AAIA 黑匣子 + Web V3** | 2026-12-09 | `agent_decision_log` SHA-256 链、`02/03/04` 套件、`:8710` 指挥中心 | `quant_app` 防篡改实证通过；全表哈希链 0 断链 | [AAIA_Decision_Blackbox_Implementation_Plan.md](./p3_5_aaia_blackbox/AAIA_Decision_Blackbox_Implementation_Plan.md) |
| **P3.6 L0 全球宏观风险过滤层 + Mac 动态切换** | 2026-12-22 | FRM `:8703` 因果算核 + 6 桶闸门、双表历史归档、`WF-10`、`WF-04/06 v3`、`:8702` PIT 注入与 A/B 过滤、Mac `gemini-4-neon (high)` + `:8650` 热切桥、`:8710` L0 历史区 | FRM `mypy --strict` (22/22) + `pytest` (Prefix-Invariance `<1e-9`) 全绿；Chrome DevTools 7/7 Bug 清零 | [L0_Global_Risk_Filter_Implementation_Plan.md](./p3_6_global_risk_layer/L0_Global_Risk_Filter_Implementation_Plan.md) / [README_P3_6_部署与实弹验收手册.md](./p3_6_global_risk_layer/README_P3_6_部署与实弹验收手册.md) |
| **P3.7 动态标的物选择模块（合龙重编 `WF-11`）** | 2026-12-22 | HK `/symbols/catalog`、`:8702` 70% IS 选标门面、5 维确定性打分与 `mac_universe_selector.py`、`WF-11` 对抗评审、`05_approve_universe_proposal.py`、`WF-01/02 v3` 去硬编码与全仓双轨无损合龙 | 全套单元测试（含合并集成测试）100% 通过、零冲突、零密钥泄露 | [README_Universe_Selection_部署与验收手册.md](./p3_research_pipeline/README_Universe_Selection_部署与验收手册.md) / [2026-12-22-repo-consolidation-and-decision-blueprint.md](./docs/superpowers/plans/2026-12-22-repo-consolidation-and-decision-blueprint.md) |
| **P4 Demo 受控执行引擎** | ⏳ 代码与离线演练就绪（待实机验收） | 补齐回测 Swap/跳空成本建模、P4 DDL 与防篡改权限、HK `1404139` (`trade_mode=0`) 四重锁死 + L1/L3 硬风控、NUC **`:8704`** 执行引擎（避让 FRM `:8703` + L0/L2 风控 + 同源沙箱）、`WF-03/WF-08`、`02_kill_switch_cli.py`、`:8710` 只读面板与 `03_p4_drill_suite.py` | 全仓 141 项单元测试 100% PASS；离线红蓝演练 `03_p4_drill_suite.py --mode local-sim` **6/6 PASS**；待 Mac→NUC/HK 实机同步与 Demo `1404139` 实弹验收 | [P4_Implementation_Plan.md](./p4_execution_engine/P4_Implementation_Plan.md) / [README_P4_部署与验收手册.md](./p4_execution_engine/README_P4_部署与验收手册.md) |
| **P5 小资金实盘** | ⏳ 远期规划 | 经人类 CIO 明确签字后以 5% 目标资金进入实盘 G6 孵化 | 待 P4 Demo 连续稳定与四大红蓝演练全绿后启动 | — |

---

## 关联连接

- [[Quant_Team_全链路流程步骤与决策原理机制手册]] — **6 大全链路操作步骤与 5 大决策引擎核心原理机制**
- [[资深量化交易团队组织架构与决策流程]] — 12 角色完整 System Prompt 模板与 G0–G9 规范
- [[Hermes+n8n量化团队编排实施方案]] — 原始编排方案与硬风控阈值基线
- [[P0_实施复盘与故障排查手册]] / [[P1_实施复盘与架构原理全解]] / [[P2_实施复盘与架构原理全解]] / [[P3_实施复盘与验收报告]]
- [[L0_Global_Risk_Filter_Implementation_Plan]] / [[ChromeDevTools_QA_Bug_Log]] / [[README_P3_6_部署与实弹验收手册]]
- [[README_Universe_Selection_部署与验收手册]] / [[P4_Implementation_Plan]] / [[README_P4_部署与验收手册]]
