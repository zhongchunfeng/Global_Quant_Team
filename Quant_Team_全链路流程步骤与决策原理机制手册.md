---
title: "Global Quant Team 全链路业务流程、操作步骤与核心决策原理机制手册"
type: synthesis
tags: [量化交易, 全链路流程, 决策机制, 第一性原理, L0全球风险, 动态选标, AAIA审计, 风控架构, CISA合规]
sources:
  - Quant_Team_系统全景架构与P0-P3里程碑总览.md
  - 资深量化交易团队组织架构与决策流程.md
  - Hermes+n8n量化团队编排实施方案.md
  - p3_6_global_risk_layer/L0_Global_Risk_Filter_Implementation_Plan.md
  - docs/superpowers/specs/2026-12-18-universe-selection-design.md
  - p3_5_aaia_blackbox/AAIA_Decision_Blackbox_Implementation_Plan.md
  - p4_execution_engine/P4_Implementation_Plan.md
last_updated: 2026-12-22
---

# Global Quant Team 全链路业务流程、操作步骤与核心决策原理机制手册

> **定位**：本项目合龙 P0 → P3.7（含 P4 演进规划）后的**核心运行与机理权威手册**。回答三个根本问题：① **系统全貌如何分权运转**；② **6 大端到端业务流程的具体操作步骤（精确到表、端点与 CLI 命令）**；③ **5 大决策引擎背后的数学、统计、博弈论与密码学原理机制**。
> **关联总账**：硬件/端口/模型与里程碑验收总账见 `Quant_Team_系统全景架构与P0-P3里程碑总览.md`；12 角色完整 System Prompt 模板见 `资深量化交易团队组织架构与决策流程.md`。

---

## 一、系统第一性原理与五层分权制衡架构

量化系统死于三件事：**过拟合幻觉**（把噪声当 Alpha）、**权限失控**（研究员/AI 直接改参数下重仓）、**尾部裸奔**（极端行情下风控失灵或跨境失联）。本系统围绕五条不可妥协的第一性原理构建物理分权架构：

1. **LLM 绝不进交易与算账热路径**：所有夏普/回撤/打分/下单/强平由 **100% 确定性 Python 代码**（`:8700` / `:8701` / `:8702` / `:8703` / 规划 `:8704`）执行；AI 智能体只负责“提出假设、编写原型、对抗挑刺、归纳简报、事前验尸”。
2. **流程与思考分离**：`n8n` 掌管确定性状态机与定时编排，`Hermes`（10 席独立进程）负责角色化推理，`PostgreSQL 16`（`quant_ops`）充当不可篡改状态账本，`人类 CIO` 垄断资金与准入终审权。
3. **Top-Down Global Risk-First（宏观风险先行）**：先由 Global FRM V2（`:8703`）测算全球 6 大资产桶系统性风险体制（L0），再筛选低摩擦正交标的（P3.7），最后在样本隔离沙箱中孵化具体策略（P3）。
4. **异构多厂商防盲区共振**：提案端（Mac `gemini-4-neon`）与审裁风控端（NUC `deepseek-reasoner` / `deepseek-chat`）及事前验尸端（NUC `gemini-4-carbon`）采用跨厂商异构模型，物理切断同源模型的系统性确认偏差。
5. **自治容灾与最小特权（CISA 合规）**：香港执行面在跨境失联时靠本地 `Dead-man Switch` 与 SQLite 自主降级冻结并脱网直连飞书；所有核心审计与决策表在数据库层对应用账号 `quant_app` 执行 `REVOKE UPDATE, DELETE, TRUNCATE`。

```mermaid
flowchart TB
    subgraph L0["层 0：全球系统性风险雷达（NUC :8703 · 100% 确定性）"]
        FRM["Global FRM V2<br/>causal_regime.py 零前视算核<br/>6 大资产桶通用风险闸门"]
    end

    subgraph L1_DEF["第一道防线：间歇研发算力面（Mac M5 Pro · 仅读前 70% IS）"]
        MAC_AG["researcher (:8651) / constructor (:8652) / quantdev (:8653)<br/>现行基准: gemini-4-neon (high) · 支持 :8650 动态热切"]
        SEL["universe_scoring.py + mac_universe_selector.py<br/>5 维确定性打分 + 策略风格适配"]
    end

    subgraph JUDGE["确定性裁判与编排中枢（NUC 24x7 · 零幻觉）"]
        N8N["n8n 9 条自动化工作流<br/>WF-01/02/04/05/06/07/09/10/11"]
        BT["OOS 物理隔离回测引擎 (:8702)<br/>AST 审计 + 断网只读 Docker + DSR 记账"]
        PG[("PG16 quant_ops 15+ 核心账本<br/>含 4 张只追加不可篡改表")]
        GIT[("Gitea :3001<br/>main 受保护分支")]
    end

    subgraph L23_DEF["第二 / 三道防线：独立对抗审裁与审计（NUC :8643~8649）"]
        IC["validator (盲审) → risk (一票否决)<br/>→ compliance (合规链) → cio-advisor (事前验尸)"]
        AAIA["ISACA AAIA 决策黑匣子<br/>PG16 SHA-256 哈希链 + 7 域审计 + Web 指挥中心 (:8710)"]
    end

    subgraph HITL["终审决策层"]
        CIO["人类 CIO 不可变签字<br/>02_record_cio_signoff / 05_approve_universe_proposal"]
    end

    subgraph EXEC["执行面（HK WinServer 2022 :8700 · 零 LLM · P4 接入 :8704）"]
        HK["mt5_bridge.py (HMAC + L1 10 项硬风控 + Dead-man Switch)<br/>→ VTMarkets-Demo 1404139 (trade_mode=0) → L3 券商强制 SL"]
    end

    FRM -->|"WF-10 PIT 落库 & 实时 cro-brief"| N8N
    N8N <--> PG
    BT <--> PG
    MAC_AG & SEL -->|"仅读取 70% IS & PIT L0"| BT
    MAC_AG -->|"feat/* PR (禁合 main)"| GIT
    SEL -->|"POST :8702/universe/propose → WF-11"| N8N
    N8N -->|"WF-05 G2/G3"| BT
    N8N -->|"WF-06 G4 / WF-11 选标复核"| IC
    IC -->|"Fail-Closed 落哈希链"| AAIA
    AAIA --> CIO
    CIO -->|"批准入池 / 晋级 G5"| PG
    N8N -->|"WF-01/07 只读中继 :8701 · P4 写通道 :8704"| HK
```

---

## 二、全项目六大端到端业务流程与精确执行步骤

