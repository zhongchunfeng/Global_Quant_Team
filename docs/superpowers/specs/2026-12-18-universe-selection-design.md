---
title: "动态标的物选择模块（Universe Selection）架构设计文档"
type: design-spec
status: approved
created: 2026-12-18
updated: 2026-12-18
scope: P3.6 / Pre-P4
---

# 动态标的物选择模块（Universe Selection）架构设计文档

> **核心定位**：废除系统中 `XAUUSD-ECN` 与 `NAS100.` 的静态硬编码，建立**由 Mac 研究面发起（Gemini Neon）、HK MT5 全量目录做硬围栏、OpenBB 宏观因子作可降级增强、NUC 二防独立挑战（DeepSeek Reasoner）+ 人类 CIO 审批入池**的动态标的物选择与全链路解耦体系。

---

## 一、意图与第一性原理（Intent & Why）

### 1.1 解决的痛点
1. **静态写死限制了策略广度**：当前 `symbol_registry` 仅硬编码 2 个标的，且 `WF-01`（自愈版）、`WF-02`、探活脚本与 3 个 Hermes Agent Prompt 均写死了 `XAUUSD-ECN` / `NAS100.`。
2. **伪分散与同源共振**：黄金与纳指同受美元实际利率与美联储流动性驱动，缺乏跨资产低相关性分散源。
3. **跨市场验真不足**：P3 投委会已明确否决单靠黄金单品种 28 笔 OOS 样本放行，系统需要高质量、低摩擦、低相关的合规标的池支撑多品种研究与策略稳健性验证。
4. **选标职责归位**：选标是量化研究与组合构建的上游核心工作，应当由 **Mac 一防研究面（`researcher` + `constructor`，现运行 Gemini Neon）** 主导发起，而不是由 NUC 运维控制面静态写死。

### 1.2 不可妥协的四条架构铁律
1. **确定性硬过滤优先，LLM 仅做定性综合与组合提案**：点差摩擦比、最小手数 0.5% 风控达标率、隔夜掉期、数据完整度、价格相关性矩阵 **100% 由确定性 Python 计算**，严禁 LLM 口算或凭空推荐高摩擦冷门品种。
2. **研究海选归 Mac，正式裁判必须同源**：标的获批入库后，G2/G3 正式回测与增量采集 K 线必须 100% 从 HK VTMarkets MT5 同源拉取。
3. **IS/OOS 物理隔离零退让**：即使为了选标需要查看未入库候选品种的历史日线，也必须由 NUC `:8702` 在服务端**先强制物理截断丢弃后 30% OOS 样本**，再返回前 70% IS 切片给 Mac。
4. **CISA 零信任与三道防线隔离**：
   - Mac 永不直连 HK `:8700`，永不持有 `BRIDGE_HMAC_SECRET`；
   - 新入选标的初始状态物理锁定为 `status = 'research_only'`，严禁跳过 `G0 → G4` 与人类 CIO 审批直接进入模拟盘/实盘；
   - 一防（Mac Gemini Neon）提案必须经二防（NUC `risk` DeepSeek Reasoner）异构对抗审查 + AAIA `agent_decision_log` 防篡改留痕 + 人类 CIO 显式签字方能写入 `symbol_registry`。

---

## 二、目标、非目标与反目标（Goals / Non-Goals / Anti-Goals）

### Goals（本模块必须达成）
1. **双层混合选标漏斗（路径 3）**：
   - **层 1（资产准入海选 · 周/月度或按需触发）**：以 HK VTMarkets 全量可交易目录为硬围栏，叠加可降级的 OpenBB / `macro_indicators` 宏观因子，由 Mac 确定性打分 + Gemini Neon（`researcher` + `constructor`）产出结构化《标的物准入/下架提案》，经 NUC 复核、二防风控审查与人类 CIO 审批后落地 `symbol_registry` 并自动回补同源历史 K 线。
   - **层 2（研究适配打分接口 · 策略立项/按需触发）**：在已入库的活跃合规池内，按策略风格（如 `trend` 趋势突破 / `mean_reversion` 均值回归 / `volatility_breakout` 波动率扩张）输出确定性适配排序，供 `WF-09` 研究队列直接引用。
