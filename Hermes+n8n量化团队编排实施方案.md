---
title: "Hermes Agent + n8n + MT5 量化团队编排实施方案（v2.1 终版定稿）"
type: synthesis
tags: [量化交易, HermesAgent, n8n, MT5, Gemma, Gemini, DeepSeek, 多Agent编排, 风控, CISA]
sources: []
last_updated: 2026-11-13
---

# Hermes Agent + n8n + MT5 量化团队编排实施方案（v2.1 终版定稿）

> **前置文档**：[[资深量化交易团队组织架构与决策流程]]（角色、提示词、G0~G9 生命周期）
> **最新总纲（2026-12-22 合龙基准）**：本文档保留为初始编排思想与第四节硬风控阈值定稿基线；实机模型与拓扑已演进至 **Mac 3 席 `gemini-4-neon (high)` + `:8650` 动态热切、NUC L0 Global FRM `:8703`（`WF-10`）、动态标的物选择（`WF-11`）及 P4 规划端口 `:8704`**，最新配置与全链路运行机制请以 [Quant_Team_系统全景架构与P0-P3里程碑总览.md](./Quant_Team_系统全景架构与P0-P3里程碑总览.md) 与 [Quant_Team_全链路流程步骤与决策原理机制手册.md](./Quant_Team_全链路流程步骤与决策原理机制手册.md) 为准。
> **实施复盘**：[[P0_实施复盘与故障排查手册]]（P0 已验收，含 11 个排错记录）

---

## 零、已确认环境基线

| 节点 | 硬件 / 系统 | 运行时 / LLM | 已有服务与现状 | 定位 |
|---|---|---|---|---|
| **Mac** | MacBook Pro M5 Pro | **oMLX**（`:8888`）· `Qwen4-35B-A3B-4bit`（本地） | 3 个独立 Profile（Tailscale `100.91.179.27:8651~8653`，`gateway.standalone: true`） | 研究算力面 |
| **NUC** | Intel NUC 48 GB · **Kali GNU/Linux Rolling** | **Hermes Agent v0.23.1**（Python 3.14.9，`spooner` 用户已开启 `Linger=yes`）<br>**DeepSeek**（直连）+ **Gemini 付费层**（Surge 网关，显式代理 `192.168.124.254:6152`） | Docker 28.5.2 运行中：<br>• `n8n_app`（`/home/spooner/docker/n8n`，端口 `5678`）<br>• `n8n_postgres`（`postgres:16-alpine`，`5432`）<br>• `openbb-risk-frontend/backend`（`3000`/`8090`）<br>• `cloudflared_tunnel`<br>⚠️ 未安装 `ufw` | **24×7 控制面** |
| **HK** | 腾讯云香港 WinServer 2022（[[WinServer2022_MT5_Quant_Hardening_v2]]） | **无 LLM** | MT5 Demo 账户 **`1404139`**（`VTMarkets-Demo`，`trade_mode=0`，100x，实测净值 **`~99,981.89 USD`**）<br>品种：**`XAUUSD-ECN`**（0.01 手起、`stops_level=20`）+ **`NAS100.`**（0.1 手起、`stops_level=0`） | **24×5 执行面** |

### 0.1 NUC（Kali Linux）P0 落地修正要点

1. **复用现有 PostgreSQL 实例**：直接在现有 `n8n_postgres` 容器中创建逻辑隔离的 `quant_ops` 数据库和最小权限账号 `quant_app`，**无需新起 PG 容器**。
2. **容器访问宿主机 Hermes**：在 `/home/spooner/docker/n8n/docker-compose.yml` 为 `n8n_app` 增加 `extra_hosts: ["host.docker.internal:host-gateway"]`；宿主机 Hermes API Server 绑定到 Docker 网桥地址（如 `172.17.0.1`），不绑定 `0.0.0.0`。
3. **防火墙与端口收敛（无 UFW）**：当前 `n8n_app`（5678）与 `openbb`（3000/8090）均绑定在 `0.0.0.0`。P0 建议将其收敛为 `127.0.0.1` 或 Tailscale 地址，外网访问统一走 `cloudflared_tunnel`，并使用 `iptables` / `nftables`（`DOCKER-USER` 链）控制 Docker 网段与 Tailscale 网段互访。
4. **复用 OpenBB 平台**：`openbb-risk-backend`（8090）已在线，后续宏观与因子特征工程可直接通过内网调用，避免重复建设。

---

## 一、第一性原理

1. **LLM 不进交易热路径**：下单、硬风控和 Kill Switch 只由确定性代码执行；Agent 只负责“想、写、审、报”。
2. **n8n 掌管流程，Hermes 负责思考，Python 负责执行，人类负责审批，风控代码拥有最终否决权。**
3. **执行自治**：香港节点在跨境失联时必须独立自保；NUC 只发送带有效期与签名的“目标仓位意图”。
4. **三厂商模型异构**：**Gemma（本地提案） + DeepSeek（审查与风控） + Gemini（搜索与统筹）**，物理消除同源模型“盲区共振”。