现行生效的全部 **9 条 n8n 自动化工作流**（`WF-01 v3`、`WF-02 v3`、`WF-04 v3`、`WF-05`、`WF-06 v3`、`WF-07 v2`、`WF-09 v2`、`WF-10`、`WF-11`）串联起了系统的日常运转、研究研发与合规治理。

### 流程 1：L0 全球宏观风险过滤与每日因果同步流（P3.6 · `WF-10`）

**目标**：将全球 24 个跨资产顶点压缩为无前视泄露的日频体制序列与 6 大资产桶通用仓位闸门，供下游回测、投委会与未来 P4 执行层消费。

```mermaid
sequenceDiagram
    participant FRM as Global FRM V2 (:8703)
    participant WF10 as n8n WF-10 (06:30 CST)
    participant PG as PG16 quant_ops
    participant FS as 飞书告警群
    participant WEB as Web 指挥中心 (:8710)

    WF10->>FRM: GET /regime-history?limit_days=14 (X-FRM-Service-Token)
    WF10->>FRM: GET /macro-pit?limit_days=14 (15 条 PIT 序列)
    WF10->>FRM: GET /risk-gate & /cro-brief & /blackout-advisories
    FRM-->>WF10: 返回因果序列 + 6 桶闸门 + Snapshot #hash
    WF10->>PG: Hex Guard 幂等 UPSERT global_risk_regime_history & macro_indicators
    WF10->>PG: 只追加 INSERT global_risk_snapshot_log (不可改删)
    alt 体制跃升至 STRESS/CRISIS 或 5 日斜率骤增
        WF10->>FS: 推送 L0 全球宏观体制预警卡片
    end
    WEB->>FRM: 实时读取 /risk-gate (超时 5s 自动降级读 PG16)
```

**精确执行步骤**：
1. **首次全量回补（2019–至今）**：在 NUC 执行 `p3_6_global_risk_layer/01_run_p3_6_db_init.sh` 建表并验签 `quant_app` 不可改删 `global_risk_snapshot_log`，随后运行 `02_sync_frm_global_risk.py --mode backfill --days 2500` 写入 1,600+ 行因果历史与首条快照。
2. **每日自动增量同步**：`WF-10`（`WF-10_l0_global_risk_sync.json`）于每交易日北京时间 `06:30`（美股收盘且 FRM 更新后）自动拉取近 14 天因果历史、15 条 PIT 宏观指标与实时 6 桶风险闸门，通过 Hex Guard 幂等写入 `global_risk_regime_history`、`macro_indicators`、`blackout_events`，并向只追加表 `global_risk_snapshot_log` 落库本次 `snapshot_hash` 与体制跳变标记。
3. **下游实时消费**：
   - `WF-04 v3`（PM 日报）与 `WF-06 v3`（G4 投委会）在推理前调用 `:8703/api/v1/quant-team/cro-brief`（设 `onError: continueErrorOutput`，超时 8s 自动降级 `FRM_UNAVAILABLE` 绝不阻塞主流程），将 `Snapshot #hash` 与压力摘要绑定写入 `agent_decision_log.input_snapshot`。
   - Web 指挥中心（`:8710`）左侧 **「全球风险历史 (L0)」** 展示实时 6 桶卡片、原生 SVG 压力走势图、日频因果表、只追加快照日志及 CSV 导出。

---

### 流程 2：动态标的物发现、量化打分与准入/退役审批流（P3.7 · `WF-11`）

**目标**：彻底告别写死 `XAUUSD-ECN`/`NAS100.` 的静态标的池，按低摩擦、风控粒度与低相关性自动发现新标的，并经二防对抗与人类 CIO 签字动态维护 `symbol_registry`（活跃池硬顶 `<= 12` 品种）。

```mermaid
flowchart LR
    A["1. HK :8700 /symbols/catalog<br/>全量品种规格 (含 Swap/点差/手数)"] -->|"经 NUC :8701 → :8702 15min 缓存"| B["2. Mac mac_universe_selector.py<br/>拉取 :8702 /universe/is_snapshot<br/>(严格物理截断前 70% IS)"]
    B --> C["3. universe_scoring.py<br/>确定性硬门槛淘汰 + 5 维量化打分<br/>输出 Top Shortlist (零 LLM 口算)"]
    C --> D["4. Mac researcher & constructor<br/>(gemini-4-neon) 结合宏观与时段互补<br/>产出受控提案 (禁编造 shortlist 外标的)"]
    D -->|"POST :8702/universe/propose"| E["5. NUC WF-11<br/>独立重核 HK 规格 + 12 上限校验<br/>落库 universe_proposals (pending_risk)"]
    E --> F["6. NUC 二防 risk (:8644)<br/>deepseek-reasoner 尾部与共振对抗审查<br/>Fail-Closed 落库 AAIA + 推飞书卡片"]
    F --> G{"7. 人类 CIO 审批<br/>05_approve_universe_proposal.py"}
    G -->|"approve (支持部分子集)"| H["写入 symbol_registry (强制 research_only)<br/>自动触发 02_backfill_historical_bars.py"]
    G -->|"retire (有活跃策略冲突阻断)"| I["校验无 G4~G6 策略/在途任务后下架<br/>写不可篡改 HITL_HUMAN 审计记录"]
```

**精确执行步骤**：
1. **层 1 扩池/调池发现（Mac 端运行）**：执行 `python3 p3_research_pipeline/mac_dev_kit/mac_universe_selector.py --mode propose --include-asset-classes FX,METAL,INDEX,ENERGY`（演练可加 `--dry-run`）。脚本经 `:8702` 拉取带 15 分钟缓存的 HK 全量目录、前 70% IS D1 快照及可降级宏观上下文。
2. **确定性筛选与协同提案**：`universe_scoring.py` 淘汰死行情/短历史/高点差/粒度超限品种，输出 5 维得分与日收益相关矩阵；随后调用 Mac `researcher`（`:8651`）与 `constructor`（`:8652`）生成入池/退役建议，代码层强校验 **绝不允许出现 shortlist 之外的幻觉代码**，再通过 `POST :8702/universe/propose` 经 NUC 本地代理转发至 `WF-11`（`/webhook/wf11/universe-propose`）。
3. **NUC 独立复核与二防对抗（`WF-11`）**：`WF-11` 不信任 Mac 上报的合约参数，直接回调 `:8701/symbols/catalog` 重核规格、检查 `active + onboard - retire <= 12` 及退役标的合法性，入库 `universe_proposals (status='pending_risk')`；接着唤醒 NUC `risk`（`:8644`, `deepseek-reasoner`）审查跨品种共振与隔夜掉期风险，Fail-Closed 将 L1/L2 双记录写入 `agent_decision_log (workflow_id='WF-11')`，更新提案为 `pending_cio` 并推飞书审批卡。
4. **人类 CIO 终审与自动入库回补**：人类 CIO 在 NUC 运行 `05_approve_universe_proposal.py --proposal-id <ID> --decision approve --reason "..."`（支持 `--approve-symbols` 部分批准；若二防投了否决票，未显式加 `--override-veto` 会被硬拦截；退役时若存在活跃 G4–G6 策略或运行中 `research_queue` 任务，未加 `--force-retire` 会硬阻断）。新批准品种强制以 `status='research_only'` 写入 `symbol_registry`，并自动调用 `02_backfill_historical_bars.py` 回补历史多周期 K 线，次轮 `WF-01 v3` 与 `WF-02 v3` 自动感知新标的，零人工改脚本。
5. **层 2 策略风格适配（Mac 研发辅助）**：研究员构思策略前可执行 `--mode rank-for-strategy --style trend|mean_reversion|volatility`，仅在已获批合规池内按 Kaufman ER 与波动扩张比输出最适配标的排序。