2. **彻底清除静态品种硬编码**：
   - 合并 `WF-01` 历史分叉为 **`WF-01 v3`（动态读 `symbol_registry` + HK IPC 诊断与单次自愈）**；
   - 升级 **`WF-02 v3`** 按 `symbol_registry` 活跃品种及其 `blackout_tags` 动态生成禁交易日历；
   - 解除 `researcher` / `constructor` / `risk` / `macro` 静态双品种 Prompt 绑定与 Web/诊断脚本硬编码默认值。
3. **对齐 Mac 模型供应链账本**：同步更新 `03_init_mac_hermes_profiles.sh`、`web_console/app/config.py` 与总览文档，将 `researcher` / `constructor` 登记为现行实机使用的 **Gemini Neon**（保持 `quantdev` 可独立配置本地 oMLX 守住核心源码不外发红线），确保 AAIA A7 审计账本与实机 100% 一致。

### Non-Goals（本阶段明确不做）
- **不引入 MT5 之外的新券商/交易所执行桥**（美股正股/IBKR/加密货币交易所执行不在本模块范围内）。
- **不开放任何下单/平仓写接口**（保留在 P4 阶段实施）。
- **不做日内高频/分钟级自动换标**（选标属于周/月度准入与策略立项级适配，避免过度换手与过拟合）。

### Anti-Goals（即使技术能跑也算失败的红线）
- 让 Mac 直接拿 `BRIDGE_HMAC_SECRET` 连 HK，或绕过 70% IS 截断拿到候选品种的 OOS 后 30% 行情；
- OpenBB 不可用时导致整个选标流程瘫痪（必须优雅降级为纯 MT5 同源筛选）；
- 无人类 CIO 签字就自动把新标的设为 `paper_demo` / `live`；
- 一次引入过多低流动性品种导致 `WF-01` 每 15 分钟轮询超时或数据库膨胀。

---

## 三、方案对比与选型结论（Approaches）

在架构收敛阶段评估了三条路径：

| 方案 | 核心机制 | 权衡取舍 | 结论 |
| :--- | :--- | :--- | :---: |
| **路径 1：外部海选 → 映射 MT5** | 从 OpenBB/外部全市场海选资产，再查映射表转 MT5 合约名 | 视野广，但极易选出券商未上架或点差/掉期/手数不达标的品种，且全市场后缀映射表极难维护 | 放弃 |
| **路径 2：纯 HK MT5 同源初筛** | 仅用 HK 全量目录与截断 IS 行情做确定性过滤 + LLM 研判 | KISS、零映射误差、100% 实盘摩擦真相；但缺乏宏观经济因子与跨资产基本面上下文 | 作为底座 |
| **路径 3：混合模式（MT5 硬围栏 + OpenBB 宏观可降级增强）** | **先用 HK MT5 目录过硬门槛砍掉 ~80% 劣质合约，再按资产类叠加 OpenBB/宏观上下文喂给 Mac Gemini Neon 做组合选标** | 既保证选出的每个标的 100% 可交易且摩擦可控，又吃满 Gemini Neon 的宏观组合推理优势；OpenBB 故障时无感降级回路径 2 | **✅ 选定** |

---

## 四、端到端系统架构与数据流

