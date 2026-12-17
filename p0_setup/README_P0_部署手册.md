# P0 执行手册（Kali NUC + Mac M5 Pro，实测修正版）

按顺序执行以下 5 步，全部脚本均为幂等设计。**注意：不要在交互式 `zsh` 中直接粘贴带 `#` 的注释行**。

## 第 1 步：NUC 容器部署与安全收敛
1. 备份原 `/home/spooner/docker/n8n/docker-compose.yaml`，使用本目录合并后的 `docker-compose.yaml` 覆盖（已包含 `127.0.0.1:5678:5678` 收敛、`host.docker.internal`、环境变量隔离与 `quant_gitea`）。
2. 启动并修复 rootless Gitea 目录权限（`UID 1000`）：
   ```bash
   cd /home/spooner/docker/n8n
   docker compose up -d
   sudo chown -R 1000:1000 gitea_data gitea_config
   docker compose restart gitea
   ```
3. 验证容器状态、`host.docker.internal` 解析与 Gitea 连通性：
   ```bash
   docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}' | grep -E 'NAMES|n8n_app|n8n_postgres|quant_gitea'
   docker exec n8n_app node -e "require('dns').lookup('host.docker.internal', (e,a)=>console.log('host.docker.internal ->', e||a))"
   docker exec n8n_app node -e "fetch('http://gitea:3000/api/v1/version').then(r=>console.log('Gitea HTTP:', r.status))"
   ```

## 第 2 步：初始化 `quant_ops` 数据库（不要加 `sudo`）
```bash
export QUANT_DB_PASS="请替换为高强度密码"
chmod +x 01_run_db_init.sh
./01_run_db_init.sh
```

## 第 3 步：创建并独立启动 NUC 上的 7 个 Hermes Profile
```bash
export DEEPSEEK_API_KEY="sk-..."
export GEMINI_API_KEY="AIza..."
chmod +x 02_init_nuc_hermes_profiles.sh
./02_init_nuc_hermes_profiles.sh
```
为 7 个 Profile 写入 `gateway.standalone: true`、重启 `default` 主网关释放托管，并用 `--force` 启动各自独立进程：
```bash
python3 - <<'PYEOF'
from pathlib import Path
for name in ["validator", "risk", "pm", "compliance", "cio-advisor", "macro", "sre"]:
    p = Path.home() / ".hermes" / "profiles" / name / "config.yaml"
    text = p.read_text(encoding="utf-8") if p.exists() else ""
    if "standalone:" not in text:
        p.write_text(text.rstrip() + "\n\ngateway:\n  standalone: true\n", encoding="utf-8")
PYEOF
hermes gateway restart
for name in validator risk pm compliance cio-advisor macro sre; do
  hermes -p "${name}" gateway install --force
  hermes -p "${name}" gateway start
done
hermes gateway list
ss -ltnp | grep -E ':864[0-9]'
```

## 第 4 步：Mac 端 oMLX 冒烟测试与 3 个研究 Profile 启动
```zsh
export OMLX_API_KEY="你的oMLX_API_Key"
export SMOKE_BASE_URL="http://127.0.0.1:8888/v1"
export SMOKE_API_KEY="${OMLX_API_KEY}"
export SMOKE_MODEL="Qwen4-35B-A3B-4bit"
export SMOKE_ROUNDS="20"
python3 04_smoke_test_tool_calling.py
```
通过（`>= 95%`）后初始化 Mac 3 个 Profile 并独立启动（绑定固定 Tailscale IP `100.91.179.27`，免疫局域网 DHCP 漂移）：
```zsh
export OMLX_BASE_URL="http://127.0.0.1:8888/v1"
export MAC_TAILSCALE_IP="100.91.179.27"
chmod +x 03_init_mac_hermes_profiles.sh
./03_init_mac_hermes_profiles.sh
```
同样写入 `gateway.standalone: true`，并执行 `hermes -p <name> gateway install --force` & `start`。

## 第 5 步：端到端验收
在 NUC 上从 `n8n_app` 容器内部测试 DeepSeek (`8643`)、Gemini (`8648`) 与 Mac Qwen4 (`100.91.179.27:8651`)，均返回 `OK` / `好的` 即通过。