---

## 二、总体架构

```mermaid
flowchart TB
    subgraph HUMAN["人类 CIO（你）"]
        H["飞书 / Discord 审批卡片"]
    end

    subgraph MAC["Mac M5 Pro · oMLX Gemma 4 26B（本地，间歇在线）"]
        QR["researcher"]
        PC["constructor"]
        QD["quantdev"]
        SBX["回测沙箱 Docker（断网）"]
    end

    subgraph NUC["NUC 48G Kali · DeepSeek + Gemini（24×7）"]
        N8N["n8n_app（/home/spooner/docker/n8n）"]
        PG[("n8n_postgres / quant_ops 库")]
        GIT[("Gitea")]
        OBB["openbb-risk-backend :8090"]
        OOS["OOS 隔离回测服务"]
        RE2["L2 组合风控引擎"]
        subgraph AG_DS["Hermes 审裁与运营组 · DeepSeek"]
            VAL["validator（chat+reasoner）"]
            RISK["risk（reasoner）"]
            PM["pm（chat）"]
            CMP["compliance（chat）"]
        end
        subgraph AG_GM["Hermes 搜索与统筹组 · Gemini 付费层"]
            CIO["cio-advisor（4-carbon）"]
            MACRO["macro（3.8-flash+Grounding）"]
            SRE["sre（quick_commands+3.5-flash-lite）"]
        end
    end

    subgraph HK["香港 Win2022 · 无 LLM（VTMarkets-Demo 1404139）"]
        BR["Python 执行桥（FastAPI）"]
        RE1["L1 本地硬风控 + Dead-man Switch"]
        MT5["MT5 终端（XAUUSD-ECN / NAS100.）"]
        EXP["行情 / 成交导出器"]
    end

    BROKER["券商交易服务器"]

    N8N <--> PG
    N8N -- "host.docker.internal :8642+" --> AG_DS & AG_GM
    N8N -- "Tailscale" --> MAC
    AG_DS & AG_GM -- "MCP 白名单工具" --> N8N
    MAC -- "MCP 白名单工具" --> N8N
    MAC --> GIT
    N8N --> OOS & OBB
    N8N --> RE2
    RE2 -- "目标仓位意图（Tailscale, HMAC, TTL）" --> BR
    BR --> RE1 --> MT5 --> BROKER
    BROKER -- "服务器端 SL/TP（L3）" --> BROKER
    EXP -- "K线 / 点差 / 成交回报" --> PG
    N8N <--> H
```

---

## 三、角色 → Hermes Profile → 模型定稿矩阵

| 角色 | Profile 名 | 主机 | 模型后端与精确 ID | 备选 / 退避 | 工具权限（最小特权） |
|---|---|---|---|---|---|
| 量化研究员 | `researcher` | Mac (`100.91.179.27:8651`) | oMLX · `Qwen4-35B-A3B-4bit` | — | 只读 IS 数据、Git 自己分支 |
| 组合构建 | `constructor` | Mac (`100.91.179.27:8652`) | oMLX · `Qwen4-35B-A3B-4bit` | — | 只读 IS 数据 |
| 量化开发 | `quantdev` | Mac (`100.91.179.27:8653`) | oMLX · `Qwen4-35B-A3B-4bit` | — | 只读 IS、Git 提 PR（`main` 禁推禁合） |
| 独立复核 | `validator` | NUC (`172.17.0.1:8643`) | **DeepSeek**（`deepseek-chat`；NUC `:8702` 确定性回测后单轮挑刺） | `gemini-4-carbon` | NUC 断网沙箱、只读报告与统计（无源码） |
| CRO / 风控 | `risk` | NUC (`172.17.0.1:8644`) | **DeepSeek** · `deepseek-reasoner` | `gemini-4-carbon` | 只读风险库、OOS 日志与挑刺意见（一票否决） |
| PM | `pm` | NUC (`172.17.0.1:8645`) | **DeepSeek** · `deepseek-chat` | `gemini-3.8-flash` | 只读 24h 运营聚合快照 |
| 合规审计 | `compliance` | NUC (`172.17.0.1:8646`) | **DeepSeek** · `deepseek-chat` | `gemini-3.5-flash-lite` | 只读 `gate_artifact` 与 `audit_log` 全链路 |
| CIO 顾问 | `cio-advisor` | NUC (`172.17.0.1:8647`) | **Gemini** · `gemini-4-carbon` *(注1)* | `deepseek-reasoner` | 只读三方评审；事前验尸；**人类拍板** |
| 宏观 / 事件 | `macro` | NUC (`172.17.0.1:8648`) | **Gemini** · `gemini-3.8-flash` + **Google Search Grounding** | `deepseek-chat` | 只读，无写工具 |
| SRE | `sre` | NUC (`172.17.0.1:8649`) | `quick_commands` 零 Token 为主 + `gemini-3.5-flash-lite` | `deepseek-chat` | 白名单只读 Shell |
| 数据 / 执行 | 不设 Agent | — | 确定性 Python 代码（`:8700` / `:8701` / `:8702`） | — | — |

