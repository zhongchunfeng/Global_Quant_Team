# 动态标的物选择模块（Universe Selection）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 废除静态双标的硬编码，构建由 Mac 研究面（Google OAuth `gemini-4-neon`）发起、HK MT5 全量目录做硬围栏、OpenBB 宏观因子可降级增强、NUC 二防（DeepSeek Reasoner）独立对抗并由人类 CIO 审批落库的动态标的物选择与全链路解耦体系。

**Architecture:** 采用跨三节点零信任分层架构——HK `mt5_bridge.py` 新增只读 `/symbols/catalog`，经 NUC 中继 `:8701` 汇聚到 NUC `:8702`（同时承担 15 分钟缓存、强制 70% IS 物理截断、可降级 OpenBB 宏观聚合与 `WF-10` 提案代理转发）；Mac 侧运行确定性过滤/5 维评分引擎并调用 `researcher`/`constructor`（`gemini-4-neon`）提交结构化提案；NUC `WF-10` 经二防 `risk` 挑战并 Fail-Closed 落 AAIA 黑匣子后由人类 CIO CLI 审批（支持部分批准与下架防冲突），最终驱动 `WF-01 v3` 与 `WF-02 v3` 动态消费 `symbol_registry`。

**Tech Stack:** Python 3.11+（标准库 + FastAPI/Pydantic + Type Hints）、PostgreSQL 16（`quant_ops` 最小特权 `quant_app`）、n8n JSON 工作流（Hex 编码防逗号拆参）、Bash（`set -euo pipefail`）、pytest / unittest。

**Spec:** [docs/superpowers/specs/2026-12-18-universe-selection-design.md](../specs/2026-12-18-universe-selection-design.md)

## Global Constraints

- 主目录契约不可破坏：`p0_setup`、`p1_hk_bridge`、`p2_n8n_workflows`、`p3_research_pipeline`、`p3_5_aaia_blackbox` 目录名保持不变。
- Python 强制 Type Hints（PEP 8）；Shell 脚本强制包含 `set -euo pipefail`；严禁硬编码密钥、Token 或真实飞书 Webhook。
- Mac 永不直连 HK `:8700`、永不持有 `BRIDGE_HMAC_SECRET`、永不接触后 30% OOS 数据。
- 新入选标的初始状态强制 `status = 'research_only'`；活跃池上限 `MAX_ACTIVE_SYMBOLS = 12`。
- Mac `researcher` / `constructor` 现网使用 **Google OAuth + `gemini-4-neon`**：初始化脚本严禁覆写破坏已有 OAuth provider/凭据；AAIA `agent_decision_log` 严禁将网关别名（`researcher`/`constructor`）记作 `model_id`。
- OpenBB `:8090` 必须设 `3s` 硬超时并可无感降级为 `mt5_only_fallback`，绝不阻断主流程。

## Review Focus

以下 5 类隐蔽边界与失效场景最容易在生产环境咬人，已逐条绑定到对应 Task 的测试用例中：

1. **未入库新候选品种的 IS/OOS 截断边界**：当 `market_bars` 无记录时，`:8702/universe/is_snapshot` 经 HK 拉取 `D1` K 线后，必须在服务端严格按 `floor(len * 0.70)` 截断且返回 `total_raw_count` 仅作计数、绝不泄露末尾 30% K 线（绑定 Task 3 测试）。
2. **Mac 网关回传角色别名污染 AAIA 账本**：当 Hermes 网关返回 `model: "researcher"` 或缺省 `model` 字段时，解析函数必须回落为 `("google-oauth", "gemini-4-neon")`，绝不落入角色名或旧的 `omlx-local`（绑定 Task 4 & Task 7 测试）。
3. **OpenBB `:8090` 超时/返回非 JSON/未配置时的静默降级**：`:8702/universe/macro_context` 必须仍返回 HTTP 200、`openbb_status="degraded_fallback"` 且保留 `quant_ops.macro_indicators` 基线数据（绑定 Task 3 测试）。
4. **`NAS100.` 在 100k 硬淘汰 vs 10k 软警示下的双层粒度口径**：`NAS100.`（`volume_min=0.1, tick_value=0.01, tick_size=0.01, ATR14_D1=300`）单笔最小手风险 `$75` 在 `100,000 USD` 下必须通过硬门槛并打标 `small_account_warning=True`，而单笔风险 `> $500` 的高门槛品种必须被标记 `GRANULARITY_FAIL` 淘汰（绑定 Task 4 测试）。
5. **下架（`retire`）仍有活跃策略/排队任务标的时的硬阻断 + 部分批准原子性**：若待下架品种存在 `strategy.stage IN ('G4','G5','G6')` 或 `research_queue.status IN ('queued','running')`，未传 `--force-retire` 时 `05_approve_universe_proposal.py` 必须拒绝执行且不修改 `symbol_registry`（绑定 Task 6 测试）。

---

## File Structure Map

