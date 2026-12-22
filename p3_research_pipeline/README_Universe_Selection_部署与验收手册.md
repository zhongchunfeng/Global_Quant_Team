# P3.7 动态标的物选择模块（Universe Selection · `WF-11`）部署与实弹验收手册

> **阶段编号说明（2026-12-22 合龙统一）**：因 n8n 实机已将 `WF-10` 分配给 P3.6 L0 全球宏观风险同步，本模块统一归口为 **P3.7 / `WF-11`**（Webhook `wf11/universe-propose`，Header `X-WF11-Token`；`:8702` 同时向下兼容读取旧变量 `WF10_WEBHOOK_TOKEN`）。
> **对应设计定稿**：[2026-12-18-universe-selection-design.md](../docs/superpowers/specs/2026-12-18-universe-selection-design.md)  
> **对应实施计划**：[2026-12-18-universe-selection.md](../docs/superpowers/plans/2026-12-18-universe-selection.md)

---

## 一、前置：同步最新代码至 NUC 与 HK

### 1.1 Mac → NUC 幂等同步（在 Mac 终端执行）

```zsh
cd /Users/spooner/Documents/Develop/Global_Quant_Team
DRY_RUN=1 ./scripts/sync_to_nuc.sh
./scripts/sync_to_nuc.sh
```

### 1.2 更新 HK 执行桥（在 HK WinServer2022 管理员 PowerShell 执行）

将更新后的 `p1_hk_bridge/mt5_bridge.py` 同步至 `C:\Quant\p1_hk_bridge\mt5_bridge.py`，然后平滑重启桥接服务（保留现有环境变量 `BRIDGE_HMAC_SECRET` / `FEISHU_WEBHOOK_URL`）：

```powershell
Get-NetTCPConnection -LocalPort 8700 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }
cd C:\Quant\p1_hk_bridge
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start_bridge.ps1 -BindHost "100.84.210.46" -NucTailscaleIp "100.75.93.73"
```

---

## 二、NUC 侧初始化数据库、探测 OpenBB 路由并重启服务

### 2.1 初始化 `universe_proposals` 与 `symbol_registry` 扩展列（幂等）

```bash
set -euo pipefail
cd ~/docker/p3_research_pipeline
chmod +x 06_run_universe_db_init.sh
./06_run_universe_db_init.sh
```

### 2.2 只读探测 OpenBB `:8090` 实际路由（可选增强源，未配自动降级）

```bash
set -euo pipefail
curl -sS --max-time 3 http://127.0.0.1:8090/openapi.json | python3 -c "
import json, sys
spec = json.load(sys.stdin)
for p in sorted(spec.get('paths', {}).keys()):
    if any(k in p.lower() for k in ('macro', 'fred', 'vix', 'yield', 'econ', 'index', 'risk')):
        print(p)
" || echo "[INFO] :8090 未提供 OpenAPI 或未启动，系统将自动降级为 mt5_only_fallback"
```

若探测到可用只读宏观端点，可在 NUC `/etc/quant-bridge/backtest.env` 中补充：

```bash
RELAY_BASE_URL=http://172.17.0.1:8701
RELAY_AUTH_TOKEN=<与 /etc/quant-bridge/relay.env 一致>
N8N_BASE_URL=http://127.0.0.1:5678
WF11_WEBHOOK_TOKEN=<与 n8n WF-11 Webhook Header Auth (X-WF11-Token) 一致的随机密钥>
# 可选：按上面探测出的实际路径填写，留空则自动优雅降级为 mt5_only_fallback
OPENBB_MACRO_BASE_URL=http://127.0.0.1:8090
OPENBB_MACRO_ENDPOINTS_JSON='{"vix":"/api/v1/your_verified_endpoint"}'
```

### 2.3 重启 NUC 中继与 `:8702` 服务，并重建 Web 控制台

```bash
set -euo pipefail
sudo systemctl restart quant-bridge-relay.service quant-backtest.service
sudo systemctl status --no-pager quant-bridge-relay.service quant-backtest.service

cd ~/docker/p3_5_aaia_blackbox/web_console
./deploy_web_console.sh
```

---

## 三、n8n 导入并切换至动态工作流（停用旧版防冲突）

登录 `https://n8n.quuda.com`（或 `http://127.0.0.1:5678`）：

