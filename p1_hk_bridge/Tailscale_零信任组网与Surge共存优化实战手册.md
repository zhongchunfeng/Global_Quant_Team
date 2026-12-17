# Tailscale 零信任组网与 Surge 共存优化实战手册

> **适用范围**：量化交易系统三端节点（**NUC Kali Linux** + **MacBook Pro M5 Pro** + **香港 WinServer2022**）以及可选的 **美国应急 VPS**。

---

## 一、整体拓扑与 CISA 零信任访问矩阵

```mermaid
flowchart LR
    subgraph Home["家庭局域网 (192.168.124.0/24)"]
        Mac["MacBook Pro<br/>Tailscale: 100.91.179.27<br/>LAN: 192.168.124.171"]
        NUC["NUC 主控 (Kali)<br/>Tailscale: 100.75.93.73"]
        GW["主路由<br/>192.168.124.1"]
        Mac <-->|"P0 算力内网直连 (<1ms)"| NUC
    end

    subgraph HK["香港执行节点 (公网: 124.156.103.115)"]
        SG["腾讯云安全组<br/>仅放行 UDP:41641<br/>删除公网 IPv4/IPv6 3389"]
        HK_TS["HK WinServer2022<br/>Tailscale: 100.84.210.46"]
        SG --- HK_TS
    end

    subgraph US["应急救援节点 (可选)"]
        VPS["美国 VPS<br/>Exit Node"]
    end

    NUC -->|"唯一允许访问 :8700 (MT5 执行桥)"| HK_TS
    Mac -->|"仅允许访问 :3389 (RDP 运维)"| HK_TS
    Mac -.->|"Trojan 挂掉时临时 Exit Node"| VPS
```

### 访问控制边界（最小特权原则）

| 源节点 | 目标节点 | 允许端口 | 限制方式 | 禁止项（红线） |
| :--- | :--- | :--- | :--- | :--- |
| **NUC (`100.75.93.73`)** | HK (`100.84.210.46`) | `TCP:8700` | HK Windows 防火墙白名单 | 公网暴露 `:8700` |
| **Mac (`100.91.179.27`)** | HK (`100.84.210.46`) | `TCP:3389` (RDP) | HK Windows 防火墙白名单 | **禁止**把 Mac 加进 `:8700` 白名单 |
| **公网 (`0.0.0.0/0` & `::/0`)** | HK (`124.156.103.115`) | 仅 `UDP:41641` | 腾讯云安全组 | **彻底删除**公网 `TCP:3389` |
| **NUC (`100.75.93.73`)** | Mac (`100.91.179.27`) | `TCP:8651~8653` | Tailscale 固定 IP（同局域网自动 Direct LAN 直连，外出漫游可用） | 禁止绑定不稳定的 DHCP 内网 IP 导致漂移或局域网明文暴露 |

---

## 二、三端标准安装流程

> 三端（NUC、HK、Mac）必须登录**同一个 Tailscale 账号**。

### 1. NUC（Kali Linux）
```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
tailscale ip -4   # 实测: 100.75.93.73
```

### 2. HK WinServer2022
```powershell
Invoke-WebRequest -Uri "https://pkgs.tailscale.com/stable/tailscale-setup-latest-amd64.msi" -OutFile "$env:TEMP\tailscale.msi"
msiexec /i "$env:TEMP\tailscale.msi" /quiet
# 托盘登录后查询 IP：
& "C:\Program Files\Tailscale\tailscale.exe" ip -4   # 实测: 100.84.210.46
```

### 3. MacBook Pro（macOS 最佳实践）
- **安装方式**：安装 **官网 `.pkg` Standalone GUI 或 Mac App Store 版**（不要用 `brew install tailscale` 的纯 CLI `tailscaled`，休眠唤醒后极易掉 `utun` 路由）。
- **终端快捷别名**（写入 `~/.zshrc`）：
  ```zsh
  alias tailscale="/Applications/Tailscale.app/Contents/MacOS/Tailscale"
  ```
- **DNS 防冲突**：在 Mac 菜单栏 Tailscale 图标中**关闭 `Use Tailscale DNS settings`**（DNS 全部交由 Surge 接管，内网直接通过 `100.x.y.z` IP 访问）。
- **防休眠设置**（Mac 跑 oMLX 与 P0 Agent 时）：
  ```bash
  sudo pmset -c sleep 0
  ```

---

## 三、macOS Surge 与 Tailscale 共存核心防坑（实测破案）

### 故障现象
Mac 上 `tailscale ping 100.84.210.46` 正常（`48ms`），但 `nc -zv -G 5 100.84.210.46 3389` 或远程桌面**始终 `Operation timed out`**。

