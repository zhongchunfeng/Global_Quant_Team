---
title: "Quant Team 系统全景架构、核心机制与 P0-P3.5 里程碑总览"
type: synthesis
tags: [量化交易, 系统架构, HermesAgent, n8n, MT5, Tailscale, PostgreSQL, CISA合规, AAIA, 里程碑总览]
sources:
  - Hermes+n8n量化团队编排实施方案.md
  - p0_setup/P0_实施复盘与故障排查手册.md
  - p1_hk_bridge/P1_实施复盘与架构原理全解.md
  - p1_hk_bridge/HK_MT5_SelfHeal_Implementation_Plan.md
  - p2_n8n_workflows/P2_实施复盘与架构原理全解.md
  - p3_research_pipeline/P3_实施复盘与验收报告.md
  - p3_5_aaia_blackbox/AAIA_Decision_Blackbox_Implementation_Plan.md
  - p3_5_aaia_blackbox/web_console/Web_Console_Implementation_Plan.md
last_updated: 2026-12-18
---

# Quant Team 系统全景架构、核心机制与 P0-P3.5 里程碑总览

> **单一真相来源（Single Source of Truth）**：本文档整合了截至 **2026-12-17** 的 **P0 → P3.5** 全部最新配置、功能需求、模块划分、底层工程机制、端到端运行流程与里程碑实证。后续新增配置或演进以本文档与各子目录实机代码为准。

---

## 一、现行实机配置总账（最新生效基准）

### 1.1 四节点零信任基础设施拓扑

| 节点 | 硬件 / 系统 | 通信地址（现行生效） | 核心服务与监听端口 | 角色定位 |
| :--- | :--- | :--- | :--- | :--- |
| **Mac** | MacBook Pro M5 Pro (macOS) | Tailscale **`100.91.179.27`**<br>（已弃用易漂移局域网 DHCP IP） | • **oMLX** `127.0.0.1:8888`（`Qwen4-35B-A3B-4bit`）<br>• Hermes 3 席独立网关：`100.91.179.27:8651~8653` | 间歇在线研究算力面 |
| **NUC** | Intel NUC 48GB · Kali Rolling | Tailscale **`100.75.93.73`**<br>Docker 网桥 `172.17.0.1`<br>4TB 磁盘 `/mnt/toshiba` | • `n8n_app` `127.0.0.1:5678`（Cloudflare Tunnel `n8n.quuda.com`, `--protocol http2`）<br>• `n8n_postgres` PG16（`quant_ops` 库，最小特权 `quant_app`）<br>• `quant_gitea` `127.0.0.1:3001`（`quant-strategies`, `main` 保护）<br>• `quant-bridge-relay.service` `172.17.0.1:8701`<br>• `quant-backtest.service` `172.17.0.1:8702`<br>• `quant_ops_console` Web 指挥中心 `100.75.93.73:8710`（零 `docker.sock`）<br>• Hermes 7 席独立网关：`172.17.0.1:8643~8649` | **24×7 控制面、裁判面与审计中枢** |
| **HK** | 腾讯云香港 WinServer 2022 | Tailscale **`100.84.210.46`**<br>公网 `124.156.103.115`（已关 3389，仅放行 `UDP:41641`） | • **MT5 Terminal**（`VTMarkets-Demo`, 账号 `1404139`, `trade_mode=0`, 100x, 净值 `~99,981.89 USD`）<br>• FastAPI 只读执行桥 `mt5_bridge.py` (`100.84.210.46:8700`)<br>• 飞书直连告警通道（脱网保底） | **24×5 执行面（无 LLM）** |
| **NAS** | Synology NAS | 内网 **`192.168.124.13`** | • `rsync` 模块 `QuantArchive/weekly/`（最小权限账号 `quant_backup`，密钥文件 `/etc/quant-bridge/nas_rsync.pass`） | Tier-2 异机离线冷归档 |

### 1.2 10 席 Hermes 多智能体 + 确定性引擎矩阵（现行最新模型）

