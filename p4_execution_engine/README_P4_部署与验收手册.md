---
title: "P4 部署与实弹验收手册：Demo 受控执行引擎、L1/L2/L3 硬风控与 WF-03/WF-08"
type: synthesis
tags: [P4, 执行引擎, 硬风控, MT5, WF-03, WF-08, 部署手册, QuantTeam]
last_updated: 2026-12-23
---

# P4 部署与实弹验收手册

本手册对应 [P4_Implementation_Plan.md](./P4_Implementation_Plan.md)，提供 **P4 Demo 受控执行引擎（NUC `:8704` + HK `:8700` + `WF-03/WF-08` + 回测 Swap/跳空升级 + `:8710` 只读监控）** 精确到行、幂等可重复执行的全端部署与实弹验收步骤。

> **安全红线前置声明**：
> - 严禁在命令行、脚本或 Git 仓库中硬编码任何真实密钥或飞书 Webhook URL；所有 Token 均通过受保护环境文件（`chmod 600`）或运行时安全环境变量注入。
> - P4 写通道四重物理锁死 `VTMarkets-Demo` 账号 **`1404139`** 且 **`trade_mode == 0`**，代码层不存在任何绕过实盘校验的开关。
> - NUC 执行引擎固定绑定 **`172.17.0.1:8704`**，严禁占用已由 P3.6 Global FRM V2 监听的 **`:8703`**。

---

## Step 1：Mac → NUC 代码全量幂等同步

在 **Mac 终端**先执行 `DRY_RUN=1` 演练确认同步清单无 `.env`/缓存污染，再正式同步（[scripts/sync_to_nuc.sh](../scripts/sync_to_nuc.sh) 已纳入 `p4_execution_engine` 共 7 大核心目录）：

```zsh
set -euo pipefail
cd /Users/spooner/Documents/Develop/Global_Quant_Team

# 1. 演练核验
DRY_RUN=1 ./scripts/sync_to_nuc.sh

# 2. 正式幂等同步 7 大核心目录至 NUC ~/docker/
./scripts/sync_to_nuc.sh
```

---

## Step 2：HK WinServer 2022 执行桥升级（`100.84.210.46:8700`）

将本仓库 `p1_hk_bridge/` 下的 4 个核心文件同步覆盖至 HK 宿主机 `C:\Quant\p1_hk_bridge\`：
- `p1_hk_bridge/mt5_bridge.py`
- `p1_hk_bridge/exec_risk_guard.py`
- `p1_hk_bridge/requirements.txt`
- `p1_hk_bridge/start_bridge.ps1`

在 **HK WinServer 2022 PowerShell** 中执行依赖安装与 `tzdata` 强制核验（若缺失 `tzdata`，Windows 下 `ZoneInfo("America/New_York")` 将在美股指数禁交易窗校验时 Fail-Closed 拒单）：

```powershell
$ErrorActionPreference = "Stop"
Set-Location C:\Quant\p1_hk_bridge

# 1. 安装新依赖并强制校验 tzdata>=2024.1（America/New_York 时区库）
C:\Quant\venv\Scripts\python.exe -m pip install -r requirements.txt
C:\Quant\venv\Scripts\python.exe -c "from importlib.metadata import version; from zoneinfo import ZoneInfo; print('tzdata=', version('tzdata'), 'ny=', ZoneInfo('America/New_York'))"

# 2. 生成并注入独立写密钥 BRIDGE_EXEC_HMAC_SECRET（严禁与只读 BRIDGE_HMAC_SECRET 相同！）
#    建议在安全终端生成 64 位 hex 随机串并同时留存供 NUC /etc/quant-bridge/execution.env 使用：
#    python -c "import secrets; print(secrets.token_hex(32))"
$env:BRIDGE_HMAC_SECRET = "<保持既有只读密钥，从系统安全配置读取>"
$env:BRIDGE_EXEC_HMAC_SECRET = "<填入新生成的独立64位hex写密钥，严禁复用 BRIDGE_HMAC_SECRET>"
$env:BRIDGE_EXECUTION_ENABLED = "true"
$env:BRIDGE_ALLOWED_LOGIN = "1404139"
$env:BRIDGE_EXEC_ALLOWED_IPS = "100.75.93.73"
$env:BRIDGE_EXEC_DB_PATH = "C:\Quant\p1_hk_bridge\logs\bridge_exec.db"
$env:L3_SL_GUARD_TIMEOUT_SEC = "3.0"
# 可选：HK 脱网直连飞书保底告警 Webhook
# $env:FEISHU_WEBHOOK_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/<YOUR_WEBHOOK_ID>"

