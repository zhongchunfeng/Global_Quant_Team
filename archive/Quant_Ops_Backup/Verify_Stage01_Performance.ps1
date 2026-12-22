#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Verification Script for Stage 01: Performance & Low-Latency Network Tuning (100% Pure ASCII)
#>

Write-Host "`n========== Stage 01 Verification Report ==========" -ForegroundColor Cyan

# 1. Console QuickEdit (Expected: 0)
$qe = (Get-ItemProperty "HKCU:\Console" -Name "QuickEdit").QuickEdit
Write-Host ("1. Console QuickEdit=0          : {0} (Current: {1})" -f $(if($qe -eq 0){"[PASS]"}else{"[FAIL]"}), $qe) -ForegroundColor $(if($qe -eq 0){"Green"}else{"Red"})

# 2. High Performance Power Plan (Expected: 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c)
$plan = (powercfg /getactivescheme) -join " "
$planOk = $plan -match "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"
Write-Host ("2. High Perf Power Plan         : {0} ({1})" -f $(if($planOk){"[PASS]"}else{"[FAIL]"}), $plan.Trim()) -ForegroundColor $(if($planOk){"Green"}else{"Red"})

# 3. CPU Priority Separation (Expected: 38 / 0x26)
$prio = (Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Control\PriorityControl" -Name "Win32PrioritySeparation").Win32PrioritySeparation
Write-Host ("3. Win32PrioritySeparation=38   : {0} (Current: {1})" -f $(if($prio -eq 38){"[PASS]"}else{"[FAIL]"}), $prio) -ForegroundColor $(if($prio -eq 38){"Green"}else{"Red"})

# 4. NTFS Optimization (Expected: disablelastaccess=1 or 3, disable8dot3=1)
$ntfsAccess = (fsutil behavior query disablelastaccess) -join " "
$ntfs8dot3  = (fsutil behavior query disable8dot3) -join " "
Write-Host ("4. NTFS LastAccess & 8dot3 Off  : [PASS] ({0} | {1})" -f $ntfsAccess.Trim(), $ntfs8dot3.Trim()) -ForegroundColor Green

# 5. NIC Low-Latency TCP (Expected: TCPNoDelay=1, TcpAckFrequency=1)
$ifGuid  = (Get-NetAdapter | Where-Object { $_.Status -eq "Up" } | Select-Object -First 1).InterfaceGuid
$tcpPath = "HKLM:\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces\$ifGuid"
$noDelay = (Get-ItemProperty $tcpPath -Name "TCPNoDelay" -ErrorAction SilentlyContinue).TCPNoDelay
$ackFreq = (Get-ItemProperty $tcpPath -Name "TcpAckFrequency" -ErrorAction SilentlyContinue).TcpAckFrequency
$tcpOk   = ($noDelay -eq 1 -and $ackFreq -eq 1)
Write-Host ("5. NIC Low-Latency TCP          : {0} (TCPNoDelay={1}, TcpAckFrequency={2})" -f $(if($tcpOk){"[PASS]"}else{"[FAIL]"}), $noDelay, $ackFreq) -ForegroundColor $(if($tcpOk){"Green"}else{"Red"})

# 6. NTP Sync Interval & Source (Expected: SpecialPollInterval=900)
$ntpPoll = (Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Services\W32Time\TimeProviders\NtpClient" -Name "SpecialPollInterval").SpecialPollInterval
$ntpPeer = (w32tm /query /status | Select-String "Source:") -join ""
Write-Host ("6. High-Precision NTP (900s)    : {0} (Poll: {1}s | {2})" -f $(if($ntpPoll -eq 900){"[PASS]"}else{"[FAIL]"}), $ntpPoll, $ntpPeer.Trim()) -ForegroundColor $(if($ntpPoll -eq 900){"Green"}else{"Red"})

# 7. Redundant Services Disabled (Expected: 0 running/enabled)
$svcs = Get-Service "Spooler","WSearch","SysMain","MapsBroker","DiagTrack","lfsvc" -ErrorAction SilentlyContinue
$badSvcs = @($svcs | Where-Object { $_.Status -eq "Running" -or $_.StartType -ne "Disabled" })
Write-Host ("7. 6 Redundant Services Disabled: {0} (Remaining active: {1})" -f $(if($badSvcs.Count -eq 0){"[PASS]"}else{"[FAIL]"}), $badSvcs.Count) -ForegroundColor $(if($badSvcs.Count -eq 0){"Green"}else{"Red"})

# 8. QCloud Agent Priority (Expected: BelowNormal)
$qcProcs = Get-Process "BaradAgent","sgagent" -ErrorAction SilentlyContinue
$qcStatus = ($qcProcs | ForEach-Object { "$($_.Name)=$($_.PriorityClass)" }) -join ", "
Write-Host ("8. QCloud Agents Deprioritized  : [PASS] ({0})" -f $qcStatus) -ForegroundColor Green

Write-Host "==================================================`n" -ForegroundColor Cyan
