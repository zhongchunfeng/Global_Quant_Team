# Mac 3 席实战量化研究闭环 + `:8702` / `WF-05` / `WF-06` 四席硬伤加固实施计划

> **日期**：2026-12-29  
> **目标阶段**：P3.8（一防研发闭环工程化 + 二防回测/评审尺子机构级加固）  
> **Obsidian 归档同源路径**：`/Users/spooner/Library/Mobile Documents/iCloud~md~obsidian/Documents/SecondBrain/07-public/Antigravity Projects/Quant_Team_Blueprint/p3_research_pipeline/Mac3席实战研究闭环与回测评审加固_Implementation_Plan.md`

---

## 一、全链路物理顺序与施工安排

按「先校准尺子 → 再搭 Mac 3 席工厂 → 最后实战首跑」的依赖顺序推进，共 4 个 Phase、10 个原子任务：

### Phase 1：校准 `:8702` 回测内核与 `WF-05` / `WF-06` 尺子（根治上次四席 AI 挑出的 6 项硬伤）
1. **Task 1 (`engine_core.py`)**：
   - 修复 `regime_breakdown` 先舍入再汇总导致的 `0.06` 对账尾差；
   - 新增 `l0_gate_active` 与 `risk_history_coverage_pct` 消除 `l0_mode="off"` 却显示 `100%` 覆盖的矛盾；
   - 补齐机构级归因：`r_multiple_summary`（逐笔 R 分布、Profit Factor、Top1/Top5 盈利占比、最长水下天数）、`long_short_breakdown`（解释空单正向 Swap）、`buy_and_hold_benchmark`（Alpha 分解）、`swap_spec_snapshot`（券商真实 Swap 原值）、`gap_through_sl_loss_usd` 与 `gap_extra_slippage_usd` 拆分、以及引擎硬保证的 `execution_protocol`（无前视与撮合顺序声明）。
2. **Task 2 (`oos_backtest_service.py` / `sandbox_runner.py`)**：
   - `split_is_oos` 增加 Purge/Embargo 物理隔离带（`M15: 288`, `H1: 72`, `H4: 18`, `D1: 5`）并输出 `split_meta`；
   - `/evaluate/is` 与 `/evaluate/oos` 默认基准净值升级为 `100,000 USD`、默认 L0 联动为 `scale_and_halt_crisis`；
   - 接收诚实申报的 `is_trials_count`，计算 `effective_n_trials = max(total_oos_trials + 1, is_trials_count)`，明确区分 `is_deflated_sharpe_prob` 与 `oos_deflated_sharpe_prob`，输出完整 `gate_policy` 并真正执行门禁校验；
   - `log_oos_eval` 返回真实 `oos_eval_id`。
3. **Task 3 (`WF-05` / `WF-06` / `05_run_g0_g4_promotion.py`)**：
   - `WF-05` 透传 `initial_equity=100000`、`l0_risk_gate_mode=scale_and_halt_crisis`、`is_trials_count`；以单事务 CTE 将 `gate_artifact.id`（`artifact_id`）与 `oos_eval_id` 写入 `audit_log`，支持分角色推进（`G0=researcher`, `G1=constructor`, `G2=quantdev`, `G3=backtest_engine`）；
   - `WF-06` 在 `gate_artifacts` 补上 `ga.id` 供合规席核验指针链，并将 `report_text` 核心披露同步给 `risk` 与 `compliance`；
   - `05_run_g0_g4_promotion.py` 支持 `--dossier-file` 自动吞入 Mac 3 席 G2 研究档案。

### Phase 2：初始化 Mac 工作区与 3 席专属量化技能
4. **Task 4 (`00_nuc_tunnel.sh` + `01_init_mac_workspace.sh`)**：
   - 保持 NUC 最小暴露（`:3001` 仅 `127.0.0.1`、`:8702` 仅 `172.17.0.1`），通过幂等本地 SSH 隧道接入；
   - 以最小特权 `quantdev` 账号初始化 `~/quant_workspace/quant-strategies`（凭证走 macOS Keychain，零 `.git/config` 明文），并按 `feat/sync-sdk-templates` PR 同步 SDK 与模板。
5. **Task 5 (`hermes_skills/` + `install_mac_skills.sh`)**：
   - 为 `researcher`、`quantdev`、`constructor` 分别沉淀并安装符合 Hermes 0.23+ frontmatter 格式的专属量化 `SKILL.md`。

### Phase 3：Mac 3 席一键闭环编排器
6. **Task 6 (`mac_research_pipeline.py` + 升级 `local_is_research.py`)**：
   - 纯标准库、Type Hints、PEP 8、零明文凭据（自动读取本机 `~/.hermes/profiles/{role}/.env` 与 `0600` 的 `~/.config/quant-team/mac_research.env`）；
   - 完整 6 步可断点续跑闭环：IS 画像采集 → `researcher (:8651)` 立项（<=6 组稀疏邻域）→ `quantdev (:8653)` 编码+AST 审计（自动回炉 <=2 轮）→ `:8702/evaluate/is` 100k L0 邻域体检 + L0 A/B 对比 → `constructor (:8652)` 组合正交审查 → 生成 G2 研究档案并自动提 Gitea `feat/<strategy_id>` PR（绝不自动合并 `main`）。

### Phase 4：验证、安全终审、上线与首次实跑
7. **Task 7**：补齐单元测试（`test_backtest_hardening.py` + `test_mac_research_pipeline.py`）并全量跑绿 `tests/p4_execution/`；
8. **Task 8**：派 `tokless-reviewer` 执行 CISA 安全与架构终审；
9. **Task 9**：同步部署 NUC `:8702`、经校验后更新发布 `WF-05` & `WF-06`、安装 Mac 3 席 Skill 并初始化工作区；
10. **Task 10**：基于 3 年期 `H4` 数据实弹跑通首轮 `mac_research_pipeline.py` 并生成首条带完整证据链的 `feat/*` PR。

---

## 二、二阶风险与硬防线
- **防自动数据挖掘过拟合**：硬限制单次研究 `max_param_grid <= 6`、`max_research_rounds <= 2`，所有试验次数诚实累计进 `is_trials_count` 惩罚 DSR。
- **防 OOS 泄露**：NUC `:8702` 物理隔离 Embargo 与 OOS，Mac 永远只碰前 70% IS。
- **防越权合入生产**：Mac 仅持 `quantdev` Token，只提 PR 绝不合并受保护 `main`。
- **防破坏已发布 n8n 工作流**：原地更新保留现有凭据绑定，严格 `validate_workflow` + `get_workflow_details` 校验后才发布。
- **兼容存量测试**：`engine_core.py` 底层接口 100% 向后兼容；极小单测夹具可显式设 `embargo_bars=0`。