# 3. 停止旧桥接进程并按最小暴露面重新后台启动（仅放行 NUC 100.75.93.73）
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -match 'mt5_bridge:app' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

.\start_bridge.ps1 -BindHost 100.84.210.46 -NucTailscaleIp 100.75.93.73

# 4. 本机核验健康态与 Demo 锁状态
Invoke-RestMethod -Uri "http://100.84.210.46:8700/health" | ConvertTo-Json -Depth 4
```

**验收标准**：
- `start_bridge.ps1` 输出 `[info] P4 执行写通道状态: ENABLED (DEMO LOCKED)`；
- `GET /health` 返回 `200 OK`；后续在 NUC 经 HMAC 只读签名访问 `/diagnose` 时，`login == 1404139` 且 `trade_mode == 0`。

---

## Step 3：NUC 数据库初始化（必须先于重启 `:8702`！）与服务上线

> **顺序铁律**：必须**先执行 `01_run_p4_db_init.sh`** 补齐 `symbol_registry.swap_rollover3days` 列，再重装/重启 `:8702` 回测服务，否则回测引擎读取合约规格列会报错。

### 3.1 非 root 初始化 P4 数据库表与 CISA 防篡改实测

在 **NUC 终端**以普通用户 `spooner` 执行（脚本内显式禁止 `root`）：

```bash
set -euo pipefail
cd ~/docker/p4_execution_engine
chmod +x 01_run_p4_db_init.sh install_execution_engine.sh 02_kill_switch_cli.py 03_p4_drill_suite.py
./01_run_p4_db_init.sh
```

**验收标准**：
- 自动补齐 `symbol_registry.swap_rollover3days` 并迁移 `exec_intent_status_check` 至 8 状态枚举；
- 新建 `execution_deals`（只追加）、`portfolio_risk_state`、`reconcile_audit`；
- 末尾 CISA 自检输出 `quant_app` 对 `execution_deals` 的 `UPDATE/DELETE` 及对 `exec_intent` / `portfolio_risk_state` / `reconcile_audit` 的 `DELETE` 均触发 `insufficient_privilege`。

### 3.2 安装并启动 NUC `:8704` 执行引擎 (`quant-exec.service`)

在 **NUC 终端**以非 root 用户 `spooner` 执行 `install_execution_engine.sh`（脚本内按需调用 `sudo`）：

```bash
set -euo pipefail
cd ~/docker/p4_execution_engine
./install_execution_engine.sh
```

该脚本自动完成以下幂等配置：
- 创建非 root 系统账号 `quant_exec`（禁止 `root` 运行）及 `/var/lib/quant-exec/tmp`（供 Docker `--network=none` 断网沙箱绑定挂载）；
- 写入 `/etc/systemd/system/quant-exec.service`，强制绑定 **`172.17.0.1:8704`**（避让 `:8703` Global FRM）；
- 初始化 `/etc/quant-bridge/execution.env`（属主 `root:root`、权限 `600`，固化 `PG_USER=quant_app` 并自动生成随机 `EXEC_AUTH_TOKEN`）。

接下来用受控编辑器完善 `/etc/quant-bridge/execution.env` 中的上游密钥与地址（严禁复用只读 `BRIDGE_HMAC_SECRET`）：

```bash
set -euo pipefail
sudo chmod 600 /etc/quant-bridge/execution.env
sudo "${EDITOR:-vi}" /etc/quant-bridge/execution.env
```

核对 `/etc/quant-bridge/execution.env` 中以下核心项已正确填入（`install_execution_engine.sh` 生成的 `HK_BRIDGE_URL` 默认即为 HK 实机 Tailscale IP `http://100.84.210.46:8700`）：
- `EXEC_AUTH_TOKEN=<脚本已自动生成，保留并记录供 n8n WF-03/08 与 CLI 使用>`
- `BRIDGE_EXEC_HMAC_SECRET=<与 Step 2 HK 端一致的独立 64 位 hex 写密钥>`
- `HK_BRIDGE_URL=http://100.84.210.46:8700`
- `NUC_RELAY_URL=http://172.17.0.1:8701`
- `RELAY_AUTH_TOKEN=<与 quant-bridge-relay 一致的只读中继 Token>`
- `FRM_RISK_GATE_URL=http://172.17.0.1:8703/api/v1/quant-team/risk-gate`
- `FRM_QUANT_SERVICE_TOKEN=<与 ~/docker/global_frm_dashboard/.env 中 FRM_QUANT_SERVICE_TOKEN 一致（引擎向后兼容回退 FRM_SERVICE_TOKEN）>`
- `GITEA_URL=http://127.0.0.1:3001`
- `GITEA_REPO=quant_cio/quant-strategies`
- `GITEA_TOKEN=<只读拉取 G5 源码的 Gitea Token>`
- `PG_USER=quant_app`
- `SANDBOX_TMP_BASE=/var/lib/quant-exec/tmp`
- `FEISHU_WEBHOOK_URL=<可选：NUC 引擎异常告警飞书 Webhook>`

