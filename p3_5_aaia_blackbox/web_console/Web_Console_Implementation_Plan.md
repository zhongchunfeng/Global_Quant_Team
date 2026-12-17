---
title: "P3.5-Web Implementation Plan (V2)：Quant Team 全栈指挥中心 Docker Web 平台"
type: synthesis
tags: [AAIA, CISA, Docker, FastAPI, Stitch, n8n, Web控制台, 全栈指挥中心, 零信任]
sources:
  - p3_5_aaia_blackbox/AAIA_Decision_Blackbox_Implementation_Plan.md
  - p3_5_aaia_blackbox/web_console/.stitch/metadata.json
last_updated: 2026-12-17
---

# P3.5-Web Implementation Plan (V2)：Quant Team 全栈指挥中心 Docker Web 平台

> **升级定位（V3 · 模块化多视图 SPA）**：以 Docker 部署在 Intel NUC（监听 Tailscale 内网 `100.75.93.73:8710`）。**默认首页「总览与快捷控制台」极简克制，仅聚焦当天获取到的宏观新闻、禁交窗口、PM 日结简报与智能体最新情报流**；所有重型运维功能（Hermes 10 席矩阵、n8n WF-01~09 编排流程图、P0–P1 探针、P3 研究流水线、**智能体审计**）全部收归左侧 6 项导航菜单，在各自独立视图中展示详细面板与实时终端输出。

---

## 一、左侧 6 大模块菜单与视图映射（100% 对齐现有代码与数据）

| 左侧菜单项 | 右侧独立视图内容（精简解耦，按需切换） | 关联后端接口 / 脚本 / 数据源 |
| :--- | :--- | :--- |
| **1. 总览与快捷控制台**（首页） | - 4 张极简状态摘要卡（今日高危事件、账户净值心跳、今日智能体产出、合规状态）<br>- **65% 主栏**：今日宏观财经新闻与禁交窗（`WF-02` `blackout_events` + `macro` 解读）+ 今日智能体动态与研究情报流（支持一键跳至“智能体审计”溯源）<br>- **35% 右栏**：今日 `WF-04` PM 每日运营日结简报 + 4 个模块快捷跳转入口 | `GET /api/overview/daily`（聚合 `blackout_events`、`agent_decision_log`、`audit_log`、`account_snapshot`、`research_queue` 当日真实记录） |
| **2. Hermes 智能体矩阵 (10 席)** | - 独立展开 NUC 7 席 (`172.17.0.1:8643–8649`) + Mac 3 席 (`100.91.179.27:8651–8653`) 状态卡片<br>- 一键并发探活全部 10 席 `/health`，展示在线/离线/睡眠态、RTT 延迟、防线与基座模型 | `GET /api/hermes/health` |
| **3. n8n 自动化编排拓扑 (WF-01~09)** | - 通栏交互式双泳道 SVG 编排流程图（上泳道 `WF-01/02/07 → quant_ops → WF-04`；下泳道 `WF-09 → WF-05 → WF-06 → HITL ⇢ WF-03/08`）<br>- 直达 `https://n8n.quuda.com` / `:5678` 入口 + `WF-06` 投委会发起 & `WF-09` 任务投递 + 底部实时执行输出台 | `GET /api/n8n/status`<br>`POST /api/jobs/wf06_review`<br>`POST /api/jobs/wf09_enqueue` |
| **4. 基础设施巡检 (P0–P1)** | - 模型 Tool Calling 冒烟压测表单 + 按钮<br>- HK MT5 跨境心跳与延迟探针按钮<br>- 底部专属实时终端 `stdout/stderr` 输出区 | `p0_setup/04_smoke_test_tool_calling.py`<br>`p1_hk_bridge/02_nuc_heartbeat_test.py` |
| **5. 行情与研究流水线 (P3)** | - 历史 K 线回补与点差基线按钮<br>- 4 大金丝雀防作弊压测（Trap 0–3）按钮<br>- G0→G4 基线端到端验收按钮<br>- 底部专属实时终端输出区 | `p3_research_pipeline/02_backfill_historical_bars.py`<br>`p3_research_pipeline/04_test_canary_traps.py`<br>`p3_research_pipeline/05_test_baseline_g0_g4.py` |
| **6. 智能体审计** | - AAIA 7 域合规审计触发区（窗口天数 + A1~A7）<br>- 人类决策溯源问询表单（支持按策略/Trace/Job/日期/角色/最近 N 条查证）<br>- 受保护的 CIO 终审签字弹窗（HITL 不可变写操作，带二防否决强拦截）<br>- 底部 65/35 Markdown 渲染报告与实时终端工作台 + 历史底稿浏览 | `p3_5_aaia_blackbox/03_aaia_audit_runner.py`<br>`p3_5_aaia_blackbox/04_explain_decision.py`<br>`p3_5_aaia_blackbox/02_record_cio_signoff.py` |