```mermaid
flowchart TB
    subgraph HK["HK 执行面 (WinServer2022 · 100.84.210.46)"]
        BR["mt5_bridge.py (:8700)<br/>新增只读 GET /symbols/catalog"]
    end

    subgraph NUC["NUC 控制/裁判/审计面 (100.75.93.73)"]
        RL["nuc_bridge_relay.py (:8701)<br/>白名单新增 GET /symbols/catalog"]
        BT["oos_backtest_service.py (:8702)<br/>新增:<br/>GET /universe/catalog (15m缓存)<br/>GET /universe/is_snapshot (强截70% IS)<br/>GET /universe/macro_context (可降级OpenBB)<br/>POST /universe/propose (代理转发WF-10)"]
        OBB["openbb-risk-backend (:8090)<br/>(可选增强源，离线自动降级)"]
        PG[("quant_ops (PG16)<br/>symbol_registry<br/>universe_proposals (新表)<br/>agent_decision_log (AAIA)<br/>market_bars / macro_indicators")]
        WF10["n8n WF-10 标的准入评审<br/>确定性复核 → risk(:8644 DeepSeek)挑战<br/>→ Fail-Closed 落 AAIA → 飞书审批卡"]
        CIO{"人类 CIO 审批<br/>(CLI 05_approve_universe_proposal.py)"}
        WF12["WF-01 v3 (动态品种+自愈)<br/>WF-02 v3 (动态禁交日历)"]
    end

    subgraph MAC["Mac 研究面 (L1 一防 · 100.91.179.27)"]
        SEL["mac_universe_selector.py<br/>1. 确定性硬过滤 + 5维打分 + 相关性矩阵<br/>2. 调 Gemini Neon (Google OAuth) researcher(:8651) & constructor(:8652)<br/>3. 生成结构化 Universe Proposal"]
    end

    BR <-->|"Tailscale + HMAC"| RL
    RL --> BT
    OBB -.->|"可选/超时降级"| BT
    PG <--> BT
    BT -->|"SSH隧道 / Bearer Token<br/>仅暴露规格+前70% IS+宏观"| SEL
    SEL -->|"POST /universe/propose (复用BACKTEST_AUTH_TOKEN)"| BT
    BT -->|"NUC本机 127.0.0.1:5678/webhook/wf10/universe-propose"| WF10
    WF10 --> PG
    WF10 --> CIO
    CIO -->|"批准: UPSERT/下架 symbol_registry<br/>+ 触发历史K线回补"| PG
    PG --> WF12
```

---

## 五、核心模块与契约详细设计

### 5.1 HK 执行桥 & NUC 中继：全量品种目录接口（纯只读）
1. **HK `mt5_bridge.py` 新增 `GET /symbols/catalog`**（HMAC-SHA256 验签，只读）：
   - 调用 `mt5.symbols_get()` 遍历券商全部品种，仅过滤保留 `trade_mode` 允许双向完整交易（`SYMBOL_TRADE_MODE_FULL`）且可见/可订阅的合约。
   - 每个品种返回标准化字段：
     - 身份与分类：`symbol`、`description`、`path`（MT5 券商分组路径，如 `Forex\ECN`、`Metals`、`Indices`、`Energies`）、`inferred_asset_class`（自动映射到 `FX | METAL | INDEX | ENERGY | CRYPTO | OTHER`）
     - 合约规格：`digits`、`point`、`trade_contract_size`、`trade_tick_value`、`trade_tick_size`、`volume_min`、`volume_max`、`volume_step`、`filling_mode`、`trade_stops_level`
     - 摩擦与持有成本：`spread`（当前实时点差 points）、`spread_float`、`swap_long`、`swap_short`、`swap_mode`、`swap_rollover3days`
     - 报价活性：`bid`、`ask`、`tick_time`（用于剔除长期无报价的僵尸合约）
   - 支持可选查询参数 `?asset_classes=FX,METAL,INDEX,ENERGY` 提前瘦身（默认排除 `CRYPTO` 与冷门股票 CFD，可配置覆盖）。
2. **NUC `nuc_bridge_relay.py` (`:8701`) 白名单扩展**：
   - 仅新增只读 `GET /symbols/catalog`，严格校验 `asset_classes` 参数正则后 HMAC 转发至 HK。

### 5.2 NUC 数据隔离、宏观聚合与提案代理门面（`oos_backtest_service.py :8702`）
Mac 研究面继续只对接 `:8702`（复用 `BACKTEST_AUTH_TOKEN`），零新增凭证、零新增 SSH 隧道、绝不裸露公网 n8n Webhook：
1. **`GET /universe/catalog`**：
   - 从 `:8701/symbols/catalog` 拉取全量目录并在内存缓存 15 分钟（支持 `?refresh=true` 强制刷新），同时附带 `current_registry`（`quant_ops.symbol_registry` 当前已注册品种列表与状态）。
