# HK MT5 IPC 断线诊断与闭环自愈实施计划 (Implementation Plan)

- **文档版本**：v1.0
- **创建日期**：2026-12-10
- **关联故障**：2026-12-08 19:09 起 HK WinServer 2022 MT5 IPC 断线（`(-10001, 'IPC send failed')`），导致 `WF-07` 账户快照停更、`WF-01` 误报 HTTP 404（`品种不存在或不可用: XAUUSD-ECN`）。
- **涉及模块**：
  1. HK 执行桥：`p1_hk_bridge/mt5_bridge.py`（自愈与真诊断加固）
  2. NUC 签名中继：`p2_n8n_workflows/nuc_bridge_relay.py`（受控只读诊断 + MT5 重连白名单）
  3. 运维脚本：`p1_hk_bridge/03_hk_mt5_diagnose_and_heal.py`（全链路分层诊断与一键自愈 CLI）
  4. 自动化流程：升级 `WF-07`（心跳监控 + 断线自愈 + 修复飞书占位符）与 `WF-01`（拉取失败真诊断 + 单次自愈重试）
  5. Web 控制台：`Quant Team 全栈指挥中心` — **基础设施巡检 (P0–P1)** 页面新增诊断/自愈操作面板

---

## 一、 第一性原理与 CISA 架构边界

1. **为什么不用 NUC SSH/WinRM 远程杀重启 Windows 进程？**
   - 违背 **CISA 最小特权与零信任边界**：HK WinServer 2022 未来承载实盘资金，绝不能向 NUC 控制面开放操作系统级管理员远程命令执行通道（RCE）。
2. **受控闭环方案（零新增攻击面）**：
   - 复用来往 NUC ↔ HK 的现有 **Tailscale + HMAC-SHA256 防重放通道**。
   - 在 `mt5_bridge.py` 内仅暴露受控 Python API（`GET /diagnose` 与 `POST /admin/reconnect-mt5`），底层只调用官方 `MetaTrader5` SDK 的 `shutdown()` / `initialize()`，**零 Shell 调用、零外部命令拼接**。
   - **Dead-man Switch 红线不变**：`/admin/reconnect-mt5` 仅恢复 MT5 IPC 管道，**绝不自动解除 `Frozen` 状态**（`Frozen` 仍仅允许人工显式审批解除）。
3. **物理边界诚实声明**：
   - 若故障为 **MT5 客户端退出/崩溃/IPC 断开**（本次实发故障，`mt5_bridge.py` 仍存活）：HTTP 自愈接口可全自动拉起/重连恢复。
   - 若故障为 **`mt5_bridge.py` 进程本身崩溃或 HK 宿主机失联**：HTTP 必然不可达，诊断接口会明确报告 `HK_BRIDGE_UNREACHABLE` 并输出 HK 本机幂等重启命令（同时附带 HK 本地进程看门狗方案，从宿主机侧消灭 Bridge 进程意外退出）。

---

## 二、 详细变更清单与设计

### 模块 1：HK 执行桥加固（`p1_hk_bridge/mt5_bridge.py`）
- **线程安全重连器 `reconnect_mt5(force: bool = False)`**：
  - 使用 `threading.Lock` 串行化，内置 **15 秒最小重连冷却**（防并发雪崩）。
  - 支持环境变量 `MT5_TERMINAL_PATH`（可选，默认空由 SDK 自动查找已安装/运行中的 MT5 终端）。
  - 执行 `mt5.shutdown()` → `mt5.initialize(...)` → 校验 `terminal_info()` 与 `account_info()`，记录结构化日志。
- **修复假 404 与接口内联自愈**：
  - `get_account_snapshot()` 与 `read_rates()` 命中 IPC 断开（`None` 或错误码 `-10001`/`-10004`）时，自动调用一次冷却保护的 `reconnect_mt5()` 重试。
  - `/rates` 明确区分错误语义：IPC 断开或终端离线 → **HTTP 503**（含 `mt5.last_error()`）；仅在 IPC 正常且品种确不存在时才返回 **HTTP 404**。
