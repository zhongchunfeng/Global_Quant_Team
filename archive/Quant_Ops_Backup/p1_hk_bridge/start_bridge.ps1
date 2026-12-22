<#
.SYNOPSIS
P1 香港 WinServer2022 只读 MT5 执行桥启动与防火墙收敛脚本（幂等）。
.DESCRIPTION
1. 仅放行 NUC 的 Tailscale IP 访问本机 8700 端口；
2. 无窗口后台启动 uvicorn（规避 QuickEdit 假死）。
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$BindHost,

    [Parameter(Mandatory = $true)]
    [string]$NucTailscaleIp,

    [int]$Port = 8700,
    [string]$PythonExe = "C:\Quant\venv\Scripts\python.exe",
    [string]$WorkDir = "C:\Quant\p1_hk_bridge"
)

$ErrorActionPreference = "Stop"

if (-not $env:BRIDGE_HMAC_SECRET) {
    throw "请先在当前会话或系统环境变量中设置 BRIDGE_HMAC_SECRET"
}

$RuleName = "Allow-NUC-Tailscale-MT5-Bridge-$Port"
$existing = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
if (-not $existing) {
    New-NetFirewallRule `
        -DisplayName $RuleName `
        -Direction Inbound `
        -Action Allow `
        -Protocol TCP `
        -LocalPort $Port `
        -RemoteAddress $NucTailscaleIp | Out-Null
    Write-Host "[ok] 已创建防火墙白名单规则: $RuleName (仅允许 $NucTailscaleIp)"
} else {
    Write-Host "[keep] 防火墙规则已存在: $RuleName"
}

$logDir = Join-Path $WorkDir "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

Start-Process `
    -FilePath $PythonExe `
    -ArgumentList "-m", "uvicorn", "mt5_bridge:app", "--host", $BindHost, "--port", $Port `
    -WorkingDirectory $WorkDir `
    -WindowStyle Hidden

Write-Host "✅ HK MT5 只读执行桥已后台启动: http://${BindHost}:${Port}"