2. **`GET /universe/is_snapshot?symbol=<SYM>&timeframe=D1&count=500`**：
   - **核心 IS/OOS 防泄露屏障**：优先读 `market_bars`；若该品种尚未入库，则由 `:8702` 经 `:8701/rates` 向 HK 拉取最多 500 根 `D1` K 线，在 NUC 内存中**按固定 `IS_RATIO = 0.70` 物理截断丢弃后 30% OOS**，仅返回前 70% IS K 线与基础统计（绝不把未截断原始数据传给 Mac）。
   - 为防滥用，阶段 A 仅开放 `D1`（单次目录扫描限 Top 25 候选 + 速率节流，避免双周期翻倍拖垮 HK Bridge）。
3. **`GET /universe/macro_context`（路径 3 可配置可降级增强层）**：
   - 聚合两部分数据：
     - **基线源（必有）**：读取 `quant_ops.macro_indicators` 最近 PIT 记录 + `blackout_events` 近期高危事件统计；
     - **增强源（可配置、可探测、可降级）**：通过环境变量 `OPENBB_MACRO_BASE_URL`（默认 `http://127.0.0.1:8090`）与 `OPENBB_MACRO_ENDPOINTS_JSON`（实施前通过只读探测 `GET http://127.0.0.1:8090/openapi.json` 确认实际只读路由与鉴权头后填入配置）请求美元指数、美债收益率、VIX、大宗商品状态（超时 `3s`）；若未配置、无对应端点或超时/离线，**静默降级并返回 `openbb_status: "degraded_fallback"`**，绝不抛 500 阻塞选标。
4. **`POST /universe/propose`（CISA 零信任代理转发）**：
   - 复用 `:8702` 现有 `BACKTEST_AUTH_TOKEN` 鉴权与请求体 Schema/大小校验，由 NUC 本机转发至 `http://127.0.0.1:5678/webhook/wf10/universe-propose`，避免将无鉴权 Webhook 暴露到公网 `n8n.quuda.com` 或在 Mac 侧增开 `:5678` 隧道。

### 5.3 数据库 Schema 扩展（幂等 DDL）
在 `quant_ops` 中新增 1 张核心治理表 + 2 处对现有表的轻量扩展（全部遵循最小特权原则）：

1. **扩展 `symbol_registry`**（`ALTER TABLE ... ADD COLUMN IF NOT EXISTS`）：
   - `swap_long NUMERIC NOT NULL DEFAULT 0`、`swap_short NUMERIC NOT NULL DEFAULT 0`、`swap_mode INT NOT NULL DEFAULT 0`（补齐 P3 投委会点名缺失的隔夜掉期元数据，直接为 P4 回测成本建模打地基）；
   - `universe_tier TEXT NOT NULL DEFAULT 'core' CHECK (universe_tier IN ('core','satellite','candidate','retired'))`；
   - `approved_proposal_id TEXT`（溯源到哪一条 CIO 批准的选标提案）。
2. **新增 `universe_proposals` 表（选标提案生命周期账本）**：
   - `proposal_id TEXT PRIMARY KEY`（如 `univ_20261218_143000`）
   - `trace_id TEXT NOT NULL`（串联 AAIA `agent_decision_log`）
   - `action_type TEXT NOT NULL CHECK (action_type IN ('onboard','retire','rebalance_pool'))`
   - `proposed_by TEXT NOT NULL`（如 `mac_selector + researcher + constructor`）
   - `model_id TEXT NOT NULL`（记录实机模型，如 `gemini-4-neon`）
   - `macro_source_mode TEXT NOT NULL CHECK (macro_source_mode IN ('hybrid_openbb','mt5_only_fallback'))`
   - `deterministic_metrics JSONB NOT NULL`（完整 5 维硬指标打分、相关性矩阵、过滤淘汰清单）
   - `proposed_symbols JSONB NOT NULL`（待新增/下架标的数组，含推荐周期、`blackout_tags`、`max_lots_cap` 与适配风格）
   - `research_rationale TEXT NOT NULL`（Gemini Neon 研判理由与组合互补逻辑）
   - `risk_review JSONB`（NUC `risk` DeepSeek Reasoner 独立对抗评审结果与 `veto_flag`）
   - `status TEXT NOT NULL DEFAULT 'pending_risk' CHECK (status IN ('pending_risk','pending_cio','approved','partially_approved','rejected','applied'))`
   - `approved_symbols JSONB NOT NULL DEFAULT '[]'::jsonb`（记录人类 CIO 最终批准的子集，支持部分批准）
   - `cio_decision_by TEXT`、`cio_decision_reason TEXT`、`decided_at TIMESTAMPTZ`、`created_at TIMESTAMPTZ NOT NULL DEFAULT now()`
   - 权限：`GRANT SELECT, INSERT, UPDATE ON universe_proposals TO quant_app`。

