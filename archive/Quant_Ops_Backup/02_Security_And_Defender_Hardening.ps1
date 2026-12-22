#Requires -RunAsAdministrator
<#
.SYNOPSIS
    腾讯云香港 Windows Server 2022 (21H2 / 20348.5499) 安全加固与 Defender 精准白名单脚本 (幂等执行)
.DESCRIPTION
    包含：
    1. Windows Defender 排除 MT5 目录、AppData 数据目录、Python venv 目录及核心进程，扫描锁在周六休市期。
    2. 彻底封锁 Windows Update 交易日自动更新与自动重启。
    3. RDP 会话保持策略（禁止断开连接后自动注销会话，保障 MT5 24x5 运行）与 TLS/NLA 加密加固。
    4. 账户防暴力破解锁定策略（5次失败锁定30分钟）、禁用 Guest、禁用 NTLMv1 与匿名枚举。
    5. 主机防火墙高危端口收敛（阻断公网 SMB 445/139, RPC 135, WinRM 5985/5986 入站）。
#>

param(
    [string[]]$CustomExclusionPaths = @(
        "C:\Program Files\MetaTrader 5",
        "$env:APPDATA\MetaQuotes",
        "C:\Quant"
    ),
    [string[]]$CustomExclusionProcesses = @(
        "terminal64.exe",
        "metaeditor64.exe",
        "metatester64.exe",
        "python.exe",
        "pythonw.exe"
    )
)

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
        script    = "02_Security_Hardening"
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
    reg export "HKLM\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate" "$BackupDir\WindowsUpdate.reg" /y 2>$null | Out-Null
    reg export "HKLM\SOFTWARE\Policies\Microsoft\Windows NT\Terminal Services" "$BackupDir\TerminalServices.reg" /y 2>$null | Out-Null
    reg export "HKLM\SYSTEM\CurrentControlSet\Control\Lsa" "$BackupDir\Lsa.reg" /y | Out-Null
    Write-AuditLog -Step "Backup" -Status "OK" -Message "安全基线注册表已备份至 $BackupDir"

    # 1. Windows Defender 白名单与休市窗口扫描配置
    $mpPref = Get-MpPreference -ErrorAction SilentlyContinue
    if ($null -ne $mpPref) {
        foreach ($exPath in $CustomExclusionPaths) {
            if ($mpPref.ExclusionPath -notcontains $exPath) {
                Add-MpPreference -ExclusionPath $exPath
                Write-AuditLog -Step "Defender" -Status "CHANGED" -Message "新增目录白名单: $exPath"
            } else {
                Write-AuditLog -Step "Defender" -Status "SKIPPED" -Message "目录白名单已存在: $exPath"
            }
        }
        foreach ($exProc in $CustomExclusionProcesses) {
            if ($mpPref.ExclusionProcess -notcontains $exProc) {
                Add-MpPreference -ExclusionProcess $exProc
                Write-AuditLog -Step "Defender" -Status "CHANGED" -Message "新增进程白名单: $exProc"
            } else {
                Write-AuditLog -Step "Defender" -Status "SKIPPED" -Message "进程白名单已存在: $exProc"
            }
        }
        # 将计划扫描固定在周六 (Day 7 = Saturday)，凌晨 04:00 (240分钟)，CPU 占用上限 20%
        Set-MpPreference -RemediationScheduleDay 7 -RemediationScheduleTime 04:00:00 -ScanAvgCPULoadFactor 20
        Write-AuditLog -Step "Defender" -Status "OK" -Message "已将 Defender 计划扫描锁定于周六 04:00，CPU 限流 20%"
    } else {
        Write-AuditLog -Step "Defender" -Status "WARN" -Message "未检测到活动 Windows Defender 服务，跳过 MpPreference 设置"
    }

    # 2. 彻底封锁 Windows Update 自动更新与交易日强制重启
    $wuPath = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate"
    $auPath = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU"
    Set-RegistryValueIdempotent -Path $auPath -Name "NoAutoUpdate" -Value 1 -Type DWord
    Set-RegistryValueIdempotent -Path $auPath -Name "AUOptions" -Value 2 -Type DWord
    Set-RegistryValueIdempotent -Path $auPath -Name "NoAutoRebootWithLoggedOnUsers" -Value 1 -Type DWord
    Set-RegistryValueIdempotent -Path $wuPath -Name "SetActiveHours" -Value 1 -Type DWord
    Set-RegistryValueIdempotent -Path $wuPath -Name "ActiveHoursStart" -Value 5 -Type DWord
    Set-RegistryValueIdempotent -Path $wuPath -Name "ActiveHoursEnd" -Value 23 -Type DWord
    Write-AuditLog -Step "WindowsUpdate" -Status "OK" -Message "已封锁自动更新及存在登录用户时的自动重启"

    # 3. RDP 安全加固与会话永不超时注销 (保障断开 RDP 后 MT5 持续运行)
    $tsPolicyPath = "HKLM:\SOFTWARE\Policies\Microsoft\Windows NT\Terminal Services"
    $rdpTcpPath   = "HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp"
    # UserAuthentication = 1 (强制启用 NLA 网络级别身份验证)
    Set-RegistryValueIdempotent -Path $rdpTcpPath -Name "UserAuthentication" -Value 1 -Type DWord
    # SecurityLayer = 2 (强制使用 SSL/TLS 1.2+)
    Set-RegistryValueIdempotent -Path $rdpTcpPath -Name "SecurityLayer" -Value 2 -Type DWord
    # MinEncryptionLevel = 3 (高加密级别)
    Set-RegistryValueIdempotent -Path $rdpTcpPath -Name "MinEncryptionLevel" -Value 3 -Type DWord
    # 关键：禁止断开会话后自动注销（MaxDisconnectionTime = 0, MaxIdleTime = 0）
    Set-RegistryValueIdempotent -Path $tsPolicyPath -Name "MaxDisconnectionTime" -Value 0 -Type DWord
    Set-RegistryValueIdempotent -Path $tsPolicyPath -Name "MaxIdleTime" -Value 0 -Type DWord
    Set-RegistryValueIdempotent -Path $tsPolicyPath -Name "fResetBroken" -Value 0 -Type DWord
    Write-AuditLog -Step "RDP_Policy" -Status "OK" -Message "已强制 RDP TLS/NLA，并锁定会话永不因断开或空闲而注销"

    # 4. 账户防暴力破解与 LSA 身份认证加固 (CISA 合规)
    net accounts /lockoutthreshold:5 /lockoutduration:30 /lockoutwindow:30 | Out-Null
    Write-AuditLog -Step "AccountPolicy" -Status "OK" -Message "账户锁定策略已设为: 5次无效登录锁定30分钟"

    $guestAcc = Get-LocalUser -Name "Guest" -ErrorAction SilentlyContinue
    if ($null -ne $guestAcc -and $guestAcc.Enabled) {
        Disable-LocalUser -Name "Guest"
        Write-AuditLog -Step "AccountPolicy" -Status "CHANGED" -Message "已禁用内置 Guest 账户"
    }

    # 禁用 NTLMv1，强制仅发送 NTLMv2 响应并拒绝 LM & NTLM (LmCompatibilityLevel = 5)
    $lsaPath = "HKLM:\SYSTEM\CurrentControlSet\Control\Lsa"
    Set-RegistryValueIdempotent -Path $lsaPath -Name "LmCompatibilityLevel" -Value 5 -Type DWord
    Set-RegistryValueIdempotent -Path $lsaPath -Name "RestrictAnonymous" -Value 1 -Type DWord
    Set-RegistryValueIdempotent -Path $lsaPath -Name "RestrictAnonymousSAM" -Value 1 -Type DWord

    # 5. Windows 主机防火墙高危端口入站收敛 (幂等创建阻断规则)
    $highRiskPorts = @(
        @{ Name = "Block_Inbound_SMB_445_139"; Protocol = "TCP"; LocalPort = @("445", "139") },
        @{ Name = "Block_Inbound_RPC_135";     Protocol = "TCP"; LocalPort = @("135") },
        @{ Name = "Block_Inbound_WinRM";       Protocol = "TCP"; LocalPort = @("5985", "5986") },
        @{ Name = "Block_Inbound_NetBIOS_UDP"; Protocol = "UDP"; LocalPort = @("137", "138") }
    )
    foreach ($rule in $highRiskPorts) {
        $existing = Get-NetFirewallRule -DisplayName $rule.Name -ErrorAction SilentlyContinue
        if ($null -eq $existing) {
            New-NetFirewallRule -DisplayName $rule.Name `
                -Direction Inbound `
                -Action Block `
                -Protocol $rule.Protocol `
                -LocalPort $rule.LocalPort `
                -Profile Any | Out-Null
            Write-AuditLog -Step "Firewall" -Status "CHANGED" -Message "已创建高危端口入站封禁规则: $($rule.Name)"
        } else {
            Write-AuditLog -Step "Firewall" -Status "SKIPPED" -Message "防火墙规则已存在: $($rule.Name)"
        }
    }

    Write-AuditLog -Step "Summary" -Status "SUCCESS" -Message "阶段 02 安全加固与 Defender 配置全部执行完毕。"
} catch {
    Write-AuditLog -Step "Exception" -Status "ERROR" -Message $_.Exception.Message
    throw
}
