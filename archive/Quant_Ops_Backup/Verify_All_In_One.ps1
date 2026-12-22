#Requires -RunAsAdministrator
<#
.SYNOPSIS
    All-In-One Verification Script (Stages 01, 02, 03, and 04 Pagefile) - 100% Pure ASCII
#>

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

if (Test-Path "$scriptDir\Verify_Stage01_Performance.ps1") {
    & "$scriptDir\Verify_Stage01_Performance.ps1"
}
if (Test-Path "$scriptDir\Verify_Stage02_Security.ps1") {
    & "$scriptDir\Verify_Stage02_Security.ps1"
}
if (Test-Path "$scriptDir\Verify_Stage03_Watchdog.ps1") {
    & "$scriptDir\Verify_Stage03_Watchdog.ps1"
}

Write-Host "========== Stage 04 Pagefile Verification Report ==========" -ForegroundColor Cyan
$compSys  = Get-CimInstance -ClassName Win32_ComputerSystem
$pageFile = Get-CimInstance -ClassName Win32_PageFileSetting | Where-Object { $_.Name -eq "C:\pagefile.sys" }
$pfOk     = (-not $compSys.AutomaticManagedPagefile) -and ($null -ne $pageFile) -and ($pageFile.InitialSize -eq $pageFile.MaximumSize)
$pfInfo   = if ($null -ne $pageFile) { "AutoManaged=$($compSys.AutomaticManagedPagefile), Initial=$($pageFile.InitialSize)MB, Max=$($pageFile.MaximumSize)MB" } else { "AutoManaged=$($compSys.AutomaticManagedPagefile)" }
Write-Host ("1. Fixed Pagefile Size Lock     : {0} ({1})" -f $(if($pfOk){"[PASS]"}else{"[WARN]"}), $pfInfo) -ForegroundColor $(if($pfOk){"Green"}else{"Yellow"})
Write-Host "===========================================================`n" -ForegroundColor Cyan