| 文件路径 | 操作 | 职责 |
| :--- | :---: | :--- |
| `p3_research_pipeline/06_init_universe_selection.sql` | Create | 幂等扩展 `symbol_registry`（掉期/层级/提案溯源列）并创建 `universe_proposals` 表与 `quant_app` 权限 |
| `p3_research_pipeline/06_run_universe_db_init.sh` | Create | 幂等执行 `06_init_universe_selection.sql` 并验证表结构与权限 |
| `p1_hk_bridge/mt5_bridge.py` | Modify | 新增 `infer_asset_class`、`build_symbols_catalog` 与只读 `GET /symbols/catalog`（HMAC 鉴权） |
| `p2_n8n_workflows/nuc_bridge_relay.py` | Modify | `do_GET` 白名单新增 `GET /symbols/catalog` 与 `asset_classes` 参数正则校验 |
| `p3_research_pipeline/backtest_engine/oos_backtest_service.py` | Modify | 新增 `/universe/catalog`（15m 缓存）、`/universe/is_snapshot`（强制 70% IS 截断）、`/universe/macro_context`（可降级 OpenBB）、`/universe/propose`（代理转发 `WF-10`） |
| `p3_research_pipeline/mac_dev_kit/universe_scoring.py` | Create | 纯确定性硬门槛过滤、双层 0.5% 粒度校验、5 维评分、IS 日收益相关性矩阵与层 2 策略风格适配排序 |
| `p3_research_pipeline/mac_dev_kit/mac_universe_selector.py` | Create | Mac 端选标 CLI（拉取 `:8702` → 确定性评分 → 调 Gemini Neon `researcher`/`constructor` → 别名防污染 → 提交提案 / `--dry-run` / `--mode rank-for-strategy`） |
| `p3_5_aaia_blackbox/n8n_workflows/WF-10_universe_admission_review.json` | Create | NUC 标的准入评审流（重校验 HK 规格 → 写 `universe_proposals` → 调二防 `risk` DeepSeek Reasoner → Fail-Closed 落 AAIA 黑匣子 → 推飞书审批卡） |
| `p3_5_aaia_blackbox/05_approve_universe_proposal.py` | Create | 人类 CIO 审批 CLI（支持全批/全拒/部分批准、`--override-veto`、下架冲突硬阻断、`HITL_HUMAN` 签字、落库 `symbol_registry` 并触发同源 K 线回补） |
| `p2_n8n_workflows/WF-01_market_bars_ingest_v3_dynamic_selfheal.json` | Create | 合并 `symbol_registry` 动态读取与 HK IPC 诊断/单次自愈的统一 `WF-01 v3`（归档旧分叉两版） |
| `p3_5_aaia_blackbox/n8n_workflows/WF-02_macro_blackout_events_v3_dynamic_aaia.json` | Create | 动态按 `symbol_registry` 与 `blackout_tags` 生成禁交易窗并落 AAIA 黑匣子（归档旧 v2） |
| `p3_5_aaia_blackbox/n8n_workflows/WF-09_mac_queue_dispatcher_v2_aaia.json` | Modify | 修正硬编码 `omlx-local` 与角色别名污染，准确记录 `google-oauth / gemini-4-neon` |
| `p0_setup/03_init_mac_hermes_profiles.sh` | Modify | 非破坏性保护 `researcher`/`constructor` Google OAuth 凭据，去除双品种静态 SOUL 硬编码 |
| `p0_setup/02_init_nuc_hermes_profiles.sh` | Modify | `risk`/`macro` SOUL 改为动态面向 `symbol_registry` 活跃标的池 |
| `p3_5_aaia_blackbox/web_console/app/config.py` | Modify | 更新 Mac `researcher`/`constructor` 模型展示为 `gemini-4-neon (Google OAuth)` |
| `p3_5_aaia_blackbox/web_console/app/db_client.py` & `main.py` | Modify | 新增 `fetch_active_symbols()`，让 `hk_diagnose`/`hk_heal` 未传 `symbols` 时自动读取 `symbol_registry` |
| `tests/universe_selection/test_*.py` | Create | 覆盖全部确定性算法、接口代理、降级、防污染、审批冲突与 JSON 结构校验的单元测试套件 |

---

### Task 1: 数据库 Schema 扩展（`symbol_registry` 增强 + `universe_proposals` 表）

**Files:**
- Create: `p3_research_pipeline/06_init_universe_selection.sql`
- Create: `p3_research_pipeline/06_run_universe_db_init.sh`
- Test: `tests/universe_selection/test_sql_schema.py`

**Interfaces:**
- Consumes: `p3_research_pipeline/01_init_p3_tables.sql` 中的 `symbol_registry` 表与 `quant_app` 角色。
- Produces:
  - `symbol_registry` 新增幂等列：`swap_long NUMERIC`, `swap_short NUMERIC`, `swap_mode INT`, `universe_tier TEXT`, `approved_proposal_id TEXT`；
  - 新表 `universe_proposals(proposal_id, trace_id, action_type, proposed_by, model_id, macro_source_mode, deterministic_metrics, proposed_symbols, approved_symbols, research_rationale, risk_review, status, cio_decision_by, cio_decision_reason, decided_at, created_at)`。

- [ ] **Step 1: 编写失败的 Schema 契约静态测试**

在 `tests/universe_selection/test_sql_schema.py` 断言：
- `p3_research_pipeline/06_init_universe_selection.sql` 存在且包含 `ALTER TABLE symbol_registry ADD COLUMN IF NOT EXISTS swap_long`、`swap_short`、`swap_mode`、`universe_tier`、`approved_proposal_id`；
- 包含 `CREATE TABLE IF NOT EXISTS universe_proposals` 且 `CHECK` 约束精确包含 `('onboard','retire','rebalance_pool')`、`('hybrid_openbb','mt5_only_fallback')`、`('pending_risk','pending_cio','approved','partially_approved','rejected','applied')`；
- 包含 `GRANT SELECT, INSERT, UPDATE ON universe_proposals TO quant_app` 且不包含 `GRANT DELETE` 或 `TRUNCATE`；
- `p3_research_pipeline/06_run_universe_db_init.sh` 存在、包含 `set -euo pipefail` 且通过 `bash -n`。

