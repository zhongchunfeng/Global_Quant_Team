# P4 Demo 受控执行引擎与回测成本补齐 实施计划

> **面向执行者**：遵循 `superpowers:subagent-driven-development`（推荐）或 `superpowers:executing-plans` 按任务逐项推进；全程采用红绿 TDD（先写失败测试 → 实现最小代码 → 验绿 → 频繁小提交），全部步骤使用复选框（`- [ ]`）追踪。

**目标（Goal）**：在不触碰任何实盘资金的前提下，先补齐确定性回测引擎的 Swap 隔夜掉期与跳空穿仓成本建模，再落装读写物理分离的 NUC `:8704` 同源信号执行引擎、HK 物理锁死 Demo (`1404139`, `trade_mode=0`) 的 SQLite 幂等受控写通道、L0/L1/L2/L3 四层硬风控、`WF-03` / `WF-08` 确定性工作流、CIO 紧急熔断 CLI、Web 只读监控及四大红蓝演练套件。

**架构（Architecture）**：维持 `:8701` 只读中继零交易权限，在 NUC 新增独立服务 `quant-execution-engine.service`（`172.17.0.1:8704`，避让 Global FRM `:8703`）独占 `EXEC_AUTH_TOKEN` 与独立写签名 `BRIDGE_EXEC_HMAC_SECRET`；策略评估直接拉取 Gitea `main` 已签字 `git_commit` 并复用断网沙箱 `strategy_sdk` 保障 ≥99% 信号一致；HK 执行桥以四重物理锁死（开关锁 + 独立写签名/±60s + 来源 IP 白名单 + `trade_mode==0 && login==1404139`）+ SQLite WAL 主键幂等账本 + L1 10 项硬风控 + L3 3 秒止损补挂/强平守卫承接目标仓位意图。

**技术栈（Tech Stack）**：Python 3.12+（强 Type Hints、PEP 8，核心测试仅用 `unittest` 标准库零外部依赖）、FastAPI / Pydantic（HK 执行桥）、SQLite WAL（HK 本地幂等与风控状态）、PostgreSQL 16（`quant_ops` 最小特权 `quant_app`）、Docker 只读断网沙箱、n8n JSON 工作流（Hex Guard）、Bash（`set -euo pipefail`）。

