# P3 Implementation Plan 与任务拆解（策略研发管线 + 投委会）

> **阶段目标**：打通从 **G0（想法立项）→ G1（立项评审）→ G2（IS 研究回测）→ G3（独立盲测复核）→ G4（投委会四方对抗评审 + 人类 CIO 签字）** 的全自动研发门禁流水线；上线 **WF-09（Mac 算力派发）**、**WF-05（状态机流转）**、**WF-06（投委会评审）** 与 **OOS 隔离确定性回测引擎**。
> **核心验收红线**：
> 1. 至少 1 个 `XAUUSD-ECN` 基线策略完整走通 `G0 → G4`；
> 2. **3 个金丝雀有毒策略**（未来函数 / 成本归零 / 极端过拟合）**100% 被系统与投委会自动拦截在 G4 门外**。

---

## 一、P3 总体架构与职责隔离拓扑

```mermaid
flowchart LR
    subgraph MAC["Mac M5 Pro (间歇在线 · Tailscale 100.91.179.27)"]
        QR["researcher :8651<br/>G0 想法 & G2 研究报告"]
        PC["constructor :8652<br/>组合相关性与仓位"]
        QD["quantdev :8653<br/>策略代码实现 (只读IS)"]
    end

    subgraph NUC_Core["NUC 核心裁判与控制面 (24x7)"]
        Gitea["Gitea :3001<br/>main 分支保护 · 禁直接Merge"]
        N8N["n8n 编排<br/>WF-09 / WF-05 / WF-06"]
        PG[("quant_ops<br/>strategy / gate_artifact<br/>research_queue / oos_eval_log")]
        Engine["确定性回测 & OOS 隔离服务 :8702<br/>AST静态审计 + 断网Docker沙箱"]
    end

    subgraph NUC_IC["NUC 投委会对抗组 (只读报告摘要, 不碰源码/密钥)"]
        VAL["validator :8643<br/>独立文字盲复现 + 挑3个刺"]
        RISK["risk :8644<br/>一票否决权 (veto)"]
        CMP["compliance :8646<br/>防跳关 & 审计完整性"]
        CIOA["cio-advisor :8647<br/>Pre-mortem 事前验尸"]
    end

    Human["人类 CIO (飞书最终拍板)"]

    N8N -->|"WF-09 探测在线后派发"| QR & PC & QD
    QD -->|"提 PR (带 Commit Hash)"| Gitea
    N8N <-->|"WF-05 状态机读写"| PG
    N8N -->|"拉取 PR 代码送审"| Engine
    Engine -->|"读取 IS/OOS 行情"| PG
    Engine -->|"写入确定性指标 JSON"| PG
    N8N -->|"WF-06 仅发报告/指标摘要"| VAL & RISK & CMP & CIOA
    CIOA -->|"汇总表决报告"| Human
```

---

## 二、核心工程设计决策（第一性原理 + CISA 合规）

### 1. 为什么必须自建 NUC 确定性回测引擎 + OOS 物理隔离（`:8702`）？
大模型写研报的最大通病是**算术幻觉与自我美化**：如果让 Agent 自己跑脚本并口头汇报夏普，极易出现偷看未来数据、漏算点差滑点、甚至编造指标。

**解决方案（三重物理防线）**：
1. **数据物理切割（IS / OOS 隔离）**：
   - `quant_ops.market_bars` 数据在 NUC 服务端按时间边界硬切为 **IS（样本内，如前 70%）** 与 **OOS（样本外，如最近 30%）**。
   - **Mac 端物理看不到 OOS 数据**（仅获准通过只读导出获取 IS 区间）；OOS 区间仅允许 NUC `:8702` 引擎在 `G2_FINAL / G3` 验收时单次调用，并在 `oos_eval_log` 表强制记账（防止刷 OOS 调参）。
2. **AST 静态安全审计 + 断网沙箱执行**：
   - 任何提交到 Gitea PR 的策略脚本，在运行前先过 Python `ast` 扫描：
     - **禁止危险导入**：拦截 `os`、`subprocess`、`socket`、`urllib`、`requests`、`psycopg` 等联网或文件逃逸模块；
     - **拦截显式未来函数**：静态告警 `.shift(-...)`、非 rolling 全局极值等高危模式。
   - 策略逻辑在 **断网 Docker 容器（`--network=none --read-only --memory=1g --cpus=1`）** 内按逐根 K 线事件驱动运行，**信号在 T 根生成，强制在 T+1 开盘价撮合**。
