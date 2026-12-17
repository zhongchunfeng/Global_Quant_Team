# P3 Task 4 部署手册（上线 WF-09 / WF-05 / WF-06 流水线）

> **执行位置**：**NUC n8n Web UI**。

---

## 第 1 步：获取新增所需的 5 个 Header Auth 凭证 Key

在 **NUC** 终端执行查看（密钥不出本机）：
```bash
echo "--- 回测引擎 (:8702) ---"
sudo grep BACKTEST_AUTH_TOKEN /etc/quant-bridge/backtest.env
echo "--- validator (:8643) / risk (:8644) / compliance (:8646) / cio-advisor (:8647) ---"
for p in validator risk compliance cio-advisor; do
  echo "[$p] $(grep '^API_SERVER_KEY=' ~/.hermes/profiles/$p/.env)"
done
```
在 **Mac** 终端查看 `WF-09` 所需的 3 个 Mac 角色 Key：
```bash
for p in researcher constructor quantdev; do
  echo "[$p] $(grep '^API_SERVER_KEY=' ~/.hermes/profiles/$p/.env)"
done
```

---

## 第 2 步：在 n8n 创建对应的 Header Auth Credentials

所有 Header Auth 的 `Name` 均为 `Authorization`，`Value` 均为 `Bearer <对应Key>`：
- `Backtest Auth`（连 `:8702`）
- `Hermes Validator Auth`（连 `:8643`）
- `Hermes Risk Auth`（连 `:8644`）
- `Hermes Compliance Auth`（连 `:8646`）
- `Hermes CIO Auth`（连 `:8647`）
- `Mac Researcher Auth` / `Mac Constructor Auth` / `Mac Quantdev Auth`（`WF-09` 连 Mac `:8651~8653`）

---

## 第 3 步：导入并激活三条工作流

1. 导入 `WF-09_mac_queue_dispatcher.json` → 绑定 Postgres (`quant_ops`) 与 3 个 Mac Header Auth → **Publish**；
2. 导入 `WF-05_strategy_gate_fsm.json` → 绑定 Postgres (`quant_ops`) 与 `Backtest Auth` → **Publish**；
3. 导入 `WF-06_ic_committee_review.json` → 绑定 Postgres (`quant_ops`)、4 个评审员 Header Auth 与飞书 Webhook URL → **Publish**。

上线完成后，即可进入 **Task 5（3 个金丝雀有毒策略拦截实弹测试）** 与 **Task 6（基线策略完整跑通 G0→G4）**！
