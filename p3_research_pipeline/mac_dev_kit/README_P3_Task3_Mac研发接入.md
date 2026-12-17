# P3 Task 3 部署手册（Mac 研发接入与 Gitea PR 规范）

> **核心规范**：Mac 端只能获取前 70% IS（样本内）数据，代码必须走 `feat/<strategy_id>` 分支推送至 NUC Gitea 并发起 PR，**无权直接合入 `main`**。

---

## 第 1 步：初始化 Mac 本地 `quant-strategies` 仓库（首次操作）

1. 在 Mac 终端确认到 NUC `:3001` 的 SSH 隧道已打开（可顺带一起转发 `:8702` 供本地拉取 IS 数据）：
   ```bash
   ssh -N -L 3001:127.0.0.1:3001 -L 8702:127.0.0.1:8702 spooner@100.75.93.73
   ```
2. **新开终端**配置本地仓库与 `quantdev` 凭证（不把 Token 写进 `.git/config` 历史，改用 Mac Keychain 或临时凭证助手）：
   ```bash
   mkdir -p ~/quant_workspace && cd ~/quant_workspace
   git clone http://127.0.0.1:3001/quant_cio/quant-strategies.git
   cd quant-strategies
   git config user.name "quantdev"
   git config user.email "quantdev@quant.local"
   git config credential.helper osxkeychain
   ```
   *(首次 push 时用户名输入 `quantdev`，密码框粘贴你的 `mac-quantdev` Token 即可安全存入 macOS 钥匙串。)*

3. **先通过管理员分支（或提交首条初始化 PR 由 `quant_cio` 在网页点合并）放入 SDK 与模板**：
   ```bash
   git checkout -b feat/init-sdk
   mkdir -p sdk strategies/_template
   cp "/Users/spooner/Documents/Develop/Global_Quant_Team/p3_research_pipeline/backtest_engine/strategy_sdk.py" sdk/strategy_sdk.py
   cp "/Users/spooner/Documents/Develop/Global_Quant_Team/p3_research_pipeline/mac_dev_kit/template_strategy.py" strategies/_template/strategy.py
   git add . && git commit -m "chore: add strategy_sdk and template strategy"
   git push -u origin feat/init-sdk
   ```
   随后到 Gitea 网页 `http://127.0.0.1:3001` 发起 Pull Request，切换为 **`quant_cio`** 合并进 `main`。

---

## 第 2 步：Mac 本地离线测试模板策略（只测 IS，且过断网沙箱）

确认 Mac 本地 Docker Desktop（或 OrbStack）已运行且 `docker pull python:3.12-alpine` 完成：
```bash
export BACKTEST_AUTH_TOKEN="<NUC /etc/quant-bridge/backtest.env 中的 Token>"
python3 "/Users/spooner/Documents/Develop/Global_Quant_Team/p3_research_pipeline/mac_dev_kit/local_is_research.py" \
  --strategy ~/quant_workspace/quant-strategies/strategies/_template/strategy.py \
  --symbol XAUUSD-ECN \
  --timeframe H4
```
