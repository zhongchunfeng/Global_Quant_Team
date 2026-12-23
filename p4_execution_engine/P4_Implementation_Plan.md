# P4 Implementation Plan 与任务拆解（Demo 受控下单 + L1/L2/L3 硬风控 + WF-03/WF-08 + 回测成本补齐）

> **状态**：✅ **已获人类 CIO 审批定稿（Approved · 2026-12-23）** — 4 项核心工程边界均按推荐默认拍板通过，已转入独立分支 `feat/p4-execution-engine` 细粒度 TDD 计划实施阶段（详单见 [2026-12-23-p4-execution-engine.md](../docs/superpowers/plans/2026-12-23-p4-execution-engine.md)）。
> **前置基线**：P0–P3.7 已合龙至本地 `main`，HK 只读执行桥（`:8700`）、NUC 签名中继（`:8701`）、OOS 确定性回测引擎（`:8702`）、P3.6 L0 全球宏观风险引擎 Global FRM V2（`:8703`）、AAIA 黑匣子与 P3.7 动态标的物选择模块（`WF-11`）已就位。
> **阶段目标**：
> 1. **先修尺子**：在确定性回测引擎（`engine_core.py` / `strategy_sdk.py`）补齐 **Swap 隔夜掉期（含三倍掉期日）** 与 **隔夜/周末跳空穿仓滑点** 成本建模，直接清偿 P3 投委会（`risk`）指出的回测失真债；
> 2. **再开闸门**：在严格物理锁死 `VTMarkets-Demo` 账号 **`1404139`** 且 **`trade_mode == 0`** 的前提下，开放 HK 受控下单与平仓通道；
> 3. **三层铁律**：落装 **L1（HK 本地毫秒级硬风控）+ L2（NUC 组合级硬风控）+ L3（券商端强制止损 + 补挂失败 3 秒强平）** 纵深防御；
> 4. **闭环编排**：上线 **`WF-03`（确定性信号执行）** 与 **`WF-08`（三向对账、TCA 归因与紧急 Kill Switch）**，全程零 LLM 进入交易热路径，所有动作写入不可篡改审计链。
>
> **P4 强制验收红线（缺一不可）**：
> - **物理防实盘**：模拟切换 `trade_mode != 0` 或 `login != 1404139` 时 100% 硬拒单（HTTP 403）并直连飞书告警；
> - **严格幂等**：同一 `intent_id` 并发/重放 10 次仅成交 1 笔，零双倍开仓；
> - **四大红蓝演练全绿**：① 补挂 SL 失败 3 秒市价强平；② L1 日损 -2% / 频控 / 禁交易窗 / 3 倍点差拦截；③ Kill Switch 一键冻结全平；④ NUC 失联触发 HK Dead-man Switch 保护；
> - **研究-实盘信号一致性 ≥ 99%**：同源策略在 Demo 连续运行期间，实际发单信号与回测引擎离线重放信号偏差 ≤ 1%，且 TCA 滑点/Swap 实测可量化回流。

---

## 一、P4 总体架构与零信任读写分离拓扑

### 1.1 为什么必须把“执行写通道”与 P2 只读中继（`:8701`）物理拆离？

现有 `nuc_bridge_relay.py`（`:8701`）面向 `n8n` 与 `quant_ops_console` 提供只读行情/心跳/诊断服务。如果直接把下单端点塞进 `:8701` 并共用 `RELAY_AUTH_TOKEN` 与 `BRIDGE_HMAC_SECRET`，将产生严重 CISA 权限扩散缺陷——**任何只读工作流或 Web 控制台凭据泄露都等同于获得下单权**。

