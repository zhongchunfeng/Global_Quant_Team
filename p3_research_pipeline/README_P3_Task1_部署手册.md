# P3 Task 1 部署手册（数据底座扩展 + 历史 K 线回补 + Gitea 建库）

> **执行位置**：数据库与回补操作在 **NUC** 完成；Gitea 初始化通过浏览器/SSH 隧道访问 NUC `:3001`。

---

## 第 1 步：初始化 P3 扩展表（5 张表 + 预置双品种规格）

将 `p3_research_pipeline/` 传到 NUC（例如 `~/docker/n8n/p3_research_pipeline`）：
```bash
cd ~/docker/n8n/p3_research_pipeline
chmod +x 01_run_p3_db_init.sh 02_backfill_historical_bars.py
./01_run_p3_db_init.sh
```
**验收**：应看到 `symbol_registry`（含 `XAUUSD-ECN` 与 `NAS100.`）、`macro_indicators`、`symbol_microstructure`、`research_queue`、`oos_eval_log` 全部就绪。

---

## 第 2 步：批量回补历史 K 线并计算微观结构点差基线

*(注：需确保 HK `:8700` 处于 `Normal` 状态；脚本通过 `sudo` 读取 `/etc/quant-bridge/relay.env` 中的 Token 走中继拉取。)*
```bash
sudo python3 ./02_backfill_historical_bars.py --count 5000
```
**验收查询**：
```bash
PG_USER=$(docker exec n8n_postgres printenv POSTGRES_USER | tr -d '\r\n')
docker exec -i n8n_postgres psql -U "$PG_USER" -d quant_ops -c "SELECT symbol, timeframe, count(*), min(bar_time) AT TIME ZONE 'Asia/Shanghai' AS earliest, max(bar_time) AT TIME ZONE 'Asia/Shanghai' AS latest FROM market_bars GROUP BY 1, 2 ORDER BY 1, 2;"
docker exec -i n8n_postgres psql -U "$PG_USER" -d quant_ops -c "SELECT symbol, count(*) AS hours_covered, round(avg(median_spread), 1) AS avg_med_spread FROM symbol_microstructure GROUP BY 1;"
```

---

## 第 3 步：升级 n8n `WF-01` 为动态读表版（可选但推荐）

1. 在 n8n 停用旧版 `WF-01`，导入 `WF-01_market_bars_ingest_v2.json`；
2. 绑定 `quant_ops`（Postgres）和 `Quant Relay Auth`（Header Auth）凭证，测试全绿后点击 **Publish**；
3. 以后新增研究品种（参考 `03_onboard_new_symbol_template.sql`），只需往 `symbol_registry` 插一行，15 分钟后 `WF-01` 自动开始持续采行情。

---

## 第 4 步：初始化 Gitea 策略仓库与分支保护

在 **Mac 终端** 建一条 SSH 隧道访问 NUC 的 Gitea（绑定在 `127.0.0.1:3001`）：
```bash
ssh -N -L 3001:127.0.0.1:3001 spooner@100.75.93.73
```
保持终端开着，在 Mac 浏览器打开 `http://127.0.0.1:3001`：
1. **首次登录初始化管理员账号**（比如 `quant_cio` 管理员，不要使用弱密码）；
2. **创建策略仓库**：新建私有仓库 `quant-strategies`（勾选初始化 README，分支名 `main`）；
3. **开启 `main` 分支保护**（核心防呆）：进入 `quant-strategies` → **设置（Settings）→ 分支（Branches）→ 添加保护规则**：
   - 分支名称模式：`main`
   - 勾选 **「禁止直接推送（Disable push）」**（或仅允许 `quant_cio` 白名单合并）
   - 勾选 **「启用合并审查 / 需要 Pull Request」**；
4. **新建研发机器人/开发账号 `quantdev`**：赋予 `quant-strategies` 的写（Write）权限（允许开 `feat/*` 分支提 PR，但**无权合并进 `main`**），并生成一个 Gitea Personal Access Token 供后续 Mac `quantdev` 使用。

    mac-quantdev Token   6101d7b6e59684a75b8569fe56b769bcd609ce53
                                                                                                                                                                                   
┌──(spooner㉿AutoServices)-[~/docker/p3_research_pipeline/backtest_engine]
└─$ echo "--- 回测引擎 (:8702) ---"
sudo grep BACKTEST_AUTH_TOKEN /etc/quant-bridge/backtest.env
echo "--- validator (:8643) / risk (:8644) / compliance (:8646) / cio-advisor (:8647) ---"
for p in validator risk compliance cio-advisor; do
  echo "[$p] $(grep '^API_SERVER_KEY=' ~/.hermes/profiles/$p/.env)"
done
--- 回测引擎 (:8702) ---
[sudo] password for spooner: 
BACKTEST_AUTH_TOKEN=de4f18d21d86bbc10cf33cc3c49ed7b42820b1278dda504b
--- validator (:8643) / risk (:8644) / compliance (:8646) / cio-advisor (:8647) ---
[validator] API_SERVER_KEY=22f8e4b06dd9d2c746ddc174b2eccd967112034318285ce8
[risk] API_SERVER_KEY=5ec3e3e2a3a47c2127d104817999eceabab46cbe1c751af2
[compliance] API_SERVER_KEY=2bfbbb52656d04543f106916470f496eef3db4a5f5a709da
[cio-advisor] API_SERVER_KEY=9dafb834fbb4078ec232bca80773fb1bde6f19d9321f1fe5

---

[researcher] API_SERVER_KEY=ef58baad4efc6cfe53f19395ba49e9b71bb64c90af031554

[constructor] API_SERVER_KEY=69c559d2258a21c377c9ac2183cff4b202d5a650473ce33e

[quantdev] API_SERVER_KEY=9a3bc62481e08eb40a6ebda55ef66ddf4b9070243e51f3f6