启动并核验 `:8704` 健康探针：

```bash
set -euo pipefail
sudo systemctl restart quant-exec
sudo systemctl status quant-exec --no-pager -l
curl -fsS http://172.17.0.1:8704/health
```

### 3.3 升级并重启 `:8702` 回测服务 + 重建 `:8710` Web 指挥中心

在 **NUC 终端**更新 `/opt/quant-backtest`（加载 Swap/跳空回测升级）并重建 `quant_ops_console`：

```bash
set -euo pipefail
# 1. 幂等重装并重启 :8702 回测沙箱（保留既有的 /etc/quant-bridge/backtest.env）
sudo bash ~/docker/p3_research_pipeline/backtest_engine/install_backtest_service.sh
curl -fsS http://172.17.0.1:8702/health

# 2. 重建 :8710 Web 指挥中心容器以加载 P4 只读执行与对账监控面板
cd ~/docker/p3_5_aaia_blackbox/web_console
docker compose up -d --build --force-recreate
curl -fsS http://127.0.0.1:8710/healthz
```

> **浏览器刷新提示**：打开 `http://100.75.93.73:8710` 后请执行一次 **硬刷新**（macOS `Cmd+Shift+R` / Windows `Ctrl+Shift+R`），以加载最新的「P4 执行与对账监控 (只读)」面板与静态资源。

---

## Step 4：n8n 导入并绑定 `WF-03` 与 `WF-08`

在 **n8n 管理后台（`https://n8n.quuda.com` 或 `http://100.75.93.73:5678`）** 依次导入两份新工作流：
1. `p4_execution_engine/n8n_workflows/WF-03_signal_execution_pipeline.json`
2. `p4_execution_engine/n8n_workflows/WF-08_execution_reconcile_and_killswitch.json`

### 4.1 绑定 4 组独立凭据（严格隔离）

| 凭据名称（与工作流节点对应） | 凭据类型 | 关键参数与安全红线 |
| :--- | :--- | :--- |
| **`Postgres (quant_ops)`** | Postgres | 绑定最小特权账号 `quant_app` 连接 `n8n_postgres / quant_ops` |
| **`Header Auth(Execution Engine :8704)`** | Header Auth | Header Name = `Authorization`；Header Value = `Bearer <EXEC_AUTH_TOKEN>`（取自 NUC `/etc/quant-bridge/execution.env`） |
| **`Header Auth(WF-03 Inbound)`** | Header Auth | 仅用于 `WF-03` 入站 Webhook，最小特权独立随机 Token |
| **`Header Auth(WF-08 Kill-Switch Inbound)`** | Header Auth | **独立高危强鉴权 Token**（控制全平/强平），**严禁与 `WF-03` 或任何其他工作流复用** |