- [ ] **Step 2: 运行测试验证失败**

Run: `python3 -m unittest tests/universe_selection/test_sql_schema.py -v`
Expected: FAIL（目标 SQL/SH 文件尚不存在）

- [ ] **Step 3: 编写幂等 DDL `p3_research_pipeline/06_init_universe_selection.sql` 与执行脚本 `06_run_universe_db_init.sh`**

- SQL 以 `\connect quant_ops` 开头，所有 `ALTER TABLE` / `CREATE TABLE` / `CREATE INDEX` 均带 `IF NOT EXISTS`；
- 执行脚本复用 `01_run_p3_db_init.sh` 的 `n8n_postgres` 容器探测模式，额外输出 `universe_proposals` 与 `symbol_registry` 新增列核验结果，`chmod +x`。

- [ ] **Step 4: 运行测试验证通过**

Run: `python3 -m unittest tests/universe_selection/test_sql_schema.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add p3_research_pipeline/06_init_universe_selection.sql p3_research_pipeline/06_run_universe_db_init.sh tests/universe_selection/test_sql_schema.py
git commit -m "feat(universe): add idempotent schema for universe_proposals and symbol_registry swap metadata"
```

---

### Task 2: HK 执行桥全量目录接口 & NUC 中继白名单扩展

**Files:**
- Modify: `p1_hk_bridge/mt5_bridge.py:473-532`
- Modify: `p2_n8n_workflows/nuc_bridge_relay.py:34-36,120-132`
- Test: `tests/universe_selection/test_bridge_and_relay_catalog.py`

**Interfaces:**
- Consumes: `mt5_bridge.py` 现有 `verify_hmac`、`_is_ipc_disconnected`、`reconnect_guard`；`nuc_bridge_relay.py` 现有 `_verify_local_token`、`_forward`。
- Produces:
  - `mt5_bridge.py`:
    - `infer_asset_class(symbol: str, path: str) -> str`（返回 `'FX'|'METAL'|'INDEX'|'ENERGY'|'CRYPTO'|'OTHER'`）
    - `build_symbols_catalog(asset_classes: set[str] | None = None) -> dict[str, Any]`（返回 `{"count": int, "filtered_asset_classes": list[str], "symbols": list[dict[str, Any]], "generated_at": int}`）
    - `GET /symbols/catalog?asset_classes=FX,METAL,INDEX,ENERGY`（HMAC 鉴权，只读）
  - `nuc_bridge_relay.py`:
    - `GET /symbols/catalog` 白名单转发（仅放行正则 `^[A-Z,]{0,64}$` 的 `asset_classes` 参数）。

- [ ] **Step 1: 编写失败的目录分类、构造与中继白名单测试**

在 `tests/universe_selection/test_bridge_and_relay_catalog.py`（通过 `sys.modules["MetaTrader5"]` 轻量 Stub 注入模拟 MT5 SDK，避免 Mac 本地无 MT5 依赖报错）：
- `test_infer_asset_class_maps_mt5_paths_and_prefixes`: 断言 `("XAUUSD-ECN", "Metals\\ECN") -> "METAL"`、`("EURUSD-ECN", "Forex\\Major") -> "FX"`、`("NAS100.", "Indices\\US") -> "INDEX"`、`("USOUSD", "Energies\\Oil") -> "ENERGY"`、`("BTCUSD", "Crypto") -> "CRYPTO"`；
- `test_build_symbols_catalog_filters_disabled_and_by_asset_class`: 断言仅保留 `trade_mode == 4`（`SYMBOL_TRADE_MODE_FULL`）且命中 `asset_classes` 白名单的品种，每项包含 `swap_long`/`swap_short`/`swap_mode`/`volume_min`/`trade_stops_level`/`spread`/`bid`/`ask`/`tick_time`；
- `test_relay_catalog_query_validation`: 断言合法 `FX,METAL,INDEX,ENERGY` 被转发，非法参数（含 `;`、`..`、空格）返回 400。

- [ ] **Step 2: 运行测试验证失败**

Run: `python3 -m unittest tests/universe_selection/test_bridge_and_relay_catalog.py -v`
Expected: FAIL（`infer_asset_class` / `build_symbols_catalog` 未定义）

- [ ] **Step 3: 实现 `mt5_bridge.py` 与 `nuc_bridge_relay.py` 只读目录接口**

- `mt5_bridge.py`：新增 `ASSET_CLASSES_RE = re.compile(r"^[A-Z,]{0,64}$")`、`infer_asset_class`、`build_symbols_catalog`（若 IPC 断开先过 `reconnect_guard.reconnect`，遍历 `mt5.symbols_get()` 跳过非 `SYMBOL_TRADE_MODE_FULL` 合约，按需过滤 `asset_classes`）及 `@app.get("/symbols/catalog")`；
- `nuc_bridge_relay.py`：在 `do_GET` 新增 `parsed.path == "/symbols/catalog"` 分支，校验 `ASSET_CLASSES_RE` 后调用 `self._forward("GET", ...)`。