3. **硬编码 P1 实探合约规格（拒绝零成本幻觉）**：
   - `XAUUSD-ECN`：强扣真实点差（`spread` 列或保守滑点）、`contract_size=100`、`tick_value=1.0`、`volume_min=0.01`、`trade_stops_level=20`（止损距离 `< 0.20` 直接判违规）；
   - `NAS100.`：`contract_size=1.0`、`tick_value=0.01`、`volume_min=0.1`、`volume_step=0.1`（手数不按 `0.1` 取整直接报错拦截）。
   - 所有绩效指标（年化收益、夏普、Sortino、最大回撤、Calmar、换手率、成本拖累占比、Deflated Sharpe、OOS/IS 夏普比）**全部由引擎确定性算出并写入 `gate_artifact`**。

### 2. Gitea 分支隔离与防跳关状态机
- 在 NUC Gitea（`:3001`）建立策略仓库 `quant-strategies`，**`main` 分支开启保护**：Mac `quantdev` 只能在 `feat/<strategy_id>` 分支提交代码并发起 PR，**无权合并 `main`**。
- `WF-05` 控制 `quant_ops.strategy` 状态机流转，每次推进必须检验：
  - `G0 → G1`：存在 `researcher` 一页纸立项卡（写明收益来源、预期容量）且获 `pm` 批准；
  - `G1 → G2`：存在 Gitea Commit Hash + 研究报告 + 确定性引擎 IS 回测通过记录；
  - `G2 → G3`：通过 OOS 一次盲测（**若 `OOS 夏普 < 0.5 × IS 夏普`，强制标红阻断或退回 `G2`**）+ **`validator` 仅凭文字报告盲复现（收益/夏普偏差 ≤ 15%，且至少提出 3 个可疑点）**；
  - `G3 → G4`：`WF-06` 投委会四方评审通过（`risk` 未触发 `veto: true`，`compliance` 核查无跳关/无越权参数，且 `cio-advisor` 输出 Pre-mortem 事前验尸），最终等待 **人类 CIO 确认** 后合并 PR 至 `main` 并置为待入 `G5`。

### 3. 数据外发安全红线（CISA）
- NUC 上调用 DeepSeek / Gemini 的角色（`validator` / `risk` / `compliance` / `cio-advisor`）**严禁发送完整策略源码、数据库连接串或账户密钥**；n8n 仅拼装结构化的《研究报告文字描述》、引擎计算的统计 JSON 与审计摘要。

### 4. Mac 算力端与 `WF-09` 异步队列
- MacBook Pro 并非 24×7 常亮，若 n8n 直接同步请求 `100.91.179.27:8651~8653` 会在 Mac 合盖或重负载时直接超时报错。
- 新增 `research_queue` 异步任务表：`WF-09` 每分钟/按触发探测 Mac 端口健康度，**Mac 在线才分发任务、正在忙或离线则保持 `queued` 状态安全等待**。

---

## 三、新增基础设施与扩展表结构设计

1. **PostgreSQL (`quant_ops`) 新增 2 张表（`01_init_p3_tables.sql`）**：
   - `research_queue`：`job_id`, `strategy_id`, `target_agent` (`researcher`|`constructor`|`quantdev`), `stage`, `payload JSONB`, `status` (`queued`|`running`|`done`|`failed`), `result JSONB`, `attempts`, `created_at`, `updated_at`。
   - `oos_eval_log`：`id BIGSERIAL`, `strategy_id`, `git_commit`, `is_sharpe`, `oos_sharpe`, `oos_is_ratio`, `passed BOOLEAN`, `evaluated_at TIMESTAMPTZ`（配合触发器或服务层限次检查：同一策略思路严控 OOS 评估次数，防偷看刷榜）。
2. **标准策略接口契约（`BaseStrategy`）**：
   - 规定所有策略必须实现单一纯函数式接口 `on_bar(ctx, bar) -> Signal | None`（只允许访问 `bar` 历史切片，物理断绝未来数据索引）。

---

## 四、二阶思维风险评估