- **新增两个 HMAC 鉴权端点**：
  - `GET /diagnose?symbols=XAUUSD-ECN,NAS100.`：返回分层诊断 JSON（`bridge_state`、`mt5_ipc_ok`、`terminal_connected`、`login`、`trade_mode`、逐品种可用性与最新 K 线时间、`last_error`、`root_cause` 枚举）。
  - `POST /admin/reconnect-mt5`：触发受控 MT5 IPC 重连并返回重连前后状态对比（受 15 秒冷却保护，不修改 `Frozen` 状态）。

### 模块 2：NUC 签名中继白名单扩展（`p2_n8n_workflows/nuc_bridge_relay.py`）
- 保持硬编码路径白名单（拒绝任意透传），仅新增：
  - `GET /diagnose`（校验 `Authorization: Bearer <RELAY_AUTH_TOKEN>` + 过滤合法 `symbols` 参数 → HMAC 转发至 HK `/diagnose`）。
  - `POST /admin/reconnect-mt5`（校验 Bearer Token → 记录审计日志 → HMAC 转发至 HK `/admin/reconnect-mt5`）。

### 模块 3：全链路诊断与自愈 Python 脚本（`p1_hk_bridge/03_hk_mt5_diagnose_and_heal.py`）
- 支持 CLI 与 Web 控制台统一调用（零 `docker.sock`，优先走 `RELAY_BASE_URL` + `RELAY_AUTH_TOKEN`，兼容直连 `HK_BRIDGE_URL` + `BRIDGE_HMAC_SECRET`）：
  - `--mode diagnose`（纯只读）：按 4 跳顺序逐层探测并计时：
    1. `NUC Relay (:8701)` 存活与鉴权；
    2. `HK Bridge (:8700)` 跨境可达性与 `bridge_state`；
    3. `MT5 IPC & 终端登录态`（精准识别 `-10001 IPC send failed` / 未连接券商）；
    4. `核心品种校验`（`XAUUSD-ECN`、`NAS100.` 报价与最新 K 线新鲜度）。
  - `--mode heal`（诊断 → 受控自愈 → 复检闭环）：
    - 先跑诊断；若状态健康则幂等跳过重连；
    - 若判定为 `MT5_IPC_DISCONNECTED` / `MT5_TERMINAL_OFFLINE`，自动发起 `POST /admin/reconnect-mt5`，等待 2 秒后复检 `/diagnose` 与 `/rates` 抽测；
    - 输出结构化 Markdown 报告与 JSON 结果（脱敏，绝不打印密钥）。

### 模块 4：自动化编排流程升级（`WF-07` & `WF-01`）
- **升级 `WF-07_心跳监控与账户快照落库` (`bjx0uhXenw1VtSTI`)**：
  1. 心跳失败且命中 `503` / `-10001` / `IPC`（或返回 `terminal_connected === false`）时，先经 **10 分钟冷却 + 连续失败 3 次熔断** 门控，自动调用 `POST http://host.docker.internal:8701/admin/reconnect-mt5`；
  2. 重连后立即重试一次 `/heartbeat`：成功则正常落库 `account_snapshot` 并发送“✅ MT5 IPC 自动自愈成功”通知；
  3. 若自愈失败或命中其他网络错误，自动调用 `GET http://host.docker.internal:8701/diagnose` 拉取根因摘要，发送带具体 `root_cause` 与 HK 兜底命令的飞书告警；
  4. **顺带修复隐藏缺陷**：将当前 `WF-07` 飞书节点里遗留的 `REPLACE_WITH_YOUR_FEISHU_WEBHOOK` 占位符对齐到实例中已生效的飞书通道（不硬编码进本地仓库文档）。
- **升级 `WF-01_同源历史K线导入` (`KHjv4z3NJ0c5rz0u`)**：
  1. 为 `从NUC中继拉取K线` 节点启用 `onError: continueErrorOutput` 错误分支；
  2. 捕获异常后调用 `GET /diagnose` 确认真实根因；若为 `MT5_IPC_DISCONNECTED`，单次触发 `POST /admin/reconnect-mt5` 并重试拉取 K 线；
  3. 若仍失败，输出清晰根因（不再被泛化为模糊 404）并交由错误流/告警留痕。
- 本地备份同步更新至 `p2_n8n_workflows/` 对应 JSON。