**规格基准（Spec）**：[P4_Implementation_Plan.md](file:///Users/spooner/Documents/Develop/Global_Quant_Team/p4_execution_engine/P4_Implementation_Plan.md)（2026-12-23 人类 CIO 审批定稿版）。

## 全局硬约束（Global Constraints）

- **零实盘风险硬红线**：HK `/exec/*` 必须同时满足 `BRIDGE_EXECUTION_ENABLED == "true"`（默认 `"false"`）、`mt5.account_info().login == int(BRIDGE_ALLOWED_LOGIN)`（锁定 `1404139`）、`mt5.account_info().trade_mode == 0`（`ACCOUNT_TRADE_MODE_DEMO`），任一不符立即 `HTTP 403` 拒单并直连飞书告警。
- **读写物理分权**：`:8701` 禁止暴露任何写端点；`:8704` 独占 `EXEC_AUTH_TOKEN` 与 `BRIDGE_EXEC_HMAC_SECRET`（时间戳偏差 `≤ 60s`）；`web_console` 保持 100% 只读且严禁注入 `EXEC_AUTH_TOKEN` 或 `BRIDGE_EXEC_HMAC_SECRET`。
- **端口与目录契约**：避让 Global FRM `:8703`，P4 执行引擎固定监听 `172.17.0.1:8704`；严禁重命名 `p0_setup` / `p1_hk_bridge` / `p3_research_pipeline` / `p3_5_aaia_blackbox` / `p3_6_global_risk_layer`；`scripts/sync_to_nuc.sh` 增量加入 `p4_execution_engine`。
- **交易热路径零 LLM**：`WF-03`、`WF-08`、`:8704`、`mt5_bridge.py` 全程禁止调用任何 LLM 网关，100% 确定性 Python 与 SQL。
- **CIO 已拍板默认策略**：L2 组合最大回撤 `-6.0%` 默认动作固定为 `freeze_only`（仅人工 Kill Switch `flatten_and_freeze` 才一键全平）；HK `margin_level < 150%` 启用自动按流动性降序强减 50% 仓位 + 2s 重测 + 锁定防新开；首批 G5 策略范围为 1 个重跑通关的 `XAUUSD-ECN H1` 策略。
- **CISA 合规与代码质量**：严禁硬编码密钥；所有 Shell 脚本包含 `set -euo pipefail`；SQL 全部幂等；`execution_deals` 对 `quant_app` 严格只追加（`REVOKE UPDATE, DELETE, TRUNCATE`）；`exec_intent` / `portfolio_risk_state` / `reconcile_audit` 显式 `REVOKE DELETE, TRUNCATE`；Python 强制 Type Hints 且单函数逻辑深度 ≤ 3 层；所有交付文档同步归档至 `/Users/spooner/Library/Mobile Documents/iCloud~md~obsidian/Documents/SecondBrain/07-public/Antigravity Projects/Quant_Team_Blueprint/`。

## 审查焦点（Review Focus — 隐性失效模式与必测防线）

1. **跨周末与周三三倍掉期日边界**：持仓跨越周五收盘到周一开盘时，不得把周六/周日多算为掉期夜，跨周三日切必须乘 `3x`，未知 `swap_mode` 必须 Fail-Closed 走保守惩罚而非静默归零（由 **Task 1** 测试钉死）。
2. **并发重放竞态与 L3 止损补挂失败 3 秒强平**：同一 `intent_id` 处于 `IN_FLIGHT` 时并发重放必须返 `HTTP 409`（绝不双开）；新开/加仓成交后若 `pos.sl == 0` 且 2 次 `TRADE_ACTION_SLTP` 补挂均失败或总耗时达 `3.0s`，必须立即市价反向强平、记为 `EMERGENCY_CLOSED`、锁定该 `magic` 并直连飞书 P0（由 **Task 3** 测试钉死）。
3. **反手信号在冻结/黑窗/危机态下的 `reduce_only` 边界**：持有多单时收到空单反手信号，若处于 `Degraded`/`Frozen`/`CRISIS`/禁交易窗/日损锁，必须严禁反手开新仓；而纯平仓（`reduce_only=true, target_lots=0`）必须无条件放行逃生（由 **Task 3 & Task 4** 测试钉死）。
4. **未收盘 K 线防泄露与 Gitea 源码防篡改**：`market_bars` 末柱若满足 `bar_time + interval_sec > now` 必须剔除；若 Gitea `main` 拉取源码 SHA256 与 G4 `gate_artifact` 不符、或策略 `stage != 'G5'`、或缺少 `HITL_HUMAN` 签字、或品种仍为 `research_only`，必须零发单拦截（由 **Task 4** 测试钉死）。
5. **空点差基线 Fail-Safe 与多策略并发共振锁**：新增品种在 `symbol_microstructure` 暂无 30 日记录时，L1 点差熔断不得除零或绕过，必须回退到保守硬上限；多策略同时评估 L2 敞口必须经 `pg_advisory_xact_lock(9041003)` 串行化以防突破 `1.0%` 同向共振上限（由 **Task 3 & Task 4** 测试钉死）。

---

## 文件职责映射（File Map）

| 文件路径 | 动作 | 核心职责 |
| :--- | :---: | :--- |
| `p3_research_pipeline/backtest_engine/strategy_sdk.py` | 修改 | `SymbolSpec` 增量补齐 `swap_long/swap_short/swap_mode/swap_rollover3days` |
| `p3_research_pipeline/backtest_engine/engine_core.py` | 修改 | 确定性 Swap 跨夜/3 倍掉期结算、跳空穿仓 `bar.open` + 2× 滑点与成本分账 |
| `p3_research_pipeline/backtest_engine/oos_backtest_service.py` | 修改 | `fetch_symbol_spec` 补查 4 列 Swap 元数据并保持旧库向后兼容 |
| `p4_execution_engine/01_init_p4_tables.sql` | 新建 | P4 全幂等 DDL + `exec_intent` 约束平滑迁移 + `execution_deals` 只追加权限 |
| `p4_execution_engine/01_run_p4_db_init.sh` | 新建 | P4 幂等落库 + CISA 权限红线实测验证脚本 |
| `scripts/sync_to_nuc.sh` | 修改 | 将 `p4_execution_engine` 纳入 Mac → NUC 幂等同步清单 |
| `p1_hk_bridge/exec_risk_guard.py` | 新建 | SQLite WAL 幂等账本 + L1 10 项硬风控 + 结构/宏观禁交窗 + `<150%` 强减计算 |
| `p1_hk_bridge/mt5_bridge.py` | 修改 | 四重物理防实盘锁死、写路由 `/exec/*`、L3 3 秒止损补挂强平守卫、强减联动 |
| `p1_hk_bridge/start_bridge.ps1` | 修改 | 透传只读默认配置，确保未显式开启时写通道保持关闭 |
| `p4_execution_engine/eval_latest_signal.py` | 新建 | 断网沙箱同源单次收盘信号评估入口（复用 `strategy_sdk` + L0 时间线） |
| `p4_execution_engine/nuc_execution_engine.py` | 新建 | NUC `:8704` 独立写服务（Gitea SHA256 + L0/L2 风控 + 写签名发单 + 三向对账） |
| `p4_execution_engine/install_execution_engine.sh` | 新建 | NUC `quant-execution-engine.service` 幂等部署脚本 |
| `p4_execution_engine/n8n_workflows/WF-03_signal_execution_pipeline.json` | 新建 | 零 LLM 确定性信号执行工作流（Schedule + Webhook + Hex Guard） |
| `p4_execution_engine/n8n_workflows/WF-08_execution_reconcile_and_killswitch.json` | 新建 | 5 分钟三向对账/TCA + 人工紧急 Kill Switch Webhook 工作流 |
| `p4_execution_engine/02_kill_switch_cli.py` | 新建 | 人类 CIO 紧急冻结/全平/解锁/巡检 CLI（写入 `HITL_HUMAN` 黑匣子） |
| `p3_5_aaia_blackbox/web_console/app/db_client.py` | 修改 | 新增纯只读 `fetch_p4_execution_summary`（缺表优雅降级） |
| `p3_5_aaia_blackbox/web_console/app/main.py` | 修改 | 新增 `GET /api/execution/summary` 只读端点（零写权、零密钥暴露） |
| `p3_5_aaia_blackbox/web_console/app/static/{index.html,app.js,styles.css}` | 修改 | 指挥中心增加最小化 P4 只读执行/对账状态视图 |
| `p4_execution_engine/03_p4_drill_suite.py` | 新建 | 四大红蓝演练套件 + 离线重放 vs 实盘信号 ≥99% 一致性校验器 |
| `p4_execution_engine/README_P4_部署与验收手册.md` | 新建 | Mac/NUC/HK 实机部署、首个 `XAUUSD-ECN H1` 放行 SOP 与红蓝演练验收手册 |
| `tests/p4_execution/test_*.py` | 新建 | P4 端到端单元测试与离线演练回归套件（纯标准库 `unittest`） |

---

### Task 1: 回测引擎补齐 Swap 隔夜掉期与跳空穿仓成本建模（先修尺子）

**Files:**
- Modify: `p3_research_pipeline/backtest_engine/strategy_sdk.py:30-46`
- Modify: `p3_research_pipeline/backtest_engine/engine_core.py:188-450`
- Modify: `p3_research_pipeline/backtest_engine/oos_backtest_service.py:106-123`
- Test: `tests/p4_execution/__init__.py`
- Test: `tests/p4_execution/test_backtest_swap_and_gap.py`

**Interfaces:**
- Consumes: `strategy_sdk.Bar`, `strategy_sdk.SymbolSpec`, `engine_core.run_backtest(payload)`
- Produces:
  - `SymbolSpec(..., swap_long: float = 0.0, swap_short: float = 0.0, swap_mode: int = 0, swap_rollover3days: int = 3)`
  - `engine_core.compute_rollover_multipliers(prev_ts: int, cur_ts: int, rollover_hour_utc: int, rollover3days: int) -> tuple[int, int]`（返回 `(nights_count, effective_multiplier_sum)`）
  - `engine_core.calc_swap_usd(direction: int, lots: float, bar_open: float, spec: SymbolSpec, multiplier: int) -> tuple[float, bool]`（返回 `(swap_usd, unknown_mode_fallback)`）
  - `engine_core.is_gap_bar(prev_bar: Bar, cur_bar: Bar, expected_interval_sec: int, spec: SymbolSpec) -> bool`
  - `run_backtest` 返回 JSON 新增：`spread_slippage_cost_usd`、`swap_cost_usd`、`gap_slippage_cost_usd`、`rollover_nights`、`gap_stop_count`（`total_cost_usd = spread_slippage_cost_usd + gap_slippage_cost_usd - swap_net_usd` 或清晰区分净掉期成本，确保 `final_equity == initial_equity + gross_profit - total_cost_usd` 严格守恒）。

- [ ] **Step 1: 创建特性分支并编写 Task 1 失败测试**

在仓库根目录执行 `git checkout -b feat/p4-execution-engine`，创建 `tests/p4_execution/__init__.py` 与 `tests/p4_execution/test_backtest_swap_and_gap.py`，覆盖以下断言：
```python
class TestBacktestSwapAndGap(unittest.TestCase):
    def test_rollover_skips_weekend_and_applies_wednesday_triple(self) -> None: ...
    def test_swap_mode_points_and_interest_and_unknown_fail_closed(self) -> None: ...
    def test_gap_stop_loss_fills_at_bar_open_with_2x_slippage(self) -> None: ...
    def test_equity_accounting_identity_with_swap_and_gap(self) -> None: ...
    def test_legacy_symbol_spec_without_swap_fields_remains_compatible(self) -> None: ...
    def test_fetch_symbol_spec_sql_selects_swap_columns(self) -> None: ...
```
（其中跨周末用例：周五 UTC 20:00 → 周一 UTC 01:00 仅计 1 个周五日切 `mult=1`；周三 UTC 20:00 → 周四 UTC 01:00 计 `mult=3`；未知 `swap_mode=99` 返回负向保守惩罚且 `unknown_mode_fallback=True`；多头止损 2600.0 遇周一开盘跳空 `bar.open=2580.0` 时成交基价强制为 `2580.0` 并加 2× 滑点，交易记录 `reason=="stop_loss_gap"`，`gap_stop_count >= 1`。）

- [ ] **Step 2: 运行单测确认 RED 失败**

Run: `python3 -m unittest tests/p4_execution/test_backtest_swap_and_gap.py -v`
Expected: FAIL（`compute_rollover_multipliers` 不存在或 `SymbolSpec` 无 `swap_long` 参数）

- [ ] **Step 3: 升级 `strategy_sdk.py`、`engine_core.py` 与 `oos_backtest_service.py`**

1. `strategy_sdk.py`：`SymbolSpec` 追加 `swap_long: float = 0.0`、`swap_short: float = 0.0`、`swap_mode: int = 0`、`swap_rollover3days: int = 3`。
2. `engine_core.py`：
   - 实现 `compute_rollover_multipliers`（遍历 `(prev_ts, cur_ts]` 内每个 UTC `rollover_hour_utc` 边界，默认 `21`，跳过周六 `weekday()==5` 与周日 `weekday()==6`；对 MT5 星期口径 `0=Sun..6=Sat` 做清晰映射：`mt5_dow = (dt.weekday() + 1) % 7`，命中 `rollover3days` 则 `mult=3` 否则 `1`）；
   - 实现 `calc_swap_usd`：支持 `0`（0.0）、`1`（Points 点数模式）、`2`（每手金额）、`5/6`（年化利率 `/360`），未知模式按保守 `-abs(swap_rate) * max(val_per_point_per_lot, 1.0) * lots * mult` 或最低 `-1.0 * lots * mult` Fail-Closed 惩罚；
   - 实现 `is_gap_bar`：按样本相邻柱时间差中位数估算 `expected_interval_sec`，满足 `cur_bar.time - prev_bar.time >= max(4 * expected_interval_sec, 12 * 3600)` 或 `abs(cur_bar.open - prev_bar.close) > max(3 * cur_bar.spread * spec.point, 0.003 * prev_bar.close)` 时判定跳空；
   - 更新 `run_backtest`：在开盘后、盘中止损前先结算跨越的 Swap 计入 `pos["swap_accrued_usd"]`；再按跳空穿仓逻辑处理 `bar.open` 击穿 SL/TP（SL 击穿强制取 `bar.open` + `2.0×` 滑点，记 `stop_loss_gap`；TP 跳空保守按 `bar.open` 成交并全额扣点差与滑点）；将累计 `swap_accrued_usd` 纳入 `mtm_equity` 与平仓 `net_usd`，输出 `spread_slippage_cost_usd`、`swap_cost_usd`（正数表示净支出成本、负数表示净赚取利息）、`gap_slippage_cost_usd`、`rollover_nights`、`gap_stop_count`、`swap_warnings`。
3. `oos_backtest_service.py`：`fetch_symbol_spec` SQL 补查 `COALESCE(swap_long, 0)::float8 AS swap_long, COALESCE(swap_short, 0)::float8 AS swap_short, COALESCE(swap_mode, 0) AS swap_mode, COALESCE(swap_rollover3days, 3) AS swap_rollover3days`。

- [ ] **Step 4: 运行 Task 1 与既有回测回归测试确认 GREEN**

Run: `python3 -m unittest tests/p4_execution/test_backtest_swap_and_gap.py tests/integration/test_backtest_l0_and_universe_merge.py -v`
Expected: 全部 PASS

- [ ] **Step 5: 提交 Task 1**

```bash
git add p3_research_pipeline/backtest_engine/strategy_sdk.py \
        p3_research_pipeline/backtest_engine/engine_core.py \
        p3_research_pipeline/backtest_engine/oos_backtest_service.py \
        tests/p4_execution/__init__.py tests/p4_execution/test_backtest_swap_and_gap.py
git commit -m "feat(p4-backtest): model rollover swap, 3x wednesday, and gap-through-SL slippage"
```

---

### Task 2: P4 数据库幂等 DDL、CISA 最小特权与同步脚本扩展

**Files:**
- Create: `p4_execution_engine/01_init_p4_tables.sql`
- Create: `p4_execution_engine/01_run_p4_db_init.sh`
- Modify: `scripts/sync_to_nuc.sh:11-20`
- Test: `tests/p4_execution/test_p4_sql_schema.py`

**Interfaces:**
- Consumes: P0 `exec_intent`, P3 `symbol_registry`, P3.7 `swap_long/swap_short/swap_mode`
- Produces:
  - `symbol_registry.swap_rollover3days`（`INT NOT NULL DEFAULT 3`）
  - 扩展后 `exec_intent`（含 `magic, symbol, timeframe, bar_time, action, target_direction, target_lots, sl_points, tp_points, expected_price, valid_until, trace_id, l2_check, l1_check, reconciled_at, updated_at` 及 8 状态 CHECK 约束）
  - 只追加表 `execution_deals`（`deal_ticket BIGINT PRIMARY KEY`, `REVOKE UPDATE, DELETE, TRUNCATE FROM quant_app`）
  - 状态表 `portfolio_risk_state`、`reconcile_audit`（`REVOKE DELETE, TRUNCATE FROM quant_app`）

- [ ] **Step 1: 编写失败测试 `tests/p4_execution/test_p4_sql_schema.py`**

断言检查：
1. `01_init_p4_tables.sql` 存在且以 `\connect quant_ops` 开头、全部 DDL 具 `IF NOT EXISTS` 幂等性；
2. 包含 `symbol_registry ADD COLUMN IF NOT EXISTS swap_rollover3days`；
3. 显式幂等替换 `exec_intent_status_check` 约束，覆盖全部 8 种状态（`pending/sent/filled/partial/rejected/expired/reconcile_mismatch/emergency_closed`）；
4. `execution_deals` 显式 `REVOKE UPDATE, DELETE, TRUNCATE ON execution_deals FROM quant_app`；
5. `exec_intent` / `portfolio_risk_state` / `reconcile_audit` 显式 `REVOKE DELETE, TRUNCATE`；
6. `01_run_p4_db_init.sh` 包含 `set -euo pipefail` 与 `quant_app` 防篡改实测语句；
7. `scripts/sync_to_nuc.sh` 的 `DIRS` 包含 `"p4_execution_engine"`。

- [ ] **Step 2: 运行单测确认 RED 失败**

Run: `python3 -m unittest tests/p4_execution/test_p4_sql_schema.py -v`
Expected: FAIL（文件不存在）

- [ ] **Step 3: 编写 `01_init_p4_tables.sql`、`01_run_p4_db_init.sh` 并更新 `scripts/sync_to_nuc.sh`**

- SQL 使用 `DO $$ ... END $$;` 动态查找并删除 `exec_intent` 既有 `status` CHECK 约束后重建命名约束 `exec_intent_status_check`（避免不同 PG 版本约束名差异），全部新表与索引幂等创建并附 CISA 最小特权语句。
- `01_run_p4_db_init.sh` 参照 `p3_6_global_risk_layer/01_run_p3_6_db_init.sh` 模式，禁止 root 执行，落库后以 `quant_app` 尝试 `UPDATE/DELETE execution_deals` 验证触发 `insufficient_privilege`。
- `scripts/sync_to_nuc.sh` 追加 `"p4_execution_engine"`。

- [ ] **Step 4: 运行单测与 `bash -n` 语法校验确认 GREEN**

Run: `bash -n p4_execution_engine/01_run_p4_db_init.sh scripts/sync_to_nuc.sh && python3 -m unittest tests/p4_execution/test_p4_sql_schema.py -v`
Expected: 全部 PASS

- [ ] **Step 5: 提交 Task 2**

```bash
git add p4_execution_engine/01_init_p4_tables.sql p4_execution_engine/01_run_p4_db_init.sh \
        scripts/sync_to_nuc.sh tests/p4_execution/test_p4_sql_schema.py
git commit -m "feat(p4-db): add idempotent execution tables, CISA append-only grants, and nuc sync"
```

---

### Task 3: HK 执行桥受控写通道、SQLite WAL 严格幂等与 L1/L3 硬风控

**Files:**
- Create: `p1_hk_bridge/exec_risk_guard.py`
- Modify: `p1_hk_bridge/mt5_bridge.py:25-115,223-270,635-655`
- Modify: `p1_hk_bridge/start_bridge.ps1`
- Test: `tests/p4_execution/test_hk_exec_guard_and_bridge.py`

**Interfaces:**
- Consumes: `mt5_bridge.BridgeState`, `mt5_bridge.send_feishu_direct_alert`, `symbol_registry` / `symbol_microstructure` / `blackout_events` 上下文同步包
- Produces:
  - `exec_risk_guard.ExecLedgerDB(db_path: str)`：方法 `try_acquire_intent(intent_id, payload) -> tuple[str, dict | None]`（返回 `"ACQUIRED"` / `"IN_FLIGHT"` / `"TERMINAL"`）、`finalize_intent(intent_id, status, result)`、`get_intent(intent_id)`、`sync_risk_context(context)`、`record_order_attempt(magic, ts)`、`count_rate(magic, now_ts) -> tuple[int, int]`、`lock_magic(magic, reason)`、`unlock_magic(magic)`、`is_magic_locked(magic)`、`update_daily_equity(day_key, equity) -> tuple[float, bool, str]`、`set_daily_loss_lock(day_key, reason)`、`unlock_daily_loss(day_key)`、`get_risk_snapshot()`
  - `exec_risk_guard.L1RiskGuard(ledger: ExecLedgerDB)`：方法 `evaluate_intent(intent: dict, account: dict, symbol_info: dict, tick: dict, bridge_state_name: str, now_ts: int) -> tuple[bool, list[str], dict]`、`select_margin_deleveraging_candidates(positions: list[dict], symbol_spreads: dict[str, float]) -> list[dict]`
  - HK FastAPI 写端点（均受四重物理锁死 `verify_exec_access` 保护）：
    - `POST /exec/intent`（目标仓位协议 + L1 10 项全检 + L3 3.0s 止损补挂/市价强平守卫）
    - `GET /exec/intent/{intent_id}`
    - `POST /exec/sync-risk-context`
    - `POST /exec/kill-switch`（`scope: magic|symbol|all`, `mode: freeze_only|flatten_and_freeze`）
    - `GET /exec/deals`（按 `from_ts` 拉取成交记录供 TCA 对账）
    - `POST /exec/admin/unlock`（解冻/解日损锁/解 `magic` 锁）

- [ ] **Step 1: 编写失败测试 `tests/p4_execution/test_hk_exec_guard_and_bridge.py`**

使用 Fake/Mock `MetaTrader5` 模块（沿用 `tests/universe_selection/test_bridge_and_relay_catalog.py` 零外部依赖注入技巧），全面覆盖：
1. 四重物理锁死：`BRIDGE_EXECUTION_ENABLED=false` → 403；错误写签名或超时 >60s → 401；非白名单 IP → 403；`trade_mode != 0`（实盘账号）→ 403 + 飞书告警；`login != 1404139` → 403 + 飞书告警；
2. 严格幂等：终态重放返回 `idempotent_replay=True` 且 `mt5.order_send` 只被调用 1 次；并发 `IN_FLIGHT` 返回 HTTP 409；
3. L1 10 项全检：Dead-man `Degraded`/`Frozen` 拦截新开但放行 `reduce_only=True, target_lots=0`；TTL 过期返回 `EXPIRED`；单笔风险 >0.5% 拒单；手数 >`max_lots_cap` 拒单；日损触及 -2.0% 锁定拒单；`margin_level < 300%` 禁开仓；点差 >3× 中位数（及无基线品种 >硬上限，不除零）拒单；单 `magic` 频控 >3/min 或 >30/day 自动锁 `magic`；结构窗口（日切 23:50~00:15、周末前后 30m、美东 09:30±5m）与宏观 `blackout_events` ±15m 禁开仓但放行平仓；反手信号在冻结/黑窗下禁止开反手新仓；
4. L3 止损 3 秒守卫：成交后模拟 `pos.sl == 0` 且 2 次 `TRADE_ACTION_SLTP` 均失败 → 自动发市价反向平仓，返回 `status == "EMERGENCY_CLOSED"`、`magic` 被锁、触发飞书直连告警；
5. `< 150%` 保证金强减排序：优先选亏损最大且点差占比最小持仓，按 `volume_step` 向下取整减 50%（低于 `volume_min` 则全平）；
6. Kill Switch：`freeze_only` 撤挂单并冻结；`flatten_and_freeze` 撤挂单 + 全平 + 冻结。

- [ ] **Step 2: 运行单测确认 RED 失败**

Run: `python3 -m unittest tests/p4_execution/test_hk_exec_guard_and_bridge.py -v`
Expected: FAIL（`exec_risk_guard` 未创建）

- [ ] **Step 3: 实现 `p1_hk_bridge/exec_risk_guard.py`、扩展 `p1_hk_bridge/mt5_bridge.py` 与 `start_bridge.ps1`**

- `exec_risk_guard.py` 使用 Python 标准库 `sqlite3`（开启 `PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;`，文件 `os.chmod(db_path, 0o600)`）；结构化禁交窗使用 `zoneinfo.ZoneInfo("America/New_York")` 准确处理夏令时美东 `09:30±5m`；
- `mt5_bridge.py` 的 `/exec/*` 严格使用独立请求头 `X-Exec-Timestamp` + `X-Exec-Signature`（`BRIDGE_EXEC_HMAC_SECRET`，±60s），来源 IP 从 `request.client.host` 校验白名单（默认 `100.75.93.73`）；L3 3 秒守卫支持通过环境变量 `L3_SL_GUARD_TIMEOUT_SEC`（默认 `3.0`）与 `L3_SL_RETRY_DELAY_SEC`（默认 `0.5`）配置便于单元测试秒级执行；`_watchdog_loop` 在 `BRIDGE_EXECUTION_ENABLED=true` 且 `margin_level < 150%` 时执行强减 50% + 2s 重测 + 锁定防新开 + 直连飞书；
- `start_bridge.ps1` 保持默认不开启执行写开关，并把 `BRIDGE_EXECUTION_ENABLED` 等环境变量以注释示例形式给出防误开。

- [ ] **Step 4: 运行 Task 3 与原有 HK 桥回归测试确认 GREEN**

Run: `python3 -m unittest tests/p4_execution/test_hk_exec_guard_and_bridge.py tests/universe_selection/test_bridge_and_relay_catalog.py -v`
Expected: 全部 PASS

- [ ] **Step 5: 提交 Task 3**

```bash
git add p1_hk_bridge/exec_risk_guard.py p1_hk_bridge/mt5_bridge.py p1_hk_bridge/start_bridge.ps1 \
        tests/p4_execution/test_hk_exec_guard_and_bridge.py
git commit -m "feat(p4-hk-bridge): add demo-locked exec endpoints, SQLite idempotency, L1/L3 guards"
```

---

### Task 4: NUC `:8704` 同源信号执行引擎、L0/L2 组合风控与三向对账

**Files:**
- Create: `p4_execution_engine/eval_latest_signal.py`
- Create: `p4_execution_engine/nuc_execution_engine.py`
- Create: `p4_execution_engine/install_execution_engine.sh`
- Test: `tests/p4_execution/test_nuc_execution_engine.py`

**Interfaces:**
- Consumes:
  - `p3_research_pipeline/backtest_engine/strategy_sdk.py` & `engine_core.py`（`_build_risk_timeline`, `_apply_l0_gate_to_risk_fraction`, `_calc_lots`, `_load_strategy`）
  - `p3_research_pipeline/backtest_engine/ast_auditor.py`
  - P3.6 Global FRM `:8703/api/v1/quant-team/risk-gate`（超时降级读 PG `global_risk_regime_history`）
  - HK `:8700/exec/*` 写协议（Task 3）
- Produces:
  - `eval_latest_signal.evaluate_latest_signal(payload: dict) -> dict`（在断网容器/本地只读模式运行同源 `strategy.on_bar(closed_bars, spec)`，返回最新已收盘柱信号字典）
  - `nuc_execution_engine.build_deterministic_intent_id(strategy_id, magic, symbol, timeframe, bar_time, action, target_direction, target_lots) -> str`
  - `nuc_execution_engine.filter_closed_bars(bars: list[dict], timeframe: str, now_ts: int) -> list[dict]`
  - `nuc_execution_engine.L2PortfolioRiskGuard.evaluate(...) -> tuple[bool, list[str], dict]`（校验 G5 + HITL 签字 + 品种 `paper_demo/live`、组合 `-4%` 预警/`-6%` `freeze_only`、单策略 `1.5x MaxDD` / `3.0%` 失效、跨品种同向共振 `<=1.0%` & 总在场 `<=2.5%`）
  - `nuc_execution_engine.ExecutionEngineService`（核心业务编排，供 HTTP Handler 与 Drill 套件复用）
  - HTTP 服务（监听 `172.17.0.1:8704`，Bearer `EXEC_AUTH_TOKEN` 鉴权）：
    - `GET /health`
    - `POST /exec/sync-risk-context`（同步 `symbol_registry`、按近 30 日 M15 `market_bars` 滚动刷新 `symbol_microstructure`、同步未来 24h `blackout_events` 至 HK）
    - `POST /exec/evaluate-and-dispatch`
    - `POST /exec/reconcile`（三向对账 + 悬空意图收敛 + TCA 写入 `execution_deals` + 裸奔 SL 自动触发 HK 守护 + L2 回撤更新）
    - `POST /exec/kill-switch`
    - `POST /exec/unlock`

- [ ] **Step 1: 编写失败测试 `tests/p4_execution/test_nuc_execution_engine.py`**

覆盖断言：
1. `filter_closed_bars` 严格剔除 `bar_time + interval_sec > now_ts` 的未收盘当前柱；
2. 确定性 `intent_id` 对相同参数 100% 一致、24 位十六进制；
3. Gitea 源码 SHA256 与 `gate_artifact` 不一致时拒绝执行并记审计；
4. 策略 `stage != 'G5'`、缺 `HITL_HUMAN` 签字、或品种 `status == 'research_only'` 均被 L2 拦截零发单；
5. L0 风险总闸按 6 桶缩放手数；`CRISIS` 或 `trading_halt_recommended=True` 时仅放行 `reduce_only=True` 平仓，阻断新开与反手；FRM `:8703` 超时时降级读 PG 最新行；
6. L2 组合回撤触及 `-6.0%` 时默认触发 `freeze_only`（绝不发 `flatten_and_freeze`）；单策略回撤超 `1.5×` 回测 MaxDD 或 `3.0%` 置 `PAUSED`；同向宏观敞口超 `1.0%` 或总在场超 `2.5%` 拒单；提交阶段 SQL 包含 `pg_advisory_xact_lock(9041003)`；
7. `sync-risk-context` 包含按近 30 日 M15 刷新 `symbol_microstructure` 的幂等 SQL；
8. `reconcile` 准确识别裸奔单（`sl == 0`）、孤儿持仓、悬空 `sent > 120s` 意图，计算 Arrival Slippage 写入 `execution_deals` 并写 `reconcile_audit`。

- [ ] **Step 2: 运行单测确认 RED 失败**

Run: `python3 -m unittest tests/p4_execution/test_nuc_execution_engine.py -v`
Expected: FAIL

- [ ] **Step 3: 实现 `eval_latest_signal.py`、`nuc_execution_engine.py` 与 `install_execution_engine.sh`**

- `nuc_execution_engine.py` 依赖注入所有外部 I/O（PG 查询、Gitea、FRM、HK 签名请求、沙箱执行），让单元测试无需真实 Docker/PG 即可 100% 测穿业务逻辑；
- 独立写签名严格使用 `BRIDGE_EXEC_HMAC_SECRET` 生成 `X-Exec-Timestamp` + `X-Exec-Signature`，不触碰只读 `BRIDGE_HMAC_SECRET`；
- 每次发单/熔断/对账异常同步写入 `audit_log` 与 `agent_decision_log`（`defense_line='OPS_EXEC'`, `evidence_tier='TIER_3_SYSTEM_LOG'`，Kill Switch 人工触发用 `defense_line='HITL_HUMAN'`）；
- `install_execution_engine.sh` 含 `set -euo pipefail`，绑定 `172.17.0.1:8704`，校验不与 `:8703` 冲突，生成 `/etc/quant-bridge/execution.env`（`chmod 600`）模板并配置 `systemd` 非 root 运行。

- [ ] **Step 4: 运行单测与语法检查确认 GREEN**

Run: `bash -n p4_execution_engine/install_execution_engine.sh && python3 -m unittest tests/p4_execution/test_nuc_execution_engine.py -v`
Expected: 全部 PASS

- [ ] **Step 5: 提交 Task 4**

```bash
git add p4_execution_engine/eval_latest_signal.py p4_execution_engine/nuc_execution_engine.py \
        p4_execution_engine/install_execution_engine.sh tests/p4_execution/test_nuc_execution_engine.py
git commit -m "feat(p4-nuc-exec): add :8704 execution engine with L0/L2 risk, Gitea hash check, and reconciler"
```

---

### Task 5: n8n `WF-03` 信号执行与 `WF-08` 三向对账 / Kill Switch 工作流

**Files:**
- Create: `p4_execution_engine/n8n_workflows/WF-03_signal_execution_pipeline.json`
- Create: `p4_execution_engine/n8n_workflows/WF-08_execution_reconcile_and_killswitch.json`
- Test: `tests/p4_execution/test_p4_n8n_workflows.py`

**Interfaces:**
- Consumes: NUC `:8704/exec/sync-risk-context`, `:8704/exec/evaluate-and-dispatch`, `:8704/exec/reconcile`, `:8704/exec/kill-switch`, PG `quant_ops`
- Produces: 2 份可直接导入 n8n 的标准 JSON 工作流（`WF-03`、`WF-08`）

- [ ] **Step 1: 编写失败测试 `tests/p4_execution/test_p4_n8n_workflows.py`**

断言检查：
1. 两份 JSON 语法合法，均**不包含任何 LLM / Hermes 端口（`:8643~:8653`）或 `@n8n/n8n-nodes-langchain`** 节点（交易热路径零 LLM）；
2. 所有执行调用均指向 `172.17.0.1:8704`（绝不混调 `:8701` 或 `:8703`），使用独立 Header Auth 凭据占位（严禁硬编码真实 Token/Webhook）；
3. `WF-03` 同时具备 15 分钟 Schedule 触发器与带 Header Auth 的 `wf03/run-cycle` Webhook 触发器；执行健康检查 → `sync-risk-context` → 遍历 `stage='G5'` 策略调用 `evaluate-and-dispatch` → 仅真实动作/风控拒单/报错推飞书（无信号静默）；
4. `WF-08` 同时具备 5 分钟对账 Schedule 与强 Header Auth `wf08/kill-switch` Webhook；对账非致死告警内置 15 分钟冷却防风暴，P0（裸奔单、Kill Switch、实盘越界）立即直推飞书；
5. 所有写入 Postgres JSONB 的节点均采用 Hex Guard（`convert_from(decode(...,'hex'),'UTF8')::jsonb`）。

- [ ] **Step 2: 运行单测确认 RED 失败**

Run: `python3 -m unittest tests/p4_execution/test_p4_n8n_workflows.py -v`
Expected: FAIL

- [ ] **Step 3: 编写 `WF-03_signal_execution_pipeline.json` 与 `WF-08_execution_reconcile_and_killswitch.json`**

严格沿用仓库现行 `WF-07 v2` / `WF-11` 的 n8n 节点风格、Hex Guard 与凭据占位规范。

- [ ] **Step 4: 运行单测确认 GREEN**

Run: `python3 -m unittest tests/p4_execution/test_p4_n8n_workflows.py -v`
Expected: 全部 PASS

- [ ] **Step 5: 提交 Task 5**

```bash
git add p4_execution_engine/n8n_workflows/ tests/p4_execution/test_p4_n8n_workflows.py
git commit -m "feat(p4-n8n): add zero-LLM WF-03 signal execution and WF-08 reconcile/kill-switch workflows"
```

---

### Task 6: 人类 CIO 紧急熔断 CLI 与 Web 指挥中心只读执行面板

**Files:**
- Create: `p4_execution_engine/02_kill_switch_cli.py`
- Modify: `p3_5_aaia_blackbox/web_console/app/db_client.py`
- Modify: `p3_5_aaia_blackbox/web_console/app/main.py`
- Modify: `p3_5_aaia_blackbox/web_console/app/static/index.html`
- Modify: `p3_5_aaia_blackbox/web_console/app/static/app.js`
- Modify: `p3_5_aaia_blackbox/web_console/app/static/styles.css`
- Test: `tests/p4_execution/test_cli_and_web_readonly.py`

**Interfaces:**
- Consumes: `:8704/exec/kill-switch`, `:8704/exec/unlock`, `:8704/exec/reconcile`, `:8704/health`, PG 表 `exec_intent`, `execution_deals`, `portfolio_risk_state`, `reconcile_audit`
- Produces:
  - `02_kill_switch_cli.py` 子命令：`status`、`freeze`、`flatten`（须显式传 `--confirm-flatten` 防误触）、`unlock`、`reconcile`
  - `db_client.fetch_p4_execution_summary(settings: Settings, limit: int = 30) -> dict[str, Any]`
  - `GET /api/execution/summary`（认证后纯只读返回风控态、最近意图、最近成交 TCA、最近对账摘要）

- [ ] **Step 1: 编写失败测试 `tests/p4_execution/test_cli_and_web_readonly.py`**

覆盖断言：
1. `02_kill_switch_cli.py` 的 `flatten` 缺少 `--confirm-flatten` 时硬拒绝；`freeze` 正确构造 `mode="freeze_only"` 携带 `reason` 与 `operator` 调用 `:8704/exec/kill-switch`；环境变量缺失 `EXEC_AUTH_TOKEN` 时清晰报错退出；
2. `web_console` 新增 `GET /api/execution/summary` 仅接受 `GET`（`POST` 返回 405），未登录返回 401，登录后返回脱敏只读摘要，且 `web_console/app/` 全部源码不包含 `EXEC_AUTH_TOKEN`、`BRIDGE_EXEC_HMAC_SECRET` 或 `/exec/intent` 写调用；
3. 当 PG 尚未执行 P4 DDL（表不存在）时，`fetch_p4_execution_summary` 优雅降级返回 `{"p4_ready": False, ...}` 不报错。

- [ ] **Step 2: 运行单测确认 RED 失败**

Run: `python3 -m unittest tests/p4_execution/test_cli_and_web_readonly.py -v`
Expected: FAIL

- [ ] **Step 3: 实现 `02_kill_switch_cli.py` 与 Web 指挥中心最小只读集成**

- `02_kill_switch_cli.py` 纯标准库 `argparse` + `urllib.request` 实现，支持 `--dry-run` 预检并脱敏打印请求；
- `web_console` 仅新增只读 SQL 聚合与只读展示卡片（在概览页或独立只读区展示：组合风控态、近 30 条 `exec_intent`、近 30 笔 `execution_deals` 平均滑点与累计 Swap、最近一次对账漂移数），严格不引入任何下单或熔断按钮。

- [ ] **Step 4: 运行 Task 6 与既有 Web 控制台集成测试确认 GREEN**

Run: `python3 -m unittest tests/p4_execution/test_cli_and_web_readonly.py tests/integration/test_web_console_merged.py -v`
Expected: 全部 PASS

- [ ] **Step 5: 提交 Task 6**

```bash
git add p4_execution_engine/02_kill_switch_cli.py \
        p3_5_aaia_blackbox/web_console/ \
        tests/p4_execution/test_cli_and_web_readonly.py
git commit -m "feat(p4-ops): add CIO kill-switch CLI and read-only execution monitor in web console"
```

---

### Task 7: P4 四大红蓝演练套件与 ≥99% 信号一致性校验器

**Files:**
- Create: `p4_execution_engine/03_p4_drill_suite.py`
- Test: `tests/p4_execution/test_p4_drill_suite.py`

**Interfaces:**
- Consumes: Task 1 `engine_core.run_backtest`, Task 3 `exec_risk_guard` & `mt5_bridge`, Task 4 `nuc_execution_engine` & `eval_latest_signal`
- Produces:
  - `03_p4_drill_suite.compare_replay_vs_live_signals(replay_signals: list[dict], live_intents: list[dict]) -> dict`（返回 `total`, `matched`, `match_rate`, `passed` (`match_rate >= 0.99`), `mismatches`）
  - `03_p4_drill_suite.run_local_simulation_drills() -> dict`（离线全真闭环演练 6 项指标，输出结构化 JSON 验收证据）
  - CLI 支持 `--mode local-sim` 与 `--mode demo-live --confirm-demo-1404139`

- [ ] **Step 1: 编写失败测试 `tests/p4_execution/test_p4_drill_suite.py`**

断言检查：
1. `run_local_simulation_drills()` 6 项演练全部 `passed == True`：
   - `drill_1_live_account_block`（`trade_mode=2` 硬拒 403）
   - `drill_2_idempotent_10x_replay`（同一 `intent_id` 10 次并发/重放仅成交 1 笔）
   - `drill_3_l3_sl_3s_emergency_flatten`（补挂 SL 失败 3 秒强平 + 锁 `magic`）
   - `drill_4_l1_risk_matrix_blocks`（日损 -2% / 频控 / 禁交窗 / 3 倍点差拦截）
   - `drill_5_kill_switch_and_deadman`（Kill Switch 全平冻结 + Dead-man 失联阻断新开）
   - `drill_6_signal_parity_ge_99pct`（同一套策略与 K 线离线重放 vs `:8704` 逐柱生成意图一致性 `>= 99.0%`）
2. `compare_replay_vs_live_signals` 在 `98/100` 一致时 `passed == False`，`99/100` 时 `passed == True`。

- [ ] **Step 2: 运行单测确认 RED 失败**

Run: `python3 -m unittest tests/p4_execution/test_p4_drill_suite.py -v`
Expected: FAIL

- [ ] **Step 3: 实现 `p4_execution_engine/03_p4_drill_suite.py`**

内置离线全真演练引擎（直接驱动真实 `ExecLedgerDB`、`L1RiskGuard`、`mt5_bridge` FastAPI 逻辑与 `ExecutionEngineService` + `eval_latest_signal`，零假跑），同时提供面向实机 Demo `1404139` 的安全演练模式（默认先验证 `account_info.trade_mode == 0 and login == 1404139`，未通过立即中止）。

- [ ] **Step 4: 运行演练与测试确认 GREEN**

Run: `python3 p4_execution_engine/03_p4_drill_suite.py --mode local-sim && python3 -m unittest tests/p4_execution/test_p4_drill_suite.py -v`
Expected: 输出 6/6 PASS 且单测全部 PASS

- [ ] **Step 5: 提交 Task 7**

```bash
git add p4_execution_engine/03_p4_drill_suite.py tests/p4_execution/test_p4_drill_suite.py
git commit -m "feat(p4-drill): add 4-scenario red-blue drill suite and >=99% signal parity verifier"
```

---

### Task 8: 部署与实弹验收手册、SSOT 文档更新、Obsidian 归档与全分支 CISA 终审

**Files:**
- Create: `p4_execution_engine/README_P4_部署与验收手册.md`
- Modify: `README.md`
- Modify: `Quant_Team_系统全景架构与P0-P3里程碑总览.md`
- Sync to Obsidian: `/Users/spooner/Library/Mobile Documents/iCloud~md~obsidian/Documents/SecondBrain/07-public/Antigravity Projects/Quant_Team_Blueprint/`

- [ ] **Step 1: 编写 `p4_execution_engine/README_P4_部署与验收手册.md`**

提供精确到行、可直接执行的幂等命令：
1. Mac 同步至 NUC (`DRY_RUN=1 ./scripts/sync_to_nuc.sh && ./scripts/sync_to_nuc.sh`) 与 HK 桥升级（独立写密钥注入 + `BRIDGE_EXECUTION_ENABLED=true` + `BRIDGE_ALLOWED_LOGIN=1404139` 核验）；
2. NUC 执行 `01_run_p4_db_init.sh`、`install_execution_engine.sh`、重启 `:8702` 与重建 `:8710`；
3. n8n 导入并绑定 `WF-03` / `WF-08` 独立凭据；
4. 首批 `XAUUSD-ECN H1` 基线策略含 Swap/跳空重跑 `G2→G3→G4` 并通过 `02_record_cio_signoff.py --promote-g5` 放行 SOP；
5. 实机执行 `03_p4_drill_suite.py --mode demo-live --confirm-demo-1404139` 与 `02_kill_switch_cli.py` 验收清账。

- [ ] **Step 2: 更新 `README.md` 与 `Quant_Team_系统全景架构与P0-P3里程碑总览.md`**

将生效工作流总账升级至 11 条（补入 `WF-03`、`WF-08`），更新 `:8704` 状态与 P4 交付清单，并将全部新增/更新文档同步复制至 Obsidian `Quant_Team_Blueprint` 项目目录。

- [ ] **Step 3: 运行全仓完整回归测试**

Run: `python3 -m unittest discover -s tests -p 'test_*.py' -v`
Expected: 全量 0 failures, 0 errors

- [ ] **Step 4: 派发独立只读审查官 `tokless-reviewer` 执行全分支 CISA 与代码终审**

审查范围：`git diff main...HEAD` 全量改动；重点核查：四重物理防实盘无绕过路径、零密钥硬编码、读写物理隔离、SQL 注入与权限防篡改、Type Hints 与逻辑嵌套深度。修复所有 Critical / Important 发现并复测全绿。

- [ ] **Step 5: 提交 Task 8 并回报验收结果**

```bash
git add p4_execution_engine/README_P4_部署与验收手册.md README.md Quant_Team_系统全景架构与P0-P3里程碑总览.md
git commit -m "docs(p4): add deployment runbook and sync SSOT overview for P4 execution engine"
```
