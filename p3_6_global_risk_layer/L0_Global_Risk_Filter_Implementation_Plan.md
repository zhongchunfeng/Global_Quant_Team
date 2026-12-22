---
title: "P3.6 实施方案：L0 全球宏观风险过滤层（Top-Down Risk-First）接入计划"
type: synthesis
tags: [QuantTeam, GlobalFRM, TopDown, 宏观风险过滤, PIT, 防前视泄露, CISA合规, ImplementationPlan]
sources:
  - 07-public/Antigravity Projects/Quant_Team_Blueprint/Quant_Team_系统全景架构与P0-P3里程碑总览.md
  - 07-public/Antigravity Projects/US-FRM-Dashboard/08_V2全球版与NUC部署_Implementation_Plan.md
  - 07-public/Antigravity Projects/US-FRM-Dashboard/09_QuantTeam_n8n集成对接手册.md
last_updated: 2026-12-22
---

# P3.6 实施方案：L0 全球宏观风险过滤层接入计划（Implementation Plan）

> **阶段定位**：**P3.6（位于 P3.5 AAIA 黑匣子与 P4 模拟盘实弹执行之间）**。
> **核心理念**：从“Bottom-Up 盯单品种 K 线”升级为 **“Top-Down Global Risk-First（全球系统性风险与宏观流动性先行过滤）”**。把 NUC 上运行的 `Global FRM V2`（`~/docker/global_frm_dashboard`，内网只读桥 `172.17.0.1:8703`）升级为**严格零前视、标的无关**的 L0 风险中枢，同步服务于：
> 1. **研发与回测验证**（`researcher` / `constructor` / `:8702` OOS 沙箱，支持 A/B 对照与分体制归因）；
> 2. **投委与运营治理**（`WF-06` CRO / `WF-04` PM / `WF-02` 宏观禁交 + AAIA 黑匣子 `Snapshot #hash` 溯源）；
> 3. **未来 P4 跨品种执行总闸**（按 6 大资产桶输出通用仓位缩放系数，彻底解耦具体 MT5 品种）。

---

## 一、前期源码体检结论（问题驱动设计）