- [ ] **Step 4: 运行测试验证通过**

Run: `python3 -m unittest tests/universe_selection/test_bridge_and_relay_catalog.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add p1_hk_bridge/mt5_bridge.py p2_n8n_workflows/nuc_bridge_relay.py tests/universe_selection/test_bridge_and_relay_catalog.py
git commit -m "feat(universe): add read-only /symbols/catalog to HK bridge and NUC relay whitelist"
```

---

### Task 3: NUC `:8702` 选标门面（15m 目录缓存 + 强制 70% IS 截断 + 可降级 OpenBB 宏观 + 提案代理）

**Files:**
- Modify: `p3_research_pipeline/backtest_engine/oos_backtest_service.py:29-45,216-255`
- Test: `tests/universe_selection/test_oos_universe_endpoints.py`

**Interfaces:**
- Consumes: Task 2 的 `:8701/symbols/catalog` 与现有 `:8701/rates`；`quant_ops.symbol_registry`、`market_bars`、`macro_indicators`、`blackout_events`；可选 `OPENBB_MACRO_BASE_URL`（`:8090`）；本机 `N8N_BASE_URL`（`127.0.0.1:5678`）。
- Produces（均复用现有 `BACKTEST_AUTH_TOKEN` Bearer 鉴权）:
  - `fetch_universe_catalog(refresh: bool = False, asset_classes: str = "FX,METAL,INDEX,ENERGY") -> dict[str, Any]` & `GET /universe/catalog`
  - `fetch_universe_is_snapshot(symbol: str, timeframe: str = "D1", count: int = 500) -> dict[str, Any]` & `GET /universe/is_snapshot`（仅允许 `timeframe == "D1"`，`count <= 500`，服务端强制按 `IS_RATIO=0.70` 截断丢弃后 30% OOS）
  - `fetch_macro_context() -> dict[str, Any]` & `GET /universe/macro_context`（返回 `{"macro_source_mode": "hybrid_openbb"|"mt5_only_fallback", "openbb_status": str, "db_macro_indicators": list, "recent_blackouts": list, "openbb_data": dict}`）
  - `forward_universe_proposal(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]` & `POST /universe/propose`（校验 `proposal_id`/`action_type`/`proposed_symbols` 后转发 `http://127.0.0.1:5678/webhook/wf10/universe-propose`）。

- [ ] **Step 1: 编写失败的 IS 截断防泄露、缓存、OpenBB 降级与提案代理测试**

在 `tests/universe_selection/test_oos_universe_endpoints.py` 编写（覆盖 Review Focus #1 和 #3）：
- `test_is_snapshot_truncates_unregistered_symbol_to_70_percent`: 模拟 `market_bars` 为空、HK `:8701/rates` 返回 200 根 D1 K 线，断言返回 `len(bars) == 140`（严格前 70%），最后 60 根 OOS 绝不出现在返回值中，且传入 `timeframe="M15"` 抛出 `ValueError`；
- `test_catalog_uses_15m_ttl_cache_and_supports_refresh`: 连续两次调用仅触发 1 次上游 `:8701` 请求，传 `refresh=True` 触发第 2 次；
- `test_macro_context_degrades_gracefully_when_openbb_timeout_or_invalid`: 模拟 `:8090` 超时/抛出 `URLError`/返回非 JSON，断言函数不抛异常，返回 `macro_source_mode == "mt5_only_fallback"`、`openbb_status == "degraded_fallback"` 且保留 DB `macro_indicators` 数据；
- `test_forward_universe_proposal_validates_payload_and_proxies_locally`: 缺少 `proposed_symbols` 或非法 `action_type` 抛 `ValueError`；合法请求正确 POST 至 `N8N_BASE_URL + "/webhook/wf10/universe-propose"`。

- [ ] **Step 2: 运行测试验证失败**

Run: `python3 -m unittest tests/universe_selection/test_oos_universe_endpoints.py -v`
Expected: FAIL（新增函数尚未实现）

- [ ] **Step 3: 在 `oos_backtest_service.py` 实现 4 个选标辅助函数与路由分支**

- 新增环境变量读取：`RELAY_BASE_URL`（默认 `http://172.17.0.1:8701`）、`RELAY_AUTH_TOKEN`、`N8N_BASE_URL`（默认 `http://127.0.0.1:5678`）、`OPENBB_MACRO_BASE_URL`（默认 `http://127.0.0.1:8090`）、`OPENBB_MACRO_ENDPOINTS_JSON`（默认 `""`）、`OPENBB_TIMEOUT_SEC`（默认 `3`）、`CATALOG_CACHE_TTL_SEC`（默认 `900`）；
- `fetch_universe_is_snapshot` 强制校验 `timeframe == "D1"`、`10 <= count <= 500`、`SYMBOL_RE.match(symbol)`，并在 NUC 侧用现有 `split_is_oos()` 丢弃后 30% OOS；
- `POST /universe/propose` 校验请求体 `<= 512KB` 及必填字段后仅向本机 `N8N_BASE_URL` 转发，透传状态码与响应体。

- [ ] **Step 4: 运行测试验证通过**

Run: `python3 -m unittest tests/universe_selection/test_oos_universe_endpoints.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add p3_research_pipeline/backtest_engine/oos_backtest_service.py tests/universe_selection/test_oos_universe_endpoints.py
git commit -m "feat(universe): add catalog cache, 70% IS snapshot, degradable macro context, and WF-10 proxy on :8702"
```

