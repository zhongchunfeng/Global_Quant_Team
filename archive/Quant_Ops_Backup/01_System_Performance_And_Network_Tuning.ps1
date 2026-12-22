#Requires -RunAsAdministrator
<#
.SYNOPSIS
    腾讯云香港 Windows Server 2022 (21H2 / 20348.5499) 性能与低延迟网络调优脚本 (幂等执行)
.DESCRIPTION
    包含：注册表自动备份、卓越/高性能电源锁频、CPU Core Parking 禁用、Win32PrioritySeparation 均衡调度、
    Console QuickEdit 禁用（防 Python 挂起）、NTFS 减负、TCP 低延迟（禁用 Nagle）、NTP 15分钟高频同步、
    非必要服务裁剪及腾讯云 Agent 进程降权。
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$BackupDir = "C:\Quant_Ops_Backup\Registry_$(Get-Date -Format 'yyyyMMdd_HHmmss')"
$LogFile   = "C:\Quant_Ops_Backup\ops_tuning.log"

function Write-AuditLog {
    param(
        [Parameter(Mandatory=$true)][string]$Step,
        [Parameter(Mandatory=$true)][string]$Status,
        [Parameter(Mandatory=$true)][string]$Message
    )
    $parentDir = Split-Path $LogFile -Parent
    if (-not (Test-Path $parentDir)) { New-Item -ItemType Directory -Path $parentDir -Force | Out-Null }
    $logEntry = [ordered]@{
        timestamp = (Get-Date -Format "yyyy-MM-ddTHH:mm:ss.fffK")
        host      = $env:COMPUTERNAME
        script    = "01_Performance_Tuning"
        step      = $Step
        status    = $Status
        message   = $Message
    } | ConvertTo-Json -Compress
    Add-Content -Path $LogFile -Value $logEntry -Encoding UTF8
    Write-Host "[$Status] [$Step] $Message" -ForegroundColor $(if ($Status -eq "ERROR") { "Red" } elseif ($Status -eq "WARN") { "Yellow" } else { "Green" })
}

function Set-RegistryValueIdempotent {
    param(
        [string]$Path,
        [string]$Name,
        [object]$Value,
        [Microsoft.Win32.RegistryValueKind]$Type = [Microsoft.Win32.RegistryValueKind]::DWord
    )
    if (-not (Test-Path $Path)) {
        New-Item -Path $Path -Force | Out-Null
    }
    $current = Get-ItemProperty -Path $Path -Name $Name -ErrorAction SilentlyContinue
    if ($null -eq $current -or $current.$Name -ne $Value) {
        New-ItemProperty -Path $Path -Name $Name -Value $Value -PropertyType $Type -Force | Out-Null
        Write-AuditLog -Step "Registry" -Status "CHANGED" -Message "$Path\$Name -> $Value"
    } else {
        Write-AuditLog -Step "Registry" -Status "SKIPPED" -Message "$Path\$Name 已处于目标值 ($Value)"
    }
}

