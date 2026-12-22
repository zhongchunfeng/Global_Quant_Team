# P1 部署手册（香港 WinServer2022 只读执行桥）

> **安全边界**：P1 仅提供**只读**接口（品种探测、签名心跳、账户快照、K 线导出、Dead-man Switch 演练），**不含任何下单接口**。

## 第 1 步：香港服务器安装依赖与探测品种
在香港 WinServer2022（确保 MT5 客户端已打开并登录 Demo 账户）将 `p1_hk_bridge/` 放到 `C:\Quant\p1_hk_bridge`：

```powershell
cd C:\Quant\p1_hk_bridge
C:\Quant\venv\Scripts\python.exe -m pip install -r requirements.txt
C:\Quant\venv\Scripts\python.exe 01_probe_mt5_symbols.py
```
> **验收**：确认输出里 `trade_mode: 0`（Demo），并记下 `XAUUSD-ECN` 与 `NAS100` 系列（如 `NAS100.`）的精确 `name`、`volume_min`、`volume_step`、`filling_mode`。

## 第 2 步：配置密钥并启动只读执行桥
生成 64 位随机 HMAC 密钥（NUC 与香港共用这一把，**不写入代码**）：
```powershell
$env:BRIDGE_HMAC_SECRET = "请替换为与NUC一致的64位随机密钥"
$env:FEISHU_WEBHOOK_URL = "你的飞书自定义机器人Webhook（失联时HK直连告警）"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start_bridge.ps1 -BindHost "<HK_TAILSCALE_IP>" -NucTailscaleIp "<NUC_TAILSCALE_IP>"
```

## 第 3 步：NUC 端验证签名心跳与 K 线导出
在 NUC 上执行：
```bash
export HK_BRIDGE_URL="http://<HK_TAILSCALE_IP>:8700"
export BRIDGE_HMAC_SECRET="与香港节点一致的密钥"
python3 02_nuc_heartbeat_test.py
```

## 第 4 步：Dead-man Switch 断连演练（P1 必过项）
1. 临时将香港节点 `DEGRADED_AFTER_SEC=30`、`FROZEN_AFTER_SEC=60` 启动测试；
2. 停止从 NUC 发心跳，观察 30 秒后 `GET /health` 变为 `Degraded`；
3. 60 秒后变为 `Frozen`，且**香港节点直接往飞书推送告警**（不经过 NUC）；
4. 使用 NUC 签名调用 `/admin/unfreeze` 恢复 `Normal`，再改回生产默认值 `180` / `900`。