### 5.4 Mac 端确定性选标引擎 + Gemini Neon 研判（`mac_universe_selector.py`）
位于 `p3_research_pipeline/mac_dev_kit/mac_universe_selector.py`（零第三方重依赖，纯 Python 标准库 + 数学统计，严格遵循两段式流水线）：

#### 阶段 A：100% 确定性硬门槛过滤与 5 维量化打分
1. **资产类白名单（默认）**：`FX`、`METAL`、`INDEX`、`ENERGY`（默认排除高隔夜跳空/周末 24×7 的 `CRYPTO` 与冷门股票 CFD，可通过 `--include-asset-classes` 显式放开）。
2. **硬剔除门槛（一票淘汰，不进打分）**：
   - 僵尸合约：最近报价距离当前 > 72 小时或 `bid <= 0`；
   - 交易权限不全：非 `SYMBOL_TRADE_MODE_FULL`；
   - **0.5% 风控粒度双层口径（防误杀 `NAS100.`）**：
     - **硬淘汰红线（`GRANULARITY_FAIL`）**：以当前 Demo 基准净值（`--reference-equity 100000`）+ `D1` ATR14 估算单笔最小手风险 `2.5 × ATR14_D1 × volume_min × (trade_tick_value / trade_tick_size)`；超过 `0.5% × reference_equity`（即 `> 500 USD`）直接淘汰（`NAS100.` 约 `75 USD`、`XAUUSD-ECN` 约 `100~150 USD` 均正常放行）；
     - **小资金实盘兼容性标签（软警示，不淘汰）**：同步对照 `--small-account-equity 10000`（`0.5% = 50 USD`），若超线则打标 `small_account_warning = true` 并在“风控粒度分”中适当扣分，提醒 CIO 该品种未来切小资金实盘时须降周期（如 `H1`/`M15`）或调高资金门槛；
   - 历史数据不足：截断后的 IS `D1` 有效 K 线 < 120 根；
   - 极端摩擦成本：`median_spread / ATR14(H1_equiv)` > 阈值（如 > 15%）。
3. **5 维确定性综合评分（0–100 分）**：
   - **成本效率分（30%）**：点差占日均真实波幅比（`spread_price / ATR14_D1`）越低分越高；
   - **持有成本分（15%）**：双边隔夜掉期（`swap_long` / `swap_short` 年化拖累）越低分越高；
   - **风控粒度分（20%）**：`volume_min` 在目标资金下可切分的仓位档位越细腻分越高；
   - **流动性与趋势/均值特征分（15%）**：Tick 活跃度 + Kaufman 效率比（ER）/ 波动率稳定性，并自动打标 `best_fit_style`（`trend` / `mean_reversion` / `hybrid`）；
   - **组合低相关增量分（20%）**：计算候选品种与当前 `symbol_registry` 活跃池收益率序列的**最大绝对相关系数 `max_abs_corr`**（用 IS 日收益计算），`max_abs_corr` 越低（例如 `< 0.35`）加分越高，物理惩罚与黄金/纳指同源共振的品种！
4. **池容量上限护栏**：确定性引擎从通过硬门槛的品种中取 Top 15 进入候选短名单，并硬性约束建议活跃总池规模 **≤ 12 个品种**（防止撑爆 `WF-01` 采集与数据库存储）。

