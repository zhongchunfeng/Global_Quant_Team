# Quant Team 全栈指挥中心 (:8710) 全球风险控制面模块、统一风险数据模型与全站 Chrome DevTools QA 实施方案（V2 合并版）

- **制定日期**：2026-12-22
- **目标系统**：`Quant Team 全栈指挥中心`（NUC `http://100.75.93.73:8710/`，容器 `quant_ops_console`）× `Global FRM Systemic Risk Terminal V2`（NUC 内网 `:8703`）
- **代码真相源**：`/Users/spooner/Documents/Develop/Global_Quant_Team/`
- **版本跃迁**：线上实机 `v=3.4` → 本次统一升级至 **`v=4.0`（全栈全球风险控制面 + 统一风险数据模型 + 十席差异化投影 + 全站零缺陷 QA 闭环）**

---

## 一、现状实测与第一性原理剖析

### 1.1 现场核查事实
1. **NUC `:8710` 线上现状（Chrome DevTools 实测）**：
   - 运行版本仍停留在 `v=3.4`（仅 6 个侧边栏菜单），完全没有 L0 全球风险模块；
   - 首屏存在 2 个 Console Error（`GET /api/auth/me 401`、`GET /favicon.ico 404`）及 23 项 DevTools 表单无障碍警告 + 密码框未包裹 `<form>` 警告。
2. **上游 Global FRM V2 (`:8703` / 截图 `127.0.0.1:18080`) 能力清点**：
   - 截图展示的 `GLOBAL FRM SYSTEMIC RISK TERMINAL V2` 源码位于 `/Users/spooner/Documents/Develop/FRM`，容器部署在 NUC `:8703`（`global-frm-backend:v2`），已在单端口暴露全部 13 个 FastAPI 端点：
     - 面板全量快照：`GET /api/v1/dashboard/snapshot`（含 8 大宏观/尾部 KPI、24 个跨资产风险顶点 GARCH-EVT/EWMA/FRTB 明细与 Rama Cont 典型化事实、Ledoit-Wolf 降噪相关矩阵 Σ*、t-Copula 下尾传染矩阵 λ_L、PCA 全球吸收率历史、核心传染预警对、美债收益率曲线、G4 主权 10Y、Merton 板块违约距离、美元净流动性/HY OAS/KRE 历史、默认组合 FRTB/CVaR 优化/历史危机重演/前瞻反事实冲击/SR 26-2 99% VaR 穿透回测、NMRF 数据质量）；
     - 信用雷达与治理：`GET /api/v1/credit/watchlist`、`GET /api/v1/credit/single-name/{symbol}`、`GET /api/v1/governance/models`（14 项 SR 26-2 模型台账）、`GET /api/v1/governance/security`（CISA 合规体检、血缘与 Append-Only 审计流）；
     - 沙盒与行情同步：`POST /api/v1/portfolio/analyze`、`POST /api/v1/system/sync`（`Bearer FRM_API_TOKEN` 写保护）；
     - Quant Team 专属只读桥：`GET /api/v1/quant-team/{risk-gate, cro-brief, macro-pit, regime-history, blackout-advisories}`（`X-FRM-Service-Token` 鉴权）。
3. **本地 `v=3.7` 代码已知缺口（一并纳入 `v=4.0` 解决）**：
   - `app.js` 仅拉取了 `risk-gate` 与 `regime-history` 的摘要，未承载截图中完整的 5 大专业面板与全量指标；
   - `app.js:1117` 存在 `null >= 0` 导致空斜率渲染为 `+--` 的数值 Bug；
   - `index.html:242` SVG 走势图使用 `preserveAspectRatio="none"` 导致圆点与文字压扁变形，且缺少鼠标悬停 Tooltip 和原生 `<dialog>` 详情钻取；
   - 现有两张 PG 表未归档 24 顶点明细、传染矩阵、信用雷达与完整快照截面，且缺少全栈 10 席共享/差异化风险数据模型契约。