### 4.2 占位符替换与错误兜底

1. 在 `WF-03`（2 处）与 `WF-08`（4 处）所有飞书 HTTP 推送节点中，将 `https://open.feishu.cn/open-apis/bot/v2/hook/REPLACE_WITH_YOUR_FEISHU_WEBHOOK` 替换为真实的飞书机器人 Webhook 地址；
2. 在两个工作流的 `Settings → Error Workflow` 中均绑定统一的告警兜底 **`errorWorkflow`**；
3. 保存后将 `WF-03` 与 `WF-08` 切换为 **`Active`**。

---

## Step 5：首批 `XAUUSD-ECN H1` 策略含 Swap/跳空重跑与 CIO 签字放行 G5 SOP

根据人类 CIO 决议，P4 上线后必须先用已补齐 Swap/跳空成本的新尺子重测基线，仅放行 **1 个 `XAUUSD-ECN H1` 策略**进入 `G5` Demo 连续运行 1–2 周采集真实滑点与 Swap TCA 数据：

### 5.1 含 Swap/跳空重跑 `G2 → G3 → G4`

在 **NUC 终端**（或通过 `WF-05` / `WF-06` Webhook）使用已补齐 Swap/跳空建模的 `:8702` 重跑 `XAUUSD-ECN H1` 基线（核验 `swap_cost_usd`、`gap_slippage_cost_usd`、`rollover_nights`、`gap_stop_count` 指标，并确保策略源码已合规合并至 Gitea `main` 分支且与 `gate_artifact.git_commit` 一致）：

```bash
set -euo pipefail
cd ~/docker/p3_research_pipeline

# 按需读取 BACKTEST_AUTH_TOKEN 运行基线 G0->G1->G2->G3 及 WF-06 (G4) 四方对抗评审
export BACKTEST_AUTH_TOKEN="$(sudo grep '^BACKTEST_AUTH_TOKEN=' /etc/quant-bridge/backtest.env | cut -d= -f2-)"
python3 05_test_baseline_g0_g4.py --n8n-url http://127.0.0.1:5678 --backtest-url http://172.17.0.1:8702
```

### 5.2 人类 CIO 签字放行进入 `G5`

待 `WF-06` 投委会报告送达且人类 CIO 复核无误后，在 **NUC 终端**执行 `02_record_cio_signoff.py` 写入不可篡改 `agent_decision_log`（`defense_line = 'HITL_HUMAN'`）并将 `strategy.stage` 推进至 `G5`：

```bash
set -euo pipefail
cd ~/docker/p3_5_aaia_blackbox

# 将 <STRATEGY_ID> 替换为 5.1 产出并通过 WF-06 评审的 XAUUSD-ECN H1 策略 ID
python3 02_record_cio_signoff.py \
  --strategy-id "<STRATEGY_ID>" \
  --decision approve \
  --promote-g5 \
  --capital-cap 10000 \
  --reason "已复核含 Swap/跳空真实成本指标与 WF-06 投委会纪要，批准首批单个 XAUUSD-ECN H1 策略进入 G5 Demo 观测 1-2 周"
```

---

## Step 6：实弹红蓝演练与紧急熔断 CLI SOP

### 6.1 离线全真回归演练（6/6 PASS）

```bash
set -euo pipefail
cd /Users/spooner/Documents/Develop/Global_Quant_Team
python3 p4_execution_engine/03_p4_drill_suite.py --mode local-sim
```

核验输出 JSON 中 `"all_passed": true`，6 项闭环实证（实盘越界 403 拦截、同 `intent_id` 并发幂等、L3 补挂 SL 失败 3s 市价强平、L1 日损/频控/禁交窗/3x 点差拦截、Kill Switch、Dead-man + >=99% 信号一致性）全部为 `true`。

