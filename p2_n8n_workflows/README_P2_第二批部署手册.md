# P2 第二批部署手册（Task 5：WF-02 宏观事件表 + WF-04 每日运营日结）

> **前提**：`WF-07` 与 `WF-01` 已上线并稳定写入 `account_snapshot` 与 `market_bars`。

---

## 第 1 步：获取 `macro` (:8648) 与 `pm` (:8645) 的本地 API Key

在 NUC 终端执行（密钥仅在本地查看，不要写入代码）：
```bash
echo "--- macro (:8648) API_SERVER_KEY ---"
grep '^API_SERVER_KEY=' ~/.hermes/profiles/macro/.env
echo "--- pm (:8645) API_SERVER_KEY ---"
grep '^API_SERVER_KEY=' ~/.hermes/profiles/pm/.env
```

---

## 第 2 步：在 n8n 创建 2 个 Hermes Header Auth 凭证

1. **`Hermes Macro Auth`**（Header Auth）：
   - Name: `Authorization`
   - Value: `Bearer <上面查到的 macro API_SERVER_KEY>`
2. **`Hermes PM Auth`**（Header Auth）：
   - Name: `Authorization`
   - Value: `Bearer <上面查到的 pm API_SERVER_KEY>`

---

## 第 3 步：导入并验证工作流

1. **导入 `WF-02_macro_blackout_events.json`**：
   - `调用macro生成禁交易表` → 绑定 `Hermes Macro Auth`
   - `写入blackout_events`、`写入audit_log` → 绑定 `quant_ops` (Postgres)
   - `推送飞书宏观日历` → 替换为你的飞书 Webhook
   - 点击 **`Test workflow`** 确认飞书收到当日宏观日历且 `audit_log` 入库后，点击 **`Publish` / 激活**（每天 `07:30 CST` 自动运行）。

2. **导入 `WF-04_pm_daily_report.json`**：
   - `聚合24h运营指标`、`写入audit_log` → 绑定 `quant_ops` (Postgres)
   - `调用pm生成运营日报` → 绑定 `Hermes PM Auth`
   - `推送飞书日报` → 替换为你的飞书 Webhook
   - 点击 **`Test workflow`** 确认飞书收到 `pm` 生成的中文运营日报后，点击 **`Publish` / 激活**（周二至周六 `05:30 CST` 自动运行）。

---

## 第 4 步：P2 结项验收标准
- 4 条只读工作流（`WF-07` / `WF-01` / `WF-02` / `WF-04`）全部处于 `Active` 状态；
- 在 NUC 执行以下 SQL 核查每日自动产出：
  ```bash
  PG_USER=$(docker exec n8n_postgres printenv POSTGRES_USER | tr -d '\r\n')
  docker exec -i n8n_postgres psql -U "$PG_USER" -d quant_ops -c "SELECT ts AT TIME ZONE 'Asia/Shanghai', actor, action FROM audit_log ORDER BY id DESC LIMIT 10;"
  ```
- **连续 10 个交易日**飞书准时收到 `WF-04` 日报且无未处理 `Frozen` 告警，即 P2 正式收官。


└─$ echo "--- macro (:8648) API_SERVER_KEY ---"
grep '^API_SERVER_KEY=' ~/.hermes/profiles/macro/.env
echo "--- pm (:8645) API_SERVER_KEY ---"
grep '^API_SERVER_KEY=' ~/.hermes/profiles/pm/.env
--- macro (:8648) API_SERVER_KEY ---
API_SERVER_KEY=8324c2c441ea449ad2b8e0aec634f4f1367d0fcf788ce9b5
--- pm (:8645) API_SERVER_KEY ---
API_SERVER_KEY=d983804b369bbaeb9c5f3a0d1b08cf1da186a86a8c1e71aa