---

### 流程 3：策略研发、OOS 物理隔离验证与 G0–G4 投委会表决流（P3 · `WF-09 → WF-05 → WF-06`）

**目标**：保证每一条策略从想法诞生到模拟盘准入前，都经过“假设先行 → IS 研发（含 L0 对照）→ AST 与断网沙箱 → OOS 一次盲测 → 四方对抗评审 → 人类 CIO 签字”的不可跳关流水线。

```mermaid
flowchart TD
    S0["Step 1 · G0 任务入队<br/>写入 PG research_queue (queued)"] --> S1["Step 2 · WF-09 异步派发 (每 2 分钟)<br/>探测 Mac 100.91.179.27:8651/health<br/>在线抢占任务 → 路由 researcher/constructor/quantdev<br/>假阳性正则拦截 + 落 AAIA"]
    S1 --> S2["Step 3 · Mac 离线研发与 A/B 验证<br/>local_is_research.py --l0-gate compare<br/>仅访问 :8702/data/is_bars (70% IS + 截断 L0 风险)<br/>推送代码至 Gitea feat/* 分支并提 PR (main 受保护)"]
    S2 --> S3["Step 4 · WF-05 状态机推进 G0 → G1 → G2<br/>Webhook wf05/advance (跳关直接 HTTP 409)<br/>G2 调 :8702/evaluate/is (AST + 断网 Docker 沙箱)"]
    S3 -->|"AST 违规 / 样本或夏普不达标"| E1["HTTP 422 截杀并写拒绝审计"]
    S3 -->|"G2 IS 达标"| S4["Step 5 · WF-05 推进 G3 盲测<br/>调 :8702/evaluate/oos (策略上限 3 次盲测)<br/>只追加落库 oos_eval_log + 计算 DSR"]
    S4 -->|"过拟合 / 回撤 > 15% / 笔数 < 5"| E2["HTTP 422 截杀并留痕 (消耗 1 次 OOS 额度)"]
    S4 -->|"G3 通过"| S5["Step 6 · WF-06 v3 投委会四方对抗评审<br/>拉取 gate_artifact + audit_log + latest_oos + FRM cro-brief<br/>1. validator 盲审 → 2. risk 一票否决<br/>→ 3. compliance 审计链 → 4. cio-advisor 事前验尸"]
    S5 --> S6["Fail-Closed 落库 4 条 agent_decision_log (含 CoT & Snapshot #hash)<br/>推送飞书表决卡片"]
    S6 --> S7{"Step 7 · 人类 CIO 终审拍板<br/>02_record_cio_signoff.py (或 :8710 弹窗)"}
    S7 -->|"approve + --promote-g5"| S8["追加 HITL_HUMAN 哈希链记录<br/>合并 Gitea PR 至 main → 策略晋级 G5 待入 P4 Demo"]
    S7 -->|"reject / 维持否决"| S9["资本分配为 0，退回修改或永久废弃"]
```

**精确执行步骤**：
1. **入队与 Mac 异步消费（`WF-09 v2`）**：在 `:8710` 控制台或 SQL 插入 `research_queue`；`WF-09` 每 2 分钟探测 Mac Tailscale `100.91.179.27:8651/health`，Mac 离线时任务安全排队，上线后自动抢占（`running`）派发至对应席位，并用正则拦截上游模型 404/限流文案（防 HTTP 200 假阳性误标 `done`），准确记录 `gemini-4-neon` 模型供应链元数据入 AAIA 黑匣子。
2. **Mac 本地 IS 与 L0 对照验证**：开发继承 `BaseStrategy` 的纯函数策略（范例见 `template_macro_filtered_strategy.py`），在 Mac 运行 `local_is_research.py --strategy <file.py> --symbol <SYM> --timeframe H1 --l0-gate compare`，一键获得“裸策略 vs L0 风险总闸”的 IS 绩效及四档体制归因表；达标后推 Gitea `feat/` 分支并提 PR。
3. **防跳关门禁推进（`WF-05`）**：调用 `POST /webhook/wf05/advance` 严格按 `G0 → G1 → G2 → G3` 推进（任何跳关直接 HTTP 409）。G2 触发 `:8702/evaluate/is`，G3 触发 `:8702/evaluate/oos`；产物经 Hex Guard 写入 `gate_artifact` 与 `audit_log`。
4. **投委会四方对抗评审（`WF-06 v3`）**：调用 `POST /webhook/wf06/ic-review`（或在 `:8710` 界面点击触发）。工作流先聚合完整数据库审计链、OOS 结果与 FRM 实时 `/cro-brief`，随后按 `180s` 超时串行调用 4 席并解析结构化判决 JSON（`veto` / `compliant`），4 条含思考链 `reasoning_text` 与 `input_snapshot` 的决策记录以 Fail-Closed 模式原子写入 `agent_decision_log`（任何一条入库失败则整体报错不静默吞错），并推送飞书卡片。
5. **人类 CIO 不可变签字**：人类 CIO 审阅飞书卡片与溯源卷宗后，在 `:8710` 控制台弹窗或 NUC 终端执行 `02_record_cio_signoff.py --strategy-id <ID> --decision approve --promote-g5 --reason "..."`（如二防 `risk` 投了否决票，必须显式输入 `--override-veto` 及二次确认口令 `OVERRIDE-VETO`，且会在后续 AAIA A3 审计中被标红复盘）。

---

