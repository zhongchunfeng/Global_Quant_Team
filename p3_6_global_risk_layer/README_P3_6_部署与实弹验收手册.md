---
title: "P3.6 部署与实弹验收手册：L0 全球宏观风险过滤层、全栈历史查询与 Mac 3 席动态模型切换"
type: synthesis
tags: [P3.6, GlobalFRM, L0风控, 部署手册, MacLLM切换, QuantTeam]
last_updated: 2026-12-22
---

# P3.6 部署与实弹验收手册

本手册对应 [L0_Global_Risk_Filter_Implementation_Plan.md](file:///Users/spooner/Library/Mobile%20Documents/iCloud~md~obsidian/Documents/SecondBrain/07-public/Antigravity%20Projects/Quant_Team_Blueprint/p3_6_global_risk_layer/L0_Global_Risk_Filter_Implementation_Plan.md) 的 **Task 1 ~ Task 7**，提供精确到行、幂等可重复执行的双端上线与验收步骤。

---

## Step 1：同步并重建 NUC 上的 Global FRM V2 (`:8703`)

在 **Mac 终端**推送已通过 `mypy --strict`（22/22）与 `pytest`（13/13，含零前视 Prefix-Invariance 测试）的 FRM 代码到 NUC：

```zsh
set -euo pipefail
cd /Users/spooner/Documents/Develop/FRM
./scripts/push_to_nuc.sh spooner@100.75.93.73 ~/docker/global_frm_dashboard
```

在 **NUC 终端**重建容器并实测 3 个新增/升级接口：

```bash
set -euo pipefail
cd ~/docker/global_frm_dashboard
./scripts/deploy.sh up
./scripts/deploy.sh test

TOKEN="$(grep '^FRM_QUANT_SERVICE_TOKEN=' .env | cut -d= -f2)"
curl -fsS -H "X-FRM-Service-Token: ${TOKEN}" \
  "http://172.17.0.1:8703/api/v1/quant-team/regime-history?limit_days=5" | jq '{model_version, row_count, latest: .rows[-1]}'
curl -fsS -H "X-FRM-Service-Token: ${TOKEN}" \
  "http://172.17.0.1:8703/api/v1/quant-team/risk-gate" | jq '{regime, global_position_scale, buckets: (.bucket_risk_gates | length)}'
```

---

## Step 2：同步 Quant Team 最新代码至 NUC

在 **Mac 终端**通过唯一代码真相源 Git 仓库一键同步全部 6 大核心目录（含 P3.6 L0 与 P3.7 动态选标合龙代码）至 NUC `~/docker/`：

```zsh
set -euo pipefail
cd /Users/spooner/Documents/Develop/Global_Quant_Team
DRY_RUN=1 ./scripts/sync_to_nuc.sh
./scripts/sync_to_nuc.sh
```

---

## Step 3：在 NUC 初始化 P3.6 两张历史表并执行 2019–至今全量回补

在 **NUC 终端**执行（严禁 root，使用 `spooner`）：

```bash
set -euo pipefail
cd ~/docker/p3_6_global_risk_layer
chmod +x 01_run_p3_6_db_init.sh 02_sync_frm_global_risk.py
./01_run_p3_6_db_init.sh

# 自动从 global_frm_dashboard/.env 读取 Token 并执行 2019-至今全量因果回补 + 首条只追加快照留档
export FRM_BRIDGE_URL="http://172.17.0.1:8703"
export FRM_QUANT_SERVICE_TOKEN="$(grep '^FRM_QUANT_SERVICE_TOKEN=' ~/docker/global_frm_dashboard/.env | cut -d= -f2)"
export PG_SUPERUSER="$(docker exec n8n_postgres printenv POSTGRES_USER | tr -d '\r\n')"
python3 02_sync_frm_global_risk.py --mode backfill --days 2500 --trigger-source initial_backfill
```

**验收标准**：
- `01_run_p3_6_db_init.sh` 输出 `CISA 防篡改红线校验通过: quant_app 对 global_risk_snapshot_log 的 UPDATE/DELETE 均触发 insufficient_privilege`；
- `global_risk_regime_history` 写入 `~1,600+` 行因果日频历史，`global_risk_snapshot_log` 写入第 `1` 条只追加快照。

---

## Step 4：在 NUC 更新 `:8702` 回测服务并重建 `:8710` 全栈指挥中心

在 **NUC 终端**执行：

```bash
set -euo pipefail
# 1. 重启 :8702 回测引擎加载 P3.6 PIT 风险注入与分体制归因
sudo systemctl restart quant-backtest.service
curl -fsS http://172.17.0.1:8702/health | jq .

# 2. 幂等将 FRM_QUANT_SERVICE_TOKEN 与 HOST_P36_DIR 注入全栈指挥中心 .env（可选生成 MAC_LLM_ADMIN_TOKEN）
cd ~/docker/p3_5_aaia_blackbox/web_console
FRM_TOK="$(grep '^FRM_QUANT_SERVICE_TOKEN=' ~/docker/global_frm_dashboard/.env | cut -d= -f2)"
grep -q '^HOST_P36_DIR=' .env || echo "HOST_P36_DIR=/home/spooner/docker/p3_6_global_risk_layer" >> .env
grep -q '^FRM_BRIDGE_URL=' .env || echo "FRM_BRIDGE_URL=http://host.docker.internal:8703" >> .env
if grep -q '^FRM_QUANT_SERVICE_TOKEN=' .env; then
  sed -i "s|^FRM_QUANT_SERVICE_TOKEN=.*|FRM_QUANT_SERVICE_TOKEN=${FRM_TOK}|" .env
else
  echo "FRM_QUANT_SERVICE_TOKEN=${FRM_TOK}" >> .env
fi
if ! grep -q '^MAC_LLM_ADMIN_TOKEN=' .env; then
  echo "MAC_LLM_ADMIN_TOKEN=$(openssl rand -hex 24)" >> .env
fi
chmod 600 .env

# 3. 重建并启动 :8710 全栈指挥中心
docker compose up -d --build --force-recreate
curl -fsS http://127.0.0.1:8710/healthz
```

---

## Step 5：在自动化编排平台 (`https://n8n.quuda.com`) 绑定凭据并启用 `WF-10`

1. 进入 `Credentials` → 新建一条 **`Header Auth`**（类型 `httpHeaderAuth`）：
   - 名称：`Global FRM Auth`
   - Header Name：`X-FRM-Service-Token`
   - Header Value：填入 NUC `~/docker/global_frm_dashboard/.env` 中的 `FRM_QUANT_SERVICE_TOKEN`
2. 打开 `Quant` 文件夹下的 **`WF-10_L0全球宏观风险同步与快照留档`**（ID `jQhPojYfsFQyhgvr`）：
   - 将 5 个 `拉取*` HTTP 节点的凭据选择为 `Global FRM Auth` → 保存并开启 `Active`；
3. （推荐）打开已发布的 **`WF-04`**（`v3kxqVs0mbQImYh5`）与 **`WF-06`**（`CkmnKlqAm6K1b74W`）中的 `拉取L0全球风险简报` 节点：
   - 将 Authentication 设为 `Generic Credential Type → Header Auth → Global FRM Auth` 并保存（未绑定前自动优雅降级，绑定后即刻注入实时 `Snapshot #hash` 到黑匣子）。

---

## Step 6（可选）：在 Mac 启动 `:8650` 白名单受控切换桥实现网页一键改 Mac 3 席模型

本机 Mac 的 3 席（`researcher`/`constructor`/`quantdev`）**已经切换生效为 `gemini-4-neon` + `reasoning_effort: high` (`google-ai-ultra`)**。

- **随时本地 CLI 切换**：
  ```zsh
  cd "/Users/spooner/Library/Mobile Documents/iCloud~md~obsidian/Documents/SecondBrain/07-public/Antigravity Projects/Quant_Team_Blueprint/p0_setup"
  ./05_switch_mac_hermes_llm.sh --role all --preset gemini-neon-high
  # 可选预设: gemini-neon-high | gemini-neon-xhigh | gemini-carbon-high | gemini-hydrogen-high | omlx-qwen4
  ```
- **开启 `:8710` 网页远程在线热切（仅绑定 Mac Tailscale IP `100.91.179.27:8650`，白名单零 RCE）**：
  将 NUC `web_console/.env` 中生成的 `MAC_LLM_ADMIN_TOKEN` 导出到 Mac 终端后启动：
  ```zsh
  export MAC_LLM_ADMIN_HOST="100.91.179.27"
  export MAC_LLM_ADMIN_PORT="8650"
  export MAC_LLM_ADMIN_TOKEN="<填入与 NUC web_console/.env 一致的 Token>"
  python3 "/Users/spooner/Library/Mobile Documents/iCloud~md~obsidian/Documents/SecondBrain/07-public/Antigravity Projects/Quant_Team_Blueprint/p0_setup/mac_llm_admin_agent.py"
  ```
  启动后，在 `http://100.75.93.73:8710` → **智能体矩阵 (10 席)** 页右上角将亮绿灯 **`受控切换桥 :8650 在线`**，可直接下拉切换 Mac 任意单席或全部 3 席模型并自动重启生效。
