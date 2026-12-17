# Global Quant Team

机构级多智能体量化交易与合规治理系统（Mac 研发算力面 + Intel NUC 24×7 控制/裁判/审计面 + HK WinServer MT5 执行面 + Synology NAS 离线冷归档）。

> **单一真相来源（架构与配置总账）**：[Quant_Team_系统全景架构与P0-P3.5里程碑总览.md](./Quant_Team_系统全景架构与P0-P3里程碑总览.md)  
> **顶层编排与风控定稿**：[Hermes+n8n量化团队编排实施方案.md](./Hermes+n8n量化团队编排实施方案.md)  
> **组织架构与 G0–G9 规范**：[资深量化交易团队组织架构与决策流程.md](./资深量化交易团队组织架构与决策流程.md)

---

## 目录结构（受运行时契约保护）

> **注意**：`p0_setup`、`p1_hk_bridge`、`p3_research_pipeline`、`p3_5_aaia_blackbox` 四个目录名被 [web_console/app/main.py](./p3_5_aaia_blackbox/web_console/app/main.py)、[web_console/docker-compose.yml](./p3_5_aaia_blackbox/web_console/docker-compose.yml) 与 [03_hk_mt5_diagnose_and_heal.py](./p1_hk_bridge/03_hk_mt5_diagnose_and_heal.py) 强引用，严禁随意重命名。

| 目录 | 阶段 / 职责 | 关键交付物 |
| :--- | :--- | :--- |
| [p0_setup/](./p0_setup/) | **P0 基础设施** | `quant_ops` 核心表 DDL、10 席 Hermes 独立进程脚本、容器收敛配置、Tool Calling 压测 |
| [p1_hk_bridge/](./p1_hk_bridge/) | **P1 香港执行桥 + IPC 自愈** | `mt5_bridge.py`（HMAC-SHA256 + Dead-man Switch + `/diagnose` + `/admin/reconnect-mt5`）、`03_hk_mt5_diagnose_and_heal.py`、Tailscale/Surge 治理手册 |
| [p2_n8n_workflows/](./p2_n8n_workflows/) | **P2 只读运营 + 3-2-1 备份** | `nuc_bridge_relay.py`（`:8701` 签名中继）、`WF-01`/`WF-07` 自愈版 JSON、4TB 日备 + Synology NAS 周归档脚本 |
| [p3_research_pipeline/](./p3_research_pipeline/) | **P3 研发管线 + OOS 隔离 + 投委会** | NUC `:8702` 确定性回测引擎（AST 审计 + 断网 Docker 沙箱 + DSR）、Mac 研发套件、`WF-05` 状态机、金丝雀与基线验收脚本 |
| [p3_5_aaia_blackbox/](./p3_5_aaia_blackbox/) | **P3.5 AAIA 黑匣子 + Web 指挥中心 V3** | `agent_decision_log` 防篡改哈希链、7 域合规审计器 `03_aaia_audit_runner.py`、决策溯源器 `04_explain_decision.py`、4 条 AAIA 升级版工作流、Docker Web 指挥中心 (`:8710`) |
| [scripts/](./scripts/) | **统一运维工具** | [sync_to_nuc.sh](./scripts/sync_to_nuc.sh)（Mac → NUC 一键幂等同步脚本，支持 `DRY_RUN=1`） |
| [archive/](./archive/) | **历史归档** | 已被新版超集替代的旧版 n8n 工作流 JSON（仅供溯源，勿直接导入覆盖生产） |

---

## 现行生效的 7 条 n8n 工作流清单

| 编号 | 现行生效文件 | 状态说明 |
| :--- | :--- | :--- |
| **WF-01** | [WF-01_market_bars_ingest_v2_selfheal.json](./p2_n8n_workflows/WF-01_market_bars_ingest_v2_selfheal.json) | 现行带 HK IPC 诊断与单次自愈版（⚠️ **已知技术债**：[WF-01_market_bars_ingest_v2.json](./p3_research_pipeline/WF-01_market_bars_ingest_v2.json) 含动态读取 `symbol_registry`，两分支待合并为 `v3`） |
| **WF-02** | [WF-02_macro_blackout_events_v2_aaia.json](./p3_5_aaia_blackbox/n8n_workflows/WF-02_macro_blackout_events_v2_aaia.json) | 宏观禁交易窗 + AAIA 黑匣子落库 |
| **WF-04** | [WF-04_pm_daily_report_v2_aaia.json](./p3_5_aaia_blackbox/n8n_workflows/WF-04_pm_daily_report_v2_aaia.json) | PM 每日运营日结 + AAIA 黑匣子落库 |
| **WF-05** | [WF-05_strategy_gate_fsm.json](./p3_research_pipeline/n8n_workflows/WF-05_strategy_gate_fsm.json) | G0 → G4 防跳关状态机门禁 |
| **WF-06** | [WF-06_ic_committee_review_v2_aaia.json](./p3_5_aaia_blackbox/n8n_workflows/WF-06_ic_committee_review_v2_aaia.json) | 投委会四方对抗评审 + AAIA 黑匣子（Fail-Closed） |
| **WF-07** | [WF-07_heartbeat_watchdog_v2_selfheal.json](./p2_n8n_workflows/WF-07_heartbeat_watchdog_v2_selfheal.json) | 跨境心跳监控 + 10 分钟冷却防风暴自愈 + 飞书告警 |
| **WF-09** | [WF-09_mac_queue_dispatcher_v2_aaia.json](./p3_5_aaia_blackbox/n8n_workflows/WF-09_mac_queue_dispatcher_v2_aaia.json) | Mac 异步研究队列派发 + 假阳性拦截 + AAIA 黑匣子 |

---

## 常用运维命令

```bash
# 1. 演练同步到 NUC（不实际写入）
DRY_RUN=1 ./scripts/sync_to_nuc.sh

# 2. 正式同步交付物至 NUC ~/docker/（自动排除 .env / .DS_Store / 缓存）
./scripts/sync_to_nuc.sh
```

---

## 里程碑进度

- [x] **P0**：基础设施、`quant_ops`、10 席 Hermes 独立进程、Gitea
- [x] **P1**：HK MT5 只读执行桥、Tailscale 零信任、Dead-man Switch 与 IPC 闭环自愈
- [x] **P2**：NUC 签名中继、只读运营工作流、4TB + Synology NAS 3-2-1 备份
- [x] **P3**：30,170+ K 线回补、OOS 物理隔离回测沙箱、`WF-05/06/09` 与金丝雀 4/4 通关
- [x] **P3.5**：ISACA AAIA 决策黑匣子、7 域合规审计器、决策溯源器、Web 全栈指挥中心 V3（代码与方案已齐备，待确认实机验收闭环）
- [ ] **P4（下一阶段）**：HK MT5 Demo (`1404139`, `trade_mode=0`) 受控下单、L1/L2/L3 硬风控、`WF-03/WF-08` 与回测 Swap/跳空成本补齐
- [ ] **P5（远期）**：经人类 CIO 签字后以 5% 目标资金切入 G6 小资金实盘