### 流程 4：24×7 数据采集、跨境心跳自愈、宏观禁交与运营日结流（P1/P2 · `WF-01/02/04/07`）

**目标**：在不依赖任何人工值守的前提下，维持 24×7 行情完整、MT5 终端 IPC 故障自动治愈、高危财经事件动态屏蔽、每日运营复盘与 3-2-1 异机冷备。

- **每 60 秒（`WF-07 v2` 心跳与防风暴自愈）**：`WF-07` 经 NUC 签名中继 `:8701` 向 HK `:8700/heartbeat` 发 HMAC-SHA256 心跳并落库 `account_snapshot`。若连续 3 次探测失败，先调 `/diagnose` 判定根因；若确认为 MT5 IPC 断链且距上次自愈 `> 10 分钟`，自动调 `/admin/reconnect-mt5` 单次重连（**绝对不解除 `Frozen` 安全锁**）；飞书告警内置 30 分钟冷却防风暴。
- **每 15 分钟（`WF-01 v3` 动态行情入库与自愈）**：从 `symbol_registry` 动态读取全部 `ingest_enabled = true` 的活跃品种与周期，分批经 `:8701/rates` 拉取最新已收盘 K 线幂等 `UPSERT market_bars`；遇拉取异常自动调 `/diagnose` 并执行单次受控重连重试。
- **每日定时（`WF-02 v3` 动态宏观禁交易窗）**：读取 `symbol_registry` 活跃品种及其 `blackout_tags`，调用 `macro (:8648)` 生成未来 24 小时高危财经事件（CPI/FOMC/非农/各国央行决议/EIA），校验 `end_ts > start_ts` 后经 Hex Guard 写入 `blackout_events` 与 `agent_decision_log` 并推飞书。
- **周二~周六 05:30（`WF-04 v3` PM 运营日结）**：聚合过去 24h 净值变化、心跳可用率、K 线入库量、禁交易事件与 FRM `/cro-brief` 全球压力状态，调用 `pm (:8645)` 生成结构化日报，绑定输入快照写入 AAIA 黑匣子并推飞书。
- **每日 + 每周 3-2-1 三级灾备**：`daily_backup_4tb.sh` 每日将 `pg_dump` + Gitea + n8n + 配置归档至 NUC 本地 4TB 磁盘（Tier-1）；`weekly_archive_nas.sh` 每周通过最小权限 `quant_backup` 经 `rsync` 离线冷归档至 Synology NAS `QuantArchive/weekly/`（Tier-2）。

---

### 流程 5：AAIA 决策溯源、合规审计与 Web 指挥中心日常运维流（P3.5 · `:8710` + `:8650`）

**目标**：让人类 CIO 对任意一条 AI 决策都能做到“10 秒查清当时看到了什么数据、推理了什么过程、由哪个模型版本产出、密码学哈希链是否完整”，并支持零 SSH 暴露的 Mac 模型动态切换。

1. **全栈指挥中心操作（`http://100.75.93.73:8710`）**：7 大视图覆盖「今日情报总览」「全球风险历史 (L0)」「智能体 10 席矩阵 + Mac 模型切换」「自动化编排拓扑 (WF-01~11)」「基础设施巡检 (P0–P1)」「行情回补与门禁压测 (P3)」「智能体审计与 CIO 签字 (AAIA)」。容器严格非 root（UID 1000）、零 `docker.sock`、仅绑定 Tailscale IP、所有子进程 `shell=False` 且实时正则脱敏（覆盖 API Key / PG 密码 / FRM Token / Mac Admin Token）。
2. **自动化 7 域合规审计**：点击控制台按钮或在 NUC 运行 `03_aaia_audit_runner.py --days 30`，独立重算全表 SHA-256 哈希链并扫描 A1–A7 七大合规域，输出 Markdown 审计底稿与 JSON。
3. **任意决策全链路取证**：按 `--strategy-id`、`--trace-id`、`--actor` 或 `--workflow` 运行 `04_explain_decision.py`，跨 5 张账本（`agent_decision_log` / `strategy` / `gate_artifact` / `audit_log` / `oos_eval_log`）现场哈希验真并生成零幻觉溯源卷宗。
4. **Mac 3 席模型动态热切（`:8650`）**：Mac 运行 `p0_setup/mac_llm_admin_agent.py`（仅监听 Tailscale `100.91.179.27:8650` + Bearer Token + 严格角色/模型白名单，零任意命令执行）；CIO 可在 `:8710` 页面一键切换 `researcher` / `constructor` / `quantdev` 至 `gemini-4-neon (high/xhigh)`、`gemini-4-carbon`、`gemini-4-hydrogen` 或本地 `omlx-qwen4`，后台并发重启（~2.4s 完成）并写 `audit_log`；离线时自动降级展示可复制的本机 `05_switch_mac_hermes_llm.sh` 命令。

---

### 流程 6：P4 Demo 受控执行、三向对账与危机熔断流（规划态 · `:8704` + `WF-03`/`WF-08`）

> 详细设计见 `p4_execution_engine/P4_Implementation_Plan.md`（端口已统一避让 `:8703` Global FRM，规划于 **`172.17.0.1:8704`**）。

1. **先修尺子**：在进入模拟盘前，向 `engine_core.py` 补齐 Swap 隔夜掉期（含周三 3 倍掉期日与多 `swap_mode` 折算）与隔夜/周末跳空穿仓滑点模型，重跑 G2→G4。
2. **确定性信号执行（`WF-03` → `:8704` → HK `:8700`）**：`WF-01 v3` 收盘 K 线落库后触发 `WF-03` → `:8704` 从 Gitea `main` 拉取 CIO 审批 `git_commit` 并校验 SHA-256 → 在与 P3 完全同源的断网沙箱执行 `on_bar` → 经 **L0 全球风险缩放（读 `:8703`）→ L2 组合硬风控** → 生成确定性 `intent_id` 并以独立写密钥签名发往 HK `POST /exec/intent` → HK 通过 **L1 10 项硬检 + `trade_mode=0 && login=1404139` 双锁死** 下单 → 成交后强制验证 **L3 券商端 SL（3 秒未挂上立刻市价强平）**。
3. **三向对账与紧急熔断（`WF-08`）**：每 5 分钟比对 PG 预期持仓、HK 实际持仓与 SL 完整性，自动采集真实滑点/Swap 做 TCA 归因；发现裸奔持仓立即触发补挂/3 秒强平，发现组合回撤触及 `-6.0%` 自动全局冻结并启动 G9 退役复盘；支持人类 CIO 通过 Webhook 或 `02_kill_switch_cli.py` 一键发起 `freeze_only` 或 `flatten_and_freeze`。