| 潜在风险 | 二阶后果 | 缓解措施 |
| :--- | :--- | :--- |
| 历史行情初期样本不足（`market_bars` 刚采几天） | 样本太短导致 IS/OOS 统计无意义，无法有效跑 G2~G4 | P3 上线前，利用 HK 执行桥 `/rates`（单次最多 `5000` 根）一次性回补 `XAUUSD-ECN` 与 `NAS100.` 的最近 5000 根 `M15`/`H1`/`D1` 历史 K 线进 `market_bars` |
| 确定性回测引擎执行用户/AI 生成的 Python 代码存在逃逸风险 | 恶意或幻觉代码读写宿主机文件、探测内网端口 | 双重隔离：先做 **AST 白名单校验**，再丢进 **`--network=none` 断网临时 Docker 沙箱容器**跑完即毁 |
| `validator`（DeepSeek-Reasoner）再次陷入工具审批阻塞或 `reasoning_content` 400 错误 | `WF-06` 投委会卡死在 G3 | 严格沿用 P2 教训 + 蓝图注 2：`WF-06` 禁用交互式终端工具，两段式调用（先确定性引擎跑出对照指标，再单轮调用 `reasoner` 挑刺，不跑多轮 Tool Calling） |
| AI 研究员把同一个策略稍微改名刷无数次 OOS（隐形数据窥探） | OOS 被变相刷过拟合，实盘依然失效 | 在 `oos_eval_log` 记录总尝试次数 $N$，回测引擎强制计算 **Deflated Sharpe Ratio (DSR)** 对多重检验打折 |

---

## 五、分阶段可执行任务清单（Task List）

- [x] **Task 1（数据底座补齐与表扩展）**：
  - 编写 `01_init_p3_tables.sql`（创建 `research_queue`、`oos_eval_log` 并授权 `quant_app`）；
  - 编写一次性历史 K 线回补脚本 `02_backfill_historical_bars.py`，通过 NUC 中继从 HK 拉取双品种 `M15`/`H1`/`H4`/`D1` 各最多 `5000` 根历史 K 线补齐 `market_bars`；
  - 初始化 Gitea 策略仓库 `quant-strategies` 并开启 `main` 分支保护。
- [x] **Task 2（确定性回测引擎与 OOS 物理隔离服务）**：
  - 实现纯事件驱动回测核心引擎（严格 `T` 算信号 `T+1` 撮合、内置 `XAUUSD-ECN`/`NAS100.` 真实合约规格与成本、`Deflated Sharpe` 计算）；
  - 实现 **AST 静态安全/未来函数审计器** + **断网 Docker 沙箱执行器**；
  - 部署 NUC 宿主机只读回测 API 服务 `oos_backtest_service`（监听 `172.17.0.1:8702`，含 IS/OOS 物理隔离切分与 `oos_eval_log` 记账）。
- [x] **Task 3（Mac 研发规范与断网沙箱接入）**：
  - 为 Mac 端 `researcher` / `constructor` / `quantdev` 注入标准策略模板 `BaseStrategy` 与 Gitea PR 规范；
  - 配置 Mac 侧局部回测验证断网沙箱，确保 Mac 端本地仅可见 IS 区间数据。
- [x] **Task 4（上线 n8n 三条编排流水线）**：
  - `WF-09_mac_queue_dispatcher.json`（Mac 在线探测 + 队列异步派发）；
  - `WF-05_strategy_gate_fsm.json`（G0 → G4 状态机严格门禁校验与 `audit_log`）；
  - `WF-06_ic_committee_review.json`（`validator` → `risk` → `compliance` → `cio-advisor` 四方对抗评审 + 飞书人工 CIO 审批通知）。
- [x] **Task 5（金丝雀有毒策略拦截演练 — P3 必过验收）**：
  - 构造并投入 **3 个有毒金丝雀策略**：① 偷看 `shift(-1)` 未来函数；② 忽略点差/滑点或违背 `NAS100.` `0.1` 手数；③ IS 暴赚、OOS 暴亏的过拟合策略；
  - 验证 **100% 自动拦截并写入拒绝审计记录**。
- [x] **Task 6（基线策略贯通演练 & P3 结项）**：
  - 构造 1 个透明合理的 `XAUUSD-ECN` 基线策略（如波动率过滤双均线/海龟突破），完整走通 `G0 → G4`（含 Gitea PR、`validator` 文字盲复现、投委会四方评审与飞书推送）；
  - 输出 `P3_实施复盘与验收报告.md`。
