---
title: "Quant Team 全栈指挥中心 V3 — Docker 部署与实弹验收手册"
type: synthesis
tags: [Docker, FastAPI, Web控制台, AAIA, n8n, 零信任, 部署手册]
sources:
  - p3_5_aaia_blackbox/web_console/Web_Console_Implementation_Plan.md
last_updated: 2026-12-17
---

# Quant Team 全栈指挥中心 V3 — Docker 部署与验收手册

本手册对应 [Web_Console_Implementation_Plan.md](./Web_Console_Implementation_Plan.md)，用于在 Intel NUC 上一键以 Docker 容器部署 **Quant Team 全栈指挥中心 V3**（零 `docker.sock`、仅限 Tailscale 内网访问、`quant_app` 最小特权隔离）。

---

## 一、同步最新全项目脚本与 Web 控制台至 NUC（在 Mac 终端执行）

以下命令将 `p0_setup`、`p1_hk_bridge`、`p3_research_pipeline`（含最新双模直连升级）与 `p3_5_aaia_blackbox`（含 `web_console`）一次性同步到 NUC：

```zsh
# 在仓库根目录一键幂等同步（自动排除 .env / .DS_Store / 缓存）
cd /Users/spooner/Documents/Develop/Global_Quant_Team
./scripts/sync_to_nuc.sh
```

---

## 二、在 NUC 上初始化 `.env` 并启动容器

### 2.1 若尚未运行过 P3.5 黑匣子建表，先执行一次（幂等）

```bash
set -euo pipefail
cd ~/docker/p3_5_aaia_blackbox
chmod +x 01_run_aaia_db_init.sh 02_record_cio_signoff.py 03_aaia_audit_runner.py 04_explain_decision.py
./01_run_aaia_db_init.sh
```

### 2.2 配置最小特权 `.env`（严禁硬编码或提交 Git）

```bash
set -euo pipefail
cd ~/docker/p3_5_aaia_blackbox/web_console
cp -n .env.example .env
chmod 600 .env
SESSION_HEX="$(openssl rand -hex 32)"
sed -i "s|^CONSOLE_SESSION_SECRET=.*|CONSOLE_SESSION_SECRET=${SESSION_HEX}|" .env
nano .env
```

必填项只有 2 个：
1. `CONSOLE_PASSWORD`：你自己的强登录密码；
2. `PGPASSWORD`：P0 阶段创建的 `quant_app` 数据库密码。

可选项（按需填入对应按钮才生效，不填不影响总览 / Hermes 探活 / n8n 拓扑 / AAIA 审计 / 决策溯源 / CIO 签字）：
- `RELAY_AUTH_TOKEN`：启用「历史 K 线回补」按钮（来自 `/etc/quant-bridge/relay.env`）；
- `BRIDGE_HMAC_SECRET`：启用「HK MT5 跨境心跳」按钮；
- `SMOKE_API_KEY`：启用「Tool Calling 冒烟」按钮；
- `CIO_ADVISOR_API_KEY`：启用决策溯源的可选 `--ai-summary`。

### 2.3 一键构建并拉起容器

```bash
set -euo pipefail
cd ~/docker/p3_5_aaia_blackbox/web_console
chmod +x deploy_web_console.sh
./deploy_web_console.sh
```

---

## 三、浏览器验收清单（在 Mac / Tailscale 内网浏览器打开 `http://100.75.93.73:8710`）

1. **零信任登录拦截**：未登录自动弹出 Human CIO 登录框，输入 `.env` 中的账号密码后进入首页。
2. **总览与快捷控制台（V3 首页）**：仅呈现今日宏观禁交易事件（`WF-02`）、PM 每日运营日结简报（`WF-04`）、今日智能体最新动态流与 4 张摘要卡，页面清爽无重型控件堆砌；点击任意动态右侧 **“在智能体审计中溯源 →”** 自动跳转并调卷。
3. **Hermes 智能体矩阵 (10 席)**：点击“一键探活全部 10 席 (`/health`)”，确认 NUC 7 席与 Mac 3 席状态及延迟毫秒级刷新。
4. **n8n 自动化编排拓扑 (WF-01~09)**：核验双泳道 SVG 流程图、右上角直达 `n8n.quuda.com` / `:5678` 入口，测试投递 1 条 `WF-09` 任务。
5. **基础设施巡检 (P0–P1) & 行情与研究流水线 (P3)**：按需点击对应脚本按钮，确认右侧黑色终端实时流式刷出 `stdout/stderr` 与退出码。
6. **智能体审计**：
   - 点击 **“立即执行 AAIA 全域合规审计”** → 左侧渲染完整 Markdown 底稿、右侧展示实时终端、支持一键下载 `.md` / `.json`；
   - 点击 **“最近 3 次”** 或输入策略 ID 运行 **人类决策溯源问询** → 渲染带 `HASH_VERIFIED` 印章的全链路时间线卷宗；
   - 点击 **“打开 CIO 终审签字弹窗”** → 核验必须输入 `CONFIRM`（特批需 `OVERRIDE-VETO`）才允许提交。