---

## 三、五大核心决策引擎的底层原理与数学/工程机制剖析

### 机制 1：L0 全球系统性风险决策原理（严格因果零前视 + 资产无关 6 桶闸门）

**为什么旧的实时看板不能直接用于回测？**
源码审计曾暴露 3 处致命历史回放前视泄露：`SIMM` 挤压百分位用了全列分布、`PCA Absorption Ratio` Z-Score 用了全样本均值方差、`GARCH-EVT` 做了全样本单次拟合。如果直接拿这些序列做回测，等于让 2020 年的策略提前“偷看”了 2022–2026 年的危机分布。

**底层数学与因果机制（`FRM/backend/app/quant/causal_regime.py`）**：
1. **严格因果算子与 Prefix-Invariance 锁死**：
   - 计算交易日 $t$ 的任何指标，严禁读取索引 $> t$ 的数据：波动率采用递归 RiskMetrics EWMA（$\lambda = 0.94$）叠加滚动 252 日 FHS 残差经验尾乘数；PCA 吸收率采用滚动 126 日 Ledoit-Wolf 降噪协方差（固定步长网格 `(i - window) % 3 == 0` 保证截断索引不漂移），其 Z-Score 与 VIX/MOVE 百分位均使用**截至 $t$ 的 Expanding 窗口**。
   - 数学证明铁律：单元测试将同一数据集截断至任意历史点 $T_0$ 计算的结果，与全量样本在 $[t_{\min}, T_0]$ 区间内逐日逐字段差值必须严格满足 $|\Delta| < 10^{-9}$。
2. **保守 PIT 发布时间对齐**：不同宏观源发布滞后不同（如 `BAMLH0A0HYM2` 滞后 1 日、`NFCI` 修正为真实 5 日滞后、`WALCL`/`TGA`/`ON_RRP` 构筑美元净流动性周频 `ffill` + 滞后 1 日）。整行体制记录统一打保守时间戳 `release_time = ref_date + 1 day @ 21:30 UTC`，且回测引擎逐根 K 线采用双指针强检 `risk.release_time <= bar.time`，物理杜绝单因子提前泄露。
3. **五因子合成压力分与四档决策边界**：
   $$S_t = 0.25 \cdot \text{Tail}_t + 0.20 \cdot \text{AR}_t + 0.20 \cdot \text{Credit}_t + 0.20 \cdot \text{Squeeze}_t + 0.15 \cdot \text{Carry}_t \in [0, 100]$$
   | 风险体制 (`regime`) | 判定边界 | 默认全局仓位乘数 | 策略层/执行层含义 |
   | :--- | :--- | :---: | :--- |
   | **`NORMAL`** | $S_t < 38$ | `1.00×` | 正常风险预算放行 |
   | **`FRAGILE`** | $38 \le S_t < 55$ | `0.80×` | 轻度收缩风险，警惕流动性收紧 |
   | **`STRESS`** | $55 \le S_t < 75$ | `0.50×` | 半仓防御，严格审视高贝塔/突破策略 |
   | **`CRISIS`** | $S_t \ge 75$ 或 $\text{VIX}/\text{VIX3M} \ge 1.12$ | `0.00×`（回测过滤空仓档） | 尾部危机爆发，拦截新开仓，仅允许平仓减险 |
4. **6 大资产桶标的无关映射**：通过 `bucket_risk_gates` 将 24 个全球资产聚合为 `US_EQUITY`、`GLOBAL_EQUITY`、`US_RATES`、`GLOBAL_CREDIT`、`FX`、`COMMODITY` 6 个通用桶，回测引擎依据任意品种的 `spec.asset_class` 自动取 $\min(\text{global\_position\_scale}, \text{bucket\_scale})$ 折减仓位，实现上游风险中枢与下游具体交易品种的彻底解耦。

---

### 机制 2：动态标的物选择决策原理（硬门槛一票否决 + 5 维量化打分 + 正交去重）

**核心理念**：先由确定性数学淘汰垃圾合约并算出客观排序，再让 LLM 在合法 shortlist 内做宏观互补判断，彻底禁止 LLM 编造品种或凭感觉选标。

1. **第一阶：确定性硬门槛过滤（任一不通过直接淘汰，`universe_scoring.py`）**：
   - **死行情/停更拦截**：`tick_time == 0` 或距今超时 `> 72 小时` 直接拒绝；
   - **历史深度拦截**：截断后的前 70% IS 日线不足 `120` 根直接拒绝；
   - **滑点摩擦比拦截**：点差价格占 `ATR14_D1` 比例 `> 15%`（`0.15`）直接拒绝（边际收益会被点差吃穿）；
   - **双层 0.5% 风控粒度门禁**：以 $2.5 \times \text{ATR}_{14, D1}$ 为止损距，计算最小手数 `volume_min` 的单笔美元风险：
     $$R_{\min} = \frac{2.5 \times \text{ATR}_{14, D1}}{\text{tick\_size}} \times \text{tick\_value} \times \text{volume\_min}$$
     - 若 $R_{\min} > 100,000 \times 0.5\% = 500\ \text{USD}$：硬淘汰（连当前 Demo 账户最小手都会爆单笔风险）；
     - 若 $R_{\min} > 10,000 \times 0.5\% = 50\ \text{USD}$：不淘汰但打 `small_account_warning = true` 并扣 20 粒度分（避免误杀 `NAS100.` 0.1 手同时警示未来小资金实盘约束）。
2. **第二阶：5 维综合量化打分（满分 100，零主观拍脑袋）**：
   $$\text{Score} = 0.30 \cdot S_{\text{cost}} + 0.15 \cdot S_{\text{swap}} + 0.20 \cdot S_{\text{gran}} + 0.15 \cdot S_{\text{liq/style}} + 0.20 \cdot S_{\text{corr}}$$
   - **成本效率分（30%）**：$100 \times (1 - \frac{\text{spread\_price}/\text{ATR}_{14}}{0.15})$，点差相对波幅越低分越高；
   - **隔夜持有成本分（15%）**：$100 \cdot \exp(-\frac{\max(0, -\min(\text{swap\_long}, \text{swap\_short}))}{\text{scale}})$，按 MT5 `swap_mode` 自动区分年化利率口径（`scale=8.0`）与点数/货币口径（`scale=20.0`）；
   - **风控粒度分（20%）**：$100 \times (1 - R_{\min}/500)$，触发 10k 小资金警示扣 20 分；
   - **流动性与风格清晰度分（15%）**：$0.6 \times \min(100, 20\log_{10}(\overline{\text{tick\_vol}}_{60})) + 0.4 \times \min(100, |\text{ER}_{20} - 0.32| \times 200 + 40)$，利用 Kaufman 效率比 $\text{ER}_{20} = \frac{|C_t - C_{t-20}|}{\sum_{k=1}^{20}|C_{t-k+1} - C_{t-k}|}$ 奖励趋势或均值回归特征鲜明的品种、惩罚无方向纯随机噪声；
   - **组合低相关增量分（20%）**：$100 \times (1 - \max_{j \in \text{Active}} |\rho_{i,j}|)$，基于 IS 截断日收益计算与现有活跃池的最高绝对 Pearson 相关性，重罚同质共线品种、奖励正交分散品种。
