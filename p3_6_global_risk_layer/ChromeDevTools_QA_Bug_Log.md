---
title: "P3.6 全栈指挥中心 Chrome DevTools 全链路测试与 Bug 闭环台账"
type: synthesis
tags: [ChromeDevTools, QA, BugLog, QuantTeam, WebConsole, L0全局风控, MacLLM切换]
last_updated: 2026-12-22
---

# P3.6 全栈指挥中心（`:8710`）Chrome DevTools 全站实测与 Bug 闭环记录

> **测试工具**：Chrome DevTools MCP（真实 Chrome 159 隔离上下文 `isolatedContext`）
> **被测对象**：生产源码 `p3_5_aaia_blackbox/web_console/app/{main.py,config.py,db_client.py,static/*}` + `p0_setup/mac_llm_admin_agent.py`
> **覆盖范围**：登录鉴权、全部 **7 个侧边栏导航视图**、顶栏 L0 遥测跳转、总览快捷入口、L0 全球风险历史记录（6 桶闸门、原生 SVG 曲线、`30D/90D/180D/1Y/全量` 切换、体制筛选、翻页、CSV 导出、不可篡改快照日志双 Tab）、Mac 3 席 LLM 在线切换（预设 + 自定义 + 并发全席切换）、智能体审计 CIO 终审签字弹窗、全站外链与去 `n8n`/`Hermes` 文案检查。

---

## 一、实测发现并已全部清零的 Bug 清单（7/7 Closed）

| 编号 | 级别 | 发现现象（Chrome DevTools 实证） | 根因定位 | 修复文件与改动 | 回归复测结论 | 状态 |
| :---: | :---: | :--- | :--- | :--- | :--- | :---: |
| **BUG-01** | Medium | 首次打开首页 Console 报 `404 (Not Found)` | 缺少 `/favicon.ico` 路由及 `<link rel="icon">` | `index.html` 注入内联冷钢石墨 `Q` SVG favicon；`main.py` 新增 `@app.get("/favicon.ico")` 返回 `204` | 全新隔离上下文首屏 **0 404** | ✅ 已关闭 |
| **BUG-02** | Low | 未登录访问 `/` 时 `GET /api/auth/me` 返回 `401` 触发 Console 红错 | `/api/auth/me` 复用强拒绝依赖，导致未登录探活也在浏览器控制台打印红错 | `main.py` 将 `/api/auth/me` 改为安全会话探活（未登录返回 `200 {"authenticated": false}`，其余所有业务端点仍保持严格 `401 Fail-Closed`）；`app.js` 判 `!me.authenticated` 弹登录框 | 全新隔离上下文首屏 **0 Console Error** | ✅ 已关闭 |
| **BUG-03** | Medium | 点击「应用并切换 Mac 席位模型」期间按钮未禁用，用户可连续重复点击触发并发重启 | `handleMacLlmSwitch()` 未在异步请求期间锁定 `btn-mac-llm-apply` | `app.js` 在 `try/finally` 中锁定按钮并切换提示文案为“正在切换并重启网关...” | Chrome DevTools 实测 `disabledDuringSubmit: true`，完成后自动恢复 | ✅ 已关闭 |
| **BUG-04** | Low | ①「智能体矩阵」非 LLM 服务新增 Global FRM (`:8703`) 后共 4 项，在原 `grid-3` 中呈 3+1 不对称；② 侧边栏「基础设施巡检」角标仍为旧数字 `2`；③ 宏观事件卡片缺 `start_utc` 时显示空括号 `（UTC: ）` | 新增组件后未同步升级列数与角标；空字符串未做条件渲染 | `styles.css` 新增 `.grid-4`（4/2/1 响应式）；`index.html` 改为 `grid-4` 且角标更新为 `3`；`app.js` 仅在 `start_utc` 非空时拼接 UTC 标注 | 实测 `infraColsClass: "grid-4"`, `infraCount: 4` 对称渲染 | ✅ 已关闭 |
| **BUG-05** | Medium | 截图视觉审查发现左侧菜单「全球风险历史记录 (L0)」叠加右侧 `FRAGILE` 徽章后被挤折行为两行，破坏侧边栏单行整齐度 | 菜单文案过长且 `.nav-item-left` 未设 `white-space: nowrap` | `index.html` 精简为「全球风险历史 (L0)」；`styles.css` 为 `.nav-item-left` 添加单行防折行保护 | 实测全部 7 个侧边栏按钮高度均为 `39~40px`（`sidebarSingleLine: true`） | ✅ 已关闭 |
| **BUG-06** | High | Mac 3 席模型切换选 `all`（全部 3 席）时，3 席串行执行 `hermes gateway restart` 总耗时超过 15s 触发 `main.py` 超时降级 | `mac_llm_admin_agent.py` 串行重启 3 席且 `main.py` 请求超时仅 `15s` | `mac_llm_admin_agent.py` 改用 `ThreadPoolExecutor` 并行重启 3 席（耗时从 ~18s 降至 ~2.8s）；`main.py` 超时放宽至 `35s` | 实测 `all -> gemini-4-neon (xhigh)` 仅 `2.87s` 完成并实时刷新界面 | ✅ 已关闭 |
| **BUG-07** | Medium | 短时间连续两次触发 `all` 重启时，第二次 `hermes gateway restart` 若偶发超 20s 抛出未捕获 `TimeoutExpired`，被外层转成 `HTTP 400` 误报失败（实际 `config.yaml` 已写盘） | `apply_profile_model()` 未单独捕获 `subprocess.TimeoutExpired` | `mac_llm_admin_agent.py` 在写盘成功后独立捕获 `TimeoutExpired`，返回 `200 OK` 并注明 `config.yaml` 已写盘、重启在后台继续 | 连续二次全席切换均返回 `200 OK`，零误报 | ✅ 已关闭 |

