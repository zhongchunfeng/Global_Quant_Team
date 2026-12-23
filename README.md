# Global Quant Team

机构级多智能体量化交易与合规治理系统（Mac 研发算力面 + Intel NUC 24×7 控制/L0 风控/裁判/审计面 + HK WinServer MT5 执行面 + Synology NAS 离线冷归档）。

> **全链路流程、操作步骤与决策原理权威手册**：[Quant_Team_全链路流程步骤与决策原理机制手册.md](./Quant_Team_全链路流程步骤与决策原理机制手册.md)  
> **单一真相来源（架构、端口与里程碑总账）**：[Quant_Team_系统全景架构与P0-P3里程碑总览.md](./Quant_Team_系统全景架构与P0-P3里程碑总览.md)  
> **12 角色 System Prompt 与 G0–G9 规范**：[资深量化交易团队组织架构与决策流程.md](./资深量化交易团队组织架构与决策流程.md)  
> **初始编排与硬风控阈值定稿基线**：[Hermes+n8n量化团队编排实施方案.md](./Hermes+n8n量化团队编排实施方案.md)

---

## 目录结构（受运行时契约保护）

> **注意**：`p0_setup`、`p1_hk_bridge`、`p3_research_pipeline`、`p3_5_aaia_blackbox`、`p3_6_global_risk_layer` 五个目录名被 [web_console/app/main.py](./p3_5_aaia_blackbox/web_console/app/main.py)、[web_console/docker-compose.yml](./p3_5_aaia_blackbox/web_console/docker-compose.yml)、[03_hk_mt5_diagnose_and_heal.py](./p1_hk_bridge/03_hk_mt5_diagnose_and_heal.py) 与 [scripts/sync_to_nuc.sh](./scripts/sync_to_nuc.sh) 强引用，严禁随意重命名。

| 目录 | 阶段 / 职责 | 关键交付物 |
| :--- | :--- | :--- |
| [p0_setup/](./p0_setup/) | **P0 基础设施 + Mac 模型热切** | `quant_ops` 核心表 DDL、10 席独立进程初始化脚本、`05_switch_mac_hermes_llm.sh`、`mac_llm_admin_agent.py`（`:8650`）、容器收敛配置 |
| [p1_hk_bridge/](./p1_hk_bridge/) | **P1 香港执行桥 + P4 受控写通道** | `mt5_bridge.py`（HMAC-SHA256 + Dead-man Switch + `/diagnose` + `/symbols/catalog` + P4 四重防实盘锁死 `/exec/*`）、`exec_risk_guard.py`（L1/L3 硬风控与 SQLite WAL 幂等）、`03_hk_mt5_diagnose_and_heal.py` |
| [p2_n8n_workflows/](./p2_n8n_workflows/) | **P2 只读运营 + 3-2-1 备份** | `nuc_bridge_relay.py`（`:8701` 签名中继 + `/symbols/catalog`）、`WF-01 v3`、`WF-07 v2`、4TB 日备 + Synology NAS 周归档脚本 |
| [p3_research_pipeline/](./p3_research_pipeline/) | **P3 研发管线 + P3.7 动态选标 + OOS 隔离** | NUC `:8702` 确定性回测（L0 PIT 风险注入 + P4 Swap/跳空成本建模 + `/universe/*` 选标门面）、`universe_scoring.py` & `mac_universe_selector.py`、`template_macro_filtered_strategy.py`、`WF-05` |
| [p3_5_aaia_blackbox/](./p3_5_aaia_blackbox/) | **P3.5 AAIA 黑匣子 + Web 指挥中心 V3 + `WF-11`** | `agent_decision_log` 防篡改哈希链、`02/03/04/05` 签字/审计/溯源/标的审批 CLI、`WF-02 v3`/`09 v2`/`11` 工作流、Docker Web 指挥中心 (`:8710`, 7 视图 + P4 只读执行监控面板) |
| [p3_6_global_risk_layer/](./p3_6_global_risk_layer/) | **P3.6 L0 全球宏观风险过滤层** | `global_risk_regime_history` / `global_risk_snapshot_log` / `global_risk_model_snapshots` / `global_risk_vertex_history` DDL、`02_sync_frm_global_risk.py`、`WF-04 v3`/`06 v3`/`10`、Chrome DevTools QA 台账与部署手册 |
| [p4_execution_engine/](./p4_execution_engine/) | **P4 Demo 受控执行引擎（代码、测试与离线 6/6 红蓝演练就绪，待实机同步验收）** | [P4_Implementation_Plan.md](./p4_execution_engine/P4_Implementation_Plan.md)、[README_P4_部署与验收手册.md](./p4_execution_engine/README_P4_部署与验收手册.md)、`nuc_execution_engine.py`（`:8704` 避让 FRM `:8703` + L0/L2 硬风控 + 同源沙箱）、`01_init_p4_tables.sql`、`02_kill_switch_cli.py`、`03_p4_drill_suite.py`、`WF-03`/`WF-08` |
| [tests/](./tests/) | **自动化回归测试套件** | `tests/unit/` + `tests/universe_selection/` + `tests/integration/` + `tests/p4_execution/`（全仓 141 项测试：L0 PIT、动态选标、WF-10/11、Web 指挥中心、Swap/跳空、L1/L2/L3 与离线 6/6 红蓝演练） |
| [scripts/](./scripts/) | **统一运维工具** | [sync_to_nuc.sh](./scripts/sync_to_nuc.sh)（Mac → NUC 一键幂等同步 7 大核心目录，支持 `DRY_RUN=1`） |
| [archive/](./archive/) | **历史归档** | 已被新版超集替代的旧版 n8n 工作流 JSON 与早期 `Quant_Ops_Backup/`（仅供溯源，勿直接覆盖生产） |