---

### Task 4: Mac 端确定性选标评分引擎 + Gemini Neon 研判提案 CLI

**Files:**
- Create: `p3_research_pipeline/mac_dev_kit/universe_scoring.py`
- Create: `p3_research_pipeline/mac_dev_kit/mac_universe_selector.py`
- Test: `tests/universe_selection/test_universe_scoring_and_selector.py`

**Interfaces:**
- Consumes: Task 3 `:8702` 的 4 个 `/universe/*` 接口；Mac Hermes 网关 `researcher (:8651)` 与 `constructor (:8652)`（OpenAI 兼容 `/v1/chat/completions`）。
- Produces:
  - `universe_scoring.py`:
    - `compute_atr14(bars: list[dict[str, Any]]) -> float`
    - `evaluate_granularity(spec: dict[str, Any], atr14_d1: float, reference_equity: float = 100000.0, small_account_equity: float = 10000.0, risk_pct: float = 0.005) -> dict[str, Any]`
    - `compute_return_correlations(candidate_bars: dict[str, list[dict[str, Any]]], active_bars: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, float]]`
    - `score_universe_candidates(catalog_symbols: list[dict[str, Any]], bars_by_symbol: dict[str, list[dict[str, Any]]], active_symbols: list[str], reference_equity: float = 100000.0, small_account_equity: float = 10000.0, now_ts: int | None = None) -> dict[str, Any]`
    - `rank_active_pool_for_strategy(active_specs: list[dict[str, Any]], bars_by_symbol: dict[str, list[dict[str, Any]]], style: str) -> list[dict[str, Any]]`
  - `mac_universe_selector.py`:
    - `resolve_mac_model_identity(role: str, gateway_response_model: str | None) -> tuple[str, str]`（防别名污染：`{"researcher","constructor","quantdev",""}` → `("google-oauth", "gemini-4-neon")`）
    - CLI 支持 `--mode propose`（含 `--dry-run`、`--reference-equity`、`--include-asset-classes`、`--max-new`）与 `--mode rank-for-strategy --style trend|mean_reversion|volatility`。

- [ ] **Step 1: 编写失败的确定性打分、双层粒度、相关性与别名防污染测试**

在 `tests/universe_selection/test_universe_scoring_and_selector.py` 编写（覆盖 Review Focus #2 和 #4）：
- `test_granularity_nas100_passes_100k_with_small_account_warning`: 构造 `NAS100.` 规格 + `ATR14_D1=300`，断言 `hard_pass is True`、`small_account_warning is True`、`min_lot_risk_usd == 75.0`；构造单笔最小手风险 `600 USD` 品种断言 `hard_pass is False` 且原因含 `GRANULARITY_FAIL`；
- `test_hard_filters_reject_stale_quotes_short_history_and_high_spread`: 验证 >72h 僵尸报价、<120 根 D1 K 线、点差/ATR > 15% 均被淘汰并归入 `rejected` 清单；
- `test_correlation_penalizes_collinear_assets_and_rewards_orthogonal`: 验证与 `XAUUSD-ECN` 相关系数 `0.95` 的候选相关性得分显著低于相关系数 `0.05` 的候选；
- `test_rank_active_pool_for_strategy_distinguishes_trend_vs_mean_reversion`: 验证高 Kaufman 效率比（单边趋势序列）在 `trend` 模式排第一，震荡序列在 `mean_reversion` 模式排第一；
- `test_resolve_mac_model_identity_blocks_role_alias_pollution`: 断言输入 `("researcher", "researcher")` 或 `("constructor", None)` 返回 `("google-oauth", "gemini-4-neon")`，输入 `("researcher", "gemini-4-neon-exp")` 保留真实上游 ID。

- [ ] **Step 2: 运行测试验证失败**

Run: `python3 -m unittest tests/universe_selection/test_universe_scoring_and_selector.py -v`
Expected: FAIL（模块尚未创建）

- [ ] **Step 3: 实现 `universe_scoring.py` 与 `mac_universe_selector.py`**

- `universe_scoring.py` 严格按 Spec 5.4 权重（成本效率 30% + 持有成本 15% + 风控粒度 20% + 流动性/风格 15% + 低相关增量 20%）输出 `shortlist`（Top 15）、`rejected`、`correlation_matrix`、`pool_capacity_remaining`（`12 - len(active_symbols)`）；
- `mac_universe_selector.py` 通过环境变量读取 `BACKTEST_URL`（默认 `http://127.0.0.1:8702`）、`BACKTEST_AUTH_TOKEN`、`MAC_RESEARCHER_URL`/`KEY`、`MAC_CONSTRUCTOR_URL`/`KEY`、`MAC_RESEARCHER_MODEL_ID`（默认 `gemini-4-neon`）；调用 Gemini Neon 时明确禁止触发交互式终端工具，提取结构化 JSON 并校验所有推荐品种均来自确定性 `shortlist`（防止 LLM 幻觉造假品种名），非 `--dry-run` 时提交至 `POST /universe/propose`。

- [ ] **Step 4: 运行测试验证通过**