#### 阶段 B：Mac Gemini Neon 协同研判（一防提案）
- 将上述确定性短名单（Top 15 量化表 + 相关性矩阵 + 宏观上下文 JSON）依次送入 Mac 本地 Hermes 网关：
  1. **`researcher`（`100.91.179.27:8651`, Gemini Neon）**：结合宏观环境与品种微观特征，从 Top 15 中精选建议新增的 2–4 个标的，说明每个标的的宏观驱动因子、与现有 `XAUUSD-ECN`/`NAS100.` 的互补机制、推荐研究周期与适配策略类型，并指出需关注的禁交易事件标签（如 `ECB_MACRO`、`BOJ_MACRO`、`EIA_INVENTORY`）；
  2. **`constructor`（`100.91.179.27:8652`, Gemini Neon）**：复核组合层面的相关性矩阵、交易时段互补（亚盘/欧盘/美盘）与跨品种风险预算建议，输出严格校验的 JSON 提案，经 NUC `:8702` `POST /universe/propose` 代理提交至 `WF-10`（支持 `--dry-run` 先本地看报告再提交）。

#### 阶段 C：层 2 策略风格适配查询接口（`--mode rank-for-strategy`）
- 在已获批的 `symbol_registry` 合规池内，按 `--style trend|mean_reversion|volatility` 与 IS 最新状态输出确定性适配排名，供 `WF-09` 研究立项直接消费。

### 5.5 NUC 治理编排与审批闭环（`WF-10` + 人类 CIO 签字）
1. **`WF-10_universe_admission_review.json`（Webhook `/webhook/wf10/universe-propose`）**：
   - 接收 Mac 提案 → NUC 独立重查 HK `/symbols/catalog` 验证每个提案品种真实存在且规格未伪造 → 写入 `universe_proposals`（状态 `pending_risk`）；
   - 调用二防 **`risk`（`172.17.0.1:8644`, `deepseek-reasoner`）** 进行异构风控挑刺（审查宏观共振、流动性枯竭时段、隔夜掉期与跳空尾部风险），产出 `risk_review` 与 `veto_flag`；
   - **Fail-Closed 写入 AAIA `agent_decision_log`**：一次性记录一防（`researcher` / `constructor`, `defense_line='L1_RESEARCH'`, `model_id='gemini-4-neon'`）与二防（`risk`, `defense_line='L2_CHALLENGE'`, `model_id='deepseek-reasoner'`），共享同一 `trace_id`；
   - 更新提案状态为 `pending_cio` 并推送飞书审批卡片（展示提案品种、5 维评分、相关性对比、CRO 是否一票否决）。
2. **人类 CIO 终审批准与自动落库（一期走 CLI `05_approve_universe_proposal.py`）**：
   - 人类 CIO 通过 CLI 执行审批，支持**整单批准/拒绝**以及 **`--approve-symbols SYM1,SYM2` 部分批准**（未选中标的记入拒绝列表，避免 4 选 3 被迫重跑全流程）；若二防 `veto_flag=true`，强制要求 `--override-veto` 与审批理由方可执行；
   - 向 `agent_decision_log` 追加 `actor='human_cio'`、`defense_line='HITL_HUMAN'` 不可变签字记录；
   - **新增（`onboard`）落库**：对批准标的执行幂等 `UPSERT symbol_registry`（**强制 `status = 'research_only'`、`ingest_enabled = true`**，同时写入 HK 实探的完整合约规格、`swap_long/swap_short` 与 `approved_proposal_id`），并自动调用 `02_backfill_historical_bars.py --symbol <新标的>` 回补 M15/H1/H4/D1 同源 K 线并计算 `symbol_microstructure`；
   - **下架（`retire` / `rebalance_pool` 中的移除项）防冲突校验**：执行下架前强制检查 `strategy` 表是否存在 `stage IN ('G4','G5','G6')` 活跃策略，以及 `research_queue` 表是否存在 `status IN ('queued','running')` 未完成任务——若命中冲突，**默认硬阻断下架**（除非人类 CIO 显式传 `--force-retire`）；放行后将目标标的更新为 `status = 'disabled', ingest_enabled = false, universe_tier = 'retired'`（绝不物理 `DELETE` 行，保全 `market_bars` 与 `symbol_microstructure` 外键历史审计完整）。
   - *Web 指挥中心范围界定*：本阶段 Web 端仅做 `config.py` 模型元数据同步与 HK 诊断接口默认读取 `symbol_registry`（去硬编码）；Web 端可视化提案列表与网页审批按钮作为二期独立增量交付。

