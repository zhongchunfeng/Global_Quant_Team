# P3 Task 2 部署手册（确定性回测引擎 + AST 审计 + 断网沙箱）

> **执行位置**：**NUC（Kali Linux）**。

---

## 第 1 步：部署 `quant-backtest` 服务至 NUC

将更新后的 `p3_research_pipeline/` 传到 NUC 后执行：
```bash
cd ~/docker/p3_research_pipeline/backtest_engine
sudo bash install_backtest_service.sh
```

若需要让回测服务通过 Gitea API 自动按 `git_commit` 拉取 `quant-strategies` 私有仓库代码，把你的 `mac-quantdev`（或只读）Token 写入 `/etc/quant-bridge/backtest.env` 的 `GITEA_TOKEN=` 后重启服务：
```bash
sudo nano /etc/quant-bridge/backtest.env
sudo systemctl restart quant-backtest
```

---

## 第 2 步：本地自检（AST 拦截 + 沙箱回测 + OOS 物理切分）

1. **查看自动生成的接口访问 Token**：
   ```bash
   sudo grep BACKTEST_AUTH_TOKEN /etc/quant-bridge/backtest.env
   ```
2. **测试拉取 IS（样本内）数据（验证 Mac/研究端永远只拿到前 70% 数据）**：
   ```bash
   sudo bash -c '
   source /etc/quant-bridge/backtest.env
   curl -s -H "Authorization: Bearer ${BACKTEST_AUTH_TOKEN}" "http://172.17.0.1:8702/data/is_bars?symbol=XAUUSD-ECN&timeframe=H4" | head -c 400 && echo ""
   '
   ```
3. **测试一个最简合法策略走通 IS 回测**（确认 `python:3.12-alpine` 断网容器正常吐出绩效 JSON）：
   ```bash
   sudo bash -c '
   source /etc/quant-bridge/backtest.env
   python3 -c "
   import json, urllib.request
   code = \"\"\"from strategy_sdk import BaseStrategy, Signal
   class SmokeSMA(BaseStrategy):
       def on_bar(self, history, spec):
           if len(history) < 25: return None
           ma_fast = sum(b.close for b in history[-5:]) / 5
           ma_slow = sum(b.close for b in history[-20:]) / 20
           return Signal(direction=1 if ma_fast > ma_slow else -1, stop_loss_points=300, take_profit_points=600)
   \"\"\"
   req = urllib.request.Request(
       \"http://172.17.0.1:8702/evaluate/is\",
       data=json.dumps({\"symbol\": \"XAUUSD-ECN\", \"timeframe\": \"H4\", \"strategy_source\": code}).encode(),
       headers={\"Authorization\": \"Bearer ${BACKTEST_AUTH_TOKEN}\", \"Content-Type\": \"application/json\"},
       method=\"POST\"
   )
   print(urllib.request.urlopen(req, timeout=60).read().decode())
   "
   '
   ```
4. **测试 AST 拦截（模拟引入 `import os` 或 `.shift(-1)` 的毒策略）**：把上面 `code` 加上 `import os`，再次请求应返回 `"audit_passed": false` 并清晰列出拦截原因，根本不会进入沙箱容器。