Run: `python3 -m unittest tests/universe_selection/test_universe_scoring_and_selector.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add p3_research_pipeline/mac_dev_kit/universe_scoring.py p3_research_pipeline/mac_dev_kit/mac_universe_selector.py tests/universe_selection/test_universe_scoring_and_selector.py
git commit -m "feat(universe): implement deterministic 5-dim universe scorer and Mac Gemini Neon selector CLI"
```

---

### Task 5: NUC `WF-10` 标的准入对抗评审工作流（含 Fail-Closed AAIA 黑匣子）

**Files:**
- Create: `p3_5_aaia_blackbox/n8n_workflows/WF-10_universe_admission_review.json`
- Test: `tests/universe_selection/test_n8n_workflows_universe.py`（Task 5 创建并验证 `WF-10`，Task 7 扩展覆盖 `WF-01 v3`/`WF-02 v3`/`WF-09`）

**Interfaces:**
- Consumes: Task 1 `universe_proposals`、Task 2 `:8701/symbols/catalog`、NUC `risk` (`172.17.0.1:8644`, `deepseek-reasoner`)、`agent_decision_log`。
- Produces: Webhook `POST /webhook/wf10/universe-propose` 完整 n8n 编排工作流 JSON（严格沿用 Hex 编码防 Postgres v2.5 逗号拆参，脱敏占位凭据，零真实密钥）。

- [ ] **Step 1: 编写失败的 `WF-10` 工作流结构与安全审计测试**

在 `tests/universe_selection/test_n8n_workflows_universe.py` 断言：
- `WF-10_universe_admission_review.json` 为合法 JSON；
- Webhook 路径为 `wf10/universe-propose`；
- 包含独立调用 `:8701/symbols/catalog` 复核节点、`universe_proposals` 写入节点、调用 `172.17.0.1:8644/v1/chat/completions`（超时 `>= 180000`）二防风控节点、使用 `decode($..., 'hex')` 写入 `agent_decision_log` 的 Fail-Closed 节点（同时记录 `L1_RESEARCH` 与 `L2_CHALLENGE`）、以及飞书审批通知节点（使用脱敏占位 URL，不含真实 hook/secret）。

- [ ] **Step 2: 运行测试验证失败**

Run: `python3 -m unittest tests/universe_selection/test_n8n_workflows_universe.py -v`
Expected: FAIL（`WF-10` JSON 尚未创建）

- [ ] **Step 3: 编写 `p3_5_aaia_blackbox/n8n_workflows/WF-10_universe_admission_review.json`**

核心节点流：
1. `Webhook (wf10/universe-propose)` → 2. `校验提案与拉取HK实时目录 (:8701/symbols/catalog)` → 3. `确定性核验品种存在性与12品种上限 (Code)` → 4. `写入 universe_proposals (pending_risk, Hex)` → 5. `调用二防 risk (:8644 deepseek-reasoner)` → 6. `解析风控veto并编码AAIA双防线黑匣子记录 (Code, Hex)` → 7. `Fail-Closed 写入 agent_decision_log (L1_RESEARCH + L2_CHALLENGE)` → 8. `更新 universe_proposals 为 pending_cio` → 9. `推送飞书 CIO 审批卡片` → 10. `返回 Webhook JSON`。

- [ ] **Step 4: 运行测试验证通过**

Run: `python3 -m unittest tests/universe_selection/test_n8n_workflows_universe.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add p3_5_aaia_blackbox/n8n_workflows/WF-10_universe_admission_review.json tests/universe_selection/test_n8n_workflows_universe.py
git commit -m "feat(universe): add WF-10 universe admission review workflow with DeepSeek risk challenge and AAIA logging"
```

---

### Task 6: 人类 CIO 标的审批与落库 CLI（支持部分批准 + 下架防冲突 + 自动回补）

**Files:**
- Create: `p3_5_aaia_blackbox/05_approve_universe_proposal.py`
- Test: `tests/universe_selection/test_approve_universe_proposal.py`

**Interfaces:**
- Consumes: Task 1 `universe_proposals` & `symbol_registry`、`agent_decision_log`、`strategy`、`research_queue`、`p3_research_pipeline/02_backfill_historical_bars.py`。
- Produces:
  - `validate_retire_conflicts(symbols_to_retire: list[str], active_strategies: list[dict[str, Any]], pending_jobs: list[dict[str, Any]], force_retire: bool) -> list[str]`
  - `build_approval_plan(proposal: dict[str, Any], decision: str, approve_symbols: list[str] | None, override_veto: bool, active_count: int, max_active_symbols: int = 12) -> dict[str, Any]`
  - CLI `05_approve_universe_proposal.py --proposal-id <ID> --decision approve|reject [--approve-symbols A,B] [--override-veto] [--force-retire] [--skip-backfill] --reason "..."`（双模 PG 连接：支持 `QUANT_PG_HOST` 直连与 `docker exec` 回退）。

- [ ] **Step 1: 编写失败的审批逻辑、部分批准、二防否决拦截与下架冲突测试**

