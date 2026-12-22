#Requires -RunAsAdministrator
<#
.SYNOPSIS
    腾讯云香港 Windows Server 2022 MT5 + Python 进程守护、CPU 优先级锁定与 RDP 无损断开部署脚本
.DESCRIPTION
    包含：
    1. 在桌面生成“无损断开远程桌面 (保持MT5前台渲染).bat”，使用 tscon 切换至 console 会话。
    2. 部署 C:\Quant_Ops_Backup\Watchdog-MT5-Python.ps1 守护脚本，自动将 terminal64.exe 与 python.exe
       提升至 AboveNormal 优先级，并在进程意外崩溃时自动拉起。
    3. 注册每 2 分钟执行一次的 Windows 计划任务 (Quant_MT5_Python_Watchdog)，实现无人值守自愈。
#>

param(
    [string]$MT5ExePath        = "C:\Program Files\MetaTrader 5\terminal64.exe",
    [string]$PythonExePath     = "C:\Quant\venv\Scripts\python.exe",
    [string]$StrategyScript    = "C:\Quant\main_strategy.py",
    [string]$StrategyWorkDir   = "C:\Quant",
    [bool]$EnableAutoRestart   = $true
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$OpsDir  = "C:\Quant_Ops_Backup"
$LogFile = "$OpsDir\ops_tuning.log"

function Write-AuditLog {
    param(
        [Parameter(Mandatory=$true)][string]$Step,
        [Parameter(Mandatory=$true)][string]$Status,
        [Parameter(Mandatory=$true)][string]$Message
    )
    if (-not (Test-Path $OpsDir)) { New-Item -ItemType Directory -Path $OpsDir -Force | Out-Null }
    $logEntry = [ordered]@{
        timestamp = (Get-Date -Format "yyyy-MM-ddTHH:mm:ss.fffK")
        host      = $env:COMPUTERNAME
        script    = "03_Watchdog_And_RDP"
        step      = $Step
        status    = $Status
        message   = $Message
    } | ConvertTo-Json -Compress
    Add-Content -Path $LogFile -Value $logEntry -Encoding UTF8
    Write-Host "[$Status] [$Step] $Message" -ForegroundColor $(if ($Status -eq "ERROR") { "Red" } elseif ($Status -eq "WARN") { "Yellow" } else { "Green" })
}

try {
    if (-not (Test-Path $OpsDir)) { New-Item -ItemType Directory -Path $OpsDir -Force | Out-Null }

    # 1. 生成“无损断开远程桌面”批处理脚本 (置于桌面及 Ops 目录)
    $tsconBatContent = @"
@echo off
:: 将当前 RDP 远程会话平滑移交至本地 Console 会话，防止关闭远程桌面后 GUI 渲染挂起
for /f "skip=1 tokens=3" %%s in ('query user %USERNAME%') do (
    %windir%\System32\tscon.exe %%s /dest:console
)
"@
    $desktopPath = [Environment]::GetFolderPath("Desktop")
    $batDesktopFile = Join-Path $desktopPath "无损退出远程桌面_保持MT5活跃.bat"
    $batOpsFile     = Join-Path $OpsDir "Disconnect-ToConsole.bat"

    Set-Content -Path $batDesktopFile -Value $tsconBatContent -Encoding Default -Force
    Set-Content -Path $batOpsFile -Value $tsconBatContent -Encoding Default -Force
    Write-AuditLog -Step "RDP_KeepAlive" -Status "OK" -Message "已生成桌面无损断开脚本: $batDesktopFile"

    # 2. 生成 MT5 + Python 进程优先级锁定与崩溃自愈守护脚本
    $watchdogScriptPath = Join-Path $OpsDir "Watchdog-MT5-Python.ps1"
    $watchdogContent = @"
# 量化生产环境 MT5 + Python 优先级锁定与存活守护脚本
`$ErrorActionPreference = "SilentlyContinue"
`$LogPath = "$OpsDir\watchdog_runtime.log"
`$MT5Exe  = "$MT5ExePath"
`$PyExe   = "$PythonExePath"
`$PyScript = "$StrategyScript"
`$WorkDir = "$StrategyWorkDir"
`$AutoRestart = [System.Convert]::ToBoolean("$EnableAutoRestart")

function Write-WatchdogLog([string]`$level, [string]`$msg) {
    `$line = "{0} [{1}] {2}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), `$level, `$msg
    Add-Content -Path `$LogPath -Value `$line -Encoding UTF8
}

# 2.1 检查并提升 MT5 (terminal64) 进程优先级为 AboveNormal (高于正常，且不抢占内核网络中断)
`$mt5Procs = Get-Process -Name "terminal64" -ErrorAction SilentlyContinue
if (`$null -eq `$mt5Procs) {
    if (`$AutoRestart -and (Test-Path `$MT5Exe)) {
        Write-WatchdogLog "WARN" "检测到 terminal64.exe 未运行，正在自动拉起..."
        Start-Process -FilePath `$MT5Exe -WorkingDirectory (Split-Path `$MT5Exe -Parent)
        Start-Sleep -Seconds 5
        `$mt5Procs = Get-Process -Name "terminal64" -ErrorAction SilentlyContinue
    }
}
foreach (`$p in `$mt5Procs) {
    if (`$p.PriorityClass -ne [System.Diagnostics.ProcessPriorityClass]::AboveNormal) {
        `$p.PriorityClass = [System.Diagnostics.ProcessPriorityClass]::AboveNormal
        Write-WatchdogLog "INFO" "已将 terminal64.exe (PID: `$(`$p.Id)) 优先级锁定为 AboveNormal"
    }
}

# 2.2 检查并提升 Python 量化进程优先级为 AboveNormal
`$pyProcs = Get-Process -Name "python", "pythonw" -ErrorAction SilentlyContinue
if (`$null -eq `$pyProcs) {
    if (`$AutoRestart -and (Test-Path `$PyExe) -and (Test-Path `$PyScript)) {
        Write-WatchdogLog "WARN" "检测到 Python 策略进程未运行，正在后台无窗口拉起..."
        `$stdOutLog = Join-Path `$WorkDir "strategy_stdout.log"
        `$stdErrLog = Join-Path `$WorkDir "strategy_stderr.log"
        Start-Process -FilePath `$PyExe -ArgumentList "`"`$PyScript`"" -WorkingDirectory `$WorkDir -WindowStyle Hidden -RedirectStandardOutput `$stdOutLog -RedirectStandardError `$stdErrLog
        Start-Sleep -Seconds 3
        `$pyProcs = Get-Process -Name "python", "pythonw" -ErrorAction SilentlyContinue
    }
}
foreach (`$p in `$pyProcs) {
    if (`$p.PriorityClass -ne [System.Diagnostics.ProcessPriorityClass]::AboveNormal) {
        `$p.PriorityClass = [System.Diagnostics.ProcessPriorityClass]::AboveNormal
        Write-WatchdogLog "INFO" "已将 Python 进程 (PID: `$(`$p.Id)) 优先级锁定为 AboveNormal"
    }
}
"@
    Set-Content -Path $watchdogScriptPath -Value $watchdogContent -Encoding UTF8 -Force
    Write-AuditLog -Step "WatchdogScript" -Status "OK" -Message "已生成守护脚本: $watchdogScriptPath"

    # 3. 幂等注册 Windows 计划任务 (每 2 分钟巡检一次)
    $taskName = "Quant_MT5_Python_Watchdog"
    $action   = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$watchdogScriptPath`""
    $trigger  = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 2) -RepetitionDuration (New-TimeSpan -Days 3650)
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 1)

    # 使用当前登录管理员交互式会话运行，确保拉起 MT5 时能够正常渲染 GUI 图表
    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
    Write-AuditLog -Step "ScheduledTask" -Status "OK" -Message "已注册每 2 分钟巡检一次的计划任务: $taskName"

    Write-AuditLog -Step "Summary" -Status "SUCCESS" -Message "阶段 03 MT5与Python守护及RDP保活配置全部完成。"
} catch {
    Write-AuditLog -Step "Exception" -Status "ERROR" -Message $_.Exception.Message
    throw
}