### 1.2 第一性原理架构决策
- **零重复造轮子（单一算核源）**：严禁在 `:8710` 重写 GARCH-EVT / Copula / Merton 数学计算，以 `:8703` 为唯一实时计算算核，`:8710` 负责 **统一风险数据模型编排、PostgreSQL 永久历史归档（PIT + Append-Only）、十席差异化投影 API、全栈可视化控制面**。
- **零重型前端框架 / 零外部 CDN 依赖（KISS + 内网离线可用）**：坚持原生 HTML/CSS + 模块化 Vanilla JS（拆出独立 `risk_module.js`）+ 等比高精度原生 SVG 可视化引擎（柱状图、双热力图、多序列折线图、收益率曲线、VaR 穿透回测图）+ 原生 `<dialog>` 详情抽屉。
- **单一风险数据模型 + 十席确定性投影**：定义版本化的 `GlobalRiskModelV1`（`p3_6_global_risk_layer/risk_data_model.py`），所有 10 个智能体席位通过确定性投影器共享同一套公共风控基底，同时各自按职责拉取/分析差异化专项维度，实现全团队口径一致且最小 Token 载荷。

---

## 二、核心设计方案

### 2.1 数据库 Schema 演进（幂等 + CISA 只追加防篡改）
在 [`p3_6_global_risk_layer/01_init_p3_6_global_risk_tables.sql`](file:///Users/spooner/Documents/Develop/Global_Quant_Team/p3_6_global_risk_layer/01_init_p3_6_global_risk_tables.sql) 中保留原有两张表完全兼容，幂等新增 2 张核心表（均由 PG 超级用户创建）：

1. **`global_risk_model_snapshots`（全量风险数据模型只追加快照表 · CISA 不可篡改）**
   - 主键：`id BIGSERIAL PRIMARY KEY`
   - 核心列：`observed_at TIMESTAMPTZ DEFAULT clock_timestamp()`、`schema_version TEXT DEFAULT 'risk_model_v1'`、`snapshot_hash TEXT NOT NULL`、`data_mode TEXT`、`data_trust_status TEXT`、`regime TEXT CHECK (...)`、`composite_stress_score NUMERIC`、`stress_slope_5d NUMERIC`、`global_position_scale NUMERIC`、`trading_halt_recommended BOOLEAN`
   - 结构化 JSONB 载荷：`kpi_metrics`（完整 8+ 顶级指标）、`bucket_risk_gates`（6 桶）、`symbol_overrides`、`tail_risks`（24 顶点）、`stylized_facts`（Rama Cont 统计）、`contagion_summary`（Ledoit-Wolf / t-Copula / PCA 吸收率 / 核心传染对）、`credit_liquidity`（曲线 / G4 主权 / Merton 板块 / 流动性历史）、`credit_watchlist`（SEC 个股/AI 重债信用）、`portfolio_sandbox`（默认组合 FRTB / CVaR / 危机重演 / 反事实冲击 / SR 26-2 回测）、`governance_meta`（模型台账与 CISA 血缘摘要）、`seat_digests`（10 席在此时点的共享+差异化投影摘要）、`trigger_source TEXT`
   - **CISA 红线**：`GRANT SELECT, INSERT ON global_risk_model_snapshots TO quant_app;` + `REVOKE UPDATE, DELETE, TRUNCATE ON global_risk_model_snapshots FROM quant_app;` + SQL 内置 `DO $$` 篡改拦截实弹自检。

2. **`global_risk_vertex_history`（24 风险顶点日频演化历史表）**
   - 主键：`PRIMARY KEY (ref_date, symbol)`
   - 核心列：`ref_date DATE`、`symbol TEXT`、`asset_name TEXT`、`category TEXT`、`asset_bucket TEXT`、`liquidity_horizon_days INT`、`cond_volatility_1d NUMERIC`、`ewma_es_975 NUMERIC`、`garch_evt_es_975 NUMERIC`、`tail_gap_bps NUMERIC`、`frtb_lh_es_975 NUMERIC`、`gpd_xi NUMERIC`、`skewness NUMERIC`、`excess_kurtosis NUMERIC`、`hill_tail_index NUMERIC`、`leverage_corr NUMERIC`、`model_status TEXT`、`snapshot_hash TEXT`、`ingested_at TIMESTAMPTZ`
   - 权限：`GRANT SELECT, INSERT, UPDATE ON global_risk_vertex_history TO quant_app;`（支持按 `(ref_date, symbol)` 幂等 UPSERT，驱动单顶点跨期尾部走势与历史查询）。

3. **同步脚本升级**：
   - 更新 [`p3_6_global_risk_layer/02_sync_frm_global_risk.py`](file:///Users/spooner/Documents/Develop/Global_Quant_Team/p3_6_global_risk_layer/02_sync_frm_global_risk.py)：在现有拉取 5 个 `/quant-team/*` 端点基础上，同步拉取 `/api/v1/dashboard/snapshot`、`/api/v1/credit/watchlist`、`/api/v1/governance/models`、`/api/v1/governance/security`，经 `risk_data_model.py` 生成标准 `GlobalRiskModelV1` 及 10 席投影，幂等写入 `global_risk_vertex_history` 并只追加写入 `global_risk_model_snapshots`（若某可选端点临时降级，记录降级状态不阻断基础同步）。

---

### 2.2 全栈团队统一风险数据模型（`GlobalRiskModelV1`）与十席共享/差异化矩阵
新建单一真相源模块 `p3_6_global_risk_layer/risk_data_model.py`（纯标准库，零重型依赖，被 `web_console` 后端、同步脚本及研究/回测流程共同引用）：

- **共享公共基底（`shared_core`，全部 10 席必采且口径绝对一致）**：
  - `schema_version`、`snapshot_hash`、`observed_at`、`data_trust_status`
  - `regime`（`NORMAL / FRAGILE / STRESS / CRISIS`）、`composite_stress_score`、`stress_slope_5d`
  - `global_position_scale`、`trading_halt_recommended`、`halt_reasons`
  - `bucket_risk_gates`（6 大资产桶通用乘数与禁行开关）

- **十席差异化专项采集与分析切片（`seat_slices`）**：

| 席位 | 节点/端口 | 防线 | 共享指标 | 专属差异化收集与分析维度 | 决策产出 |
| :--- | :---: | :---: | :---: | :--- | :--- |
| `researcher` | Mac :8651 | 一防研究 | `shared_core` | PIT 因果体制日频序列 + 24 顶点 Rama Cont 典型化事实（Hill α、偏度、超额峰度、杠杆相关）+ 6 桶乘数历史 | 策略适用体制声明、去厚尾畸变选标、IS 阶段“裸策略 vs L0 总闸”A/B 对照 |
| `constructor` | Mac :8652 | 一防组合 | `shared_core` | Ledoit-Wolf 降噪相关矩阵 Σ* + Student t-Copula 下尾传染矩阵 λ_L + 核心传染对 + PCA 全球吸收率 + CVaR 优化参考权重与分散度 | 动态活跃池（≤12 品种）跨资产去共振、左尾相关性控制、6 桶风险预算配比 |
| `quantdev` | Mac :8653 | 一防编码 | `shared_core` | 6 桶风险闸门 + `symbol_overrides`（逐品种手数乘数/停机）+ FRTB 流动性期限 LH (10–120d) + `data_quality` 异常跳变/停滞 | 工程化硬风控乘数、停机开关、异常行情清洗护栏、研究与生产信号逐笔一致 |
| `macro` | NUC :8648 | 一防宏观 | `shared_core` | G4 流动性（美元净流动性/4w 变化、Fed SWPT、10Y-2Y、SOFR-EFFR、G4 主权 10Y、BTP-Bund）+ 期权前瞻（VIX/VIX3M、SKEW、MOVE、OVX）+ 日元套息压力 + `blackout_events` | 生成 UTC 重大宏观事件禁交易窗口与全球流动性摩擦简报 |
| `validator` | NUC :8643 | 二防盲审 | `shared_core` | 24 顶点正态低估缺口（`tail_gap_bps`）+ GPD 形状参数 ξ + SR 26-2 99% VaR Kupiec 回测（交通灯）+ 历史危机重演 & 反事实冲击 + NMRF 警告 | 对抗式质疑肥尾低估、正态假设陷阱与多重检验过拟合（Deflated Sharpe） |
| `risk` (CRO) | NUC :8644 | 二防风控 | `shared_core` | 全视角风控聚合：24 顶点 GARCH-EVT ES & FRTB LH-ES + Merton 板块违约距离 DD + SEC 个股/AI 重债信用雷达（PD / 合成 CDS）+ SIMM 保证金挤压 + 传染预警对 | 硬限审查与 `{"veto": true}` 一票否决权、CRO 每日风险裁决简报 |
| `pm` | NUC :8645 | 运营日结 | `shared_core` | 6 桶预算乘数变化 + 组合 FRTB LH-ES 分散化红利 + 近期体制跳变统计 + 活跃标的映射敞口 | 每日 PnL 归因（分离策略 Alpha 与 L0 宏观体制降仓影响）、研究管线排期 |
| `compliance` | NUC :8646 | 三防合规 | `shared_core` | SR 26-2 14 项模型治理台账 + CISA 数据供应链血缘（Lineage）+ 不可篡改快照链完整性 + 运行时安全合规项（非 root / 只读配置 / Token 守卫） | 核查策略与模型合规血缘、防跳关、防历史风险快照篡改 |
| `cio-advisor` | NUC :8647 | 投委顾问 | `shared_core` | 高层决策浓缩包：体制态势与 5d 动量 + 历史危机情景重演 + 3 大前瞻反事实冲击 + 历史体制分布占比 + CRO/合规联席摘要 | 事前验尸（Pre-mortem）、资本分配与策略下线触发条件建议 |
| `sre` | NUC :8649 | 运维值守 | `shared_core` | 数据供应链鲜度与延迟（`lineage.latency_ms` / `status`）+ `data_trust_status` + `:8703` 健康状态 + 同步任务状态与失败域隔离指标 | 监控数据源健康度、告警响应、确保行情延迟不误触发 MT5 死人开关 |

- **同步更新十席 Profile 声明**：在 [`p0_setup/02_init_nuc_hermes_profiles.sh`](file:///Users/spooner/Documents/Develop/Global_Quant_Team/p0_setup/02_init_nuc_hermes_profiles.sh) 与 [`p0_setup/03_init_mac_hermes_profiles.sh`](file:///Users/spooner/Documents/Develop/Global_Quant_Team/p0_setup/03_init_mac_hermes_profiles.sh) 中，将各席位对统一风险数据模型的消费契约写入对应 `SOUL.md` 模板。

---

### 2.3 全栈指挥中心 (`:8710`) 后端新接口契约
在 `p3_5_aaia_blackbox/web_console/app/main.py` 与 `db_client.py` 中新增/升级如下受鉴权保护接口（全部走现有 HttpOnly Session Cookie 鉴权，零上游密钥泄露）：

1. `GET /api/risk-model/terminal`（支持 `?force=1` 与 `?snapshot_id=<id>` 回放历史完整快照）：
   - 实时模式：并发拉取 `:8703` 的 `snapshot` + `watchlist` + `models` + `security` + `risk-gate`（带 30s 轻量内存缓存）；若 `:8703` 暂不可达自动降级读取 `global_risk_model_snapshots` 最新归档，保证不断服；
   - 历史回放模式：直接按 `snapshot_id` 从 `global_risk_model_snapshots` 还原该时点完整面板数据；
   - 返回统一规范化的 `GlobalRiskModelV1` 结构 + 实时/降级来源标记 + DB 归档元数据。
2. `GET /api/risk-model/seats` & `GET /api/risk-model/seat/{seat_name}`（支持 `?snapshot_id=<id>`）：
   - 返回全栈 10 席共享/差异化指标矩阵、跨席位指标重叠对照表，以及指定席位的标准化风险数据包（供前端展示，同时作为各席位智能体和 n8n 的统一契约接口）。
3. `GET /api/risk-model/snapshots` & `GET /api/risk-model/snapshots/diff?left_id=A&right_id=B`：
   - 查询 `global_risk_model_snapshots` 历史快照时间轴，并支持任意两个历史时点的结构化差异对比（体制、压力分、8 大 KPI、6 桶乘数、24 顶点 GARCH-EVT ES 变动 Top 排名）。
4. `GET /api/risk-model/vertex/{symbol}/history?days=180`：
   - 查询单个风险顶点（白名单正则校验 `^[A-Z0-9.\-]{1,12}$`）在 `global_risk_vertex_history` 中的历史尾部风险演化序列。
5. `GET /api/risk-model/credit/{symbol}`：
   - 受控代理查询 `:8703` `/api/v1/credit/single-name/{symbol}`（SEC EDGAR XBRL 个股/AI 重债主体按需穿透计算）。
6. `POST /api/risk-model/portfolio/analyze`：
   - 受控代理调用 `:8703` `/api/v1/portfolio/analyze`（严格校验权重键白名单、范围 `[0,1]`、上限与试验次数，记录操作审计日志）。
7. `POST /api/jobs/frm_upstream_sync`：
   - 受控触发上游 `:8703` `POST /api/v1/system/sync`（后端使用环境变量 `FRM_API_TOKEN`，绝不透传前端）并自动串联执行 `02_sync_frm_global_risk.py --mode incremental` 将最新全量风险模型落盘归档（若未配置写 Token 则返回明确结构化提示，不 500 崩溃）。
8. 保留原有 `/api/l0/summary`、`/api/l0/history`、`/api/l0/snapshots`、`/api/l0/history/export.csv`、`/api/jobs/frm_sync` 100% 向后兼容。

---

### 2.4 全栈指挥中心 (`:8710`) 前端「全球风险控制面」模块架构（`v=4.0`）
在左侧菜单将风险模块升级为独立核心模块 **`全球风险控制面 (FRM)`**（保留原有 7 菜单整体清爽结构，顶栏 `L0` 徽章一键直达），采用独立前端脚本 `app/static/risk_module.js` 避免 `app.js` 臃肿：

- **顶部态势头（1:1 承接截图核心数据 + 全栈风控控制栏）**：
  - 标题 + `Snapshot #hash | 起止日期 (天数) | Mode` + `DATA TRUST` 徽章（点击跳 Tab 7）+ `SR 26-2 模型台账 (14)` 抽屉按钮 + 历史快照切换下拉框（支持“实时态”与任意历史归档快照一键切换）+ `同步归档 (14D)` / `全量回补 (2019+)` / `刷新上游行情`；
  - 体制横幅：`REGIME: <LEVEL> (<score>/100 | 5d <slope>)` + 体制摘要 + 全局仓位乘数 + 停机预警标志；
  - **8 张顶级 KPI 卡片**（1:1 映射截图 8 卡：`SPY 1D GARCH-EVT ES`、`VIX/VIX3M 倒挂比`、`CBOE SKEW`、`美债 MOVE`、`日元套息平仓压力`、`PCA 全球吸收率`、`US HY OAS`、`美联储美元净流动性`）；
  - **6 大资产桶通用风险闸门条**（点击高亮关联顶点）。
- **模块内 7 个专项子面板 Tab**：
  1. **全球尾部与流动性期限 (`GARCH-EVT / FRTB`)**：24 顶点分组柱状图（EWMA vs GARCH-EVT vs FRTB LH-ES，等比 SVG + 悬停 Tooltip + 类别筛选）+ 尾部算子与 Rama Cont 典型化事实诊断矩阵表（点击行开原生 `<dialog>` 看单顶点详情与历史演化）；
  2. **跨市场传染与矩阵降噪 (`Ledoit-Wolf / t-Copula`)**：收缩统计 KPI + Ledoit-Wolf Σ* 相关热力图 + t-Copula λ_L 下尾传染热力图 + PCA 全球吸收率走势 SVG + 核心跨市场极端传染预警对表；
  3. **G4 流动性 · SEC 个股/AI 重债信用雷达**：美债曲线（当前 vs 1M）SVG + G4 主权 10Y 表 + 美元净流动性/HY OAS/KRE 违约距离走势 SVG + Merton (1974) 结构化板块雷达表 + SEC EDGAR XBRL 个股/AI 重债雷达表（含自定义美股代码即时查询框）；
  4. **CVaR 优化沙盒 · 前瞻冲击与 SR 26-2 回测**：交互式权重调整与求解器（调用 `POST /api/risk-model/portfolio/analyze`）+ 优化前后指标与权重对比 + 历史危机重演表 + 前瞻反事实冲击表 + SR 26-2 99% VaR 穿透回测图与 Kupiec 交通灯；
  5. **历史记录与跨期对比 (`PIT & Append-Only`)**：体制压力分等比 SVG 走势（30D/90D/180D/1Y/全量 + 悬停 Tooltip）+ 4 档体制分布快捷筛选胶囊（NORMAL/FRAGILE/STRESS/CRISIS）+ 日期筛选/重置 + CSV 导出 + 日频 PIT 历史表（修掉 `null >= 0` 显示 `+--` Bug，行点击开 `<dialog>` 详情）+ 不可篡改快照留档表 & 双时点快照 Diff 对比；
  6. **全栈十席风险数据模型 (`Shared vs Seat-Specific`)**：统一模型契约说明 + 共享公共基底面板 + 10 席卡片选择器（NUC 7 + Mac 3）+ 选中席位实时/历史切片详情与 API 端点一键复制 + “指标 × 10 席”共享/差异化覆盖矩阵表；
  7. **CISA 合规 · 数据血缘与模型治理 (`SR 26-2`)**：安全合规状态检查项 + 外部数据供应链血缘与延迟表 + 不可篡改安全审计事件流 + SR 26-2 14 项模型台账快速穿透。
- **关联页面与无障碍统一修复**：
  - 首页「今日情报与宏观资讯总览」新增 **L0 全球风险态势速览卡**；
  - 「智能体矩阵 (10 席)」每席卡片挂载其风险数据模型切片标签，支持一键跳转至 Tab 6 对应席位；
  - 全面修复 23+ 表单 `<label for>` / `aria-label` 与 `<form id="login-form">` 警告，确保 DevTools Console **0 Error / 0 404 / 0 Form Issues**；静态资源缓存版本升级至 `?v=4.0`。

---

## 三、二阶思维风险评估与防御策略

| 风险点 | 二阶后果 | 防御与缓解措施 |
| :--- | :--- | :--- |
| **R1. `:8703` 上游瞬时不可达或冷启动耗时** | 若前端强依赖实时接口，会导致整个风险模块白屏，进而影响 CIO 巡检 | 后端增加 30s 内存缓存 + 8s 超时保护；失败自动无缝降级读取 PG `global_risk_model_snapshots` 最新归档并标注 `PG_SNAPSHOT_FALLBACK` |
| **R2. 历史快照 JSONB 体积膨胀** | 高频重复落盘可能导致 PG 磁盘膨胀或列表查询变慢 | 快照列表查询仅 `SELECT` 轻量化元字段（不拉取大 JSONB），仅点击回放/Diff 时按 `id` 精确读载荷；仅在显式同步/定时调度时追加，且只追加表由超级用户建表并严禁 `quant_app` 修改 |
| **R3. 密钥与权限泄露风险（CISA）** | 上游 `FRM_API_TOKEN` / `FRM_QUANT_SERVICE_TOKEN` 若下发前端或写入日志将构成高危漏洞 | 所有上游 Token 严格留在 `:8710` 后端容器环境变量中；代码/日志/测试报告零明文打印；`credit/{symbol}` 严格白名单正则防 SSRF；CSV 导出保留公式注入转义 |
| **R4. 图表压扁与 DOM 膨胀** | 复杂图表在 1280px/1440px 屏幕下变形或切页卡顿 | 全部采用等比 `viewBox` 原生 SVG（严禁 `preserveAspectRatio="none"`），按当前激活的 Sub-Tab 懒渲染，拆出独立 `risk_module.js` |
| **R5. 线上部署跨版本跳变（`v=3.4` → `v=4.0`）** | 缺表或缺少挂载目录可能导致新接口报 500 | 部署前先在 NUC 幂等执行 `01_run_p3_6_db_init.sh`（自动验证新老 4 张表 + CISA 防篡改自检），`DRY_RUN=1 ./scripts/sync_to_nuc.sh` 核对变更后再实推并 `docker compose up -d --build` |
| **R6. QA 自动化污染生产审计账本** | Chrome DevTools 点击写接口可能误写入假 CIO 签字或误触发高成本任务 | 严格遵循红线：AAIA 签字弹窗仅测打开/空校验/取消，绝不提交假签字；仅执行安全只读验证与幂等增量同步；上游行情刷新仅测受控状态响应 |

---

## 四、分解任务与执行路线图（获批后按序执行）

1. **Step 1 · Modern Web Guidance 规范检索**：调用 `modern-web-guidance` 检索原生 `<dialog>`、可访问表单标签、SVG 响应式图表最佳实践。
2. **Step 2 · 数据库 Schema 与统一风险数据模型（TDD）**：
   - 更新 `p3_6_global_risk_layer/01_init_p3_6_global_risk_tables.sql`（幂等新增 `global_risk_model_snapshots` + `global_risk_vertex_history` 及 CISA 自检）；
   - 新建 `p3_6_global_risk_layer/risk_data_model.py`（`GlobalRiskModelV1` 统一规范化器 + 10 席共享/差异化投影器 + 快照 Diff 引擎）；
   - 升级 `p3_6_global_risk_layer/02_sync_frm_global_risk.py` 支持同步全量风险模型快照与 24 顶点历史；
   - 更新 `p0_setup/02_init_nuc_hermes_profiles.sh` 与 `03_init_mac_hermes_profiles.sh` 十席 `SOUL.md` 风险模型契约；
   - 编写单元测试覆盖数据模型、10 席投影、Diff、降级与 CISA 校验。
3. **Step 3 · 全栈指挥中心 (`:8710`) 后端与 `v=4.0` 前端模块开发（TDD）**：
   - 扩展 `web_console/app/db_client.py` 与 `main.py` 全部 `/api/risk-model/*` 接口及缓存/降级逻辑；
   - 编写独立 `web_console/app/static/risk_module.js`，升级 `index.html`、`app.js`、`styles.css`（7 子面板 + 原生 SVG 图表 + `<dialog>` 抽屉 + 总览 L0 速览卡 + 智能体矩阵联动 + 全站 23+ 表单 A11y 修复 + `?v=4.0`）；
   - 跑通全量本地单元测试、`py_compile`、`bash -n` 与 CISA 密钥扫描。
4. **Step 4 · 同步 NUC、初始化新表并重建 `:8710` 容器**：
   - `DRY_RUN=1 ./scripts/sync_to_nuc.sh` 演练 → `./scripts/sync_to_nuc.sh` 同步；
   - SSH 到 NUC 幂等执行 `01_run_p3_6_db_init.sh` 验权、核查 `:8703` 在线态与 `.env` 键名（绝不打印明文）、重建启动 `quant_ops_console` (`:8710`) 并运行一次首次增量同步入库。
5. **Step 5 · Chrome DevTools MCP 全站逐链接实测、Bug 台账与闭环修复**：
   - 开启全新隔离上下文访问 `http://100.75.93.73:8710/`，验证首屏 0 Error / 0 404 / 0 Form Issues；
   - 逐一实测登录流、顶栏全部胶囊与按钮、全部 **7 个侧边栏模块**、**全球风险控制面全部 7 个子 Tab 与每个交互控件/弹窗/查询/沙盒/Diff/CSV 导出/历史回放/十席切换**、首页跳转、10 席矩阵联动、自动化拓扑 `WF-01~11`、基建巡检、P3 流水线、AAIA 审计（不写入假签字）与归档底稿；
   - 将每个发现与回归结果写入 [`p3_6_global_risk_layer/ChromeDevTools_QA_Bug_Log.md`](file:///Users/spooner/Documents/Develop/Global_Quant_Team/p3_6_global_risk_layer/ChromeDevTools_QA_Bug_Log.md) 并同步 Obsidian，发现 Bug 当场修完、重测直至 **0 未决 Bug**，最后做本地 Git 提交（不 push）。