### 5.6 彻底清除全仓静态品种硬编码 & 模型供应链对齐
1. **`WF-01 v3`（合并分叉技术债）**：将 `p3_research_pipeline/WF-01_market_bars_ingest_v2.json` 的 **`SELECT symbol, ingest_timeframes FROM symbol_registry WHERE ingest_enabled = true`** 与 `p2_n8n_workflows/WF-01_market_bars_ingest_v2_selfheal.json` 的 **HK `/diagnose` + 单次 IPC 自愈** 合二为一，同时内置单轮批次限流防超时。
2. **`WF-02 v3`（动态宏观禁交易日历）**：先从 `symbol_registry` 读取全部 `ingest_enabled = true` 的品种及其 `blackout_tags`（如 `USD_MACRO` / `EUR_MACRO` / `JPY_MACRO` / `EIA_INVENTORY`），动态拼接给 `macro (:8648)` 的 Prompt，再写入 `blackout_events` 与 AAIA 黑匣子。
3. **Hermes 角色 Prompt 去硬编码 + Mac Google OAuth `gemini-4-neon` 供应链对齐**：
   - **保护 Mac 现网 Google OAuth 配置**：更新 `p0_setup/03_init_mac_hermes_profiles.sh`，对 `researcher`、`constructor` **严禁覆写破坏已认证的 Google OAuth `provider` 与凭据**（脚本仅采用非破坏性更新 SOUL.md / 端口 / `gateway.standalone`，默认登记 `model: gemini-4-neon`；`quantdev` 保持独立本地 oMLX 可选配置，守住核心策略源码不外发红线）；SOUL 文案去掉写死的 `XAUUSD-ECN / NAS100.`，改为“围绕当前 `symbol_registry` 活跃研究池开展工作”。
   - **防止 AAIA A7 账本被角色别名污染**：因 Mac Hermes 网关设置了 `API_SERVER_MODEL_NAME=${name}`（`response.model` 可能返回 `researcher`/`constructor`），在 `mac_universe_selector.py`、`WF-10` 以及 `WF-09_mac_queue_dispatcher_v2_aaia.json`（修正原硬编码 `model_provider: 'omlx-local'`）中统一实现真实模型元数据解析：**若 `response.model` 属于角色别名集合 `{researcher, constructor, quantdev}`，自动回落至环境变量显式登记的真实上游模型（`google-oauth` / `gemini-4-neon`）**，确保不可篡改的 `agent_decision_log` 100% 准确反映供应链真相。
   - 更新 `p0_setup/02_init_nuc_hermes_profiles.sh`：`risk`、`macro` SOUL 文案改为动态评估当前 `symbol_registry` 活跃品种池的跨资产共振与对应宏观事件。
   - 更新 `p3_5_aaia_blackbox/web_console/app/config.py` 中 Mac `researcher`/`constructor` 模型元数据为 `gemini-4-neon (Google OAuth)`，并在 `web_console/app/main.py` 的 HK 诊断接口支持未传 `symbols` 时自动读取 `symbol_registry` 活跃品种。

---

## 六、二阶思维风险评估与缓解

