---
title: "Quant Team 全栈指挥中心 (:8710) Chrome DevTools 全链路测试与 Bug 闭环台账 (V3.6–V4.3)"
type: synthesis
tags: [ChromeDevTools, QA, BugLog, QuantTeam, WebConsole, GlobalFRM, GlobalRiskModelV1]
last_updated: 2026-12-22
---

# Quant Team 全栈指挥中心（`:8710`）Chrome DevTools 全站实测与 Bug 闭环记录

> **测试环境**：NUC 线上真实生产实例 `http://100.75.93.73:8710/`（容器 `quant_ops_console`）× `Global FRM V2`（`http://172.17.0.1:8703`）× `PG16 quant_ops`
> **测试工具**：Chrome DevTools MCP（真实 Chrome 159 多隔离上下文 `isolatedContext` + 1440×900 视觉截图逐页审阅）
> **最终交付版本**：**`v=4.3`（全栈全球风险控制面 + 4 张历史/只追加表 + 统一风险数据模型 `GlobalRiskModelV1` + 全栈 10 席共享/差异化矩阵）**

---

## 一、V4.0–V4.3 实机部署与 Chrome DevTools 捕获并全部清零的 Bug 清单（10/10 Closed）

| 编号 | 级别 | 发现阶段 / 实测现象 | 根因定位 | 修复文件与改动 | 回归复测结论 | 状态 |
| :---: | :---: | :--- | :--- | :--- | :--- | :---: |
| **V4-00A** | High | 线上 `:8703` 执行 `02_sync_frm_global_risk.py --mode backfill` 返回 `HTTP 404` 且 `bucket_risk_gates` 为空 | NUC 上 `global-frm-backend` 停留在 Dec 10 版本，缺少 Dec 22 新增的 `causal_regime.py` 与 `/api/v1/quant-team/regime-history` | 同步 `FRM/backend/app/`（5 个核心文件）至 NUC 并重建 `:8703` | `/regime-history` 上线，单次拉取 **1,672 天**因果历史 + **24 顶点** + **6 大资产桶** | ✅ 已关闭 |
| **V4-00B** | High | 容器内执行 `02_sync_frm_global_risk.py` 报 `未找到可用的 psql 客户端或 docker 命令` | 容器环境变量命名为 `QUANT_PG_HOST`/`PGPASSWORD`，脚本仅读 `QUANT_DB_HOST`/`QUANT_DB_PASSWORD`；且 `credit/watchlist` 首次拉取超时 30s | `02_sync_frm_global_risk.py` 兼容 `QUANT_DB_*` 与 `QUANT_PG_*`/`PGPASSWORD` 并将 `watchlist` 超时提至 50s | 容器内成功写入 `regime_history=1672`、`vertex_history=24`、`macro_pit=25953`、`watchlist=6`、`snapshot_log=2`、`model_snapshots=2` | ✅ 已关闭 |
| **V4-01** | Critical | Chrome DevTools 首次访问 V4 页面，`GET /api/risk-model/terminal` 与 `/api/risk-model/seats` 报 `HTTP 500` | Docker 容器中 `/app/main.py` 仅 2 层父目录，`_load_risk_data_model()` 硬索引 `Path(__file__).resolve().parents[3]` 抛 `IndexError: 3` | `main.py` 改为安全遍历 `Path(__file__).resolve().parents`；单测加入 `assertNotIn("parents[3]")` 防回归 | 两接口均返回 **`HTTP 200`**，控制台 0 报错 | ✅ 已关闭 |
| **V4-02** | Critical | 首屏访问在 Tailscale 中继链路（~17KB/s）下 `reload` 超时 10s，实测 `/api/risk-model/terminal` 耗时 `131s`（141KB 未压缩） | ① 缺少 GZip 压缩；② 首屏总览页即同步拉取 141KB 含 48KB 的 SR 26-2 14 篇 Markdown 全文；③ `terminal` 与 `seats` 并发穿透缓存无锁 | `main.py` 启用 `GZipMiddleware(minimum_size=500)` + `asyncio.Lock` 60s 缓存 + 拆分 `GET /api/risk-model/models` 懒加载；`risk_module.js` 首屏仅调轻量 `/api/l0/summary` | 首屏重载 **< 2s** 秒开，进入风险控制面 **~2s** 渲染完 24 顶点，SR 26-2 弹窗按需秒开 | ✅ 已关闭 |
| **V4-03** | Low | 首页总览 L0 速览卡冷启动时 `SPY 1D ES` 显示 `5.45%`，与全球风险控制面及截图的 `4.68%` 存在口径差异 | 冷启动时 `/api/l0/summary` 退回读取 `global_risk_regime_history.spy_ewma_es_975_pct`，未优先读 `global_risk_model_snapshots.kpi_metrics` 中的 `spy_garch_evt_es_975_pct` | `db_client.py` `fetch_l0_db_summary` 新增 `latest_model_kpi` CTE；`main.py` 优先返回 GARCH-EVT 口径 | 首页与风险控制面均精准显示 **`4.68%`** | ✅ 已关闭 |
| **V4-04** | Critical | 视觉截图审查发现进入 Tab 1 时，下方同时暴露出 Tab 7（安全与审计流）等所有非激活子面板 | `styles.css` 中 `.stack { display: flex; }` 作者样式表优先级覆盖了 HTML 原生 `[hidden] { display: none; }` | `styles.css` 显式增加 `[hidden] { display: none !important; }` 并加入集成测试断言 | 实测 `hidden_panels_leaked: []`，每次仅渲染当前激活 Tab | ✅ 已关闭 |
| **V4-05** | High | 视觉截图审查发现主工作区横向溢出，出现全局水平滚动条且顶栏右侧被推出视口 | `.shell` 网格使用 `grid-template-columns: 248px 1fr`（`1fr` 等价于 `minmax(auto, 1fr)`）且 `.main`/`.card` 缺少 `min-width: 0` | `styles.css` 改为 `grid-template-columns: 248px minmax(0, 1fr)` 并为 `.main`、`.card` 设置 `min-width: 0` | 全站各页面 1440px 实测 `overflow_px: 0`（零水平溢出） | ✅ 已关闭 |
| **V4-06** | Low | 首页视觉截图审查发现左侧菜单「全球风险控制面 (FRM)」叠加 `FRAGILE` 徽章后截断成 `全球风险控制面 (FF` | 菜单文本叠加右侧动态体制徽章后宽度超 248px 侧边栏 | `index.html` 将菜单文案精简为「全球风险控制面」 | 实测 `navTruncated: false`，单行完整显示无截断 | ✅ 已关闭 |
| **V4-07** | Medium | 点击左侧归档列表中的 `frm_l0_sync_*.md`（位于 `task_logs` 目录）时，工作台跳至纯终端视图而非 Markdown 渲染报告 | `app.js` `openArchivedReport()` 按目录 `kind === "task"` 一刀切走纯终端分支，未按 `.md`/`.json`/`.log` 后缀分流 | `app.js` 改为按文件扩展名精准分流：`.md` 渲染 Markdown 报告、`.json` 渲染 JSON 证据包、`.log` 渲染深色终端 | 实测点击 `.md` 渲染 851 字符含表格 (`mdHasTable: true`)；点击 `.json` 渲染 3,879 字符证据包 | ✅ 已关闭 |
| **V4-08** | Low | 视觉截图审查发现 Tab 1 24 顶点柱状图最高刻度标签 `60%` 紧贴 SVG 顶边略有 2px 裁切 | `tail-bar-svg` 顶部内边距 `padT = 18` 偏紧 | `risk_module.js` 与 `index.html` 将 `viewBox` 调整为 `0 0 980 296`、`padT = 24` | 实测 `tailSvgViewBox: "0 0 980 296"`，顶刻度呼吸空间完整 | ✅ 已关闭 |