| 岗位 | Profile / 服务 | 宿主机与监听端点 | 现行模型 / 实现 | 权限边界（CISA 最小特权） |
| :--- | :--- | :--- | :--- | :--- |
| 量化研究员 | `researcher` | Mac `100.91.179.27:8651` | Google OAuth · **`gemini-4-neon`** | 只读 IS 数据、动态标的筛选提案与研报 |
| 组合构建 | `constructor` | Mac `100.91.179.27:8652` | Google OAuth · **`gemini-4-neon`** | 只读 IS 数据、组合相关性、时段互补与权重 |
| 量化开发 | `quantdev` | Mac `100.91.179.27:8653` | oMLX · **`Qwen4-35B-A3B-4bit`** | 实现 `BaseStrategy`、Gitea 提 PR（禁合 `main`，源码留本地） |
| 独立复核官 | `validator` | NUC `172.17.0.1:8643` | DeepSeek · `deepseek-chat` | 禁调工具；仅看文字描述与 `:8702` 指标盲审挑刺 |
| CRO 首席风控 | `risk` | NUC `172.17.0.1:8644` | DeepSeek · `deepseek-reasoner` | 禁调工具；尾部风险审查、拥有**一票否决权 (`veto`)** |
| 组合经理 PM | `pm` | NUC `172.17.0.1:8645` | DeepSeek · `deepseek-chat` | 只读 24h 数据库聚合快照生成运营日结 |
| 合规审计官 | `compliance` | NUC `172.17.0.1:8646` | DeepSeek · `deepseek-chat` | 核验 `gate_artifact` 与 `audit_log` 顺序与完整性 |
| CIO 投委会顾问 | `cio-advisor` | NUC `172.17.0.1:8647` | Gemini · **`gemini-4-carbon`** | 汇总三方评审、执行 6 个月 Pre-mortem 事前验尸 |
| 宏观事件官 | `macro` | NUC `172.17.0.1:8648` | Gemini · `gemini-3.8-flash` (+ Grounding) | 每日生成 `blackout_events` 高危禁交易窗口 |
| SRE 运维官 | `sre` | NUC `172.17.0.1:8649` | `quick_commands` + `gemini-3.5-flash-lite` | 只读排障诊断 |
| 数据/回测/执行 | 无 LLM | `:8700` / `:8701` / `:8702` | **100% 确定性 Python 代码** | 杜绝模型算术幻觉、零密钥外泄 |

### 1.3 HK MT5 实探交易标的规格（`symbol_registry` 真相表）

| 品种 (`symbol`) | 资产类 | 小数位 / Point | 合约乘数 / Tick Value | 最小手数 / 步长 | `filling_mode` | `trade_stops_level` | 滑点容忍 / 单策略手数上限 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`XAUUSD-ECN`** | `METAL` | `2` / `0.01` | `100.0` / `1.0` | `0.01` / `0.01` | `2` (IOC) | `20` (`$0.20`) | `30 pts` / `0.10` 手 |
| **`NAS100.`** | `INDEX` | `2` / `0.01` | `1.0` / `0.01` | `0.1` / `0.1` | `2` (IOC) | `0` | `50 pts` / `0.50` 手 |

---

## 二、核心功能需求重梳（第一性原理视角）

系统围绕**“用机构级治理把 AI 量化从玩具变成耐审生产系统”**拆解出五大不可妥协的核心需求：

1. **职责彻底分离（制衡而非一团和气）**：研究产创意（Mac）≠ 裁判算绩效（NUC `:8702`）≠ 盲审挑刺/一票否决（NUC 投委会）≠ 资金执行（HK MT5）≠ 最终拍板（人类 CIO）。
2. **物理根绝算术幻觉与过拟合**：严禁 LLM 口算夏普或自行读取 OOS；回测必须由确定性事件驱动引擎在**断网沙箱**中执行，IS/OOS 物理隔离且强制记账（`oos_eval_log` + Deflated Sharpe）。
3. **防跳关与不可篡改审计（CISA 合规）**：策略必须严格走 `G0 → G1 → G2 → G3 → G4`，任何跳关直接 HTTP 409；`audit_log` 与 `oos_eval_log` 在数据库层面 `REVOKE UPDATE, DELETE, TRUNCATE`。
4. **零信任与跨境容灾（24×7 自治）**：三端通信全走 Tailscale 加密内网、公网 3389 彻底关闭、NUC 失联时 HK 独立触发 Dead-man Switch 保护账户并直连飞书告警；数据落盘实行 4TB + NAS 3-2-1 备份。
5. **间歇算力解耦**：MacBook Pro 并非 24×7 常亮且可能外出切换网络，必须通过固定 Tailscale IP + 数据库异步队列（`research_queue`）解耦派发，离线安全排队、在线自动消费。

---

## 三、已实现模块全景清单