| 潜在风险 | 二阶后果 | 缓解措施 |
| :--- | :--- | :--- |
| HK `/symbols/catalog` 一次性遍历数百个品种且逐个订阅行情 | MT5 终端卡顿或响应超 15 秒导致中继超时 | HK 端仅读取活跃/完整交易模式合约、按资产类过滤、跳过无效品种，并在 NUC `:8702` 做 15 分钟内存缓存 |
| Mac 拉取几十个未入库候选品种的历史 K 线做相关性计算 | 慢请求打爆 HK Bridge 或意外泄露 OOS 后 30% 数据 | 限定只对**通过静态规格硬门槛的 Top 25 候选**拉取 `D1` K 线，由 NUC `:8702` 服务端强制截断前 70% IS 并做单次速率节流 |
| OpenBB 容器未启动、无外网或接口 schema 变更 | 选标脚本直接崩溃无法工作 | `GET /universe/macro_context` 对 `:8090` 设 `3s` 硬超时并 `try/except` 静默降级至 `quant_ops.macro_indicators` + `mt5_only_fallback`，不阻断主流程 |
| 活跃标的池无节制扩张（比如塞进 30 个品种） | `WF-01` 每 15 分钟拉取 30×4 周期超时、4TB/NAS 备份膨胀 | 硬性设池容量上限（`MAX_ACTIVE_SYMBOLS = 12`），提案阶段强制检查当前活跃数 + 新增数 ≤ 12，超限须同步下架旧品种 |
| Mac `researcher`/`constructor` 切换 Gemini Neon (Google OAuth) 后网关回传角色别名或脚本覆盖凭据 | 覆盖破坏现网 OAuth 登录态，或把 `researcher` 角色名写进不可篡改的 `agent_decision_log.model_id` 污染 AAIA A7 审计 | `03_init_mac_hermes_profiles.sh` 对已存在的 OAuth 配置做只读保留不覆盖；`WF-09`/`WF-10`/选标脚本内置别名检测，命中角色别名时自动映射为真实登记模型 `google-oauth / gemini-4-neon` |

---

## 七、决策归属划分（What's Decided vs. Left to Implementation）

### 已与人类 CIO 确认的核心决策
1. **选标归属**：标的物选择与研究提案从 **Mac 研究面**引入。
2. **数据架构**：采用 **路径 3（混合模式）**——HK MT5 全量可交易目录作硬围栏 + OpenBB/宏观因子作可降级增强。
3. **研究面 LLM**：Mac `researcher` / `constructor` 采用现网 **Google OAuth + `gemini-4-neon`**；二防审裁继续锁死 **DeepSeek** 保持异构制衡。

### 我方已敲定的工程默认项（供审阅核查，可随时覆盖）
1. **提案提交零信任链路**：Mac 经现有 `:8702` 新增的 `POST /universe/propose`（复用 `BACKTEST_AUTH_TOKEN`）由 NUC 本机转发至 `127.0.0.1:5678/webhook/wf10/universe-propose`，不额外开 SSH 隧道、不暴露无鉴权公网 Webhook。
2. **OpenBB `:8090` 可探测适配器**：实施前置阶段只读探测 `http://127.0.0.1:8090/openapi.json` 确认真实只读路由后再填入环境变量配置；未配置或超时 3s 自动优雅降级至 `quant_ops.macro_indicators` + `mt5_only_fallback`。
3. **0.5% 风控粒度双层口径**：以 `100,000 USD` + `D1` ATR14 为硬淘汰线（避免误杀 `NAS100.` 且阶段 A 无需双周期翻倍拉 K 线），以 `10,000 USD` 为小资金实盘兼容性警告标签与扣分项。
4. **下架防冲突 + 部分批准**：支持 CIO 按 `--approve-symbols` 部分批准提案；下架标的时默认硬阻断仍有 `G4/G5/G6` 活跃策略或运行中研究任务的品种（除非 `--force-retire`），且仅逻辑禁用不物理删表。
5. **本阶段交付边界**：CIO 审批先走 CLI `05_approve_universe_proposal.py` 跑通全链路闭环；Web 指挥中心本阶段仅同步 `config.py` 模型元数据与诊断接口去硬编码，网页端审批面板放二期增量。
6. **默认资产类与池上限**：默认白名单 `FX, METAL, INDEX, ENERGY`（排除周末高跳空 `CRYPTO` 与冷门股票 CFD，可参数覆盖）；活跃池上限 `MAX_ACTIVE_SYMBOLS = 12`。