在 `tests/universe_selection/test_approve_universe_proposal.py` 编写（覆盖 Review Focus #5）：
- `test_veto_blocks_approval_without_override_flag`: 二防 `risk_review.veto_flag=True` 且 `override_veto=False` 时抛出 `ValueError`；传 `override_veto=True` 放行；
- `test_partial_approval_marks_partially_approved_and_enforces_research_only`: 提案含 3 个品种、`approve_symbols=["EURUSD-ECN","USOUSD"]` 时，返回 `next_status == "partially_approved"`、仅 2 个进入 `to_onboard` 且每项强制 `status == "research_only"`；
- `test_pool_capacity_cap_blocks_exceeding_12_symbols`: 当前活跃 11 个且试图净增 2 个时抛 `ValueError`；
- `test_retire_conflict_hard_blocks_active_g4_g6_or_running_queue`: 待下架品种存在 `stage='G5'` 策略或 `research_queue.status='running'` 时，未传 `force_retire` 返回非空冲突列表并阻断；传 `force_retire=True` 放行并标记仅逻辑禁用（`status='disabled', ingest_enabled=False, universe_tier='retired'`）。

- [ ] **Step 2: 运行测试验证失败**

Run: `python3 -m unittest tests/universe_selection/test_approve_universe_proposal.py -v`
Expected: FAIL（脚本尚未创建）

- [ ] **Step 3: 实现 `p3_5_aaia_blackbox/05_approve_universe_proposal.py`**

- 遵循 `02_record_cio_signoff.py` 的双模 `psql` 访问与单事务写入风格；
- 批准落库原子写入：① `agent_decision_log`（`actor='human_cio'`, `defense_line='HITL_HUMAN'`）；② `symbol_registry`（新增强制 `status='research_only', ingest_enabled=true`；下架置 `status='disabled', ingest_enabled=false, universe_tier='retired'`）；③ `universe_proposals`（状态 `applied` / `rejected` 与 `approved_symbols`）；
- 若存在新增标的且未传 `--skip-backfill`，逐个调用 `subprocess.run([sys.executable, backfill_script, "--symbol", sym], shell=False)` 完成同源历史 K 线回补，`chmod +x`。

- [ ] **Step 4: 运行测试验证通过**

Run: `python3 -m unittest tests/universe_selection/test_approve_universe_proposal.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add p3_5_aaia_blackbox/05_approve_universe_proposal.py tests/universe_selection/test_approve_universe_proposal.py
git commit -m "feat(universe): add CIO universe approval CLI with partial approval, retire conflict guard, and auto-backfill"
```

---

### Task 7: 全仓去静态品种硬编码（`WF-01 v3` / `WF-02 v3` / `WF-09` / Hermes 脚本 / Web 控制台）

**Files:**
- Create: `p2_n8n_workflows/WF-01_market_bars_ingest_v3_dynamic_selfheal.json`
- Move to archive: `p2_n8n_workflows/WF-01_market_bars_ingest_v2_selfheal.json` & `p3_research_pipeline/WF-01_market_bars_ingest_v2.json` → `archive/n8n_workflows_legacy/`
- Create: `p3_5_aaia_blackbox/n8n_workflows/WF-02_macro_blackout_events_v3_dynamic_aaia.json`
- Move to archive: `p3_5_aaia_blackbox/n8n_workflows/WF-02_macro_blackout_events_v2_aaia.json` → `archive/n8n_workflows_legacy/`
- Modify: `p3_5_aaia_blackbox/n8n_workflows/WF-09_mac_queue_dispatcher_v2_aaia.json`
- Modify: `p0_setup/03_init_mac_hermes_profiles.sh`
- Modify: `p0_setup/02_init_nuc_hermes_profiles.sh`
- Modify: `p3_5_aaia_blackbox/web_console/app/config.py:30-37`
- Modify: `p3_5_aaia_blackbox/web_console/app/db_client.py` & `p3_5_aaia_blackbox/web_console/app/main.py:94-102,338-395`
- Modify: `tests/universe_selection/test_n8n_workflows_universe.py`
- Create: `tests/universe_selection/test_decoupling_and_supply_chain.py`

**Interfaces:**
- Consumes: `symbol_registry(symbol, ingest_enabled, ingest_timeframes, blackout_tags)`；Task 4 模型映射约定（`google-oauth / gemini-4-neon`）。
- Produces:
  - `db_client.py`: `fetch_active_symbols(cfg: ConsoleConfig) -> list[str]`（失败时兜底返回 `["XAUUSD-ECN", "NAS100."]`）
  - `WF-01 v3`（动态 `symbol_registry` + HK `/diagnose` + 单次 IPC 自愈）
  - `WF-02 v3`（动态 `symbol_registry` + `blackout_tags` + AAIA 黑匣子）
  - 非破坏性 `03_init_mac_hermes_profiles.sh`（保护 Google OAuth 现网配置）。

- [ ] **Step 1: 编写失败的去硬编码、OAuth 保护与供应链一致性测试**

在 `tests/universe_selection/test_n8n_workflows_universe.py` 与 `tests/universe_selection/test_decoupling_and_supply_chain.py` 断言：
- `WF-01_market_bars_ingest_v3_dynamic_selfheal.json` 同时包含 `symbol_registry` 动态查询节点与 `/diagnose` + `/admin/reconnect-mt5` 自愈节点，且不包含写死的双品种数组；
- `WF-02_macro_blackout_events_v3_dynamic_aaia.json` 包含 `symbol_registry` 查询节点与 `blackout_tags` 动态拼接逻辑，并保留 `agent_decision_log` Hex 写入；
- `WF-09_mac_queue_dispatcher_v2_aaia.json` 不再硬编码 `omlx-local` 给 `researcher`/`constructor`，而是对角色别名做映射落入 `google-oauth` / `gemini-4-neon`；
- `p0_setup/03_init_mac_hermes_profiles.sh` 通过 `bash -n`，且对 `researcher`/`constructor` 不强写 `provider: openai-api` 覆盖已有 OAuth 配置，SOUL 不含写死的 `专注于 XAUUSD-ECN 与 NAS100`；
- `web_console/app/config.py` 中 `researcher`/`constructor` 模型标注含 `gemini-4-neon`；`db_client.fetch_active_symbols` 在数据库返回 `["XAUUSD-ECN","EURUSD-ECN"]` 时动态返回该列表，数据库异常时安全回退默认双品种。