通过对 [FRM](file:///Users/spooner/Documents/Develop/FRM) 与 [Quant_Team_Blueprint](file:///Users/spooner/Library/Mobile%20Documents/iCloud~md~obsidian/Documents/SecondBrain/07-public/Antigravity%20Projects/Quant_Team_Blueprint) 源码逐行审计，确认本次改造必须精准解决以下 **5 个确凿缺口**：

| 编号 | 实测缺口 | 源码位置 | 本方案对策 |
| :---: | :--- | :--- | :--- |
| **G1** | 合成体制（`REGIME` / `composite_stress_score` / `PCA AR` / `carry` / `squeeze`）仅算最新单点，无历史日频接口；`macro-pit` 漏 `WTREGEN` / `RRPONTSYD` / `OVX` 且 `limit_days <= 365` | `FRM/backend/app/api/service.py:413-486`, `quant_team.py:154-168`, `main.py:217` | 新增 `/api/v1/quant-team/regime-history`；补齐 3 个序列并放宽 `limit_days <= 2500` |
| **G2** | 3 处算子用于历史回放会引入全样本前视泄露：`SIMM` 百分位用全列、`PCA AR Z-Score` 用全窗、`GARCH-EVT` 全样本单次拟合 | `credit_liquidity.py:315-325`, `covariance_copula.py:69-71`, `tail_risk.py:89-97` | 新增独立纯因果引擎 `causal_regime.py`（纯 Expanding/Rolling + 因果 EWMA），并写 **Prefix-Invariance 单元测试**数学锁死零前视 |
| **G3** | `NFCI` PIT 发布滞后写为 `lag_days=3`，实际为周五观测、次周三发布（5 天） | `FRM/backend/app/api/quant_team.py:163` | 修正 `NFCI` `lag_days=5`，所有合成体制行按最慢输入因子对齐 `release_time`（UTC `21:30` + 1d 保守护栏） |
| **G4** | `risk-gate` 与 `blackout-advisories` 仅硬映射 `XAUUSD-ECN` / `NAS100.` | `FRM/config/risk_universe.yaml:320-330`, `quant_team.py:60-86` | 升级输出 **6 大资产桶通用闸门 `bucket_risk_gates`**（向后兼容保留 `symbol_overrides`） |
| **G5** | `:8702` 回测引擎与 `strategy_sdk.py` 尚未向策略暴露 PIT 风险上下文与分体制报表 | `backtest_engine/strategy_sdk.py:64`, `engine_core.py:181-298` | 向后兼容扩展 `BaseStrategy` 只读 `risk_state` / `risk_history`，新增引擎级 L0 风险过滤 A/B 开关与分体制绩效表 |

---

## 二、总体架构与数据流设计

```mermaid
flowchart LR
    subgraph FRM["NUC: Global FRM V2 (:8703 只读内网桥)"]
        CAUSAL["causal_regime.py\n严格零前视日频历史算核"]
        API1["GET /regime-history\n2019-至今因果体制序列"]
        API2["GET /macro-pit\n15条原始PIT宏观序列"]
        API3["GET /risk-gate & /cro-brief\n6大资产桶闸门 + 快照Hash"]
        API4["GET /blackout-advisories\n极端体制禁交建议"]
        CAUSAL --> API1
    end

    subgraph NUC_CTRL["NUC: Quant Team 控制与审计中枢"]
        WF10["WF-10 每日同步 + 一次性回补脚本\n(Hex Guard 防逗号拆参)"]
        PG["PG16 quant_ops\n• global_risk_regime_history (新)\n• macro_indicators (PIT)\n• blackout_events"]
        BT["NUC :8702 回测沙箱\n• IS 70% / OOS 30% 硬隔离\n• release_time <= bar.time\n• L0 A/B 对照 + 分体制拆解"]
        WF06["WF-06 (CRO/CIO) & WF-04 (PM)\n+ agent_decision_log 黑匣子"]
        WEB["全栈指挥中心 (:8710)\nL0 风险体制灯 + 一键回补"]
    end

    subgraph MAC["Mac M5 Pro: 研发生产面 (仅看 IS 70%)"]
        RES["researcher (:8651) & constructor (:8652)\nTop-Down 风险过滤与跨资产研究"]
    end

    API1 & API2 & API4 -->|"X-FRM-Service-Token"| WF10
    WF10 --> PG
    API3 -->|"实时快照 + Snapshot #hash"| WF06
    API3 --> WEB
    PG --> BT
    BT -->|"仅前 70% IS + 对应 PIT 风险切片"| RES
    RES -->|"Gitea PR → WF-05 G2/G3"| BT
```

---

## 三、分模块详细设计

### 模块 A：FRM V2 端零前视因果升级（`/Users/spooner/Documents/Develop/FRM`）

#### A.1 新增纯因果历史体制算核 `backend/app/quant/causal_regime.py`
**绝对铁律**：计算交易日 $t$ 的任何指标，严禁读取索引 $> t$ 的任何数据，严禁使用全样本均值/标准差/分位数/协方差。

| 导出字段 | 因果数学定义（仅使用 $\le t$ 数据） | 滞后/发布时刻（PIT） |
| :--- | :--- | :--- |
| `spy_ewma_es_975_pct` | `compute_ewma_volatility_series(SPY[:t+1], lam=0.94)`（递归纯因果）转正态 97.5% ES，并叠加滚动 252d 标准化残差 97.5% 经验尾乘数（FHS 滚动 252d，避免全样本 GARCH 拟合） | 观测日 `21:30 UTC` |
| `absorption_ratio` / `ar_zscore` | 滚动 `126` 交易日（`arr[t-126:t+1]`）Ledoit-Wolf 协方差 Top-K 特征值占比；`ar_zscore` 用**截至 $t$ 的 Expanding 窗口**（`min_periods=60`）计算均值/标准差 | 观测日 `21:30 UTC` |
| `simm_squeeze_score` | `VIX[t]`、`MOVE[t]` 在**截至 $t$ 的 Expanding 窗口**（`min_periods=126`）内的历史百分位 × 0.4 + 滚动 60d `ΔMOVE` 与 `ΔHY_OAS` 相关性映射 × 0.2 | `BAMLH0A0HYM2` 滞后 1d → 次日 `21:30 UTC` |
| `carry_unwind_score` | 滚动 5d `FXY` 收益 + 滚动 21d `FXY` 波动 + 当日 `VIX/VIX3M` + 当日已发布 `SWPT`（滞后 1d） | 次日 `21:30 UTC` |
| `hy_oas_pct` / `fed_net_liq_4w_chg_pct` | `BAMLH0A0HYM2`（滞后 1d）与 `WALCL - TGA - ON_RRP`（周频 `ffill` + 滞后 1d）相对 21 个交易日前的变化率 | 次日 `21:30 UTC` |
| `composite_stress_score` & `regime` | 按与线上一致权重 `0.25*tail + 0.20*ar + 0.20*credit + 0.20*squeeze + 0.15*carry` 合成 `0..100`；分档 `NORMAL (<38)` / `FRAGILE (38..55)` / `STRESS (55..75)` / `CRISIS (>=75 or VIX/VIX3M>=1.12)` | **整行统一取保守 `release_time = ref_date + 1 day @ 21:30 UTC`**（杜绝任何单因子提前泄露） |
| `global_position_scale` & `bucket_scales` | 全局乘数：`NORMAL=1.0, FRAGILE=0.8, STRESS=0.5, CRISIS=0.0`（可配置回测/实盘差异：实盘 `risk-gate` 可保留 0.25 减仓档，研发过滤提供清晰 `0.0` 空仓档）；6 大资产桶各自滚动 1D EWMA ES 超阈值时额外折减 | 同上 |

> **零前视数学锁定（Prefix-Invariance Test）**：在 `FRM/backend/tests/test_causal_regime.py` 中强制测试——将同一份价格与宏观 DataFrame 截断在历史某日 $T_0$（如前 60% 样本）算出的序列，与全量样本算出的序列在 $[t_{\min}, T_0]$ 区间内**逐日逐字段差值 $< 10^{-9}$**。只要该测试通过，从数学上保证零未来函数。

#### A.2 升级 `/api/v1/quant-team/*` 端点（保持 100% 向后兼容）
1. **新增 `GET /api/v1/quant-team/regime-history`**（参数 `since: YYYY-MM-DD | None`, `limit_days: int = Query(365, ge=1, le=2500)`）：返回上述严格因果日频历史序列（带 `model_version="causal_v1"` 与 `snapshot_hash`），并按 `snapshot_hash` 内存缓存，避免重复计算。
2. **增强 `GET /api/v1/quant-team/macro-pit`**：
   - 补齐 `WTREGEN`（`lag_days=1`）、`RRPONTSYD`（`lag_days=1`）、`OVX`（`lag_days=0`）；
   - 修正 `NFCI` `lag_days` 由 `3` 改为 `5`；
   - 放宽 `limit_days` 上限由 `365` 改为 `2500`。
3. **升级 `GET /api/v1/quant-team/risk-gate`**：
   - 在现有响应中**追加** `bucket_risk_gates: list[QuantTeamBucketRiskGate]`，覆盖全部 6 大资产桶（`US_EQUITY` / `GLOBAL_EQUITY` / `US_RATES` / `GLOBAL_CREDIT` / `FX` / `COMMODITY`），每桶输出代表代理、平均/最大 1D GARCH-EVT ES、桶内最高 `gpd_xi`、`bucket_position_scale` 与 `bucket_halt_recommended`；
   - 原有 `symbol_overrides`（`XAUUSD-ECN` / `NAS100.`）完整保留，零破坏。

---

### 模块 B：Quant Team NUC 端数据库、自动化与 AAIA 黑匣子

#### B.1 新增增量幂等 DDL：`p3_6_global_risk_layer/01_init_p3_6_global_risk_tables.sql`
在 `quant_ops` 库新增两张互补表（不破坏任何既有表，并按 CISA 最小特权严格分级授权）：

1. **`global_risk_regime_history`（因果历史日频表，供 `:8702` 回测与历史查询）**：

```sql
CREATE TABLE IF NOT EXISTS global_risk_regime_history (
  ref_date                DATE NOT NULL,
  model_version           TEXT NOT NULL DEFAULT 'causal_v1',
  release_time            TIMESTAMPTZ NOT NULL,
  regime                  TEXT NOT NULL CHECK (regime IN ('NORMAL','FRAGILE','STRESS','CRISIS')),
  composite_stress_score  NUMERIC NOT NULL,
  stress_slope_5d         NUMERIC NOT NULL DEFAULT 0,
  global_position_scale   NUMERIC NOT NULL CHECK (global_position_scale BETWEEN 0 AND 1),
  spy_ewma_es_975_pct     NUMERIC,
  vix                     NUMERIC,
  vix_term_ratio          NUMERIC,
  skew                    NUMERIC,
  move                    NUMERIC,
  hy_oas_pct              NUMERIC,
  fed_net_liq_bn          NUMERIC,
  fed_net_liq_4w_chg_pct  NUMERIC,
  absorption_ratio_pct    NUMERIC,
  absorption_ratio_zscore NUMERIC,
  carry_unwind_score      NUMERIC,
  simm_squeeze_score      NUMERIC,
  bucket_scales           JSONB NOT NULL DEFAULT '{}'::jsonb,
  snapshot_hash           TEXT NOT NULL DEFAULT '',
  ingested_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (ref_date, model_version)
);

CREATE INDEX IF NOT EXISTS idx_global_risk_pit_release
  ON global_risk_regime_history (model_version, release_time DESC);
```

2. **`global_risk_snapshot_log`（CISA 只追加不可篡改快照归档表，防上游修订覆盖历史真相）**：
   - 记录每次同步/实盘采集到的真实 `snapshot_hash`、`observed_at`、`regime`、`composite_stress_score`、`global_position_scale`、`data_trust_status`、`regime_changed`、`bucket_risk_gates JSONB` 与 `cro_brief_md`；
   - **数据库级硬防篡改**：对最小特权账号 `quant_app` 仅授 `SELECT, INSERT` 并 **`REVOKE UPDATE, DELETE, TRUNCATE`**（与 `audit_log` / `oos_eval_log` / `agent_decision_log` 同级）。

#### B.2 历史回补脚本 + `WF-10` 每日定时同步 + `WF-06` / `WF-04` 注入
1. **一次性全量回补 & 手动同步脚本**：`p3_6_global_risk_layer/02_sync_frm_global_risk.py`（纯 Python 标准库，遵循环境变量密钥注入 `FRM_BRIDGE_URL` + `FRM_QUANT_SERVICE_TOKEN`）：
   - 支持 `--mode backfill --days 2500`（首次把 2019–至今全量因果历史与 15 条 PIT 宏观序列幂等写入 PG16）和 `--mode incremental --days 14`（日常增量）；
   - 同时把同步结果输出结构化 JSON 与 Markdown 报告，方便挂载到 `:8710` 全栈指挥中心。
2. **新增自动化工作流 `WF-10_global_risk_pit_sync.json`**（严格遵守 n8n 官方 skill 与 Hex Guard）：
   - 定时：每交易日 UTC `22:30`（北京时间 `06:30`，美股收盘且 FRM 同步后）运行；
   - 流程：调 `http://172.17.0.1:8703/api/v1/quant-team/regime-history?limit_days=14` + `/macro-pit?limit_days=14` + `/blackout-advisories` → Hex Guard 幂等写入 `global_risk_regime_history` / `macro_indicators` / `blackout_events` → 若 `regime` 跃升至 `STRESS`/`CRISIS` 或 5 日斜率骤增，推送飞书宏观体制预警。
3. **升级 `WF-06`（G4 投委会）与 `WF-04`（PM 运营日报）**：
   - 前置节点拉取 `GET http://172.17.0.1:8703/api/v1/quant-team/cro-brief`（启用 `onError: continueErrorOutput`，若 `:8703` 暂时不可用则注入 `FRM_UNAVAILABLE` 降级文本，绝不阻断投委或日报主流程）；
   - 将 `summary_markdown`、`regime`、`global_position_scale` 与 `snapshot_hash` 注入 `risk`（`:8644`）、`cio-advisor`（`:8647`）、`pm`（`:8645`）上下文，并**一并写入 `agent_decision_log.input_snapshot`**，确保日后用 `04_explain_decision.py` 追查任何决策时都能精确定位当时的全球风险快照 Hash。

---

### 模块 C：`:8702` 回测引擎、Mac 研发套件与智能体角色升级

#### C.1 向后兼容扩展 `strategy_sdk.py` 与 `engine_core.py`（零破坏旧策略）
1. **`strategy_sdk.py` 新增只读对象 `GlobalRiskState`（`@dataclass(frozen=True)`）**：
   - 字段涵盖 `release_time`、`ref_date`、`regime`、`composite_stress_score`、`global_position_scale`、`vix_term_ratio`、`move`、`hy_oas_pct`、`fed_net_liq_4w_chg_pct`、`absorption_ratio_pct`、`carry_unwind_score`、`bucket_scale`（引擎根据当前 `spec.asset_class` 自动映射对应桶缩放，实现**标的无关**）。
   - `BaseStrategy` 新增默认只读属性 `self.risk_state: GlobalRiskState | None = None` 与 `self.risk_history: tuple[GlobalRiskState, ...] = ()`。**`on_bar(self, history, spec)` 签名完全不变**，旧策略零改造直接运行；新策略直接读取 `self.risk_state` 即可写全局风险过滤逻辑。
2. **`oos_backtest_service.py` 物理防作弊注入**：
   - 切分 `is_bars, oos_bars = split_is_oos(all_bars)` 后，计算 `is_cutoff_ts = is_bars[-1]["time"]`；
   - **`/data/is_bars` 与 `/evaluate/is` 物理上只查询 `WHERE release_time <= to_timestamp(is_cutoff_ts)` 的风险历史**，OOS 时段的宏观风险数据绝不进入 Mac 内存或 IS 沙箱；
   - **`/evaluate/oos`** 在 `oos_bars` 沙箱中传入截至 `oos_bars[-1]["time"]` 的完整 PIT 风险历史，由 `engine_core.py` 逐根 K 线按**双指针严格校验 `risk.release_time <= bar.time`** 喂给策略。
3. **`engine_core.py` 新增两大硬核科研能力**：
   - **分体制绩效拆解 (`regime_breakdown`)**：每次回测自动按开仓/持仓所处的 `NORMAL` / `FRAGILE` / `STRESS` / `CRISIS` 四个体制拆解交易笔数、胜率、净收益、日均收益与最大回撤——一眼看穿策略在哪种全球天气下赚钱、哪种天气下送人头；
   - **引擎级 L0 风险总闸 A/B 开关 (`l0_risk_gate_mode`: `"off" | "scale_only" | "scale_and_halt_crisis" | "halt_stress_and_crisis"`)**：哪怕是对一个纯 K 线策略（不改一行代码），也能在 `:8702` 上一键对比“裸跑” vs “叠加 L0 全球风险过滤总闸”的 IS/OOS 夏普、回撤与 Calmar 变化，用数学证伪风险过滤是否真有效。

#### C.2 智能体角色（`SOUL.md`）与 Mac 研发套件升级
- 更新 [03_init_mac_hermes_profiles.sh](file:///Users/spooner/Library/Mobile%20Documents/iCloud~md~obsidian/Documents/SecondBrain/07-public/Antigravity%20Projects/Quant_Team_Blueprint/p0_setup/03_init_mac_hermes_profiles.sh) 与 [02_init_nuc_hermes_profiles.sh](file:///Users/spooner/Library/Mobile%20Documents/iCloud~md~obsidian/Documents/SecondBrain/07-public/Antigravity%20Projects/Quant_Team_Blueprint/p0_setup/02_init_nuc_hermes_profiles.sh) 中的角色契约（幂等更新 `SOUL.md`）：
  - **`researcher`**：确立 Top-Down Risk-First 研究规范——任何立项必须显式声明**适用的全球风险体制、禁行的脆弱/危机条件、以及基于无前视 L0 风险特征的对照实验假设**；
  - **`constructor`**：强制纳入跨资产相关性与极端尾部传染评估，不局限于既有双品种；
  - **`risk` / `macro`**：将 FRM `Snapshot #hash` 与 6 大资产桶风险闸门列为硬核审查输入。
- 升级 [local_is_research.py](file:///Users/spooner/Library/Mobile%20Documents/iCloud~md~obsidian/Documents/SecondBrain/07-public/Antigravity%20Projects/Quant_Team_Blueprint/p3_research_pipeline/mac_dev_kit/local_is_research.py) 支持 `--l0-gate` A/B 对照模式，并新增标准范例 `template_macro_filtered_strategy.py`。

#### C.3 全栈指挥中心（`:8710`）新增「全球风险历史记录」查看区
严格沿用现有 V3 架构与**方案 B 冷钢石墨视觉**，严守界面文案去 `n8n` / `Hermes` 规范，不破坏原有 6 个左侧菜单功能：
- **后端只读与同步 API（`web_console/app/main.py` & `db_client.py`）**：
  - `GET /api/l0/summary`：返回最新 L0 体制状态（优先实时拉 `:8703/risk-gate`，超时 5s 自动降级读 PG16 最新行并标记鲜度）、6 大资产桶缩放矩阵及历史记录统计摘要；
  - `GET /api/l0/history?days=180&regime=ALL&start_date=&end_date=&limit=200&offset=0`：分页查询 `global_risk_regime_history` 因果日频序列（同时返回轻量走势图点列）；
  - `GET /api/l0/snapshots?limit=100`：查询不可篡改只追加表 `global_risk_snapshot_log` 历次真实快照与体制跳变轨迹；
  - `GET /api/l0/history/export.csv`：导出当前筛选条件下的历史记录 CSV；
  - `POST /api/jobs/frm_sync`：受控触发 `02_sync_frm_global_risk.py`（支持 `incremental` 14 天与 `backfill` 2500 天两种模式，互斥串行执行并写 `audit_log`）。
- **前端界面（`web_console/app/static/index.html` & `app.js`）**：
  - **总览顶栏**：补充精简 **L0 全球风险体制徽章**（显示 `NORMAL/FRAGILE/STRESS/CRISIS`、全局仓位乘数与快照 Hash，点击直达「全球风险历史记录」页）；
  - **左侧菜单新增一级项 `global-risk` — 「全球风险历史记录 (L0)」**，页面包含 4 个紧凑模块：
    1. **实时体制与 6 大资产桶闸门条**：`REGIME`、综合压力分、5 日斜率、全局仓位乘数、数据可信灯、快照 Hash + 6 大资产桶缩放卡片；
    2. **历史压力分与体制走势图（零外部 CDN，纯原生响应式 SVG）**：支持快捷切换 `30d / 90d / 180d / 365d / 全量 (2019–至今)` 与按 `regime` / 起止日期筛选，绘制 38 (`FRAGILE`) / 55 (`STRESS`) / 75 (`CRISIS`) 警戒虚线及悬停数值提示；
    3. **双视图历史记录明细区**：
       - **Tab 1：日频因果历史序列**（`ref_date`、`release_time`、`regime`、压力分、全局乘数、`VIX/VIX3M`、`MOVE`、`HY OAS`、`PCA 吸收率`、`套息压力`，支持分页 + 一键导出 CSV）；
       - **Tab 2：不可篡改快照留档日志**（只追加 `global_risk_snapshot_log`，标注体制跳变事件与 `Snapshot #hash`，支持点击展开当时完整 6 桶闸门 JSON）；
    4. **受控同步操作区**：提供「增量同步（近 14 天）」与「全量历史回补（2019–至今，二次确认）」按钮及实时输出终端。

#### C.4 Mac 3 席智能体 LLM 动态可切换机制 & 升级为 `Gemini 4 Neon (High)`
基于对本机 `~/.hermes/config.yaml` 与 Gemini API 官方文档的实机核验，`Gemini Neon High` 的精确生产配置为：
- `model.default`: **`gemini-4-neon`**
- `model.provider`: **`google-ai-ultra`**（复用 Mac 本机已登录的 Google AI Ultra 凭据，亦支持切至 `gemini` + `GEMINI_API_KEY` 或切回本地 `openai-api` + oMLX）
- `model.base_url`: **`https://generativelanguage.googleapis.com/v1beta`**
- `agent.reasoning_effort`: **`high`**（支持 `low | medium | high | xhigh`）

**双层零信任可修改方案（绝不向 NUC 暴露 Mac SSH RCE）**：
1. **Mac 本地一键幂等切换脚本**（`p0_setup/05_switch_mac_hermes_llm.sh`，同步升级 `03_init_mac_hermes_profiles.sh`）：
   - 支持按席位（`all` 或 `researcher` / `constructor` / `quantdev`）在白名单预设（`gemini-neon-high`、`gemini-neon-xhigh`、`gemini-carbon-high`、`gemini-hydrogen-high`、`omlx-qwen4`）或自定义 `provider/model/base_url/effort` 间幂等切换，保留 `config.yaml` 其余配置并自动安全重启目标网关 + `/health` 自检；
   - 本次执行阶段直接将本机 Mac 3 席切换生效为 **`gemini-4-neon` (`reasoning_effort: high`)**。
2. **全栈指挥中心（`:8710`）在线查看与切换（配白名单受控守护桥 `mac_llm_admin_agent.py` @ `100.91.179.27:8650`）**：
   - Mac 端仅在 Tailscale 内网监听 `:8650`，强制 `Bearer` 强随机 Token + 严格角色白名单（`researcher|constructor|quantdev`）+ 严格模型/Effort 白名单（零任意命令执行）；
   - 提供 `GET /models/status`（实时读 Mac 3 席真实模型配置）与 `POST /models/switch`（校验白名单、改写 `config.yaml` 并重启目标网关）；
   - `:8710` 后端新增 `GET /api/mac/llm/config` 与 `POST /api/mac/llm/switch`（写入 `quant_ops.audit_log` 留痕；若 Mac `:8650` 离线则优雅降级展示本地配置并输出一键可复制的 Mac CLI 切换命令）；
   - 彻底清理 `web_console/app/config.py` 与 `index.html` 中硬编码的 `Qwen4-35B-A3B-4bit` 静态文案，在「智能体矩阵 (10 席)」页的 Mac 3 席卡片上提供**实时模型/思考深度展示 + 下拉切换与「应用并重启」按钮**。

#### C.5 Chrome DevTools 全链路逐链接自动化测试与 Bug 闭环（强制交付门禁）
所有代码开发完成并拉起本地/实机验收实例后，必须按 `chrome-devtools` MCP 技能规范执行全量浏览器 E2E 测试：
- **测试范围**：登录鉴权流程 → 逐一点击左侧全部 **7 个导航菜单**（`总览` / `全球风险历史记录` / `智能体矩阵` / `自动化编排拓扑` / `基础设施巡检` / `行情与研究流水线` / `智能体审计`）→ 逐一触发每个页面内的全部子 Tab、筛选器、日期选择器、CSV 导出、Mac 3 席模型切换表单、折叠面板与只读/同步操作按钮；
- **强检验项**：
  1. `list_console_messages`：**零 `error` 级报错**、零未捕获 Promise Rejection；
  2. `list_network_requests`：**零未预期 `4xx` / `5xx` 或静态资源 404**；
  3. **DOM 与视觉检验**：`take_snapshot` 校验关键数据渲染与按钮可点击性，`take_screenshot` 检验方案 B 冷钢石墨视觉、SVG 图表无溢出、无残余 `n8n` / `Hermes` 可见文案；
  4. **Bug 记录与清零闭环**：测试中发现的任何问题一律按 `BUG-01 / 复现步骤 / 根因 / 修复文件 / 复测证据` 记录至 `p3_6_global_risk_layer/ChromeDevTools_QA_Bug_Log.md`，逐项修复并重新全链路回归，直至 **0 Open Bugs** 方可交付。

---

## 四、二阶思维风险评估矩阵（CISA & 量化工程双重视角）

| 风险项 | 一阶故障表现 | 二阶连锁后果 | 工程级防御 / 降级机制 |
| :--- | :--- | :--- | :--- |
| **1. 隐蔽未来函数混入回测** | 某项合成指标误用全样本统计量或提前一天生效 | `researcher` 在 IS 刷出虚假高夏普，浪费 `oos_eval_log` 额度，上线后真实回撤失控 | 独立 `causal_regime.py` + `pytest` 强制 **Prefix-Invariance 测试（截断对比误差 `<1e-9`）** + `release_time` 保守加 1 日护栏 + `engine_core` 逐柱硬检 `release_time <= bar.time` |
| **2. 历史时间轴覆盖错位** | `market_bars` 历史跨度与 `global_risk_regime_history`（2019-10 起）起止不完全一致 | 早期 K 线匹配不到风险状态导致策略崩溃或静默跳过 | `engine_core` 明确定义无匹配时 `risk_state = None`；统计 `risk_coverage_pct` 写入回测指标；`WF-06` 与回测报告显式提示覆盖率 |
| **3. 过度过滤导致样本稀疏** | 过滤条件过严（如 `FRAGILE` 就全空仓） | 策略交易笔数跌破 IS `<15` / OOS `<5`，夏普虚高但无统计显著性 | `:8702` 保留现有最小交易笔数与 DSR 门禁；`regime_breakdown` 透明展示各体制被滤掉的信号比例 |
| **4. FRM 容器短暂维护/断网** | `172.17.0.1:8703` 超时或返回 503 | `WF-06` 投委评审卡死、`WF-04` 日报漏发、Web 控制台首页白屏 | 所有下游调用设 `timeout <= 10s` + 独立异常降级（标记 `FRM_UNAVAILABLE` 而不中断主链路）；故障域与 HK Dead-man Switch 完全物理隔离 |
| **5. 密钥泄露或越权暴露** | `FRM_QUANT_SERVICE_TOKEN` 硬编码进 n8n JSON 或提交到 Git/Obsidian | 内网凭证泄露，违反 CISA 合规红线 | 所有脚本与 Web 控制台仅通过 `.env`（权限 `0600`）或 n8n Header Auth Credential 注入；Obsidian 备份 JSON 强制正则脱敏审计 |
| **6. NUC 算力与内存争抢** | 全量 1800 天逐日计算 Ledoit-Wolf PCA 耗时过长 | 拖慢 FRM 容器响应或挤占 NUC 上 `n8n`/PG16 资源 | 滚动 PCA 采用向量化预计算 + 每 3 个交易日步长/日频缓存（与 `snapshot_hash` 绑定，仅每日数据更新时重算 1 次，API 查询毫秒级命中缓存） |

---

## 五、任务分解清单（Task List，待批准后逐项执行）

- [x] **Task 1（FRM 端）**：实现纯因果模块 `backend/app/quant/causal_regime.py`，编写并通过 **Prefix-Invariance 零前视单元测试**；升级 `quant_team.py` / `schemas.py` / `service.py` / `main.py`（新增 `/regime-history`、补齐 `macro-pit` 并修正 `NFCI` 滞后、升级 6 大资产桶 `risk-gate`），在本地运行 `mypy --strict` + `pytest` 验收。
- [x] **Task 2（PG16 与回补脚本）**：落地 `p3_6_global_risk_layer/01_init_p3_6_global_risk_tables.sql`（新建 `global_risk_regime_history` 与只追加防篡改 `global_risk_snapshot_log` + CISA 最小特权校验）与 `02_sync_frm_global_risk.py`（支持全量 2500d 回补、每日增量同步及快照留档）。
- [x] **Task 3（回测引擎与 Mac 研发套件）**：向后兼容升级 `strategy_sdk.py`、`engine_core.py`、`oos_backtest_service.py`、`local_is_research.py` 并新增 `template_macro_filtered_strategy.py`；运行本地端到端单元测试验证：① 旧策略零改造通过；② IS 严格物理截断不泄露 OOS 风险行；③ `L0` A/B 对照与分体制报表准确输出。
- [x] **Task 4（自动化工作流 + AAIA 黑匣子）**：按 n8n 官方 skill 规范构建并校验 `WF-10_global_risk_pit_sync.json`；升级 `WF-06` 与 `WF-04` 接入 `/cro-brief`（带 `Snapshot #hash` 入黑匣子与超时降级）；备份脱敏 JSON 并核查零密钥泄露。
- [x] **Task 5（智能体角色、Mac 3 席 LLM 动态切换至 `Gemini 4 Neon High` 与全栈指挥中心 `:8710` 升级）**：
  - 幂等升级 Mac/NUC `SOUL.md` 初始化脚本确立 Top-Down Risk-First 契约；
  - 新增 `p0_setup/05_switch_mac_hermes_llm.sh` 与白名单受控守护桥 `p0_setup/mac_llm_admin_agent.py`（`:8650`），并将本地 Mac 3 席切换为 **`gemini-4-neon` + `reasoning_effort: high` (`google-ai-ultra`)**；
  - 在 `:8710` Web 控制台新增 `/api/l0/*`、`/api/jobs/frm_sync`、`/api/mac/llm/*` 接口，总览增加 L0 状态徽章，左侧新增 **「全球风险历史记录 (L0)」**（6 桶闸门、原生 SVG 历史走势图、日频因果表 + 不可篡改快照日志双 Tab、筛选/分页/CSV 导出与受控同步按钮），并在「智能体矩阵 (10 席)」页接入 **Mac 3 席 LLM 实时配置展示与在线切换面板**（清除所有硬编码 `Qwen4-35B-A3B-4bit` 文案，保持方案 B 冷钢石墨视觉与去 `n8n`/`Hermes` 文案规范）。
- [x] **Task 6（Chrome DevTools 全站逐链接测试、Bug 记录与闭环修复）**：使用 `chrome-devtools` MCP 逐一点击全栈指挥中心全部 7 个菜单、Mac 3 席模型切换控件、全球风险历史筛选/分页/CSV 导出/同步按钮及所有既有模块，抓取 Console / Network / Snapshot / Screenshot，将所有发现的问题记入 `p3_6_global_risk_layer/ChromeDevTools_QA_Bug_Log.md`，逐项修复并二次回归至全绿（0 Console Error、0 异常请求、0 Open Bugs）。
- [x] **Task 7（双端部署指南、实弹验收与知识库同步）**：输出精确到行的 FRM（`push_to_nuc.sh` + NUC 重建）与 Quant Team（建表 + 2019–至今全量回补 + `:8702` / `:8710` 重建）部署命令；更新 `Quant_Team_系统全景架构` 与 SecondBrain `/wiki/`（含 `index.md` 与 `log.md`）。

---

## 六、验收标准（Definition of Done）

1. **零前视数学验证通过**：FRM `pytest`（含 Prefix-Invariance 测试）与 `mypy --strict` 100% 通过。
2. **历史与不可篡改快照落库**：NUC `quant_ops.global_risk_regime_history` 存满 2019–至今因果日频序列（`~1,600+` 行），`global_risk_snapshot_log` 锁死只追加权限（`quant_app` `UPDATE/DELETE` 触发权限拒绝），`macro_indicators` 补齐 15 条 PIT 序列。
3. **A/B 对照实弹跑通**：用同一条基线策略在 `:8702` 上分别跑通 `l0_risk_gate_mode="off"` 与 `"scale_and_halt_crisis"`，输出完整的 IS/OOS 对比与四档体制绩效拆解表。
4. **治理与黑匣子闭环**：触发一次 `WF-06`，`agent_decision_log.input_snapshot` 可查到带 `Snapshot #hash` 的全球风险简报；关闭 FRM 模拟超时时 `WF-06` 优雅降级不报错。
5. **Mac 3 席 LLM 可切换且已生效为 `Gemini 4 Neon (High)`**：本机 `researcher`/`constructor`/`quantdev` 三席 `config.yaml` 均为 `model.default: gemini-4-neon` + `agent.reasoning_effort: high`，支持经 CLI 脚本或 `:8710` 网页面板安全切换模型与思考深度并落库审计。
6. **Chrome DevTools 全链路全绿**：`:8710` 全部 7 个菜单及内部全部控件、图表、分页、导出、Mac 模型切换与任务触发逐一实测通过，`ChromeDevTools_QA_Bug_Log.md` 中所有已登记 Bug 全部关闭。
7. **安全合规全绿**：全量脚本 `set -euo pipefail` + Type Hints，零硬编码密钥，零 `docker.sock`，零无鉴权 RCE，零破坏旧策略与既有 API，可见界面零 `n8n`/`Hermes` 文案泄露。

---

## 关联连接

- [[Quant_Team_系统全景架构与P0-P3里程碑总览]] — 系统现行四节点架构与 P0–P3 基准
- [[08_V2全球版与NUC部署_Implementation_Plan]] — Global FRM V2 与 `:8703` 只读桥设计
- [[09_QuantTeam_n8n集成对接手册]] — FRM `:8703` 原始 4 端点与 Hex Guard SQL 契约
- [[AAIA_Decision_Blackbox_Implementation_Plan]] — P3.5 AAIA 决策黑匣子与防篡改哈希链规范