3. **第三阶：防泄露与容量治理约束**：
   - 未入库品种的快照由 `:8702` 服务端固定拉取 500 根 D1 后物理丢弃后 30% OOS，防止客户端变换 `count` 滑窗套取 OOS；
   - `WF-11` 与 `05_approve_universe_proposal.py` 双重强制锁死 `MAX_ACTIVE_SYMBOLS = 12` 及“新入池品种强制初始 `research_only`（绝不跳过 G0–G4 直接交易）”。

---

### 机制 3：策略统计防作弊与门禁状态机决策原理（物理隔离 + 沙箱 + DSR + 防跳关）

**核心理念**：不相信任何研究员（无论是人还是 LLM）口头汇报的夏普，只相信由隔离裁判机在断网容器中重算出来的统计结果，并对“反复试参挑最好看曲线”征收统计税。

1. **三层防作弊物理围栏**：
   - **数据围栏**：`market_bars` 与 `global_risk_regime_history` 在 `:8702` 数据库查询层硬切前 70% 为 IS、后 30% 为 OOS；Mac 研发面只有 `/data/is_bars` 与 `/evaluate/is` 权限，OOS 样本在物理内存中从未到达过 Mac。
   - **代码与运行围栏**：`ast_auditor.py` 先静态放行 11 个安全标准库，拦截一切系统/网络导入、`eval/exec/open/getattr`、`__subclasses__/__globals__` 反射逃逸与显式未来函数 `.shift(-N)`；通过后送入 `--network=none --read-only --memory=1g --cpus=1 --pids-limit=64` 临时 Docker 容器执行。
   - **撮合因果围栏**：`engine_core.py` 强制 `T` 根收盘柱传给 `on_bar(bars[:idx+1], spec)`，产出的 `Signal` 严禁在 `T` 根成交，必须延迟至 `T+1` 根开盘价叠加实时点差与滑点撮合；无有效止损（`stop_loss_points <= 0` 或 `< trade_stops_level`）直接拒单；手数按单笔最大 `0.5%` 净值反算并受 `volume_step` 向下取整与 `max_lots_cap` 封顶。
2. **多重检验防刷榜（Deflated Sharpe Ratio · DSR）**：
   每调一次 `/evaluate/oos`，不可改删的 `oos_eval_log` 累计全系统尝试次数 $N$（且单策略限额 `MAX_OOS_PER_STRATEGY = 3` 次，超限 HTTP 429）。引擎按 Bailey & López de Prado 算法先算 $N$ 次独立试验下纯靠运气就能刷出的预期最大夏普基准：
   $$\text{SR}_0(N) = \frac{(1 - \gamma)\Phi^{-1}(1 - 1/N) + \gamma\Phi^{-1}(1 - 1/(Ne))}{\sqrt{n - 1}}, \quad \gamma \approx 0.5772$$
   再结合收益序列的偏度 $\hat{\gamma}_3$ 与峰度 $\hat{\gamma}_4$ 校正非正态肥尾方差，求出真实超额夏普的置信概率：
   $$\text{DSR} = \Phi\!\left(\frac{(\widehat{\text{SR}} - \text{SR}_0(N))\sqrt{n - 1}}{\sqrt{1 - \hat{\gamma}_3\widehat{\text{SR}} + \frac{\hat{\gamma}_4 - 1}{4}\widehat{\text{SR}}^2}}\right)$$
   这意味着试错次数 $N$ 越多、曲线肥尾/负偏越重，统计门槛自动抬高，物理阻断数据挖掘刷榜。
3. **G3 自动化门禁与 `WF-05` 状态机**：
   - G3 机器硬门禁同时要求：`IS trades >= 15`、`OOS trades >= 5`、`IS Sharpe > 0`、`OOS Sharpe > 0`、`OOS/IS >= 0.50`、`OOS MaxDD <= 15.0%`；
   - `WF-05` 校验合法状态迁移边（`G0→G1→G2→G3`），任何跳关请求返回 **HTTP 409 Conflict**，回测不达标返回 **HTTP 422**；所有参数统一用 JS `TextEncoder` 编码为 Hex，PostgreSQL 端 `convert_from(decode($N, 'hex'), 'UTF8')::jsonb` 还原，根治 n8n Postgres 节点英文逗号拆参破坏 JSONB 的底层缺陷。

---

### 机制 4：投委会四方对抗博弈与 AAIA 密码学黑匣子原理（真实案例解剖）

**核心理念**：用制度化的利益冲突代替“AI 自吹自擂”，并用密码学链条把每一次投票和推理过程永久钉在案板上。

1. **四方对抗博弈机制（`WF-06 v3`）**：
   - **席 1 `validator`（`deepseek-chat` · 二防盲审）**：故意**不给源码**、禁调工具，仅依据文字策略描述与 `:8702` 统计报表手算复核、寻找逻辑矛盾与未来函数嫌疑，至少提出 3 条硬核质疑；
   - **席 2 `risk`（`deepseek-reasoner` · 二防 CRO）**：阅读 `validator` 挑刺意见、OOS 数据与 FRM 实时 `/cro-brief`（含 `Snapshot #hash`），围绕尾部跳空、Swap、宏观共振与 L0 体制做出独立风险判断，拥有**一票否决权**（`{"veto": true}`；若解析失败按 **Fail-Closed 默认 `veto = true`**）；
   - **席 3 `compliance`（`deepseek-chat` · 三防合规）**：逐条核查 `gate_artifact` 归属、时间戳与 `audit_log` 状态迁移链，奉行 **“无法证实即不通过”**（`{"compliant": false}`）；
   - **席 4 `cio-advisor`（`gemini-4-carbon` · 投委顾问）**：汇总前三方报告，执行 **6 个月 Pre-mortem（事前验尸）**——假设策略上线半年后亏损超预期，倒推最可能的 3 个死因并给出下线条件，但**无权推翻二防硬限否决**。