---

## 现行生效的 11 条 n8n 工作流唯一总账

| 编号 | 现行生效文件 | 状态说明 |
| :--- | :--- | :--- |
| **WF-01 v3** | [WF-01_market_bars_ingest_v3_dynamic_selfheal.json](./p2_n8n_workflows/WF-01_market_bars_ingest_v3_dynamic_selfheal.json) | 动态读取 `symbol_registry` + HK IPC 诊断与单次自愈 |
| **WF-02 v3** | [WF-02_macro_blackout_events_v3_dynamic_aaia.json](./p3_5_aaia_blackbox/n8n_workflows/WF-02_macro_blackout_events_v3_dynamic_aaia.json) | 按 `symbol_registry` 与 `blackout_tags` 动态生成宏观禁交易窗 + AAIA 黑匣子 |
| **WF-03** | [WF-03_signal_execution_pipeline.json](./p4_execution_engine/n8n_workflows/WF-03_signal_execution_pipeline.json) | **P4** 确定性信号执行流水线（零 LLM 热路径 + `:8704` 同源评估下单 + Hex Guard） |
| **WF-04 v3** | [WF-04_pm_daily_report_v3_l0_risk.json](./p3_6_global_risk_layer/n8n_workflows/WF-04_pm_daily_report_v3_l0_risk.json) | PM 每日运营日结 + L0 Global FRM `/cro-brief` 注入 + AAIA 黑匣子 |
| **WF-05** | [WF-05_strategy_gate_fsm.json](./p3_research_pipeline/n8n_workflows/WF-05_strategy_gate_fsm.json) | `G0 → G3` 防跳关状态机门禁（跳关 HTTP 409） |
| **WF-06 v3** | [WF-06_ic_committee_review_v3_l0_risk.json](./p3_6_global_risk_layer/n8n_workflows/WF-06_ic_committee_review_v3_l0_risk.json) | 投委会四方对抗评审 + L0 `/cro-brief` (`Snapshot #hash`) + Fail-Closed AAIA 黑匣子 |
| **WF-07 v2** | [WF-07_heartbeat_watchdog_v2_selfheal.json](./p2_n8n_workflows/WF-07_heartbeat_watchdog_v2_selfheal.json) | 跨境心跳监控 + 10 分钟冷却防风暴自愈（绝不解 `Frozen` 锁）+ 飞书告警 |
| **WF-08** | [WF-08_execution_reconcile_and_killswitch.json](./p4_execution_engine/n8n_workflows/WF-08_execution_reconcile_and_killswitch.json) | **P4** 5 分钟三向对账 / TCA 归因与独立鉴权 Kill Switch 紧急熔断工作流 |
| **WF-09 v2** | [WF-09_mac_queue_dispatcher_v2_aaia.json](./p3_5_aaia_blackbox/n8n_workflows/WF-09_mac_queue_dispatcher_v2_aaia.json) | Mac 异步研究队列派发 + 假阳性拦截 + `gemini-4-neon` 供应链准确入库 |
| **WF-10** | [WF-10_l0_global_risk_sync.json](./p3_6_global_risk_layer/n8n_workflows/WF-10_l0_global_risk_sync.json) | **P3.6** L0 全球宏观风险因果日频历史同步 + 15 条 PIT 序列 + 只追加快照留档与体制预警 |
| **WF-11** | [WF-11_universe_admission_review.json](./p3_5_aaia_blackbox/n8n_workflows/WF-11_universe_admission_review.json) | **P3.7** Mac 动态选标提案复核 + DeepSeek 二防风控对抗 + Fail-Closed AAIA + 飞书 CIO 审批卡 |