### 6.2 实机安全预检与只读写签名探针（不自动发出强平单）

在 **NUC 终端**从受保护文件加载读写密钥后运行 `--mode demo-live --confirm-demo-1404139`（核验 `:8704/health`、HK `:8700/diagnose` 确认 `login == 1404139 && trade_mode == 0`，并对 `/exec/intent/drill_probe_nonexistent` 执行非破坏性写通道 HMAC 验签探针）：

```bash
set -euo pipefail
cd ~/docker/p4_execution_engine

# 从受控环境文件临时导出密钥（严禁硬编码；HK 只读 HMAC 密钥从 relay env 读取）
export BRIDGE_EXEC_HMAC_SECRET="$(sudo grep '^BRIDGE_EXEC_HMAC_SECRET=' /etc/quant-bridge/execution.env | cut -d= -f2-)"
export BRIDGE_HMAC_SECRET="$(sudo grep '^BRIDGE_HMAC_SECRET=' /etc/quant-bridge/relay.env | cut -d= -f2-)"
export EXEC_ENGINE_URL="http://172.17.0.1:8704"
export HK_BRIDGE_URL="http://100.84.210.46:8700"

python3 03_p4_drill_suite.py --mode demo-live --confirm-demo-1404139
```

Demo 运行 1–2 周后，可执行离线重放 vs 实盘 `exec_intent` 信号一致性校验（门槛 `>= 99%`）：

```bash
set -euo pipefail
cd ~/docker/p4_execution_engine
python3 03_p4_drill_suite.py --mode demo-live --confirm-demo-1404139 --parity-only \
  --replay-json /path/to/offline_replay_signals.json \
  --live-intents-json /path/to/live_exec_intents.json
```

### 6.3 人类 CIO 紧急熔断与运维 CLI SOP（`02_kill_switch_cli.py`）

以下命令均严格支持 `--dry-run` 脱敏预检（绝不打印明文 `EXEC_AUTH_TOKEN`），`flatten` 缺失 `--confirm-flatten` 时代码硬拒绝：

```bash
set -euo pipefail
cd ~/docker/p4_execution_engine

export EXEC_ENGINE_URL="http://172.17.0.1:8704"
export CIO_OPERATOR="cio_spooner"
export EXEC_AUTH_TOKEN="$(sudo grep '^EXEC_AUTH_TOKEN=' /etc/quant-bridge/execution.env | cut -d= -f2-)"

# 1. 查看 :8704 执行引擎健康状态（免 Token）
python3 02_kill_switch_cli.py status

# 2. 冻结新开仓（保留已有带 SL 持仓；可加 --dry-run 先预检）
python3 02_kill_switch_cli.py freeze --scope all --reason "CIO 人工紧急冻结新开仓"
# 按单策略或单品种冻结示例：
# python3 02_kill_switch_cli.py freeze --scope magic --magic 41001 --strategy-id "<STRATEGY_ID>" --reason "单策略回撤异动暂停"
# python3 02_kill_switch_cli.py freeze --scope symbol --symbol "XAUUSD-ECN" --reason "黄金流动性异常暂停"

# 3. 紧急全平并冻结（必须显式传 --confirm-flatten）
python3 02_kill_switch_cli.py flatten --scope all --confirm-flatten --reason "极端风险事件紧急全平冻结"

# 4. 人工复盘后按需解锁（必须显式指定解锁项与原因）
python3 02_kill_switch_cli.py unlock \
  --unlock-bridge \
  --unlock-daily-loss \
  --reason "CIO 复盘确认风险事件结束，解除全局与日损锁"
# 解锁单个 magic / symbol / strategy 示例：
# python3 02_kill_switch_cli.py unlock --unlock-magic 41001 --unlock-strategy "<STRATEGY_ID>" --reason "策略参数校准后恢复"

# 5. 手动触发 WF-08 三向对账（PG vs HK MT5 vs L3 SL）
python3 02_kill_switch_cli.py reconcile
```