**P4 采用读写物理分权架构**：
- **只读面不变**：`:8701`（`quant-bridge-relay.service`）继续只放行只读与重连白名单，绝不触碰任何交易指令；
- **执行写面独立**：新增 NUC 宿主机受控服务 **`quant-execution-engine.service`（`172.17.0.1:8704`，避让已由 Global FRM V2 实机占用的 `:8703`）**，独占 `EXEC_AUTH_TOKEN`（内网调用鉴权）与独立 HK 写签名密钥 `BRIDGE_EXEC_HMAC_SECRET`；
- **L0 全球风险前置联防**：`:8704` 在计算目标手数前强制读取 P3.6 Global FRM (`172.17.0.1:8703/api/v1/quant-team/risk-gate`，超时降级读 PG16 `global_risk_regime_history` 最新行），按对应资产桶乘数缩放仓位；当 `CRISIS` 触发全局停机时仅放行 `reduce_only` 平仓意图；
- **HK 端双密钥校验**：`mt5_bridge.py` 对只读路由验证 `BRIDGE_HMAC_SECRET`，对 `/exec/*` 写路由强制校验独立请求头 `X-Exec-Timestamp` + `X-Exec-Signature`（`BRIDGE_EXEC_HMAC_SECRET`，±60s 防重放）+ 来源 IP 白名单（`100.75.93.73`）。

```mermaid
flowchart TB
    subgraph NUC["NUC 控制面 (100.75.93.73 · 24×7 · 交易热路径零 LLM)"]
        GITEA[("Gitea :3001<br/>main 受保护分支<br/>仅 CIO 签字 G5 源码")]
        PG[("quant_ops (PG16)<br/>strategy / symbol_registry<br/>blackout_events / exec_intent<br/>execution_deals / portfolio_risk_state<br/>audit_log / agent_decision_log")]
        WF01["WF-01 v3<br/>收盘 K 线入库"]
        WF03["WF-03<br/>确定性信号执行流水线"]
        WF08["WF-08<br/>5min 三向对账 / TCA / Kill Switch"]
        SBX["断网只读 Docker 沙箱<br/>(复用 P3 strategy_sdk)"]
        EXEC["quant-execution-engine :8704<br/>同源信号评估 + L0/L2 组合风控<br/>+ 确定性 intent_id + 写签名"]
        CLI["02_kill_switch_cli.py<br/>人类 CIO 紧急熔断/解锁 CLI"]
    end

    subgraph HK["HK 执行面 (100.84.210.46 · 无 LLM · 锁死 Demo 1404139)"]
        BR["mt5_bridge.py :8700<br/>写端点独立验签 + 来源 IP 锁"]
        L1["L1 本地硬风控 10 项全检<br/>+ Dead-man Switch"]
        SQLITE[("bridge_exec.db (SQLite WAL)<br/>local_intents 严格幂等<br/>daily_risk_state / rate_log<br/>blackout & spread 本地缓存")]
        MT5["MT5 Terminal<br/>VTMarkets-Demo 1404139<br/>强制 trade_mode == 0"]
    end

    BROKER["券商交易服务器<br/>L3 服务器端强制 SL/TP"]
    FS["飞书告警群<br/>(NUC 常规 + HK 脱网直连保底)"]

    WF01 -->|"收盘 K 线落库后触发"| WF03
    WF03 -->|"Bearer EXEC_AUTH_TOKEN"| EXEC
    WF08 -->|"5min 对账 / Kill Switch"| EXEC
    CLI -->|"紧急熔断 / 解锁"| EXEC
    EXEC <--> PG
    EXEC -->|"拉取 G5 Commit 源码"| GITEA
    EXEC -->|"历史 K 线切片运行 on_bar"| SBX
    EXEC -->|"POST /exec/intent (HMAC写签名, TTL≤300s)"| BR
    BR --> L1 <--> SQLITE
    L1 -->|"仅当 10 项全过 + trade_mode=0"| MT5
    MT5 -->|"附带强制 SL + 3s 补挂强平守卫"| BROKER
    WF03 & WF08 --> FS
    L1 -.->|"失联 / 强平 / 实盘越界直连保底"| FS
```

---

## 二、核心工程设计决策（第一性原理 + CISA 合规）

### 2.1 先修尺子：回测引擎补齐 Swap 隔夜掉期与跳空成本建模

P3 投委会已明确指出：**不计 Swap 和跳空穿仓的回测，本质上是在奖励“扛隔夜单”和“赌周末不跳空”的脆弱策略**。在进入 Demo 模拟盘前，必须升级 `strategy_sdk.py`、`engine_core.py` 与 `oos_backtest_service.py`（严格保持向后兼容，旧 P3 策略源码无需修改即可运行）：

1. **合约规格扩展（无缝衔接 P3.7 `symbol_registry`）**：
   - `symbol_registry` 幂等新增 `swap_rollover3days INT NOT NULL DEFAULT 3`（MT5 原生三倍掉期日：`0=Sun..6=Sat`，默认 `3=Wednesday`），并从 HK `/symbols/catalog` 同步真实值；
   - `SymbolSpec` 新增带默认值的字段：`swap_long: float = 0.0`、`swap_short: float = 0.0`、`swap_mode: int = 0`、`swap_rollover3days: int = 3`；
   - `oos_backtest_service.py:fetch_symbol_spec` 同步读取以上 4 列注入沙箱。
2. **确定性 Swap 隔夜掉期结算模型**：
   - 配置日切时刻 `rollover_hour_utc`（默认 `21`，即 GMT+3/GMT+2 券商服务器 00:00 对应 UTC 21:00/22:00，支持按环境变量校准）；
   - 当持仓从前一根柱 `prev_bar.time` 跨过一个或多个日切边界到达 `bar.time` 时，逐个结算已跨越的交易日（跳过无结算的周六/周日），若该日星期数等于 `spec.swap_rollover3days`，乘数 `mult = 3`，否则 `mult = 1`；
   - 按 MT5 `swap_mode` 确定性换算单夜美元费用（正数为赚取、负数为扣除）：
     - `swap_mode == 0`（禁用）：`0.0`；
     - `swap_mode == 1`（Points 点数模式，常见于 FX / 黄金）：`swap_rate * val_per_point_per_lot * lots * mult`；
     - `swap_mode == 2`（Base/Account Currency 每手金额）：`swap_rate * lots * mult`；
     - `swap_mode in (5, 6)`（年化百分比利率，常见于股指 CFD 如 `NAS100.`）：`(bar.open * spec.trade_contract_size * lots) * (swap_rate / 100.0) / 360.0 * mult`；
     - 其他未知模式：记入告警并按保守惩罚折算（Fail-Closed，绝不静默归零）。
   - 累计掉期费实时计入持仓 `swap_accrued_usd` 与日终 `mtm_equity`，平仓时纳入 `net_usd`。
3. **隔夜/周末跳空穿仓与跳空滑点模型（Gap Protection）**：
   - **判定跳空**：当 `bar.time - prev_bar.time >= gap_time_threshold_sec`（默认 `>= 4 * expected_bar_interval` 或跨周末 `>= 12h`），或价格跳空 `abs(bar.open - prev_bar.close) > max(3 * bar.spread * spec.point, 0.003 * prev_bar.close)` 时，标记为跳空柱；
   - **真实穿仓止损成交价（终结回测作弊）**：
     - 多头持仓若 `bar.open <= pos["sl"]`：真实成交基价强制取 **`bar.open`**（不再幻想成交在 `pos["sl"]`），并额外叠加 `gap_slippage_multiplier`（默认 `2.0×`）滑点，记为 `reason = "stop_loss_gap"`；
     - 空头持仓若 `bar.open >= pos["sl"]`：真实成交基价强制取 **`bar.open`** 并叠加跳空滑点；
     - 止盈跳空保守处理：仅当 `bar.open` 跳过止盈位时按 `bar.open` 成交但仍全额扣点差与滑点，避免虚增跳空暴利。
   - **透明成本分账**：回测结果 JSON 新增 `spread_slippage_cost_usd`、`swap_cost_usd`、`gap_slippage_cost_usd`、`rollover_nights`、`gap_stop_count`，并同步计入 `total_cost_usd` 与 `cost_drag_ratio`。

---

### 2.2 双锁死物理防实盘与 HK 受控执行桥设计

为彻底杜绝“配置文件拷错 / MT5 登录切错账号导致误打实盘资金”的灾难性事故，HK 执行桥实施 **四重物理锁死**：

1. **开关锁**：`BRIDGE_EXECUTION_ENABLED` 必须显式为 `"true"`（默认 `"false"`，不配即只读）；
2. **账号锁**：`BRIDGE_ALLOWED_LOGIN` 必须显式配置（P4 锁定 `"1404139"`），每次写请求实时校验 `mt5.account_info().login == int(BRIDGE_ALLOWED_LOGIN)`；
3. **模式锁**：每次写请求实时校验 `mt5.account_info().trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO`（数值 `0`），**即便有人把 `BRIDGE_ALLOWED_LOGIN` 改成实盘号，`trade_mode != 0` 仍会在代码中硬拒单（HTTP 403）**；
4. **网络与密钥锁**：所有 `/exec/*` 端点强制校验独立写签名 `BRIDGE_EXEC_HMAC_SECRET`（时间戳偏差 `≤ 60s`）与客户端 IP 白名单（`BRIDGE_EXEC_ALLOWED_IPS="100.75.93.73"`）。

#### 跨境目标仓位意图协议（Target-Position Intent Protocol）

NUC 不下达“再买 0.02 手”这种有状态易重单的增量指令，而是发送**幂等、带有效期、声明最终目标仓位**的意图包：

```json
{
  "intent_id": "a9f3c1e8b4027d61e9045a12",
  "trace_id": "wf03-20261219-1000-001",
  "strategy_id": "xau_donchian_v2",
  "magic": 41001,
  "symbol": "XAUUSD-ECN",
  "action": "open",
  "target_direction": 1,
  "target_lots": 0.02,
  "sl_points": 250.0,
  "tp_points": 500.0,
  "max_slippage_points": 30,
  "reduce_only": false,
  "valid_until": 1797646200,
  "bar_time": 1797645900,
  "timeframe": "H1",
  "expected_price": 2650.40
}
```

- **确定性 `intent_id`**：`sha256(f"{strategy_id}:{magic}:{symbol}:{timeframe}:{bar_time}:{action}:{target_direction}:{target_lots}")[:24]`。同一根收盘 K 线触发的重试永远产生同一 `intent_id`。
- **HK 本地 SQLite（`bridge_exec.db`，WAL 模式）严格幂等流程**：
  1. 原子开启事务尝试 `INSERT INTO local_intents (intent_id, status='IN_FLIGHT', ...)`；
  2. 若命中主键冲突：
     - 状态为终态（`FILLED`/`PARTIAL`/`REJECTED`/`EXPIRED`/`EMERGENCY_CLOSED`）→ 直接原样返回历史结果（`idempotent_replay: true`），**绝不二次发单**；
     - 状态为 `IN_FLIGHT` → 返回 `HTTP 409 Conflict`（防并发竞态双开）；
  3. 仅当首次插入成功且通过 L1 全部 10 项校验后，才按 `delta = target_signed_lots - current_magic_symbol_signed_lots` 执行真实 `mt5.order_send`，并同步落盘 `mt5_retcode`、`order_ticket`、`position_ticket`、`exec_price`；
  4. **L3 止损 3 秒硬守卫**：凡新开仓或加仓成交后，立刻轮询 `mt5.positions_get(ticket=position_ticket)` 验证 `pos.sl > 0`。若 `pos.sl == 0`，最多发起 2 次 `TRADE_ACTION_SLTP` 补挂；**若总耗时超过 3.0 秒仍未成功挂上有效 SL，立即市价反向平仓**，状态记为 `EMERGENCY_CLOSED`，锁定该 `magic` 并由 HK 直连飞书发送 P0 告警。

---

### 2.3 L1 / L2 / L3 三层硬风控矩阵（动态标的物原生兼容）

严格沿用 [Hermes+n8n量化团队编排实施方案.md](file:///Users/spooner/Documents/Develop/Global_Quant_Team/Hermes+n8n量化团队编排实施方案.md) 定稿阈值（全部按**账户实时净值百分比**计算，同时全面适配 P3.6 L0 全球宏观风险总闸与 P3.7 `symbol_registry` 动态品种池，零硬编码品种名）：

| 层级 | 执行位置 | 控制项 | 定稿阈值 | 触发动作与解锁规则 |
| :--- | :--- | :--- | :--- | :--- |
| **L0 全球** | NUC FRM `:8703` → `:8704` | 6 大资产桶宏观风险总闸 | `NORMAL=1.0x / FRAGILE=0.8x / STRESS=0.5x / CRISIS=0.0x` | 实时按 `bucket_risk_gates` 缩放目标手数；`CRISIS` 或 `trading_halt_recommended=true` 时仅允许 `reduce_only` 平仓 |
| **L3 券商** | 券商服务器 + HK 3s 守卫 | 服务器端强制止损 | `sl_points > 0` 且 `≥ symbol.trade_stops_level` | 无有效 SL 拒单；成交后补挂失败 **3 秒内市价强平** + 锁 `magic` + 飞书 P0 |
| **L1 本地** | HK `mt5_bridge.py` | Demo 账号与模式双锁 | `trade_mode == 0` 且 `login == 1404139` | 任一不符立即 HTTP 403 拒单 + HK 直连飞书 P0 |
| **L1 本地** | HK `mt5_bridge.py` | Dead-man & 冻结态 | `Degraded (>180s)` / `Frozen (>900s)` | `Degraded` 仅允许 `reduce_only` 平仓；`Frozen` 禁一切开仓，须人工校验 `/admin/unfreeze` |
| **L1 本地** | HK `mt5_bridge.py` | 意图有效期 TTL | `now ≤ valid_until`（上限 300s） | 过期直接 `EXPIRED` 拒单，杜绝跨网延迟后的僵尸单 |
| **L1 本地** | HK `mt5_bridge.py` | 单笔最大风险反算 | **≤ 0.5% 实时净值** | HK 独立按实时 `equity` 与 `tick_value` 反算上限手数，超限拒单（不盲信 NUC） |
| **L1 本地** | HK `mt5_bridge.py` | 单策略单品种手数硬顶 | `≤ symbol_registry.max_lots_cap`（动态同步） | 物理封死代码 Bug 引起的重仓（如 `XAUUSD-ECN ≤ 0.10`, `NAS100. ≤ 0.50`） |
| **L1 本地** | HK `mt5_bridge.py` | 组合日内亏损熔断 | 预警 **-1.2%** / 硬限 **-2.0%** | 触及 -2.0% 立即置 `daily_loss_locked=true`、撤挂单、禁开新仓；**须人工解锁** |
| **L1 本地** | HK `mt5_bridge.py` | 最低保证金水平 | 预警 **500%** / 禁开仓 **< 300%** / 强减 **< 150%** | `< 300%` 禁开新仓；`< 150%` 守护线程按流动性降序强减 50% 仓位并直连飞书 |
| **L1 本地** | HK `mt5_bridge.py` | 动态点差熔断 | `> 3×` 同小时 30 日中位数（或品种硬上限，如 XAU `> 45 pts`） | 拒绝开新仓（允许平仓）；基线由 NUC 定期同步至 HK SQLite |
| **L1 本地** | HK `mt5_bridge.py` | 滑点容忍（Deviation） | 动态读取 `symbol_registry.default_slippage_points` | 随 `mt5.order_send` 透传至券商服务器直接拒单 |
| **L1 本地** | HK `mt5_bridge.py` | 报单频控防循环发疯 | 单 `magic` **≤ 3 笔/分钟**、**≤ 30 笔/日** | 超限立即锁定该 `magic` 并推飞书 P0 告警 |
| **L1 本地** | HK `mt5_bridge.py` | 禁交易窗口（结构+宏观） | 日切 `23:50~00:15`；周末收/开盘前后 `30m`；美股指数美东 `09:30±5m`；`blackout_events` 高危事件前后 `15m` | 窗口内**禁开新仓（允许平仓）**；结构窗口 HK 本地硬算，脱网照样生效 |
| **L2 组合** | NUC `:8704` | 策略准入与 CIO 签字门禁 | `strategy.stage = 'G5'` + 有效 `HITL_HUMAN` 签字 + `symbol.status IN ('paper_demo','live')` | 未过 G4 人类签字或品种仅 `research_only` 一律硬拦截 |
| **L2 组合** | NUC `:8704` | 组合最大回撤硬限 | 预警 **-4.0%** / 硬限 **-6.0%** | 触及 -6.0% 全局置 `FROZEN`，调用 HK Kill Switch 停开新仓并启动 G9 复盘 |
| **L2 组合** | NUC `:8704` | 单策略失效熔断 | 实盘回撤 `> 1.5×` 回测 MaxDD 或 **> 3.0% 净值** | 自动置该 `magic` 为 `PAUSED`，停止后续开仓意图下发并推飞书 P0 |
| **L2 组合** | NUC `:8704` | 跨品种同向共振敞口 | 同向宏观敞口总风险 **≤ 1.0% 净值**；组合总在场风险 **≤ 2.5% 净值** | 按 `blackout_tags` / 资产组实时聚合敞口，防止数据公布时多品种同时踩踏 |

> **关键设计说明（保证金强减顺序）**：当 `margin_level < 150%` 触发强减时，HK 按以下确定性规则挑选待减仓位：① 优先减当前**亏损最大且流动性最好**（点差占比最小）的持仓；② 单次减仓按 `volume_step` 向下取整约 50%（若剩余低于 `volume_min` 则整笔平仓）；③ 每次强减后等待 2s 重测 `margin_level`，避免一次性误杀全部仓位。

---

### 2.4 NUC `:8704` 同源信号引擎与 `WF-03` / `WF-08` 编排设计

#### 1. 同源信号生产（保证 ≥ 99% 一致性）
- **零重写原则**：P4 严禁为模拟盘单独重写一套策略代码。`:8704` 直接从 NUC Gitea `:3001` `quant-strategies` 的受保护 `main` 分支拉取该策略在 `gate_artifact` 记录的已审批 `git_commit` 源码（并核验源码 SHA256 与 G4 审批记录一致，防止篡改）；
- **复用断网沙箱**：拉取 `quant_ops.market_bars` 中该品种/周期最近 `N` 根**已收盘** K 线（严格过滤未收盘当前柱），连同 `SymbolSpec` 与 PIT `GlobalRiskState` 喂给与 P3/P3.6 完全相同的只读断网 Docker 容器运行 `strategy.on_bar(history, spec)`；
- **执行链路**：`Signal` → L0 全球风险缩放 + L2 组合风控检查 + 仓位换算 → 确定性 `intent_id` 写入 `exec_intent` → 签名发往 HK `POST /exec/intent` → 回写 `exec_intent` + 写入 `audit_log` + 写入 `agent_decision_log`（`defense_line='OPS_EXEC'`, `evidence_tier='TIER_3_SYSTEM_LOG'`）。

#### 2. `WF-03_signal_execution_pipeline.json`（确定性信号执行工作流）
- **触发方式**：支持 **Schedule（每 15 分钟收盘后 +20 秒，确保 `WF-01 v3` 已落库最新 K 线）** + **受鉴权 Webhook（`wf03/run-cycle`，供 `WF-01 v3` 收尾链式触发或演练手动触发）**；
- **执行步骤**：
  1. 校验系统全局风控态（非 `FROZEN`）与最新心跳健康（距今 `< 120s`）；
  2. 调用 `:8704/exec/sync-risk-context` 同步 `symbol_registry` / `symbol_microstructure` / 未来 24h `blackout_events` 至 HK；
  3. 从 `quant_ops.strategy` 查询所有 `stage = 'G5'` 且未处于 `PAUSED/FROZEN` 的策略，逐策略调用 `:8704/exec/evaluate-and-dispatch`；
  4. 所有结果通过 **Hex Guard**（`decode($N, 'hex')`）记入审计表；仅当发生**真实开/平仓、风控拒单、紧急强平或执行报错**时推飞书卡片（无信号静默不刷屏）。

#### 3. `WF-08_execution_reconcile_and_killswitch.json`（三向对账 + TCA + Kill Switch）
- **双通道设计**：
  - **定时通道（每 5 分钟）**：调用 `:8704/exec/reconcile`：
    1. 拉取 HK 实时持仓与新增成交（`GET /exec/deals`），幂等写入只追加表 `execution_deals` 并计算实时 **Arrival Slippage（实际成交价 vs 信号期望价）** 与累计 **Swap**；
    2. **三向对账**：比对 ① PG 预期净持仓（按 `magic + symbol` 聚合）vs ② HK MT5 实际持仓 vs ③ 持仓 SL 完整性；
    3. 发现以下 4 类异常立即写 `reconcile_audit` + 推飞书 P0 告警（带 15 分钟同类冷却防风暴）：
       - **裸奔持仓（`pos.sl == 0`）**：自动呼叫 HK 触发 SL 补挂/3 秒强平守卫；
       - **孤儿持仓**（MT5 有持仓但 DB 无对应 `G5` 策略或手数不符）；
       - **悬空意图**（`exec_intent.status = 'sent'` 超过 120s 未收到回执 → 主动查询 HK `GET /exec/intent/{id}` 收敛终态）；
       - **L2 回撤越线**（更新 `portfolio_risk_state`，触及组合 `-6.0%` 或单策略失效阈值时自动冻结）。
  - **Webhook 通道（`wf08/kill-switch`，带强 Header Token 鉴权）**：
    - 接收人工紧急指令（`scope: magic|symbol|all`, `mode: freeze_only|flatten_and_freeze`, `reason`, `operator`）；
    - 转发 `:8704/exec/kill-switch` → HK `POST /exec/kill-switch` → 写入不可篡改 `audit_log` + `agent_decision_log (defense_line='HITL_HUMAN')` → 飞书 P0 广播结果。

---

## 三、数据库与本地状态表结构扩展（全部幂等 + CISA 最小特权）

### 3.1 NUC PostgreSQL (`quant_ops`) — `p4_execution_engine/01_init_p4_tables.sql`

| 表名 | 变更类型 | 核心列与约束 | CISA 权限边界 (`quant_app`) |
| :--- | :--- | :--- | :--- |
| `symbol_registry` | `ALTER TABLE` 幂等扩展 | 新增 `swap_rollover3days INT NOT NULL DEFAULT 3` | `SELECT, INSERT, UPDATE`（禁 `DELETE/TRUNCATE`） |
| `exec_intent` | `ALTER TABLE` 幂等扩展 | 补齐 `magic`, `symbol`, `timeframe`, `bar_time`, `action`, `target_direction`, `target_lots`, `sl_points`, `tp_points`, `expected_price`, `valid_until`, `trace_id`, `l2_check JSONB`, `l1_check JSONB`, `reconciled_at`, `updated_at`；`status` CHECK 覆盖 `pending/sent/filled/partial/rejected/expired/reconcile_mismatch/emergency_closed` | `SELECT, INSERT, UPDATE`（显式 `REVOKE DELETE, TRUNCATE`） |
| `execution_deals` | `CREATE TABLE IF NOT EXISTS` | `deal_ticket BIGINT PRIMARY KEY`, `order_ticket BIGINT`, `position_ticket BIGINT`, `intent_id TEXT`, `strategy_id TEXT`, `magic INT`, `symbol TEXT`, `side TEXT`, `entry_type TEXT`, `volume NUMERIC`, `expected_price NUMERIC`, `exec_price NUMERIC`, `slippage_points NUMERIC`, `commission NUMERIC`, `swap NUMERIC`, `profit NUMERIC`, `deal_time TIMESTAMPTZ`, `ingested_at TIMESTAMPTZ` | **只追加**：`SELECT, INSERT`；显式 `REVOKE UPDATE, DELETE, TRUNCATE` |
| `portfolio_risk_state` | `CREATE TABLE IF NOT EXISTS` | `scope_key TEXT PRIMARY KEY`（`PORTFOLIO` / `MAGIC:<id>`）, `hwm_equity NUMERIC`, `day_start_equity NUMERIC`, `day_anchor_date DATE`, `current_dd_pct NUMERIC`, `status TEXT CHECK (IN ('ACTIVE','WARN','PAUSED','FROZEN'))`, `reason TEXT`, `updated_at TIMESTAMPTZ` | `SELECT, INSERT, UPDATE`（显式 `REVOKE DELETE, TRUNCATE`） |
| `reconcile_audit` | `CREATE TABLE IF NOT EXISTS` | `reconcile_id TEXT PRIMARY KEY`, `ts TIMESTAMPTZ`, `drift_count INT`, `naked_sl_count INT`, `orphan_count INT`, `drift_detail JSONB`, `auto_action TEXT`, `resolved BOOLEAN` | `SELECT, INSERT, UPDATE`（显式 `REVOKE DELETE, TRUNCATE`） |

### 3.2 HK 本地 SQLite（`bridge_exec.db`，WAL 模式 + `chmod 600`）

- `local_intents`：本地主键幂等表（`intent_id PRIMARY KEY`, `status`, `payload_json`, `result_json`, `mt5_retcode`, `order_ticket`, `position_ticket`, `created_at`, `updated_at`）；
- `daily_risk_state`：当日服务器日切期初净值、`daily_loss_locked`、`locked_reason`、`updated_at`；
- `magic_locks`：因频控超限或补挂 SL 失败被锁定的 `magic` 清单；
- `order_rate_log`：近 24 小时报单时间戳（支撑 `≤3/min`、`≤30/day` 滑动窗口）；
- `risk_context_cache`：NUC 下发的 `symbol_limits`、`spread_baselines`、`blackout_events` 只读本地副本（保证脱网或 NUC 短暂抖动时 L1 照常生效）。

---

## 四、二阶思维风险评估（Failure Modes & Second-Order Risks）

| 潜在风险场景 | 二阶连锁后果 | 确定性硬缓解措施 |
| :--- | :--- | :--- |
| **网络超时导致“HK 已成交、NUC 未收到回执”** | 若 NUC 重试生成新单号，将造成双倍仓位甚至爆仓 | ① 确定性 `intent_id`（绑定 `strategy+bar_time+target`）；② HK 本地 SQLite 先落 `IN_FLIGHT` 再发单，重放直接返原结果；③ `WF-08` 5 分钟内主动查 `/exec/intent/{id}` 收敛悬空状态 |
| **市价成交后 MT5 拒挂 SL（如价格瞬跳越过 `stops_level`）** | 持仓裸奔无止损，遇黑天鹅事件击穿日损甚至爆仓 | HK 成交后立即验证 `pos.sl > 0`，补挂 2 次仍失败且耗时达 **3 秒**即自动市价强平 + 锁 `magic` + 飞书 P0；`WF-08` 每 5 分钟二次全仓复查裸奔单 |
| **误将实盘 MT5 账号登录至 HK 终端或环境变量被误改** | 未经 G6 审批的测试策略直接操作真金白银 | 四重物理锁死：`BRIDGE_EXECUTION_ENABLED` + `BRIDGE_ALLOWED_LOGIN=1404139` + 实时 `mt5.account_info().trade_mode == 0` 强断言 + 独立写签名密钥，代码层绝无绕过开关 |
| **回测与实盘信号不一致（K 线未收盘/时区错位/代码漂移）** | Demo 表现与 G3 回测脱节，无法判断是策略失效还是工程 Bug | ① `:8704` 强制从 Gitea `main` 拉取审批通过的 `git_commit` 并验 SHA256，复用 P3/P3.6 同一套断网沙箱与 `strategy_sdk`；② 严格过滤未收盘 K 线（`bar_time + interval <= now`）；③ P4 验收强制跑离线重放 vs 实盘信号比对（门槛 ≥ 99%） |
| **跨周末或重大消息跳空直接击穿止损** | 回测虚高误放行脆性策略；实盘单笔亏损突破 0.5% | ① 回测引擎已补齐跳空穿仓价（取 `bar.open` + 2× 滑点）与 Swap 掉期成本；② L1 禁交易窗覆盖周末收/开盘前后 30m 与宏观事件前后 15m；③ L1 日损 -2% 硬熔断兜底 |
| **MT5 `swap_mode` 在不同品种口径差异（如黄金点数 vs 股指年化利率）** | 回测 Swap 估算偏离实盘扣费 | ① 实机部署前由诊断脚本采集活跃池全品种 `swap_long/short/mode/rollover3days`；② P4 Demo 运行期由 `WF-08` 采集 `execution_deals.swap` 实测值与回测模型逐夜对账校准 |
| **多策略并发写 `exec_intent` 与 `portfolio_risk_state` 产生竞态** | 两条策略同时通过 L2 敞口校验，合计超 1.0% 共振上限 | `:8704` 在 L2 敞口核算与落库阶段统一使用 `pg_advisory_xact_lock(9041003)` 串行化提交，杜绝并发穿透 |
| **HK 端 `margin_level < 150%` 强减与 `WF-03` 开仓指令撞车** | 一边强减、一边继续开新仓形成死循环 | `margin_level < 300%` 时 HK L1 立即拒绝所有非 `reduce_only` 意图；触发 `< 150%` 强减后自动切换 `Degraded/Frozen` 阻断新开仓并直连飞书 |
| **单 `magic` 被锁或 `WF-03` 异常触发告警风暴** | 飞书群被刷屏导致真正 P0 事故被淹没 | 沿用 P1.1/P2 工程铁律：同类型非致死告警内置 15~30 分钟冷却，P0 级（强平、Kill Switch、实盘越界、Dead-man）立即直推 |

---

## 五、分阶段可执行任务清单（Task List · TDD 驱动）

所有任务在获批后均在独立特性分支 `feat/p4-execution-engine` 上按 **先写失败测试（RED）→ 实现（GREEN）→ 静态与安全复核** 推进：

- [ ] **Task 1（回测引擎 Swap 隔夜掉期与跳空成本升级）**：
  - 扩展 `p3_research_pipeline/backtest_engine/strategy_sdk.py`、`engine_core.py`、`oos_backtest_service.py`；
  - 实现日切跨夜检测、三倍掉期日（`swap_rollover3days`）、多 `swap_mode` 折算与跳空穿仓止损（`bar.open` + 跳空滑点），输出拆分成本账单；
  - 编写单元测试覆盖黄金/股指 Swap 结算、周三 3 倍掉期、周一跳空穿仓止损及 P3 旧策略向后兼容。
- [ ] **Task 2（P4 数据库幂等 DDL 与 CISA 最小特权）**：
  - 编写 `p4_execution_engine/01_init_p4_tables.sql` 与 `01_run_p4_db_init.sh`（含 `set -euo pipefail`）；
  - 扩展 `symbol_registry`、`exec_intent`，新建 `execution_deals`（只追加）、`portfolio_risk_state`、`reconcile_audit`；
  - 编写 Schema 与权限单测（验证 `quant_app` 无法 `UPDATE/DELETE/TRUNCATE execution_deals`，无法 `DELETE/TRUNCATE exec_intent`）。
- [ ] **Task 3（HK 执行桥受控下单 + SQLite 严格幂等 + L1/L3 硬风控）**：
  - 新增 `p1_hk_bridge/exec_risk_guard.py`（SQLite WAL 幂等账本 + 10 项 L1 硬风控 + 结构/宏观禁交易窗 + 报单频控 + 日损锁 + `<150%` 强减逻辑）；
  - 升级 `p1_hk_bridge/mt5_bridge.py`：接入独立写签名鉴权、来源 IP 锁、`trade_mode=0 && login=1404139` 双锁死、`/exec/intent`、`/exec/intent/{id}`、`/exec/sync-risk-context`、`/exec/kill-switch`、`/exec/deals` 与 L3 补挂 SL 3 秒强平守卫；
  - 编写完整单测（Mock MT5 覆盖全部 10 项 L1 拦截、实盘越界 403、并发幂等重放、补挂 SL 失败 3 秒强平）。
- [ ] **Task 4（NUC L0/L2 组合风控与同源信号执行引擎 `:8704`）**：
  - 编写 `p4_execution_engine/nuc_execution_engine.py` 与 `install_execution_engine.sh`（`systemd` 绑定 `172.17.0.1:8704`，避让 `:8703` Global FRM）；
  - 实现 Gitea `main` 受保护源码拉取 + SHA256 核验 + 断网沙箱同源 `on_bar` 评估 + L0 全球风险总闸（读取 `:8703`）+ L2 四大风控闸门（G5/CIO 签字门禁、组合 -6% 回撤、单策略 1.5×/3% 失效熔断、1.0% 共振敞口）+ `pg_advisory_xact_lock` + HK 写签名调用 + 三向对账引擎；
  - 编写单测覆盖 L2 全闸门、并发锁、确定性 `intent_id` 与对账漂移检测。
- [ ] **Task 5（n8n `WF-03` 与 `WF-08` 工作流上线）**：
  - 编写 `p4_execution_engine/n8n_workflows/WF-03_signal_execution_pipeline.json` 与 `WF-08_execution_reconcile_and_killswitch.json`（零 LLM 热路径、Hex Guard 安全落库、AAIA 黑匣子留痕、飞书回执与 P0 告警）；
  - 编写工作流结构、鉴权与 Hex Guard 合规单测。
- [ ] **Task 6（人类 CIO 紧急运维 CLI + Web 控制台只读集成）**：
  - 编写 `p4_execution_engine/02_kill_switch_cli.py`（一键冻结/全平、解除日损锁/解冻、查看实盘持仓与漂移）；
  - 最小化扩展 `web_console` 只读展示 P4 执行意图、实时持仓与风控状态（严格维持零写权限与零 `EXEC_AUTH_TOKEN` 泄露原则）。
- [ ] **Task 7（P4 四大红蓝演练套件 + 信号一致性校验）**：
  - 编写 `p4_execution_engine/03_p4_drill_suite.py`（支持本地模拟验收与实机 Demo `1404139` 安全演练）；
  - 演练并留痕：① 实盘模式拦截；② 幂等重放；③ 补挂 SL 失败 3 秒强平；④ Kill Switch + Dead-man 失联；⑤ 离线重放 vs 实盘信号 ≥ 99% 一致性校验。
- [ ] **Task 8（部署与验收手册 + 全景总览更新 + 独立安全终审）**：
  - 产出 `p4_execution_engine/README_P4_部署与验收手册.md`，同步更新 [README.md](file:///Users/spooner/Documents/Develop/Global_Quant_Team/README.md) 与 [Quant_Team_系统全景架构与P0-P3里程碑总览.md](file:///Users/spooner/Documents/Develop/Global_Quant_Team/Quant_Team_系统全景架构与P0-P3里程碑总览.md)；
  - 运行独立 `tokless-reviewer` 全分支 CISA 安全与代码终审。

---

## 六、人类 CIO 最终拍板决议（Approved · 2026-12-23）

以下 4 项工程边界已获人类 CIO 全部按推荐方案拍板锁定，并补充 3 项代码核验衔接项：

1. **执行通道隔离（读写分权）**：✅ **已定稿** — 新增独立 NUC 宿主机服务 `quant-execution-engine.service`（`172.17.0.1:8704`，避让 Global FRM `:8703`）+ 独立写签名密钥 `BRIDGE_EXEC_HMAC_SECRET`，与只读中继 `:8701` 物理拆离。
2. **L2 组合最大回撤 -6.0% 触发时的默认动作**：✅ **已定稿** — 默认执行 **`freeze_only`**（撤挂单 + 禁开新仓 + 保留带 L3 止损的现有持仓 + 飞书 P0 触发 G9 复盘）；仅当人工显式触发 Kill Switch `flatten_and_freeze` 时才一键市价全平。
3. **HK 端 `margin_level < 150%` 强减策略**：✅ **已定稿** — 启用自动按流动性优先强减 50% 仓位 + 2s 重测 + 锁定防新开 + HK 直连飞书 P0 告警。
4. **P4 首批放行进入 `G5` Demo 模拟盘的策略范围**：✅ **已定稿** — Task 1 补齐 Swap/跳空后重跑基线 `G2 → G3 → G4`，经 `02_record_cio_signoff.py --promote-g5` 明确签字后，先放行 **1 个 `XAUUSD-ECN H1` 策略**连续运行 1~2 周收集真实滑点与掉期 TCA 数据。
5. **现行代码核验衔接补丁（自动并入 Task 2 / Task 3 / Task 4）**：
   - `symbol_microstructure` 滚动保鲜：`:8704/exec/sync-risk-context` 定期按近 30 日 M15 `market_bars` 刷新点差基线，空基线品种退化到保守点差硬上限；
   - `exec_intent.status` CHECK 约束平滑迁移：`01_init_p4_tables.sql` 先幂等替换 P0 原 5 状态约束，扩展为 8 状态；
   - `scripts/sync_to_nuc.sh` 纳入 `p4_execution_engine` 目录同步。