### 根因定位
执行 `route -n get 100.84.210.46` 发现：
```text
destination: 100.64.0.0
    gateway: 192.168.124.1
  interface: en0
```
**底层原理**：macOS 上 Surge 开启增强模式时，会把 `[General]` 中 `tun-excluded-routes` 里的网段**强行写入 macOS 内核静态路由表并绑定到物理默认网关（`192.168.124.1 / en0`）**。
- `100.64.0.0/10` 放进 `tun-excluded-routes` 后，直接覆盖了 Tailscale 自己的虚拟网卡（如 `utun9`）路由！
- 导致实际 TCP 数据包全被丢给家里路由器黑洞丢弃，而 `tailscale ping` 不走系统路由表所以不受影响。

### 正确配置方案
1. **在 Surge 配置文件 `[General]` 中**：
   - 从 **`tun-excluded-routes` 里删除 `100.64.0.0/10`**（它只应保留物理局域网段如 `192.168.0.0/16`、`10.0.0.0/8`）。
   - 在 **`skip-proxy` 中保留 `100.64.0.0/10`**。
2. **在 Surge 配置文件 `[Rule]` 最顶部加入**：
   ```ini
   # 1. Tailscale 内网数据段直连
   IP-CIDR,100.64.0.0/10,DIRECT,no-resolve
   # 2. HK 服务器公网 IP 直连，防止底层 UDP 打洞包绕道美国代理
   IP-CIDR,124.156.103.115/32,DIRECT,no-resolve
   # 3. Tailscale 控制面按需走代理，保障大陆环境登录与节点同步稳定
   DOMAIN-SUFFIX,tailscale.com,PROXY
   ```
3. **生效动作**：重载 Surge 配置 → 在 Mac Tailscale 菜单 **Disconnect 后重新 Connect**（重挂 `utun` 路由）。
4. **验证**：
   ```bash
   route -n get 100.84.210.46 | grep interface   # 应为 utunX，不再是 en0
   nc -zv -G 5 100.84.210.46 3389                # 应返回 succeeded
   ```

---

## 四、关闭公网 3389，全量收口至 Tailscale RDP

### 1. 为什么安全性直接拉满？
- **公网开 3389 = 公开靶场**：全网僵尸网络 7×24 小时扫描爆破，且历史上 RDP 多次爆出无需密码即可拿最高权限的远程代码执行漏洞（如 BlueKeep）。
- **关公网 3389 + 仅走 Tailscale = 零暴露 + 密码学前置认证**：公网端口对未授权请求静默丢弃（`DROP`）；所有连接数据包到达 Windows `3389` 前必须先通过 Tailscale WireGuard 私钥校验，未授权设备连 TCP 握手包都发不进去，直接免疫公网爆破与 RDP 0-day。

### 2. 操作顺序（防锁死铁律）
> **严禁先关公网 3389 再配 Tailscale！** 必须先确保 Tailscale RDP 实测连通。

1. **HK 管理员 PowerShell 放行 Tailscale 网卡到 3389**：
   ```powershell
   # 1. 将 Tailscale 虚拟网卡设为专用网络（避免 Windows 公用网络规则拦截）
   Get-NetConnectionProfile | Where-Object { $_.InterfaceAlias -like "*Tailscale*" } | Set-NetConnectionProfile -NetworkCategory Private

   # 2. 添加防火墙入站放行（可把 100.64.0.0/10 进一步收紧为 Mac 的 Tailscale IP）
   New-NetFirewallRule -DisplayName "Allow-Tailscale-RDP-3389" -Direction Inbound -Protocol TCP -LocalPort 3389 -RemoteAddress 100.64.0.0/10 -Action Allow
   ```
2. **Mac 实测连通**：用远程桌面成功连接 `100.84.210.46` 并进入 HK 桌面。
3. **腾讯云安全组收口**（在安全组「入站规则」操作）：
   - **删除** `0.0.0.0/0` → `TCP:3389`
   - **删除** `::/0` → `TCP:3389`（**切勿漏掉 IPv6 入口**）
   - **新增** `0.0.0.0/0` → `UDP:41641` → `允许`（Tailscale WireGuard P2P 端口，无私钥不回包，可大幅提升 P2P 直连率）
   - **保持不变**：「出站规则」保持全放行（确保 HK 能连券商 MT5、Tailscale 控制面、飞书告警）。

---

## 五、NUC ↔ HK 延迟优化实战（`324~436ms` → `~45ms`）

### 根因对比
- **Mac → HK**：实测 `48~50ms`（正常大陆直连香港物理延迟）。
- **NUC → HK**：实测 `324ms` (DERP) / `436ms` (P2P)。
- **原因**：NUC 流量经由家庭网关/代理绕去了美国 VPS 再回香港，多出跨太平洋往返（`~300ms`）。

### 三步压回 ~45ms
1. **NUC 侧验证路径**：
   ```bash
   ip route show default
   traceroute -n 124.156.103.115
   ```