2. **真实对抗案例复盘（2026-12-08 `xau_donchian_1796714503` 实弹拦截）**：
   在早期基线策略冒烟测试中，尽管 G3 机器门禁因 `OOS/IS = 1.107 > 0.50` 判了 `passed = true`，但四方投委会依然完成了教科书级的深度拦截：
   - `validator` 仅凭汇总数字手算出 **F5 致命矛盾**（IS 胜率 31.03% 配合声明的 2.5ATR 止损 / 6.0ATR 止盈，理论期望仅 `0.055R`，而账面净利达 `0.26R` 相差近 5 倍，戳破了“描述与实现出场规则不自洽”）与 **F3 统计矛盾**（DSR 仅 `0.647`、28 笔 OOS 样本 t 值仅 `0.85`）；
   - `risk` 精准抓住黄金突破策略天然聚集在 NFP/CPI/FOMC 扩点差时段且缺 Swap/跳空穿仓建模的致命软肋，果断投出 `veto: true`（这也直接催生了 P4“先修尺子补齐 Swap 与跳空成本”的硬性设计）；
   - `compliance` 拒绝仅凭聚合字段 `artifact_count = 4` 放行，要求逐门绑定时间戳与状态迁移链（直接推动了 `WF-06` 升级为扁平 SQL 全量拉取审计链）。
3. **ISACA AAIA 决策黑匣子密码学防篡改原理（`01_init_aaia_blackbox.sql` + `03_aaia_audit_runner.py`）**：
   - **防并发分叉锁**：`BEFORE INSERT` 触发器获取事务级咨询锁 `pg_advisory_xact_lock(9041001)`，串行读取上一行 `record_hash` 作为本行 `prev_hash`；
   - **23 字段全要素封缄**：`compute_adl_record_hash()` 将 `adl-v1`、`prev_hash`、UTC 微秒时间戳、`trace_id`、`workflow_id`、`actor`、三道防线标签、5 级证据等级（`TIER_1_REEXEC` ~ `TIER_5_UNVERIFIED`）、模型供应商与精确 ID、`input_snapshot` / `reasoning_text` / `output_text` 的原生 `sha256`、`verdict`、`veto_flag`、`hitl_status` 拼装计算链式哈希；
   - **拒绝数据库自证清白**：`03_aaia_audit_runner.py` 每日扫描 A1–A7 七大审计域（A1 密码学哈希链与只追加表最小特权、A2 敏感凭据防泄与盲审源码隔离、A3 三道防线独立性与有效挑战〔含特批覆写否决追踪〕、A4 IS/OOS 隔离与门禁防跳关、A5 HITL 人机回环签字闭环、A6 输入快照与思维链（CoT）留痕完整度、A7 基础模型供应链统计与漂移监测），并在 **Python 侧使用独立 `hashlib.sha256` 逐行重算并与 PG 函数结果交叉比对**，任何一字节暗改立即触发 `Critical`（退出码 `2`）。

---

### 机制 5：执行层四级纵深风控、幂等协议与自治容灾原理（热路径零 LLM）

| 防御层级 | 物理载体 | 决策与保护机制 | 不可绕过设计 |
| :--- | :--- | :--- | :--- |
| **L0 全球宏观** | NUC FRM `:8703` | 按 6 大资产桶缩放手数；`CRISIS` 停开新仓 | 实时读取 + PG16 降级，带 `Snapshot #hash` 留痕 |
| **L2 组合硬控** | NUC `:8704`（P4） | 核验 `stage='G5'` + 人类 CIO 签字 + 品种非 `research_only`；组合回撤 `-4%` 预警 / **`-6%` 全局冻结**；单策略回撤 `> 1.5×` 回测或 `> 3%` 暂停 `magic`；跨品种同向宏观共振敞口 `<= 1.0%`、总在场风险 `<= 2.5%` | `pg_advisory_xact_lock(9041003)` 串行化敞口核扣，杜绝多策略并发穿透 |
| **L1 本地毫秒控** | HK `:8700` `mt5_bridge.py` | 10 项硬检：① `trade_mode==0 && login==1404139` 双锁死；② 独立写 HMAC + IP 白名单；③ `TTL <= 300s`；④ 独立按实时净值反算单笔风险 `<= 0.5%`；⑤ `max_lots_cap` 硬顶；⑥ 日损 `-1.2%` 预警 / **`-2.0%` 日损锁**；⑦ 保证金 `<300%` 禁开 / `<150%` 按流动性降序强减 50%；⑧ `> 3×` 30 日同时段中位点差过滤；⑨ 单 `magic <= 3笔/分, <= 30笔/日`；⑩ 结构+宏观禁交易窗 | **Target-Position 确定性 `intent_id`**（`sha256(strategy:magic:symbol:tf:bar_time:action:dir:lots)[:24]`）+ HK 本地 SQLite WAL 主键锁，并发重放 10 次只成 1 笔，零双倍开仓 |
| **L3 券商硬底线** | 券商服务器 + HK 守卫 | 强制附带服务器端 `SL > 0` 且 `>= trade_stops_level`；成交后立即轮询持仓，若 `pos.sl == 0` 补挂 2 次仍失败且耗时达 **3.0 秒**，立刻市价反手强平 + 锁 `magic` + 直连飞书 P0 | 物理终结“裸奔持仓遇黑天鹅爆仓” |
| **跨境自治容灾** | HK 后台守护线程 | **Dead-man Switch**：NUC 每 60s 签名心跳；失联 `> 180s` 降级 `Degraded`（仅允许 `reduce_only` 平仓）；失联 `> 900s` 升级 `Frozen` 并由 HK **直接走公网推飞书**（不依赖已失联的 NUC） | 任何自动重连脚本均严禁解除 `Frozen` 锁，必须人工核查后调 `/admin/unfreeze` |

---

## 四、10 席智能体 + 确定性引擎现行角色矩阵与 RACI 权责

> 详细 System Prompt（身份 / 职责 / 决策框架 / 输出模板 / 硬约束 / 禁止项）保留于 `资深量化交易团队组织架构与决策流程.md`；以下为已落地到实机的现行分工基准。