- [ ] **Step 2: 运行测试验证失败**

Run: `python3 -m unittest tests/universe_selection/test_n8n_workflows_universe.py tests/universe_selection/test_decoupling_and_supply_chain.py -v`
Expected: FAIL

- [ ] **Step 3: 落地所有工作流升级、脚本非破坏性更新与 Web 控制台去硬编码**

- 创建 `WF-01 v3` 与 `WF-02 v3`，将旧分叉 3 份 JSON 移入 `archive/n8n_workflows_legacy/` 并更新其 `README.md`；
- 更新 `WF-09_mac_queue_dispatcher_v2_aaia.json` 的编码节点：若 `target_agent` 为 `researcher`/`constructor` 且 `response.model` 为空或命中角色别名，写入 `model_provider='google-oauth'`、`model_id='gemini-4-neon'`；`quantdev` 保留 `omlx-local` / `Qwen4-35B-A3B-4bit` 默认值；
- 更新 `03_init_mac_hermes_profiles.sh`（默认跳过修改 `researcher`/`constructor` 的 `model.provider`/`base_url` 与 OAuth 凭据，仅更新去硬编码 `SOUL.md` 与 `API_SERVER_HOST/PORT/KEY`；新增 `--configure-quantdev-omlx` 逻辑仅按需配 `quantdev`）与 `02_init_nuc_hermes_profiles.sh`（`risk`/`macro` SOUL 去双品种硬编码）；
- 更新 `web_console/app/config.py`、`db_client.py`、`main.py`（`HkDiagnoseReq.symbols` / `HkHealReq.symbols` 默认改为空字符串，未传时自动调用 `fetch_active_symbols(cfg)`）。

- [ ] **Step 4: 运行全量测试验证通过**

Run: `python3 -m unittest discover -s tests/universe_selection -v`
Expected: ALL PASS

- [ ] **Step 5: Commit**

```bash
git add p2_n8n_workflows/ p3_research_pipeline/ p3_5_aaia_blackbox/ p0_setup/ archive/n8n_workflows_legacy/ tests/universe_selection/
git commit -m "feat(universe): merge WF-01 v3, dynamize WF-02 v3/Hermes/Web console, and align Gemini Neon OAuth metadata"
```

---

### Task 8: 文档总览更新、OpenBB 前置探测指引与全仓合规验收

**Files:**
- Create: `p3_research_pipeline/README_Universe_Selection_部署与验收手册.md`
- Modify: `README.md`
- Modify: `Quant_Team_系统全景架构与P0-P3里程碑总览.md`

**Interfaces:**
- Consumes: Task 1–7 全部新增/升级交付物。
- Produces: 可直接逐行执行的部署、OpenBB `:8090/openapi.json` 前置只读探测、实机验收与回滚手册，以及更新后的仓库 SSOT 总览。

- [ ] **Step 1: 编写部署与实弹验收手册并更新 `README.md` 与全景总览**

- 手册精确到行包含：① NUC 侧只读探测 `curl -sS http://127.0.0.1:8090/openapi.json | head -c 1000` 确认 OpenBB 实际路由；② `./scripts/sync_to_nuc.sh` 同步与 `./06_run_universe_db_init.sh` 建表；③ HK 重启 `mt5_bridge.py`、NUC 重启 `quant-bridge-relay` 与 `quant-backtest`；④ n8n 导入 `WF-01 v3`、`WF-02 v3`、`WF-10` 并停用旧版；⑤ Mac 侧 `--dry-run` 与正式提案提交 → NUC 二防挑战 → `05_approve_universe_proposal.py` 审批与自动回补验收命令；
- 同步更新 `README.md` 与 `Quant_Team_系统全景架构与P0-P3里程碑总览.md` 反映最新 8 条现行工作流（新增 `WF-10`、`WF-01 v3`、`WF-02 v3`）与 Mac Gemini Neon 配置基线。

- [ ] **Step 2: 运行全仓静态语法、类型注解、Shell 严格模式、JSON、断链与 CISA 密钥零泄露总验收**

Run:
```bash
python3 -m unittest discover -s tests/universe_selection -v
```
并执行全仓 Python `ast.parse` + 返回类型注解检查 + `bash -n` + `set -euo pipefail` + JSON 解析 + Markdown 相对链接零断链 + CISA 凭据零泄露总检。
Expected: 全部 0 错误、0 缺失返回类型注解、0 断链、0 凭据命中。

- [ ] **Step 3: Commit**

```bash
git add README.md Quant_Team_系统全景架构与P0-P3里程碑总览.md p3_research_pipeline/README_Universe_Selection_部署与验收手册.md docs/superpowers/specs/2026-12-18-universe-selection-design.md docs/superpowers/plans/2026-12-18-universe-selection.md
git commit -m "docs(universe): add deployment runbook and sync SSOT overview for dynamic universe selection"
```