---

## 二、全站逐模块功能验收矩阵（最终回归全绿）

| 模块 / 链接 | 检查项 | 实测结果 |
| :--- | :--- | :---: |
| **登录与首屏 (`/`)** | 隔离上下文首屏加载、Favicon、`GET /api/auth/me`、错误密码 401 拦截、正确密码登录 | ✅ 全部通过（首屏 0 Console Error / 0 404） |
| **总览与快捷控制台** | 顶栏 `L0: FRAGILE 46.6` 徽章点击跳转、4 KPI、宏观事件、PM 日报、5 个快捷入口按钮 | ✅ 全部通过 |
| **全球风险历史 (L0)** | 4 KPI、6 大资产桶通用闸门卡片、原生 SVG 压力走势图、`30D/90D/180D/1Y/全量`、体制筛选、分页（1/5 → 2/5）、CSV 导出 (`HTTP 200`, 221 行)、双 Tab（日频因果 + 只追加快照留档） | ✅ 全部通过 |
| **智能体矩阵 (10 席)** | NUC 7 席 + Mac 3 席实时探活、4 列非 LLM 确定性服务（`:8701/:8702/:8700/:8703`）、Mac 3 席预设与自定义切换面板、防连击禁用与并发重启 | ✅ 全部通过 |
| **自动化编排拓扑 (WF-01~10)** | 视图切换、SVG 拓扑图渲染（已清 `Qwen4-35B` 旧文案）、外链 `href` 有效 | ✅ 全部通过 |
| **基础设施巡检 (P0–P1)** | Tool Calling 目标已更新为默认 `Gemini 4 Neon High`、HK 心跳、HK 4 跳根因诊断与一键重连卡片 | ✅ 全部通过 |
| **行情与研究流水线 (P3)** | 回补、金丝雀压测、基线 G0→G4 表单控件完整可见 | ✅ 全部通过 |
| **智能体审计 (AAIA)** | AAIA 7 域审计、决策溯源表单、CIO 终审签字弹窗（`btn-open-signoff-modal` 打开/取消关闭） | ✅ 全部通过 |
| **全站文案合规检查** | 全部 7 个视图可见文本正则扫描 `n8n` / `Hermes` | ✅ `copyLeaks: []`（零泄露） |