| 角色 / 服务 | Profile / 端口 | 宿主机 | 现行模型 / 引擎 | 防线定位 | 核心决策权与红线 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **量化研究员** | `researcher` `:8651` | Mac `100.91.179.27` | `gemini-4-neon (high)`（`:8650` 可热切） | 一防研究 | Top-Down 构思、动态选标提案、只读 70% IS（严禁触碰 OOS） |
| **组合构建师** | `constructor` `:8652` | Mac `100.91.179.27` | `gemini-4-neon (high)`（`:8650` 可热切） | 一防研究 | 活跃池正交性（`<=12`）、6 大资产桶预算、Ledoit-Wolf / t-Copula 传染评估 |
| **量化开发** | `quantdev` `:8653` | Mac `100.91.179.27` | `gemini-4-neon (high)` / 本地 `oMLX` | 一防研发 | 编写 `BaseStrategy`、Gitea `feat/` 提 PR（物理禁合 `main`） |
| **独立复核官** | `validator` `:8643` | NUC `172.17.0.1` | DeepSeek `deepseek-chat` | 二防盲审 | 禁源码、禁工具，对抗挑刺逻辑与统计矛盾 |
| **首席风控官 CRO** | `risk` `:8644` | NUC `172.17.0.1` | DeepSeek `deepseek-reasoner` | 二防风控 | 结合 L0 `Snapshot #hash` 与尾部风险审查，拥有 **一票否决权 (`veto`)** |
| **投资组合经理 PM** | `pm` `:8645` | NUC `172.17.0.1` | DeepSeek `deepseek-chat` | 运营执行 | 每日 24h 聚合指标与 L0 简报归因日结（禁随意改策略参数） |
| **合规审计官** | `compliance` `:8646` | NUC `172.17.0.1` | DeepSeek `deepseek-chat` | 三防审计 | 逐门核验 `gate_artifact` 与 `audit_log` 顺序完整性（无法证实即不通过） |
| **CIO 投委顾问** | `cio-advisor` `:8647` | NUC `172.17.0.1` | Gemini `gemini-4-carbon` | 终审顾问 | 汇总四方意见、执行 6 个月 Pre-mortem 事前验尸（无权推翻二防否决） |
| **宏观事件官** | `macro` `:8648` | NUC `172.17.0.1` | Gemini `gemini-3.8-flash` (+ Grounding) | 一防宏观 | 按 `symbol_registry` 与 L0 体制生成 UTC 高危禁交易日历 |
| **SRE 运维官** | `sre` `:8649` | NUC `172.17.0.1` | `quick_commands` + `gemini-3.5-flash-lite` | 运维值守 | 只读故障诊断与 P0–P2 止血摘要 |
| **确定性基础设施** | `:8700`/`:8701`/`:8702`/`:8703`/(P4 `:8704`) | HK / NUC | **100% 确定性 Python** | 裁判/执行 | 行情/心跳、签名中继、AST+OOS 沙箱、Global FRM L0、未来受控下单 |
| **人类 CIO** | `:8710` / CLI | 人工终端 | **人类最终决策** | HITL 终审 | 唯一有权合并 `main`、批准标的入池、晋级 G5/G6 及特批覆盖否决票 |

---

## 五、CIO 日常运维与关键审批速查 SOP

以下所有命令均为幂等、精确到行、可直接执行的生产级入口：

```bash
set -euo pipefail

# 1. [Mac] 演练并同步合并后的全部 6 大核心模块至 NUC ~/docker/
cd /Users/spooner/Documents/Develop/Global_Quant_Team
DRY_RUN=1 ./scripts/sync_to_nuc.sh
./scripts/sync_to_nuc.sh

# 2. [Mac] 本地一键切换 Mac 3 席模型与思考深度（默认基准 gemini-4-neon / high）
./p0_setup/05_switch_mac_hermes_llm.sh --role all --preset gemini-neon-high
# 可选预设: gemini-neon-high | gemini-neon-xhigh | gemini-carbon-high | gemini-hydrogen-high | omlx-qwen4

# 3. [Mac] 运行 P3.7 动态标的物发现与确定性 5 维打分（先 --dry-run 演练，确认后再去掉提交 WF-11）
python3 p3_research_pipeline/mac_dev_kit/mac_universe_selector.py --mode propose --include-asset-classes FX,METAL,INDEX,ENERGY --dry-run

# 4. [Mac] 本地 IS 样本内策略验证 + L0 全球风险过滤 A/B 对照
python3 p3_research_pipeline/mac_dev_kit/local_is_research.py \
  --strategy p3_research_pipeline/mac_dev_kit/template_macro_filtered_strategy.py \
  --symbol XAUUSD-ECN --timeframe H4 --l0-gate compare

# 5. [NUC] 人类 CIO 审批动态标的物入池/退役提案（支持 --approve-symbols 部分批准）
python3 ~/docker/p3_5_aaia_blackbox/05_approve_universe_proposal.py \
  --proposal-id <PROPOSAL_ID> --decision approve --reason "低相关且点差成本达标，先入 research_only 池"

# 6. [NUC] 人类 CIO 签署策略 G4 终审决议（如需晋级模拟盘加 --promote-g5）
python3 ~/docker/p3_5_aaia_blackbox/02_record_cio_signoff.py \
  --strategy-id <STRATEGY_ID> --decision approve --promote-g5 --capital-cap 5000 \
  --reason "OOS 与 L0 压力测试全部达标，放行进入 G5 Demo 孵化"

# 7. [NUC] 运行 ISACA AAIA 7 域合规审计与任意决策全链路哈希验真溯源
python3 ~/docker/p3_5_aaia_blackbox/03_aaia_audit_runner.py --days 30
python3 ~/docker/p3_5_aaia_blackbox/04_explain_decision.py --strategy-id <STRATEGY_ID>

# 8. [NUC] 手动执行 P3.6 L0 全球风险增量同步（或 2500 天全量回补）
python3 ~/docker/p3_6_global_risk_layer/02_sync_frm_global_risk.py --mode incremental --days 14
```

---

## 关联连接

- [[Quant_Team_系统全景架构与P0-P3里程碑总览]] — 最新实机四节点拓扑、15+ 账本与 P0–P3.7 里程碑验收总账
- [[资深量化交易团队组织架构与决策流程]] — 12 角色完整 System Prompt 模板、G0–G9 规范与十大反模式
- [[Hermes+n8n量化团队编排实施方案]] — 原始编排与硬风控阈值定稿基线
- [[L0_Global_Risk_Filter_Implementation_Plan]] / [[README_P3_6_部署与实弹验收手册]] — P3.6 L0 全球宏观风险过滤层实施方案与部署手册
- [[README_Universe_Selection_部署与验收手册]] — P3.7 动态标的物选择模块部署与验收手册
- [[P4_Implementation_Plan]] — 下一阶段 P4 Demo 受控执行引擎（`:8704`）待审规划