### 模块 1：零信任网络与基础设施加固（P0 / P1 / P3）
- **Tailscale + Surge 共存治理**：[Tailscale_零信任组网与Surge共存优化实战手册.md](./p1_hk_bridge/Tailscale_零信任组网与Surge共存优化实战手册.md) — 排除 `100.64.0.0/10` 冲突路由、HK 仅开 `UDP:41641` 并封杀公网 3389、Mac 研发网关统一收敛至 `100.91.179.27`。
- **容器与网关收敛**：[docker-compose.yaml](./p0_setup/docker-compose.yaml)、[docker-compose.override.yml](./p0_setup/docker-compose.override.yml)（`n8n` 收敛 `127.0.0.1:5678` + `EXECUTIONS_DATA_PRUNE=true / 168h`；`cloudflared` 锁定 `--protocol http2`；`quant_gitea` 跑在 `127.0.0.1:3001`）。
- **Hermes 10 席独立初始化脚本**：[02_init_nuc_hermes_profiles.sh](./p0_setup/02_init_nuc_hermes_profiles.sh)、[03_init_mac_hermes_profiles.sh](./p0_setup/03_init_mac_hermes_profiles.sh)。
- **一键部署同步脚本**：[sync_to_nuc.sh](./scripts/sync_to_nuc.sh)（自动排除 `.env` / `.DS_Store` / 缓存与运行产物，支持 `DRY_RUN=1`）。

### 模块 2：数据治理与 3-2-1 三级备份（P0 / P2 / P3 / P3.5）
- **PostgreSQL `quant_ops` 13 张核心账本**：
  - P0（[01_init_quant_ops_db.sql](./p0_setup/01_init_quant_ops_db.sql)）：`strategy`、`gate_artifact`、`audit_log`（只追加）、`exec_intent`、`account_snapshot`。
  - P2（[01_init_p2_tables.sql](./p2_n8n_workflows/01_init_p2_tables.sql)）：`market_bars`、`blackout_events`。
  - P3（[01_init_p3_tables.sql](./p3_research_pipeline/01_init_p3_tables.sql)）：`symbol_registry`、`macro_indicators`（PIT `release_time`）、`symbol_microstructure`、`research_queue`、`oos_eval_log`（只追加）。
  - P3.5（[01_init_aaia_blackbox.sql](./p3_5_aaia_blackbox/01_init_aaia_blackbox.sql)）：`agent_decision_log`（PG16 原生 `sha256` 哈希链只追加决策黑匣子）。
- **历史回补与多品种入库**：[02_backfill_historical_bars.py](./p3_research_pipeline/02_backfill_historical_bars.py)、[03_onboard_new_symbol_template.sql](./p3_research_pipeline/03_onboard_new_symbol_template.sql)。
- **三级灾备体系**：[daily_backup_4tb.sh](./p2_n8n_workflows/backup_archive/daily_backup_4tb.sh)（Tier-1 每日 `pg_dump` + Gitea/n8n/配置落 4TB）、[weekly_archive_nas.sh](./p2_n8n_workflows/backup_archive/weekly_archive_nas.sh)（Tier-2 每周 `rsync` 推 Synology NAS `QuantArchive`）、[install_backup_timers.sh](./p2_n8n_workflows/backup_archive/install_backup_timers.sh)。

### 模块 3：HK MT5 只读执行桥、IPC 闭环自愈与 NUC 签名中继（P1 / P1.1 / P2）
- **HK 执行桥（含 IPC 自愈加固）**：[mt5_bridge.py](./p1_hk_bridge/mt5_bridge.py)（HMAC-SHA256 验签、防重放时间戳、Dead-man Switch `180s Degraded / 900s Frozen`、飞书直连告警、`/admin/unfreeze`、线程安全重连器、`GET /diagnose`、`POST /admin/reconnect-mt5`）、[01_probe_mt5_symbols.py](./p1_hk_bridge/01_probe_mt5_symbols.py)、[03_hk_mt5_diagnose_and_heal.py](./p1_hk_bridge/03_hk_mt5_diagnose_and_heal.py)、[start_bridge.ps1](./p1_hk_bridge/start_bridge.ps1)。
- **NUC 宿主机签名中继**：[nuc_bridge_relay.py](./p2_n8n_workflows/nuc_bridge_relay.py)（`quant-bridge-relay.service` @ `172.17.0.1:8701`，白名单转发 `/heartbeat`、`/rates`、`/diagnose`、`/admin/reconnect-mt5`，隔离 HMAC 密钥不让 n8n 容器接触明文）。