### 模块 5：Quant Team 全栈指挥中心 — 基建页面集成
- **严格锁定**：沿用 V3 布局与 **方案 B（冷钢石墨架构终端）** 视觉样式，界面文案不含 `n8n` / `Hermes` 字样。
- **后端（`web_console/app/main.py`）**：
  - 新增 `POST /api/jobs/hk_diagnose`（触发 `03_hk_mt5_diagnose_and_heal.py --mode diagnose`）；
  - 新增 `POST /api/jobs/hk_heal`（触发 `03_hk_mt5_diagnose_and_heal.py --mode heal`，执行前后向 `quant_ops.audit_log` 写入可审计操作记录）。
- **前端（`web_console/app/static/index.html`、`app.js`）**：
  - 在「基础设施与跨境连通性巡检 (P0–P1)」页面新增 **「HK MT5 链路根因诊断与 IPC 一键自愈」** 卡片：
    - 4 跳状态条（NUC 中继 / HK 执行桥 / MT5 IPC / 核心品种）；
    - **`▶ 执行全链路根因诊断（只读）`** 按钮；
    - **`↻ 一键重连 MT5 IPC 并复检`** 按钮（需二次确认弹窗，执行完自动刷新顶部 `HK MT5` 状态灯）；
    - 折叠区展示 HK 宿主机兜底 PowerShell 重启命令（仅在 `HK_BRIDGE_UNREACHABLE` 时需手工使用，附一键复制）。

---

## 三、 二阶思维风险评估与防线

| 风险场景 | 二阶后果 | 防御措施 |
| :--- | :--- | :--- |
| MT5 账号失效或弹窗阻塞，自动重连反复触发 | `WF-07` 每分钟触发导致 MT5 进程风暴/CPU 打满 | 三重防抖：HK 端 15s 锁冷却 + `WF-07` 10 分钟冷却且连续 3 次失败熔断 + `WF-01` 单次最多重试 1 次 |
| 攻击者/误操作在 `Frozen` 状态下点一键自愈 | 绕过 Dead-man Switch 导致失控开仓 | `/admin/reconnect-mt5` 与 `Frozen` 状态机物理隔离，绝不改动 `bridge_state` 的 `Frozen` 锁 |
| `mt5_bridge.py` 本身崩溃或 HK 断网 | HTTP 自愈请求超时 502，用户误以为按钮坏了 | 诊断脚本明确区分 `HK_BRIDGE_UNREACHABLE` 与 `MT5_IPC_DISCONNECTED`，前端直接提示原因并高亮兜底重启命令 |
| 密钥经由 Web 输出或 n8n 告警泄露 | HMAC Secret / Bearer Token / 飞书 Hook 外泄 | 全程使用环境变量与 n8n 凭据系统，脚本输出与前端日志强制零回显凭据 |

---

## 四、 分阶段执行任务清单 (Task List)

- [x] **Task 1**：升级 `p1_hk_bridge/mt5_bridge.py`（线程锁自动重连、`GET /diagnose`、`POST /admin/reconnect-mt5`、修正 404/503 语义）+ `py_compile` 校验
- [x] **Task 2**：升级 `p2_n8n_workflows/nuc_bridge_relay.py`（白名单扩展 `/diagnose` 与 `/admin/reconnect-mt5`）+ `py_compile` 校验
- [x] **Task 3**：编写 `p1_hk_bridge/03_hk_mt5_diagnose_and_heal.py` 全链路诊断与自愈脚本 + 端到端闭环单测校验
- [x] **Task 4**：通过 n8n MCP 升级并发布 `WF-07` 与 `WF-01`（含防风暴熔断、错误分支诊断与自愈、修复 `WF-07` 飞书占位符），并导出脱敏备份 JSON 至 Obsidian 项目目录
- [x] **Task 5**：升级 `Quant Team 全栈指挥中心`（`main.py`、`db_client.py`、`job_runner.py`、`index.html`、`app.js`）在基建页面集成诊断与一键自愈功能 + 静态与路由全量校验
- [x] **Task 6**：全量校验通过（语法 6/6、DOM 102/102、API 21/21、零文案/密钥泄露、3 组 E2E 闭环全绿），输出 3 步部署与实弹验收命令
