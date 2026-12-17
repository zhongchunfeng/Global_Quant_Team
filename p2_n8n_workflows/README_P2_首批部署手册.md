# P2 首批部署手册（Task 1~3：数据库扩展 + 签名中继 + WF-07 / WF-01）

> **执行位置**：以下操作**全部在 NUC（Kali Linux）** 上完成；HK WinServer2022 保持 P1 状态不动。

---

## 第 1 步：初始化 P2 数据库表（Task 1）

将 `p2_n8n_workflows/` 上传至 NUC（例如 `~/p2_n8n_workflows`），执行：
```bash
cd ~/p2_n8n_workflows
chmod +x 01_run_p2_db_init.sh
./01_run_p2_db_init.sh
```
**验收**：输出应能看到 `market_bars` 与 `blackout_events` 两张表创建成功。

---

## 第 2 步：安装并启动 NUC 只读签名中继（Task 2）

```bash
cd ~/p2_n8n_workflows
sudo bash install_nuc_relay.sh
```
首次执行会自动生成 `/etc/quant-bridge/relay.env`（权限 `600`）并创建随机 `RELAY_AUTH_TOKEN`。

1. 编辑填入与 HK 一致的 64 位 `BRIDGE_HMAC_SECRET`：
   ```bash
   sudo nano /etc/quant-bridge/relay.env
   ```
2. 记下该文件里的 `RELAY_AUTH_TOKEN`（下一步配置 n8n Credential 要用），然后启动服务：
   ```bash
   sudo systemctl restart quant-bridge-relay
   sudo systemctl status quant-bridge-relay --no-pager
   ```
3. **本机验通中继（在 NUC 执行）**：
   ```bash
   curl -s http://172.17.0.1:8701/health && echo ""
   ```
   看到 `{"ok":true,"bridge_state":"Normal",...}` 即中继链路全通。

---

## 第 3 步：在 n8n 中配置 2 个凭证并导入 WF-07 / WF-01（Task 3）

### 3.1 顺手开启 n8n 执行历史自动清理（推荐）
在 `/home/spooner/docker/n8n/docker-compose.yaml` 的 `n8n.environment` 中追加以下两行并 `docker compose up -d`（避免 `WF-07` 每分钟执行刷爆历史表）：
```yaml
- EXECUTIONS_DATA_PRUNE=true
- EXECUTIONS_DATA_MAX_AGE=168
```

### 3.2 在 n8n Web UI 创建 2 个 Credentials
1. **Postgres (`quant_ops`)**：
   - Host: `postgres`（Docker 内网服务名）
   - Database: `quant_ops`
   - User: `quant_app`
   - Password: `<你在 P0 设置的 QUANT_DB_PASS>`
   - SSL: `Disable`
2. **Header Auth (`Quant Relay Auth`)**：
   - Name: `Authorization`
   - Value: `Bearer <relay.env 中的 RELAY_AUTH_TOKEN>`

### 3.3 导入与绑定工作流
1. 在 n8n 分别导入 `WF-07_heartbeat_monitor.json` 和 `WF-01_market_bars_ingest.json`；
2. 打开各节点选择刚刚建好的 Credential：
   - `HTTP Request`（中继调用节点）→ 选 `Quant Relay Auth`；
   - `Postgres` 节点 → 选 `quant_ops`；
   - `WF-07` 两个飞书告警节点 → 将 URL 里的 `REPLACE_WITH_YOUR_FEISHU_WEBHOOK` 替换为你的真实飞书 Webhook；
3. **先手动点一次 `Test workflow` 验证全绿**，再把两条工作流右上角切换为 **`Active`（启用）**。

---

## 第 4 步：落库验收（Task 4）

运行几分钟后，在 NUC 上查数据库确认实时写入成功：
```bash
PG_USER=$(docker exec n8n_postgres printenv POSTGRES_USER | tr -d '\r\n')
docker exec -i n8n_postgres psql -U "$PG_USER" -d quant_ops -c "SELECT ts, equity, bridge_state FROM account_snapshot ORDER BY ts DESC LIMIT 5;"
docker exec -i n8n_postgres psql -U "$PG_USER" -d quant_ops -c "SELECT symbol, timeframe, count(*), max(bar_time) FROM market_bars GROUP BY 1, 2 ORDER BY 1, 2;"
```