### 模块 4：确定性回测引擎、OOS 物理隔离与 Mac 研发套件（P3）
- **策略契约与静态审计**：[strategy_sdk.py](./p3_research_pipeline/backtest_engine/strategy_sdk.py)（纯函数式 `BaseStrategy.on_bar(history, spec)`）、[ast_auditor.py](./p3_research_pipeline/backtest_engine/ast_auditor.py)（模块白名单 + 未来函数 `.shift(-)` 静态拦截）。
- **确定性撮合与断网沙箱**：[engine_core.py](./p3_research_pipeline/backtest_engine/engine_core.py)（T 收盘信号 → T+1 开盘撮合、强扣点差滑点、手数精度与 `stops_level` 强检、Deflated Sharpe）、[sandbox_runner.py](./p3_research_pipeline/backtest_engine/sandbox_runner.py)（`python:3.12-alpine` `--network=none --read-only`）、[oos_backtest_service.py](./p3_research_pipeline/backtest_engine/oos_backtest_service.py)（`quant-backtest.service` @ `:8702`）。
- **Mac 研发套件**：[template_strategy.py](./p3_research_pipeline/mac_dev_kit/template_strategy.py)、[local_is_research.py](./p3_research_pipeline/mac_dev_kit/local_is_research.py)。

### 模块 5：n8n 8 条全自动编排工作流（现行生效版，旧版归档于 `archive/n8n_workflows_legacy/`）

| 编号 | 现行生效工作流文件 | 触发方式 | 核心职责与关键防御 |
| :--- | :--- | :--- | :--- |
| **WF-01 v3** | [WF-01_market_bars_ingest_v3_dynamic_selfheal.json](./p2_n8n_workflows/WF-01_market_bars_ingest_v3_dynamic_selfheal.json) | 定时每 15 分钟 | 动态读取 `symbol_registry` 活跃品种入库 `market_bars` + 失败调用 `/diagnose` 与单次 IPC 自愈重试 |
| **WF-02 v3** | [WF-02_macro_blackout_events_v3_dynamic_aaia.json](./p3_5_aaia_blackbox/n8n_workflows/WF-02_macro_blackout_events_v3_dynamic_aaia.json) | 每日定时 | 按 `symbol_registry` 与 `blackout_tags` 动态调用 `macro (:8648)` 生成禁交易窗入 `blackout_events`、写入 AAIA 黑匣子并推飞书 |
| **WF-04** | [WF-04_pm_daily_report_v2_aaia.json](./p3_5_aaia_blackbox/n8n_workflows/WF-04_pm_daily_report_v2_aaia.json) | 周二~六 05:30 | 聚合 24h 净值/心跳可用率/K线/禁交易事件，调 `pm (:8645)` 生成简报、绑定输入快照落 AAIA 黑匣子并推飞书 |
| **WF-05** | [WF-05_strategy_gate_fsm.json](./p3_research_pipeline/n8n_workflows/WF-05_strategy_gate_fsm.json) | Webhook `wf05/advance` | 严格控制 `G0→G1→G2→G3` 状态流转（跳关 409、回测失败 422）、Hex 防拆参落库 `gate_artifact` + `audit_log` |
| **WF-06** | [WF-06_ic_committee_review_v2_aaia.json](./p3_5_aaia_blackbox/n8n_workflows/WF-06_ic_committee_review_v2_aaia.json) | Webhook `wf06/ic-review` | 扁平 SQL 拉取完整审计链 + OOS 快照 → 串行调用四席（超时 `180s`）→ Fail-Closed 全量写入 `agent_decision_log`（含 `reasoning_content`）+ 推飞书 |
| **WF-07** | [WF-07_heartbeat_watchdog_v2_selfheal.json](./p2_n8n_workflows/WF-07_heartbeat_watchdog_v2_selfheal.json) | 每分钟 | 经 `:8701` 发签名心跳入 `account_snapshot`；内置 10 分钟自愈冷却 + 3 次失败熔断 + 30 分钟告警防风暴与根因诊断推送 |
| **WF-09** | [WF-09_mac_queue_dispatcher_v2_aaia.json](./p3_5_aaia_blackbox/n8n_workflows/WF-09_mac_queue_dispatcher_v2_aaia.json) | 每 2 分钟 | 探测 `100.91.179.27:8651/health`，抢占 `research_queue` 路由至 Mac 3 席，含假阳性退回护栏、别名防污染与 AAIA 黑匣子落库 |
| **WF-10** | [WF-10_universe_admission_review.json](./p3_5_aaia_blackbox/n8n_workflows/WF-10_universe_admission_review.json) | Webhook `wf10/universe-propose` | 接收经 `:8702` 代理的 Mac 动态选标提案 → 独立重核 HK 合约目录与 12 上限 → 调二防 `risk (:8644)` 挑战 → Fail-Closed 落 AAIA + 飞书审批卡 |