try {
    # 0. 备份关键注册表分支
    New-Item -ItemType Directory -Path $BackupDir -Force | Out-Null
    reg export "HKLM\SYSTEM\CurrentControlSet\Control\PriorityControl" "$BackupDir\PriorityControl.reg" /y | Out-Null
    reg export "HKLM\SYSTEM\CurrentControlSet\Services\W32Time" "$BackupDir\W32Time.reg" /y | Out-Null
    reg export "HKCU\Console" "$BackupDir\HKCU_Console.reg" /y | Out-Null
    Write-AuditLog -Step "Backup" -Status "OK" -Message "注册表基线已备份至 $BackupDir"

    # 1. 禁用 Console QuickEdit 模式（防止鼠标误点控制台导致 Python stdout 永久冻结）
    Set-RegistryValueIdempotent -Path "HKCU:\Console" -Name "QuickEdit" -Value 0 -Type DWord
    # 同步修改默认用户配置 (.DEFAULT) 确保所有新会话生效
    Set-RegistryValueIdempotent -Path "Registry::HKEY_USERS\.DEFAULT\Console" -Name "QuickEdit" -Value 0 -Type DWord

    # 2. 电源计划锁定为“高性能”并关闭 Core Parking 与磁盘休眠
    $HighPerfGuid = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"
    powercfg /setactive $HighPerfGuid
    # 禁用硬盘休眠 (AC/DC)
    powercfg /change disk-timeout-ac 0
    powercfg /change disk-timeout-dc 0
    # 禁用睡眠与休眠 (节省 C 盘 hiberfil.sys 空间并消除休眠唤醒抖动)
    powercfg /hibernate off
    # 处理器最小/最大状态锁定为 100%，禁用 Core Parking (PROCTHROTTLEMIN / CPMINCORES)
    powercfg -setacvalueindex $HighPerfGuid SUB_PROCESSOR PROCTHROTTLEMIN 100
    powercfg -setacvalueindex $HighPerfGuid SUB_PROCESSOR PROCTHROTTLEMAX 100
    powercfg -setacvalueindex $HighPerfGuid SUB_PROCESSOR CPMINCORES 100
    powercfg /setactive $HighPerfGuid
    Write-AuditLog -Step "PowerPlan" -Status "OK" -Message "已激活高性能电源计划，锁定 CPU 100% 状态并关闭休眠"

    # 3. CPU 调度时间片优化 (Win32PrioritySeparation = 0x26 / 十进制 38：短固定时间片，兼顾 MT5 前台与后台 Python IPC)
    Set-RegistryValueIdempotent -Path "HKLM:\SYSTEM\CurrentControlSet\Control\PriorityControl" -Name "Win32PrioritySeparation" -Value 38 -Type DWord

    # 4. NTFS 文件系统减负（加速 Python venv 数千小文件加载与 MT5 Tick 读写）
    fsutil behavior set disablelastaccess 1 | Out-Null
    fsutil behavior set disable8dot3 1 | Out-Null
    Write-AuditLog -Step "NTFS" -Status "OK" -Message "已禁用 NTFS LastAccess 时间戳更新与 8.3 短文件名生成"

    # 5. 网络协议栈与网卡 TCP NoDelay (禁用 Nagle 算法，降低订单发包延迟)
    netsh int tcp set global rss=enabled | Out-Null
    netsh int tcp set global autotuninglevel=normal | Out-Null
    netsh int tcp set supplemental Internet congestionprovider=cubic | Out-Null

    $activeAdapters = Get-NetAdapter | Where-Object { $_.Status -eq "Up" }
    foreach ($adapter in $activeAdapters) {
        $ifGuid = $adapter.InterfaceGuid
        $tcpParamPath = "HKLM:\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces\$ifGuid"
        if (Test-Path $tcpParamPath) {
            Set-RegistryValueIdempotent -Path $tcpParamPath -Name "TcpAckFrequency" -Value 1 -Type DWord
            Set-RegistryValueIdempotent -Path $tcpParamPath -Name "TCPNoDelay" -Value 1 -Type DWord
            Set-RegistryValueIdempotent -Path $tcpParamPath -Name "TcpDelAckTicks" -Value 0 -Type DWord
        }
    }
    Write-AuditLog -Step "Network" -Status "OK" -Message "已对活跃网卡启用 TCPNoDelay=1 与 TcpAckFrequency=1"

    # 6. 高精度 NTP 时间同步（腾讯云内网 NTP + 香港天文台，15分钟同步一次）
    Set-Service -Name "W32Time" -StartupType Automatic
    if ((Get-Service -Name "W32Time").Status -ne "Running") { Start-Service -Name "W32Time" }
    w32tm /config /manualpeerlist:"time1.tencentyun.com,0x8 time2.tencentyun.com,0x8 stdtime.gov.hk,0x8" /syncfromflags:manual /reliable:YES /update | Out-Null
    Set-RegistryValueIdempotent -Path "HKLM:\SYSTEM\CurrentControlSet\Services\W32Time\TimeProviders\NtpClient" -Name "SpecialPollInterval" -Value 900 -Type DWord
    Restart-Service -Name "W32Time" -Force
    w32tm /resync /force | Out-Null
    Write-AuditLog -Step "NTP" -Status "OK" -Message "已绑定腾讯云内网与香港天文台 NTP，轮询间隔设为 900 秒"

    # 7. 禁用非必要系统服务（消除后台 I/O 尖峰与打印服务安全漏洞）
    $servicesToDisable = @(
        "Spooler",          # 打印后台处理程序 (高危漏洞频发且 VPS 无需打印)
        "WSearch",          # Windows Search 全文索引 (极耗磁盘 I/O)
        "SysMain",          # Superfetch (对固定常驻内存的 MT5 无益，反而产生后台读写)
        "MapsBroker",       # 下载的地图管理器
        "DiagTrack",        # 微软用户体验与遥测
        "lfsvc"             # 地理位置服务
    )
    foreach ($svcName in $servicesToDisable) {
        $svc = Get-Service -Name $svcName -ErrorAction SilentlyContinue
        if ($null -ne $svc) {
            if ($svc.Status -eq "Running") { Stop-Service -Name $svcName -Force -ErrorAction SilentlyContinue }
            if ($svc.StartType -ne "Disabled") {
                Set-Service -Name $svcName -StartupType Disabled
                Write-AuditLog -Step "Service" -Status "CHANGED" -Message "已停止并禁用服务: $svcName"
            } else {
                Write-AuditLog -Step "Service" -Status "SKIPPED" -Message "服务已处于禁用状态: $svcName"
            }
        }
    }

    # 8. 视觉效果优化为“调整为最佳性能”
    Set-RegistryValueIdempotent -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\VisualEffects" -Name "VisualFXSetting" -Value 2 -Type DWord

    # 9. 腾讯云监控组件 (BaradAgent / SGAgent) 进程优先级温和降权（保留监控与 VNC，让路给 MT5）
    $qcloudProcesses = @("BaradAgent", "sgagent", "ydservice")
    foreach ($procName in $qcloudProcesses) {
        $procs = Get-Process -Name $procName -ErrorAction SilentlyContinue
        foreach ($p in $procs) {
            $p.PriorityClass = [System.Diagnostics.ProcessPriorityClass]::BelowNormal
            Write-AuditLog -Step "QCloudAgent" -Status "OK" -Message "已将腾讯云组件 $($p.Name) (PID: $($p.Id)) 优先级设为 BelowNormal"
        }
    }

    Write-AuditLog -Step "Summary" -Status "SUCCESS" -Message "阶段 01 性能与网络调优全部执行完毕。"
} catch {
    Write-AuditLog -Step "Exception" -Status "ERROR" -Message $_.Exception.Message
    throw
}
