#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Verification Script for Stage 03: Watchdog, Priority Lock & RDP KeepAlive (100% Pure ASCII)
#>

Write-Host "`n========== Stage 03 Watchdog & RDP KeepAlive Verification Report ==========" -ForegroundColor Cyan

# 1. RDP Lossless Disconnect Batch Script (tscon.exe)
$opsBat     = "C:\Quant_Ops_Backup\Disconnect-ToConsole.bat"
$desktopDir = [Environment]::GetFolderPath("Desktop")
$deskBat    = Get-ChildItem -Path $desktopDir -Filter "*.bat" -ErrorAction SilentlyContinue | Where-Object { (Get-Content $_.FullName -Raw -ErrorAction SilentlyContinue) -match "tscon" }
$batOk      = (Test-Path $opsBat) -and ($null -ne $deskBat)
Write-Host ("1. RDP KeepAlive Script (tscon) : {0} (OpsBat={1}, DesktopBat={2})" -f $(if($batOk){"[PASS]"}else{"[FAIL]"}), (Test-Path $opsBat), ($deskBat.Name -join ",")) -ForegroundColor $(if($batOk){"Green"}else{"Red"})

# 2. Watchdog PowerShell Script Deployed
$wdScript = "C:\Quant_Ops_Backup\Watchdog-MT5-Python.ps1"
$wdExists = Test-Path $wdScript
Write-Host ("2. Watchdog Script Deployed     : {0} ({1})" -f $(if($wdExists){"[PASS]"}else{"[FAIL]"}), $wdScript) -ForegroundColor $(if($wdExists){"Green"}else{"Red"})

# 3. Scheduled Task Registration & Immediate Trigger Test
$taskName = "Quant_MT5_Python_Watchdog"
$task     = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($null -ne $task) {
    Start-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
    $taskInfo = Get-ScheduledTaskInfo -TaskName $taskName -ErrorAction SilentlyContinue
    $taskOk   = ($task.State -eq "Ready" -or $task.State -eq "Running")
    Write-Host ("3. Scheduled Task Active (2min) : {0} (State={1}, LastRun={2}, Result={3})" -f $(if($taskOk){"[PASS]"}else{"[FAIL]"}), $task.State, $taskInfo.LastRunTime, $taskInfo.LastTaskResult) -ForegroundColor $(if($taskOk){"Green"}else{"Red"})
} else {
    Write-Host "3. Scheduled Task Active (2min) : [FAIL] (Task Quant_MT5_Python_Watchdog not found)" -ForegroundColor Red
}

# 4. MT5 (terminal64.exe) Process Priority Check (Expected: AboveNormal when running)
$mt5Procs = @(Get-Process -Name "terminal64" -ErrorAction SilentlyContinue)
if ($mt5Procs.Count -gt 0) {
    $mt5PrioOk = ($mt5Procs | Where-Object { $_.PriorityClass -ne "AboveNormal" }).Count -eq 0
    $mt5Info   = ($mt5Procs | ForEach-Object { "PID:$($_.Id)=$($_.PriorityClass)" }) -join ", "
    Write-Host ("4. MT5 Process Priority Lock    : {0} ({1})" -f $(if($mt5PrioOk){"[PASS]"}else{"[WARN]"}), $mt5Info) -ForegroundColor $(if($mt5PrioOk){"Green"}else{"Yellow"})
} else {
    Write-Host "4. MT5 Process Priority Lock    : [INFO] (terminal64.exe not running yet; will lock to AboveNormal once started)" -ForegroundColor Gray
}

# 5. Python Strategy Process Priority Check (Expected: AboveNormal when running)
$pyProcs = @(Get-Process -Name "python","pythonw" -ErrorAction SilentlyContinue)
if ($pyProcs.Count -gt 0) {
    $pyPrioOk = ($pyProcs | Where-Object { $_.PriorityClass -ne "AboveNormal" }).Count -eq 0
    $pyInfo   = ($pyProcs | ForEach-Object { "$($_.Name)(PID:$($_.Id))=$($_.PriorityClass)" }) -join ", "
    Write-Host ("5. Python Process Priority Lock : {0} ({1})" -f $(if($pyPrioOk){"[PASS]"}else{"[WARN]"}), $pyInfo) -ForegroundColor $(if($pyPrioOk){"Green"}else{"Yellow"})
} else {
    Write-Host "5. Python Process Priority Lock : [INFO] (python.exe not running yet; will lock to AboveNormal once started)" -ForegroundColor Gray
}

Write-Host "===========================================================================`n" -ForegroundColor Cyan