### 模块 6：AAIA 决策黑匣子与 Quant Team 全栈指挥中心 V3（P3.5）
- **防篡改黑匣子与 HITL 签字**：[01_init_aaia_blackbox.sql](./p3_5_aaia_blackbox/01_init_aaia_blackbox.sql)（`pg_advisory_xact_lock` + PG16 `sha256()` 链式触发器）、[02_record_cio_signoff.py](./p3_5_aaia_blackbox/02_record_cio_signoff.py)（人类 CIO 不可变终审签字）。
- **自动化合规审计与决策溯源**：[03_aaia_audit_runner.py](./p3_5_aaia_blackbox/03_aaia_audit_runner.py)（A1~A7 七大审计域，Critical/High/Medium/Low 分级底稿）、[04_explain_decision.py](./p3_5_aaia_blackbox/04_explain_decision.py)（跨 5 表零幻觉取证 + 现场哈希验真 + 脱敏门禁）。
- **Docker Web 指挥中心 V3**：[web_console/](./p3_5_aaia_blackbox/web_console/)（FastAPI + 异步流式任务引擎 + 左侧 6 视图 SPA，监听 `100.75.93.73:8710`，零 `docker.sock`、UID 1000 非 root、白名单 `shell=False` 执行、A2 出口脱敏）。

---

## 四、核心运行机制深度剖析

1. **死人开关（Dead-man Switch）与双通道防失联**：
   - `WF-07` 每 60s 向 HK 发送带时间戳与 HMAC 签名的心跳；
   - HK `mt5_bridge.py` 后台守护线程持续检查距离上次有效心跳的间隔：`> 180s` 降级 `Degraded`（禁开新仓），`> 900s` 升级 `Frozen` 并由 HK **直接走公网推飞书**（不依赖已失联的 NUC）；恢复后须经人工校验调用 `/admin/unfreeze`。
2. **n8n Postgres 参数安全编码机制（Hex Guard）**：
   - 针对 `n8n Postgres v2.5` `queryReplacement` 按英文逗号 `,` 拆分参数导致 JSONB 损坏的底层缺陷，在 `WF-05 / WF-06 / WF-09` 统一采用纯 JS `TextEncoder` 编成 Hex 字符串，PostgreSQL 端以 `convert_from(decode($N, 'hex'), 'UTF8')::jsonb` 还原，彻底免受正文逗号、引号或换行符破坏。
3. **三层防作弊回测与 OOS 物理隔离**：
   - **层 1（数据隔离）**：`market_bars` 固定前 70% 为 IS、后 30% 为 OOS，Mac 端只能调用 `/data/is_bars` 与 `/evaluate/is`；
   - **层 2（代码与运行隔离）**：源码先过 `ast_auditor.py` 查禁用模块与 `.shift(-)`，再挂载进 `--network=none --read-only` 临时 Docker 容器执行；
   - **层 3（统计防刷榜）**：每次 OOS 评估写入不可改删的 `oos_eval_log`，基于尝试次数 $N$ 计算 Deflated Sharpe Ratio（DSR）并执行 `OOS/IS >= 0.50`、正夏普与最大回撤门禁。
4. **LLM 交互阻断与假阳性防护**：
   - 所有被 n8n 同步调用的 Hermes 角色 Prompt 均显式禁止触发外部交互式终端工具，防止网关陷入 `Exec approval` 永久挂起；
   - `WF-09` 对 Hermes HTTP 200 返回体增加正则核验，捕获上游模型 404/不可用提示文案后自动走失败分支退回 `queued` 重试，拒绝误标 `done`。

---

## 五、两条端到端具体业务实现流程

### 流程 A：24×7 数据采集、心跳监控、运营日报与三级灾备闭环