> *(注 1)* 原 `gemini-4-argon` 已被 Google AI Studio 下线（HTTP 404），2026-12-08 已切换至 `gemini-4-carbon` 并实弹验证通过。Mac 本地研发模型亦于同日由 `gemma-4-26B` 升级为 `Qwen4-35B-A3B-4bit`，通信地址由局域网 DHCP 切换至固定 Tailscale `100.91.179.27`。
> *(注 2)* `validator` 拆为两段式是为了规避 `deepseek-reasoner` 多轮 Tool Calling 必须回传 `reasoning_content` 否则报 `400 Bad Request` 的协议限制。

---

## 四、Demo 阶段硬风控阈值定稿（按账户净值百分比执行）

本表为团队独立设定的硬限（`XAUUSD-ECN` + `NAS100.`），均以**账户实时净值百分比**为准（当前实机 `VTMarkets-Demo 1404139` 约 `100,000 USD`，括号内同时保留 `10,000 USD` 基准参考），写入香港 L1 与 NUC L2 只读配置：

| 层级 | 控制项 | 定稿阈值 | 触发动作 |
|---|---|---|---|
| **L3 券商** | 强制止损 | `sl_points > 0` 必填 | 无 SL 拒单；成交后补挂失败 3 秒内市价平仓 |
| **L1 香港** | 单笔最大风险 | **0.5% 净值（50 USD）** | 按 `止损点数 × tick_value` 反算手数，超限拒单 |
| **L1 香港** | 单策略单品种最大手数 | `XAUUSD-ECN` **≤ 0.10 手**<br>`NAS100` 按同风险等价折算 | 物理封死模型幻觉或代码 bug 引起的重仓 |
| **L1 香港** | 组合日内亏损熔断 | 预警 **-1.2%（-120 USD）**<br>硬限 **-2.0%（-200 USD）** | 触及 -2.0% 立即禁开新仓并撤挂单，次日人工解锁 |
| **L1 香港** | 最低保证金水平 | 预警 **500%** / 禁开仓 **< 300%** / 强减 **< 150%** | < 300% 禁开新仓；< 150% 按流动性顺序减仓 50% |
| **L1 香港** | 点差过滤 | `XAUUSD-ECN` **> 0.45 美元**（或 > 3 倍 5 日同时段中位数）<br>`NAS100` **> 3 倍 5 日同时段中位数** | 拒绝开仓并告警 |
| **L1 香港** | 滑点容忍（Deviation） | `XAUUSD-ECN`：**30 points**；`NAS100`：P1 读取 `symbol_info` 后定值 | MT5 服务器端直接拒单 |
| **L1 香港** | 报单频率防失控 | 单 `magic` **≤ 3 笔/分钟**、**≤ 30 笔/日** | 锁定该 `magic` 并推送 P0 告警 |
| **L1 香港** | 禁交易窗口（服务器时间） | • 日切：`23:50 ~ 00:15`<br>• 宏观事件：CPI / FOMC / 非农前后各 **15 分钟**<br>• 美股开盘：`NAS100` 美东 09:30 前后 **5 分钟**（按实际点差观察调整）<br>• 周末：周五收盘前 **30 分钟** & 周一开盘后 **30 分钟** | 窗口内禁止开新仓（允许平仓） |
| **L2 NUC** | 组合最大回撤硬限 | 预警 **-4.0%（-400 USD）**<br>硬限 **-6.0%（-600 USD）** | 触及 -6.0% 全局进入 `Frozen`，启动 G9 复盘 |
| **L2 NUC** | 单策略失效熔断 | 实盘回撤 > 回测最大回撤 **1.5 倍**（或 **-3.0% / -300 USD**） | 暂停该 `magic` 意图下发 |
| **L2 NUC** | 跨品种共振敞口 | `XAUUSD-ECN` + `NAS100` 同向宏观敞口总风险 **≤ 1.0% 净值（100 USD）** | 防止数据发布时双品种同时满仓踩踏 |

---

## 五、跨境意图协议、状态机与安全基线