*(注：旧版代码中遗留的 `app.js:1117` `null >= 0` 渲染 `+--`、`preserveAspectRatio="none"` SVG 压扁、以及线上 `v=3.4` 首屏 23 项 DevTools 表单 `<label>` 缺失与密码框未包 `<form>` 警告已在 V4.0 架构重构中同步彻底清除，Chrome DevTools 实测 `has_plus_dash_bug: false`、`has_login_form: true`、`pass_in_form: true`、0 Form Issues。)*

---

## 二、V4.3 全站逐链接与逐子面板实测验收矩阵（全部实机全绿）

| 视图 / 链接 / 控件 | 实测验证项 | Chrome DevTools 实机铁证 | 状态 |
| :--- | :--- | :--- | :---: |
| **认证与零信任边界** | 未登录 `/api/auth/me`、未登录调 `/api/risk-model/terminal`、错误密码登录、标准 `<form id="login-form">` | `unauth_me_authenticated: false` (`200`)、受保护 API `401`、错密 `401`（“用户名或密码错误”）、`pass_in_form: true`、0 Console Error | ✅ 通过 |
| **顶栏遥测与全局控件** | `L0: FRAGILE 46.6` 跳转、`Mac: 3/3`、`NUC: 7/7`、`HK MT5: 694ms`、`A1链: VERIFIED (38)`、外链 `https://n8n.quuda.com/`、全局刷新 | 全部遥测实时亮绿、点击 `L0` 胶囊精准跳入全球风险控制面 | ✅ 通过 |
| **总览与快捷控制台** | L0 态势速览卡（`4.68%` / `0.854` / `3.65%` / `\$5,899.7B`）、4 KPI、宏观事件、PM 日报、智能体情报流、5 快捷入口、`overflow_px` | `overflow_px: 0`、11/11 请求 HTTP `200`、0 Console Error | ✅ 通过 |
| **全球风险控制面 · 顶部态势头** | `Snapshot #891ad1040bb93358`、8 大核心 KPI 卡片、6 大资产桶风险闸门（`COMMODITY 0.25x` 自动告警）、`SR 26-2 模型台账 (14)` 原生 `<dialog>`、历史快照回放下拉 | `kpi8_count: 8`、`buckets_count: 6`、`models_loaded: 14`、`replay_options: 3`、弹窗 ESC/关闭正常 | ✅ 通过 |
| **Tab 1 · 全球尾部与流动性期限** | 24 顶点三色柱状图（EWMA/GARCH-EVT/FRTB）、资产桶筛选（`COMMODITY`→3 行）、排序（最高 ES→`COPX`）、点击 `SPY` 行开原生 `<dialog>` 查 PG 顶点历史 | `all_rows: 24`、`commodity_rows: 3`、`bar_rects: 24`、`spy_dialog_open: true`、`spy_history_rows: 1` | ✅ 通过 |
| **Tab 2 · 跨市场传染与矩阵降噪** | 4 项降噪 KPI、Ledoit-Wolf Σ* 热力图、t-Copula λ_L 热力图、PCA 吸收率折线、核心传染预警对表 | `shrinkage: 0.0262`、`dof: 14.00`、`corr_cells: 576` (24×24)、`tail_cells: 576`、`pairs_rows: 7`、`abs_polyline: true` | ✅ 通过 |
| **Tab 3 · G4 流动性与 SEC 信用雷达** | 利率管道 KPI、美债曲线 SVG、HY OAS vs KRE SVG、G4 主权 10Y 表、Merton 板块表、SEC Watchlist 表、自定义代码 `MSFT` 实时穿透测算 | `sovereign_rows: 5`、`merton_rows: 6`、`watchlist_rows: 6`、`MSFT` 实时返回 `AA / AAA · ACTIVE_SEC_VERIFIED` | ✅ 通过 |
| **Tab 4 · CVaR 沙盒与 SR 26-2 回测** | 24 资产权重输入框、实弹点击 `POST /api/risk-model/portfolio/analyze` 凸优化求解、历史危机重演、前瞻冲击、99% VaR 穿透回测图 | `status_msg: "求解完成 ✓（已记录审计日志）"`、`es_evt: 2.59%`、`es_frtb: 9.08%`、`replays: 4`、`shocks: 3`、`EWMA YELLOW / EVT GREEN` | ✅ 通过 |
| **Tab 5 · 历史记录与跨期对比** | 1,672 天因果历史、4 档体制快捷筛选胶囊、`CRISIS` 筛选、日期反序拦截、重置、CSV 导出、日频行 `<dialog>` 详情、轻量快照日志、全量模型快照 `#1 vs #2` Diff 与回放 | `kpi_days: 1672 天`、`has_plus_dash_bug: false`、`csv_status: 200` (127 行)、`diff_preview` 完整、回放横幅正常且可切回实时 | ✅ 通过 |
| **Tab 6 · 全栈十席风险数据模型** | 7 项共享公共基底、遍历全部 10 席（`researcher`..`sre`）专属切片与 API 端点、「风险维度 × 10 席」覆盖对照矩阵 | `total_seats: 10`、`coverage_rows: 10`、每席 3–4 张专属切片卡与 `/api/risk-model/seat/{id}` 精准一致 | ✅ 通过 |
| **Tab 7 · CISA 合规与数据血缘** | 6 项运行时安全体检、数据供应链血缘表、不可篡改安全审计事件流、直达 SR 26-2 台账按钮 | `checks: 6`、`lineage_rows: 4`、`audit_rows: 30` | ✅ 通过 |
| **智能体矩阵 (10 席) & 跨页联动** | NUC 7 席 + Mac 3 席状态卡、10 张卡均挂「风控模型 →」按钮、点击 `validator` 按钮直达 Tab 6 对应席位 | `nucTiles: 7`、`macTiles: 3`、`seatLinkBtns: 10`、`jumpedToValidator: true` | ✅ 通过 |
| **自动化拓扑 / 基建 / 流水线 / 审计 / 归档** | `WF-01~11` 遥测（含 `WF-10 FRAGILE`、`WF-11 活跃池 2`）、基建与流水线面板、AAIA CIO 签字弹窗（仅测打开/空校验拦截/取消，绝不写假签字）、左侧 `.md`/`.json` 归档点击、去品牌泄露检查 | `signoffOpened/Closed: true`、空理由被拦截、`.md` 渲染含表格、`.json` 渲染证据包、`brand_leak_in_nav: false` | ✅ 通过 |

---

## 三、历史 P3.6 基线 Bug 台账（7/7 Closed，保留完整审计血缘）

| 编号 | 级别 | 历史摘要 | 状态 |
| :---: | :---: | :--- | :---: |
| **BUG-01** | Medium | 补齐 `/favicon.ico` 与 SVG 图标消除首屏 404 | ✅ 已关闭 |
| **BUG-02** | Low | `/api/auth/me` 未登录返回 `200 {"authenticated": false}` 消除首屏 Console 401 红错 | ✅ 已关闭 |
| **BUG-03** | Medium | Mac 3 席 LLM 切换期间按钮防连击禁用 | ✅ 已关闭 |
| **BUG-04** | Low | 智能体矩阵非 LLM 服务升级 `grid-4` 与角标同步 | ✅ 已关闭 |
| **BUG-05** | Medium | 侧边栏单行防折行保护 | ✅ 已关闭 |
| **BUG-06** | High | Mac 3 席模型切换改用线程池并发重启（18s → 2.8s） | ✅ 已关闭 |
| **BUG-07** | Medium | `apply_profile_model` 独立捕获 `TimeoutExpired` 防误报 400 | ✅ 已关闭 |