```mermaid
sequenceDiagram
    participant N8N as NUC n8n (WF-01/02/04/07)
    participant RELAY as NUC Relay (:8701)
    participant HK as HK MT5 Bridge (:8700)
    participant PG as quant_ops (PG16)
    participant FS as 飞书群
    participant BAK as 4TB + NAS 灾备

    loop 每 60 秒 (WF-07)
        N8N->>RELAY: 请求心跳与账户快照
        RELAY->>HK: HMAC-SHA256 签名请求 (Tailscale)
        HK-->>RELAY: Normal + 净值/持仓/保证金
        RELAY-->>N8N: 返回快照
        N8N->>PG: 写入 account_snapshot (异常30分钟冷却告警)
    end

    loop 每 15 分钟 (WF-01 v2)
        N8N->>PG: 读取 symbol_registry 启用清单
        N8N->>RELAY: 拉取最新 M15/H1/H4/D1 K线
        RELAY->>HK: /rates
        HK-->>N8N: 返回行情
        N8N->>PG: UPSERT market_bars
    end

    Note over N8N,FS: 每日定时 WF-02 (macro) 写 blackout_events 并推飞书<br/>周二~六 05:30 WF-04 (pm) 聚合 24h 快照生成运营日结推飞书
    Note over PG,BAK: 每日 4TB pg_dump + Gitea/n8n 备份 → 每周 rsync 异机归档至 Synology NAS
```

### 流程 B：从策略研发到投委会表决的 G0 → G4 全链路

```mermaid
flowchart TD
    A["1. 写入 research_queue 任务"] --> B["WF-09 每2分钟探测 100.91.179.27:8651"]
    B -->|"Mac 在线"| C["Mac Qwen4-35B-A3B-4bit 执行研发/编码<br/>仅访问 :8702 IS 样本内数据"]
    C --> D["推送代码至 Gitea feat/ 分支并发起 PR<br/>(main 分支禁推禁合)"]
    D --> E["WF-05 状态机推进 G0 → G1<br/>校验合法流转并记入 gate_artifact + audit_log"]
    E --> F["WF-05 推进 G2: 调用 :8702 /evaluate/is<br/>AST静态审计 + 断网Docker沙箱"]
    F -->|"违规/不达标"| F_ERR["HTTP 422 拦截并写拒绝审计"]
    F -->|"IS 达标"| G["WF-05 推进 G3: 调用 :8702 /evaluate/oos<br/>OOS 一次盲测 + oos_eval_log 只追加记账"]
    G -->|"过拟合/回撤超限"| G_ERR["HTTP 422 截杀并留痕"]
    G -->|"G3 通过"| H["WF-06 触发 G4 投委会四方对抗评审<br/>拉取 gate_artifacts + audit_chain + latest_oos"]
    H --> I["1. validator 盲审挑刺 → 2. risk 一票否决<br/>3. compliance 审计链核验 → 4. cio-advisor 事前验尸"]
    I --> J["落库 G4 纪要与审计 + 飞书推送表决摘要"]
    J --> K{"人类 CIO 最终拍板"}
    K -->|"批准"| L["合并 Gitea PR 至 main → 待进 P4/G5 模拟盘"]
    K -->|"否决/冻结"| M["维持冻结，资本分配为 0"]
```

---

## 六、P0 ~ P3.5 阶段性里程碑验收总账