*(注：常驻服务 `mt5_bridge.py`、`nuc_bridge_relay.py`、`oos_backtest_service.py` 及 Mac 3 席 Hermes 由顶部状态条实时探活监控，不在按钮区重复启动。)*

---

## 二、第一性原理与 CISA 零信任安全架构

```mermaid
flowchart LR
    CIO["人类 CIO 浏览器<br/>(仅限 Tailscale 100.x 内网)"] -->|"Basic / Cookie 鉴权<br/>100.75.93.73:8710"| WEB["quant_ops_console 容器<br/>FastAPI + Uvicorn (UID 1000)<br/>零 docker.sock 挂载"]
    WEB -->|"受控白名单 subprocess<br/>shell=False + 并发锁"| PY["8 个统一 Python 脚本<br/>(P0 / P1 / P3 / P3.5)<br/>双模 PG 直连 + 宿主机 CLI 兼容"]
    PY -->|"Docker 内网 :5432<br/>最小特权 quant_app"| PG[("n8n_postgres (PG16)<br/>quant_ops")]
    WEB -->|"内网 Webhook / REST API"| N8N["n8n_app (:5678)<br/>WF-01 ~ WF-09"]
    PY -->|"host.docker.internal<br/>:8701 / :8702"| SVC["NUC systemd 服务<br/>Relay :8701 / Backtest :8702"]
    PY -->|"Tailscale 内网"| REMOTE["Mac :8651..8653<br/>HK Bridge :8700"]
    WEB --> VOL[("持久化卷挂载<br/>audit_reports/ & decision_dossiers/<br/>& task_logs/")]
```

1. **彻底零 `docker.sock` 挂载**：容器内安装 `postgresql-client`（`psql`），升级 `02_backfill_historical_bars.py`、`04_test_canary_traps.py`、`02_record_cio_signoff.py`、`03_aaia_audit_runner.py`、`04_explain_decision.py` 全部支持环境变量 `QUANT_PG_HOST=n8n_postgres` 直连 PostgreSQL（同时保留无环境变量时自动回退 `docker exec`，宿主机 CLI 100% 向下兼容）。
2. **最小特权 `quant_app` + 密钥零硬编码**：
   - Web 容器只持 `quant_app` 凭据（对 `agent_decision_log`/`audit_log`/`oos_eval_log` 物理无 `UPDATE/DELETE/TRUNCATE`）；
   - 所有外部密钥（`QUANT_PG_PASS`、`CONSOLE_PASSWORD`、`RELAY_TOKEN`、`BRIDGE_HMAC_SECRET`、`SMOKE_API_KEY`、`N8N_API_KEY`）统一通过宿主机 `chmod 600` 的 `.env` 注入容器环境，绝不写进代码或镜像层，且前端代码永不接触任何密钥。
3. **零命令注入 & 防误操作**：
   - 每个脚本对应独立强类型 Pydantic Schema（正则白名单校验策略 ID、品种、轮次范围、枚举项），底层 `subprocess.run(argv, shell=False, timeout=...)`；
   - 终端输出返回前端前再次过 A2 脱敏过滤器（屏蔽 `Bearer`/`sk-`/`*_KEY=`），防止子进程异常打印密钥到网页。
4. **网络边界隔离**：仅绑定 `100.75.93.73:8710`（Tailscale 内网）与 `127.0.0.1:8710`，非 `root` 用户（UID 1000）运行。

---

## 三、Google Stitch V3 UI 设计定稿

- **Stitch 项目**：`Quant AAIA Blackbox Console`（`projectId: 4771269373630580639`）
- **设计系统**：`assets/db4c951e81c64ba784895dbdf7d4d831`
- **唯一保留定稿画面**：`Quant Team 全栈指挥中心 V3`（`screenId: fcde02a621e0476c887facf35b8d3b94` — 极简当日新闻与情报总览 + 左侧 6 项菜单，各重型功能模块收归对应左菜单独立子视图）
  - 设计图：[quant_ops_command_center_v3_overview.png](./.stitch/designs/quant_ops_command_center_v3_overview.png)
  - 静态 HTML：[quant_ops_command_center_v3_overview.html](./.stitch/designs/quant_ops_command_center_v3_overview.html)