沿用 v2 设计：
- **目标仓位意图协议**：`intent_id` + `magic` + `symbol` + `target_lots` + `sl_points` + `valid_until`（5 分钟 TTL） + `HMAC-SHA256`。香港本地 SQLite 记录 `intent_id` 实现严格幂等。
- **Dead-man Switch**：NUC 每 60 秒发送签名心跳；失联 > 3 分钟进入 `Degraded`（禁开新仓）；> 15 分钟进入 `Frozen` 并由香港节点**直连飞书 Webhook** 告警。
- **PostgreSQL 状态机**：建在 `n8n_postgres` 的 `quant_ops` 库中，核心表为 `strategy`（含 `magic`、`symbols`、`kill_criteria`）、`gate_artifact`、`audit_log`（`REVOKE UPDATE, DELETE`）、`exec_intent`、`account_snapshot`。
- **数据外发红线**：发往 DeepSeek 与 Gemini 的内容由 n8n 预检拦截，**绝不发送完整源码、MT5 账号与密码**；仅发送策略文字描述与统计指标。

---

## 六、分阶段实施路线与实时进度（截至 2026-12-08）

| 阶段 | 状态 | 核心任务 | 验收结果 / 验收标准 |
|---|---|---|---|
| **P0 基础设施** | ✅ 已完成 | 1. NUC/Mac 10 个 Hermes Profile 独立进程化（`gateway.standalone: true`）<br>2. `n8n_postgres` 初始化 `quant_ops` 库与最小特权账号 `quant_app`；部署 `quant_gitea` (`:3001`)<br>3. `n8n_app` 收敛至 `127.0.0.1:5678` + `host.docker.internal` 映射 | ✅ 全链路打通，详见 [[P0_实施复盘与故障排查手册]] |
| **P1 香港执行桥（只读）** | ✅ 已完成 | 三节点 Tailscale 零信任组网（关闭公网 3389）；锁定 `VTMarkets-Demo 1404139` 与 `XAUUSD-ECN`/`NAS100.` 精确合约规格；上线 FastAPI 只读桥（`:8700`）与 Dead-man Switch | ✅ 心跳、`Degraded`/`Frozen` 切换、飞书直连告警与 `/admin/unfreeze` 全演练通过，详见 [[P1_实施复盘与架构原理全解]] |
| **P2 只读运营 + 三级备份** | ✅ 已完成 | 上线 NUC 中继（`:8701`）、`WF-01` / `WF-02` / `WF-04` / `WF-07`（含 30 分钟告警冷却）；`cloudflared` 切 `http2`；上线 4TB 本地日备 + Synology NAS `QuantArchive` 周归档 | ✅ 连续日结送达（心跳 1440/1440 Normal）、三级备份验证通过，详见 [[P2_实施复盘与架构原理全解]] |
| **P3 研究管线 + 投委会** | ✅ 已完成 | 回补 30,104+ 根历史 K 线；上线 NUC `:8702` 确定性回测引擎（AST + 断网 Docker 沙箱 + IS/OOS 物理隔离）；上线 `WF-05` / `WF-06` / `WF-09`；Mac 切 Tailscale `100.91.179.27` + `Qwen4-35B-A3B-4bit` | ✅ 金丝雀 4/4 全拦截、`XAUUSD-ECN H1` 基线走通 G0→G4 并实测投委会对抗与飞书弹窗、`WF-09` 真回复回写 `done`，详见 [[P3_实施复盘与验收报告]] |
| **P4 Demo 实战** | ⏳ 待启动 | 接入 `VTMarkets-Demo 1404139` 受控下单（物理锁死 `trade_mode=0`），落装 L1/L2/L3 硬风控与 `exec_intent` 幂等对账 | 信号一致性 ≥ 99%；Kill Switch、补挂 SL 失败、失联 3 项演练全通过 |
| **P5 小资金实盘** | ⏳ 待审批 | 经人类 CIO 明确签字后，以目标资金 5% 接入实盘 | 按 G6 孵化标准执行 |

---

## 关联连接

- [[Quant_Team_系统全景架构与P0-P3里程碑总览]] — **最新总览（含现行实机配置、模块机制、端到端流程与里程碑总账）**
- [[资深量化交易团队组织架构与决策流程]]
- [[P0_实施复盘与故障排查手册]] / [[P1_实施复盘与架构原理全解]] / [[P2_实施复盘与架构原理全解]] / [[P3_实施复盘与验收报告]]
- [[Tailscale_零信任组网与Surge共存优化实战手册]]
- [[HermesAgent]] / [[Hermes_Profiles]] / [[Gateway-Hermes]]
- [[n8n]] / [[N8n_Integration]]
- [[WinServer2022_MT5_Quant_Hardening_v2]]
- [[OpenBB_Financial_Risk_Platform]]
- [[量化系统多EA并发风控标准规范(方案一)]]
- [[XAUUSD_CFD_Strategy]] / [[NASDAQ100_Caisen_Strategy]]