| 阶段 | 完成时间 | 里程碑核心交付 | 关键实弹验收指标 | 详细复盘 / 计划 |
| :--- | :---: | :--- | :--- | :--- |
| **P0 基础设施** | 2026-11-13 | `quant_ops` 库、`quant_gitea`、10 席独立 Hermes 进程、`n8n` 本地收敛 | 10 席独立 PID 监听；`n8n_app` 跨机实测联通；Tool Calling 20/20 (100%) | [P0_实施复盘与故障排查手册.md](./p0_setup/P0_实施复盘与故障排查手册.md) |
| **P1 香港执行桥** | 2026-12 | 三节点 Tailscale + Surge 共存优化；锁定 `VTMarkets-Demo 1404139`；FastAPI 只读桥与死人开关 | 实探双品种合约参数；断网演练 `Degraded -> Frozen` + 飞书直连告警 + `/admin/unfreeze` 全通过 | [P1_实施复盘与架构原理全解.md](./p1_hk_bridge/P1_实施复盘与架构原理全解.md) |
| **P1.1 HK MT5 自愈** | 2026-12-10 | `mt5_bridge.py` 线程安全重连与 `/diagnose`、中继白名单、`03_hk_mt5_diagnose_and_heal.py`、`WF-01/07` 自愈升级、Web 基建页集成 | 语法 6/6、DOM 102/102、API 21/21、3 组 E2E 闭环校验全绿 | [HK_MT5_SelfHeal_Implementation_Plan.md](./p1_hk_bridge/HK_MT5_SelfHeal_Implementation_Plan.md) |
| **P2 只读运营 + 3-2-1 备份** | 2026-12 | `:8701` 签名中继、`WF-01/02/04/07`、`cloudflared http2`、4TB+NAS 三级备份 | 连续日结送达（心跳 `1440/1440 Normal`）；4TB 日备与 Synology `QuantArchive` 周归档实测通过 | [P2_实施复盘与架构原理全解.md](./p2_n8n_workflows/P2_实施复盘与架构原理全解.md) |
| **P3 研发管线 + 投委会** | 2026-12-08 | `30,170` 根多周期 K 线、`:8702` OOS 隔离沙箱、`WF-05/06/09`、Mac 切 `100.91.179.27` + `Qwen4-35B-A3B-4bit` | 金丝雀 **4/4 全拦截**；`xau_donchian_1796721404` 走通 `G0→G4`（`compliant=true`, `risk_veto=true`, 飞书弹窗）；`WF-09` 真回复回写 `done` | [P3_实施复盘与验收报告.md](./p3_research_pipeline/P3_实施复盘与验收报告.md) |
| **P3.5 AAIA 黑匣子 + Web V3** | 2026-12-09 | `agent_decision_log` 防篡改哈希链、`02/03/04` 签字/审计/溯源 CLI、4 条 AAIA 工作流、Docker Web 指挥中心 V3 (`:8710`) | 代码与部署手册齐备（待确认实机验收闭环并补齐复盘报告） | [AAIA_Decision_Blackbox_Implementation_Plan.md](./p3_5_aaia_blackbox/AAIA_Decision_Blackbox_Implementation_Plan.md) / [Web_Console_Implementation_Plan.md](./p3_5_aaia_blackbox/web_console/Web_Console_Implementation_Plan.md) |
| **P3.6 动态标的物选择** | 2026-12-18 | HK `/symbols/catalog`、NUC `:8702` 70% IS 隔离+可降级宏观门面、Mac 5 维打分与 `gemini-4-neon` 选标 CLI、`WF-10` 对抗评审、`05_approve_universe_proposal.py`、`WF-01 v3`/`WF-02 v3` 全仓去硬编码 | 28/28 单元测试与全仓静态/安全合规验收全绿（待 NUC/HK 实机部署） | [README_Universe_Selection_部署与验收手册.md](./p3_research_pipeline/README_Universe_Selection_部署与验收手册.md) |
| **P4 Demo 实战** | ⏳ 下一阶段 | 开放 HK `1404139` 模拟盘受控下单（锁死 `trade_mode=0`）、L1/L2/L3 硬风控、`exec_intent` 幂等对账、`WF-03/08`、补齐回测 Swap/跳空成本 | 待起草 `P4_Implementation_Plan.md` 提请审核 | — |
| **P5 小资金实盘** | ⏳ 规划中 | 经人类 CIO 签字后以 5% 目标资金进入实盘 G6 孵化 | 待 P4 连续稳定验收后启动 | — |

---

## 关联连接

- [[Hermes+n8n量化团队编排实施方案]] — 总体组织编排与硬风控阈值定稿
- [[资深量化交易团队组织架构与决策流程]] — 12 角色职责、SOUL 规范与 G0~G9 生命周期
- [[P0_实施复盘与故障排查手册]] / [[P1_实施复盘与架构原理全解]] / [[P2_实施复盘与架构原理全解]] / [[P3_实施复盘与验收报告]] — 分阶段实弹复盘文档
- [[Tailscale_零信任组网与Surge共存优化实战手册]] — 三端零信任组网与 Surge 路由排障
- [[synthesis-quant-team-p0-p3-architecture-and-milestones]] — SecondBrain Wiki 编译综合页
- [[synthesis-hermes-agent-kali-linux-deployment]] / [[synthesis-n8n-feishu-integration-and-card-workflow]] / [[synthesis-nas-backup-architecture]] / [[synthesis-mt5-ea-development-and-backtesting-guide]]
