#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Verification Script for Stage 02: Security Hardening & Defender Exclusions (100% Pure ASCII)
#>

Write-Host "`n========== Stage 02 Security Hardening Verification Report ==========" -ForegroundColor Cyan

# 1. Windows Defender Exclusions & Scan Schedule
$mp = Get-MpPreference -ErrorAction SilentlyContinue
if ($null -ne $mp) {
    $hasTerm = ($mp.ExclusionProcess -contains "terminal64.exe") -and ($mp.ExclusionProcess -contains "python.exe")
    $hasPath = ($mp.ExclusionPath | Where-Object { $_ -match "MetaTrader|MetaQuotes|Quant" }).Count -ge 1
    $defOk   = $hasTerm -and $hasPath
    Write-Host ("1. Defender Exclusions (MT5/Py) : {0} (Procs: {1} | Paths: {2})" -f $(if($defOk){"[PASS]"}else{"[FAIL]"}), ($mp.ExclusionProcess -join ","), ($mp.ExclusionPath -join ",")) -ForegroundColor $(if($defOk){"Green"}else{"Red"})
    Write-Host ("   Defender Scan Cap & Schedule : [INFO] (Day={0}, CPUCap={1}%)" -f $mp.RemediationScheduleDay, $mp.ScanAvgCPULoadFactor) -ForegroundColor Gray
} else {
    Write-Host "1. Defender Exclusions          : [SKIP] (Defender service not active)" -ForegroundColor Yellow
}

# 2. Windows Update Auto-Reboot Block (Expected: NoAutoUpdate=1, NoAutoRebootWithLoggedOnUsers=1)
$auPath   = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU"
$noAu     = (Get-ItemProperty $auPath -Name "NoAutoUpdate" -ErrorAction SilentlyContinue).NoAutoUpdate
$noReboot = (Get-ItemProperty $auPath -Name "NoAutoRebootWithLoggedOnUsers" -ErrorAction SilentlyContinue).NoAutoRebootWithLoggedOnUsers
$wuOk     = ($noAu -eq 1 -and $noReboot -eq 1)
Write-Host ("2. Windows Update Reboot Blocked: {0} (NoAutoUpdate={1}, NoAutoReboot={2})" -f $(if($wuOk){"[PASS]"}else{"[FAIL]"}), $noAu, $noReboot) -ForegroundColor $(if($wuOk){"Green"}else{"Red"})

# 3. RDP TLS/NLA & Session Persistence (Expected: UserAuth=1, SecLayer=2, MaxDisconnectionTime=0)
$rdpPath  = "HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp"
$tsPath   = "HKLM:\SOFTWARE\Policies\Microsoft\Windows NT\Terminal Services"
$nla      = (Get-ItemProperty $rdpPath -Name "UserAuthentication" -ErrorAction SilentlyContinue).UserAuthentication
$secLayer = (Get-ItemProperty $rdpPath -Name "SecurityLayer" -ErrorAction SilentlyContinue).SecurityLayer
$maxDisc  = (Get-ItemProperty $tsPath -Name "MaxDisconnectionTime" -ErrorAction SilentlyContinue).MaxDisconnectionTime
$maxIdle  = (Get-ItemProperty $tsPath -Name "MaxIdleTime" -ErrorAction SilentlyContinue).MaxIdleTime
$rdpOk    = ($nla -eq 1 -and $secLayer -eq 2 -and $maxDisc -eq 0 -and $maxIdle -eq 0)
Write-Host ("3. RDP TLS/NLA & KeepSession=0  : {0} (NLA={1}, TLS={2}, MaxDisc={3}, MaxIdle={4})" -f $(if($rdpOk){"[PASS]"}else{"[FAIL]"}), $nla, $secLayer, $maxDisc, $maxIdle) -ForegroundColor $(if($rdpOk){"Green"}else{"Red"})

# 4. Account Lockout, Guest Disabled & NTLMv2 Enforced (Expected: Guest=False, LmLevel=5, RestrictAnon=1)
$guestDisabled = -not (Get-LocalUser -Name "Guest" -ErrorAction SilentlyContinue).Enabled
$lsaPath       = "HKLM:\SYSTEM\CurrentControlSet\Control\Lsa"
$lmLevel       = (Get-ItemProperty $lsaPath -Name "LmCompatibilityLevel" -ErrorAction SilentlyContinue).LmCompatibilityLevel
$restAnon      = (Get-ItemProperty $lsaPath -Name "RestrictAnonymous" -ErrorAction SilentlyContinue).RestrictAnonymous
$lockoutLine   = (net accounts | Select-String "threshold") -join ""
$authOk        = ($guestDisabled -and $lmLevel -eq 5 -and $restAnon -eq 1)
Write-Host ("4. LSA NTLMv2 & Guest Disabled  : {0} (GuestOff={1}, LmLevel={2}, RestrictAnon={3})" -f $(if($authOk){"[PASS]"}else{"[FAIL]"}), $guestDisabled, $lmLevel, $restAnon) -ForegroundColor $(if($authOk){"Green"}else{"Red"})
Write-Host ("   Account Brute-Force Policy   : [INFO] ({0})" -f $lockoutLine.Trim()) -ForegroundColor Gray

# 5. Host Firewall High-Risk Inbound Block Rules (Expected: 4 active block rules)
$ruleNames = @("Block_Inbound_SMB_445_139", "Block_Inbound_RPC_135", "Block_Inbound_WinRM", "Block_Inbound_NetBIOS_UDP")
$fwRules   = @(Get-NetFirewallRule -DisplayName $ruleNames -ErrorAction SilentlyContinue | Where-Object { $_.Enabled -eq "True" -and $_.Action -eq "Block" })
$fwOk      = ($fwRules.Count -eq 4)
Write-Host ("5. Firewall High-Risk Port Block: {0} (Active Block Rules: {1}/4)" -f $(if($fwOk){"[PASS]"}else{"[FAIL]"}), $fwRules.Count) -ForegroundColor $(if($fwOk){"Green"}else{"Red"})

Write-Host "=====================================================================`n" -ForegroundColor Cyan