2. **强制 HK 公网 IP 直连（不进美国代理）**：
   - 方法 A：在 Surge `[Rule]` 顶部添加 `IP-CIDR,124.156.103.115/32,DIRECT,no-resolve`。
   - 方法 B（NUC 本地路由表硬直连物理主路由）：
     ```bash
     sudo ip route replace 124.156.103.115/32 via 192.168.124.1
     ```
3. **HK 腾讯云安全组放行 `UDP:41641`**：防止 NAT 超时后退回 DERP 中继再重新打洞。
4. **验收**：NUC 执行 `tailscale ping 100.84.210.46`，延迟降至 `40~55ms` 且稳定在 `via 124.156.103.115:41641` 即达标。

---

## 六、中国大陆网络可用性与美国 VPS 应急翻墙（Exit Node）

### 1. 不翻墙能否在国内使用 Tailscale？
- **数据面（设备 ↔ 设备）**：两台设备能通过 UDP 打洞建立 P2P 时，**无需翻墙即可直连**。
- **控制面与中继（有干扰风险）**：节点认证与密钥交换依赖海外 `controlplane.tailscale.com`，打洞失败时依赖海外 DERP 中继（国内无官方 DERP 节点）。部分运营商/时段可能对控制面域名或跨国 WireGuard UDP 做干扰或 QoS 限速。
- **最佳实践**：Surge 规则中 `DOMAIN-SUFFIX,tailscale.com,PROXY`（控制面走代理）+ `100.64.0.0/10` & `124.156.103.115/32` 走 `DIRECT`（数据面直连）。

### 2. 美国 VPS 安装与应急 Exit Node 完整配置

在已有的美国 VPS 上部署 Tailscale 并声明为 Exit Node，即可充当 Surge / Trojan 故障时的**应急救援通道**。

#### A. 美国 VPS 端部署步骤（Linux）
1. **开启内核 IP 转发（Exit Node 必备，否则连接后无法转发公网流量）**：
   ```bash
   echo 'net.ipv4.ip_forward = 1' | sudo tee -a /etc/sysctl.d/99-tailscale.conf
   echo 'net.ipv6.conf.all.forwarding = 1' | sudo tee -a /etc/sysctl.d/99-tailscale.conf
   sudo sysctl -p /etc/sysctl.d/99-tailscale.conf
   ```
2. **安装 Tailscale 并以 Exit Node 模式启动**：
   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up --advertise-exit-node
   ```
   打开终端输出的授权 URL，登录与 Mac / NUC / HK 相同的 Tailscale 账号。*(注：仅传 `--advertise-exit-node`，不影响 VPS 上原有的 Trojan 与 SSH 服务。)*
3. **Web 控制台批准出口权限**：
   登录 `https://login.tailscale.com/admin/machines` → 找到美国 VPS 右侧 **`...`** → **Edit route settings...** → 勾选 **`Use as exit node`** → Save。
4. **防火墙与安全隔离**：
   - 如启用 `ufw` 或云厂商安全组，放行 `UDP:41641`（如 `sudo ufw allow 41641/udp`）提升 P2P 打洞成功率；
   - **CISA 隔离红线**：严禁将美国 VPS 的 Tailscale IP 加入 HK 服务器的 `:8700` 或 `:3389` 白名单。

#### B. 速度影响与日常/应急切换 SOP
- **待命状态（Mac `Exit Node -> None`）：0 影响**
  只要 Mac 侧保持 `None`，日常全部上网仍走 Surge + Trojan，VPS 端仅维持极低心跳保活，不影响 Trojan 速度。
- **启用状态（Mac `Exit Node -> 美国 VPS`）：会明显变慢，仅作应急**
  1. 无 GeoIP/域名分流，国内网站也会绕道美国（延迟飙至 300ms+）；
  2. WireGuard 属标准 UDP 协议，易触发国内运营商跨国大流量 QoS 限速；
  3. 同时开启 Surge 增强模式与 Exit Node 会产生虚拟网卡默认路由冲突。
- **Google 访问与防 DNS 污染切换动作（SOP）**：
  启用 Exit Node 后可以正常访问 Google / YouTube / GitHub / Gemini，但因日常共存时关闭了 `Use Tailscale DNS settings`，应急切换必须同步操作 DNS：
  1. **进入应急模式**：关闭 Surge 增强模式 → Mac Tailscale 菜单选择 **`Exit Node -> 美国 VPS`** → **勾选 `Use Tailscale DNS settings`**（由美国 VPS 无污染代解析 DNS）→ `curl -s https://ipinfo.io/ip` 确认出口已变为美国 VPS IP；
  2. **恢复日常模式**（Trojan 修好后）：取消勾选 `Use Tailscale DNS settings` → `Exit Node` 切回 **`None`** → 重新开启 Surge 增强模式。

> **黄金组合定位**：**日常主力靠 Surge + Trojan（高速分流），内网运维与故障抢修靠 Tailscale（零信任 + Exit Node 兜底）**。