---

## 常用运维与测试命令

```bash
# 1. 本地全量回归测试（标准库零依赖）
python3 -m unittest discover -s tests -p 'test_*.py' -v

# 2. 演练同步到 NUC（不实际写入）
DRY_RUN=1 ./scripts/sync_to_nuc.sh

# 3. 正式同步 7 大核心目录至 NUC ~/docker/（自动排除 .env / .DS_Store / 缓存）
./scripts/sync_to_nuc.sh

# 4. P4 离线全真 6/6 红蓝对抗演练
python3 p4_execution_engine/03_p4_drill_suite.py --mode local-sim
```

---

## 里程碑进度

- [x] **P0**：基础设施、`quant_ops`、10 席 Hermes 独立进程、Gitea
- [x] **P1 / P1.1**：HK MT5 只读执行桥、Tailscale 零信任、Dead-man Switch 与 IPC 闭环自愈
- [x] **P2**：NUC 签名中继（`:8701`）、只读运营工作流、4TB + Synology NAS 3-2-1 备份
- [x] **P3**：30,170+ K 线回补、OOS 物理隔离回测沙箱（`:8702`）、`WF-05/06/09` 与金丝雀 4/4 通关
- [x] **P3.5**：ISACA AAIA 决策黑匣子、7 域合规审计器、决策溯源器、Web 全栈指挥中心 V3（`:8710`）
- [x] **P3.6（L0 全球宏观风险过滤层 + Mac 动态切换）**：Global FRM V2（`:8703`）严格因果零前视算核、6 大资产桶通用闸门、`WF-10` & `WF-04/06 v3`、`:8702` PIT 风险注入与 A/B 对照、Mac 3 席切换至 `gemini-4-neon (high)` + `:8650` 受控桥、`:8710` L0 历史视图与 Chrome DevTools 7/7 Bug 清零
- [x] **P3.7（动态标的物选择模块 & 全仓双轨合龙）**：HK `/symbols/catalog`、`:8702` 70% IS 选标门面、5 维打分与 `mac_universe_selector.py`、重编 `WF-11` 消除撞号、`05_approve_universe_proposal.py`、`WF-01/02 v3` 去硬编码与全仓双轨无损合龙
- [ ] **P4（代码、测试与离线 6/6 红蓝演练就绪，待实机同步验收）**：回测 Swap/跳空成本补齐、HK MT5 Demo (`1404139`, `trade_mode=0`) 四重防实盘锁死、NUC **`:8704`** 执行引擎（避让 FRM `:8703`）、L0/L1/L2/L3 硬风控、`WF-03/WF-08`、`02_kill_switch_cli.py` 与 `:8710` 只读监控面板（详单见 [README_P4_部署与验收手册.md](./p4_execution_engine/README_P4_部署与验收手册.md)）
- [ ] **P5（远期）**：经人类 CIO 签字后以 5% 目标资金切入 G6 小资金实盘