---

## 四、二阶思维风险评估与缓解

| 潜在风险 | 二阶后果 | 缓解措施 |
| :--- | :--- | :--- |
| 长耗时任务（如 `05_test_baseline_g0_g4.py` 需 2~4 分钟、回补 K 线需 1~2 分钟）触发 HTTP 响应超时 | 浏览器断开连接看不到输出，误以为失败重复点击 | 后端采用**异步作业管理 + SSE / 轮询流式拉取实时 `stdout/stderr`**（`POST /api/jobs/<action>` 立即返回 `job_id`，前端 1s 实时刷新终端流，跑完自动渲染 Markdown/JSON 并落盘至 `task_logs/`） |
| 并发执行多个写数据库脚本（如同时触发 K 线回补与金丝雀压测） | 连接争用或测试数据干扰 | 写操作与重型压测使用分组执行锁，前端实时展示正在运行中的任务列表并支持查看进度 |
| `04_test_canary_traps.py` / `05_test_baseline_g0_g4.py` 在容器内访问宿主机 `172.17.0.1:8701/8702` 与 `n8n_app:5678` | 网络不通导致脚本报错 | `docker-compose.yml` 显式配置 `extra_hosts: ["host.docker.internal:host-gateway"]` + 加入 `n8n_postgres`/`n8n_app` 同一 Docker 网络，并通过环境变量传入 `N8N_BASE_URL=http://n8n_app:5678`、`BACKTEST_BASE_URL=http://host.docker.internal:8702`、`RELAY_BASE_URL=http://host.docker.internal:8701` |
| 历史报告/日志下载接口遭路径穿越或前端 Markdown XSS | 敏感信息泄露或凭据劫持 | 严格白名单文件名正则 + `is_relative_to()` 边界检查；前端 Markdown 渲染器先 HTML 转义再解析语法，禁用原始 HTML 标签 |

---

## 五、分阶段可执行任务清单（Task List）

- [ ] **Web-Task 1（全项目 5 个数据库相关脚本双模升级，100% 向下兼容）**：
  - 为 `p3_research_pipeline/02_backfill_historical_bars.py`、`04_test_canary_traps.py` 及 `p3_5_aaia_blackbox/02_record_cio_signoff.py`、`03_aaia_audit_runner.py`、`04_explain_decision.py` 统一增加 `QUANT_PG_HOST` 直连模式（容器内直连 `n8n_postgres:5432`，无该变量时自动走原 `docker exec`），并让 `04`/`05` 支持通过环境变量指定 `N8N_BASE_URL` / `BACKTEST_BASE_URL`。
- [ ] **Web-Task 2（FastAPI 全栈控制后端与异步流式任务引擎）**：
  - 编写 `web_console/app/main.py` 与 `web_console/app/job_runner.py`：实现登录鉴权、4 节点与 n8n 7 工作流遥测聚合（`/api/telemetry`）、8 个 Python 脚本 + `WF-06`/`WF-09` Webhook 的受控白名单异步执行与实时日志流（`/api/jobs/...`）、历史报告/卷宗浏览下载（`/api/reports/...`）与 A2 出口脱敏。
- [ ] **Web-Task 3（基于 Stitch V2 确认稿落地交互式前端）**：
  - 落地 `web_console/app/static/{index.html,app.js,styles.css}`：完整还原 V2 指挥中心 5 域导航、4 节点顶栏、2×2 全栈按钮面板、n8n 平台直达与工作流卡片、CIO 终审二次确认弹窗、以及底部 65/35 实时终端流 + Markdown/JSON 报告工作台。
- [ ] **Web-Task 4（Docker 容器化与一键部署脚本）**：
  - 编写 `Dockerfile`（`python:3.11-slim` + `postgresql-client` + 非 root UID 1000）、`docker-compose.yml`（绑定 `100.75.93.73:8710`、零 `docker.sock`、挂载只读脚本目录与读写报告目录）、`.env.example`、`.gitignore`、`deploy_web_console.sh`（自动探测 `n8n_postgres` Docker 网络并幂等启动）。
- [ ] **Web-Task 5（全量静态/接口自测与 NUC 实弹验收手册）**：
  - 完成语法/安全/API 离线自测并输出部署手册，引导在 NUC 一键拉起并实弹点击验收全栈按钮与 n8n 联动。