| 新版工作流 JSON | 需停用的旧版 | 需绑定的凭据 |
| :--- | :--- | :--- |
| `p2_n8n_workflows/WF-01_market_bars_ingest_v3_dynamic_selfheal.json` | 旧 `WF-01` | Postgres (`quant_app`) + Relay Header Auth |
| `p3_5_aaia_blackbox/n8n_workflows/WF-02_macro_blackout_events_v3_dynamic_aaia.json` | 旧 `WF-02` | Postgres (`quant_app`) + `macro` Header Auth + 飞书 Hook |
| `p3_5_aaia_blackbox/n8n_workflows/WF-09_mac_queue_dispatcher_v2_aaia.json` | 原 `WF-09`（原地更新） | Postgres (`quant_app`) + Mac 3 席 Header Auth |
| `p3_5_aaia_blackbox/n8n_workflows/WF-11_universe_admission_review.json` | 新增（P3.7，已避让 P3.6 L0 `WF-10`） | Webhook Header Auth (`X-WF11-Token`) + Postgres (`quant_app`) + Relay Auth + `risk` Header Auth + 飞书 Hook |

---

## 四、Mac 端非破坏性对齐 SOUL & 实弹演练选标闭环

### 4.1 更新 Mac SOUL（严格保留现网 Google OAuth `gemini-4-neon` 凭据）

```zsh
set -euo pipefail
export MAC_TAILSCALE_IP="100.91.179.27"
./p0_setup/03_init_mac_hermes_profiles.sh
```

### 4.2 演练 Mac 选标引擎（先 `--dry-run` 查看 5 维打分与 Gemini Neon 研判）

```zsh
set -euo pipefail
# 确保已开 SSH 隧道转发 NUC :8702：ssh -N -L 8702:127.0.0.1:8702 spooner@100.75.93.73
export BACKTEST_URL="http://127.0.0.1:8702"
export BACKTEST_AUTH_TOKEN="<NUC backtest.env 中的 Token>"
export MAC_RESEARCHER_URL="http://100.91.179.27:8651"
export MAC_CONSTRUCTOR_URL="http://100.91.179.27:8652"
export MAC_RESEARCHER_API_KEY="$(grep -E '^API_SERVER_KEY=' ~/.hermes/profiles/researcher/.env | cut -d= -f2-)"
export MAC_CONSTRUCTOR_API_KEY="$(grep -E '^API_SERVER_KEY=' ~/.hermes/profiles/constructor/.env | cut -d= -f2-)"

# 1. 本地 Dry-Run（不提交 NUC，先检查 shortlist、相关性矩阵与 Gemini Neon 提案）
python3 p3_research_pipeline/mac_dev_kit/mac_universe_selector.py --mode propose --dry-run

# 2. 正式提交至 NUC WF-11（经 :8702 零信任代理转发，触发 DeepSeek CRO 挑战 + AAIA 黑匣子 + 飞书通知）
python3 p3_research_pipeline/mac_dev_kit/mac_universe_selector.py --mode propose

# 3. 层 2 策略风格适配排序（在已入库合规池中按风格排名）
python3 p3_research_pipeline/mac_dev_kit/mac_universe_selector.py --mode rank-for-strategy --style trend
```

### 4.3 人类 CIO 审批入池与自动同源回补（在 NUC 执行）

```bash
set -euo pipefail
cd ~/docker/p3_5_aaia_blackbox

# 整单批准（或加 --approve-symbols EURUSD-ECN,USOUSD 仅批准部分品种）
python3 05_approve_universe_proposal.py \
  --proposal-id "<WF-11 返回的 proposal_id>" \
  --decision approve \
  --reason "认同低相关互补分析，准入 research_only 并启动同源历史K线回补"
```

**验收标准**：
1. `symbol_registry` 新增标的状态为 `research_only`、`ingest_enabled=true`，且携带真实 `swap_long/swap_short`；
2. `02_backfill_historical_bars.py` 自动完成新标的 M15/H1/H4/D1 回补；
3. `agent_decision_log` 中同一 `trace_id` 下可见 `L1_RESEARCH`（`google-oauth / gemini-4-neon`）、`L2_CHALLENGE`（`deepseek / deepseek-reasoner`）与 `HITL_HUMAN`（`human_cio`）三段完整防篡改哈希链，运行 `03_aaia_audit_runner.py` 验签 100% 通过且 `Critical=0`。
